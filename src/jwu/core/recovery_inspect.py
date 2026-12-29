"""Read-only evidence for one registered checkout. A digest is not a writer lock."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import time
import unicodedata
from pathlib import Path

from . import bounded_process, jobremoval as probe, linked_worktree
from .store import JobWorktreeConflict


class _Blocked(Exception):
    """Only constant, public operation codes may be passed here."""


class _GitFailure(RuntimeError):
    """Keep subprocess failures distinct from linked_worktree identity errors."""


def _runner(deadline):
    # Never inherit repository overrides, trace destinations, helpers or user config.
    env = dict(PATH=os.environ.get("PATH", os.defpath), LC_ALL="C", GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_TERMINAL_PROMPT="0", GIT_NO_REPLACE_OBJECTS="1", GIT_OPTIONAL_LOCKS="0")
    budget = 32 * 1024 * 1024

    def run(cmd):
        nonlocal budget
        remaining = deadline - time.monotonic()
        if remaining <= 0 or budget <= 0:
            raise _Blocked("timeout" if remaining <= 0 else "output_limit")
        args = ["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                "-c", "protocol.allow=never", "-c", "core.hooksPath=/dev/null", *cmd[1:]]
        try:
            code, out, err = bounded_process.run(args, env=env, timeout=remaining,
                                                 max_output=min(budget, bounded_process.OUTPUT_LIMIT))
        except bounded_process.OutputLimitExceeded as exc:
            raise _Blocked("output_limit") from exc
        except OSError as exc:
            raise _GitFailure from exc
        budget -= len(out)
        if err or code not in (0, 1):
            raise _GitFailure
        return code, os.fsdecode(out)

    return run


def _operations(root, repo, branch):
    common = repo / ".git"
    admin = linked_worktree._pointer(root / ".git", b"gitdir: ")
    if admin.parent != common / "worktrees":
        raise _Blocked("identity")
    markers = {
        "rebase": ("REBASE_HEAD", "rebase-merge", "rebase-apply"),
        "cherry-pick": ("CHERRY_PICK_HEAD",), "revert": ("REVERT_HEAD",),
        "sequencer": ("sequencer",), "bisect": ("BISECT_START", "BISECT_LOG"),
        "merge": ("MERGE_HEAD", "MERGE_MSG", "MERGE_AUTOSTASH", "AUTO_MERGE", "SQUASH_MSG"),
        "lock": ("HEAD.lock", "index.lock", "locked"),
    }
    for operation, names in markers.items():
        for name in names:
            try:
                (admin / name).lstat()
            except FileNotFoundError:
                continue
            raise _Blocked(operation)
    if not branch or any(p in ("", ".", "..") for p in branch.split("/")):
        raise _Blocked("identity")
    for name in ("packed-refs.lock", "refs/stash.lock", "logs/refs/stash.lock",
                 "refs/heads/" + branch + ".lock", "config.lock"):
        try:
            (common / name).lstat()
        except FileNotFoundError:
            continue
        raise _Blocked("lock")


def _stash(run, root, common, size):
    # Shared stash: bind every entry, never expose messages or identities.
    tip = probe._read(run, root, "for-each-ref", "--format=%(objectname)", "refs/stash")
    log = common / "logs/refs/stash"
    if log.resolve() != log:
        raise _Blocked("stash")
    try:
        node = log.lstat()
    except FileNotFoundError:
        if tip:
            raise _Blocked("stash")
        return []
    if not stat.S_ISREG(node.st_mode) or node.st_nlink != 1 or node.st_size > 4 * 1024 * 1024:
        raise _Blocked("stash")
    with os.fdopen(os.open(log, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        if probe._stamp(os.fstat(stream.fileno())) != probe._stamp(node):
            raise OSError
        data = stream.read(node.st_size + 1)
    if len(data) != node.st_size or probe._stamp(log.lstat()) != probe._stamp(node):
        raise OSError
    entries = []
    for row in data.split(b"\n")[:-1]:
        if len(entries) >= 10000:
            raise _Blocked("stash")
        fields = row.split(b" ", 2)
        if len(fields) != 3 or not all(len(f) == size and re.fullmatch(b"[0-9a-f]+", f) for f in fields[:2]):
            raise _Blocked("stash")
        entries.append(fields[1].decode("ascii"))
    if (data and not data.endswith(b"\n")) or tip != (entries[-1] + "\n" if entries else ""):
        raise _Blocked("stash")
    return entries


def _layers(run, root, head):
    raw = probe._read(run, root, "ls-files", "--stage", "-v", "-z")
    tree = probe._read(run, root, "ls-tree", "-rz", head)
    # An intent-to-add entry can have the same blob and mode as a tracked empty file.
    def staged(visibility):
        return probe._read(run, root, "diff", "--cached", "--name-only", "-z", "--no-renames",
                           "--no-ext-diff", "--no-textconv", visibility, head, "--")
    if staged("--ita-visible-in-index") != staged("--ita-invisible-in-index"):
        raise _Blocked("intent_to_add")
    if any(value and not value.endswith("\0") for value in (raw, tree)):
        raise OSError
    rows = raw.split("\0")[:-1]
    for row in rows:
        if row.startswith("M ") or row.partition("\t")[0].endswith((" 1", " 2", " 3")):
            raise _Blocked("conflict")
        if not row.startswith("H "):
            raise _Blocked("index")
    index = probe._entries("\0".join(row[2:] for row in rows), index=True)
    base = probe._entries(tree, index=False)
    if any(mode == "120000" for mode, _ in (*base.values(), *index.values())):
        raise _Blocked("symlink")
    return base, index


def _counts(base, index, files, deadline, ignored_paths):
    spellings = {}
    for name in base.keys() | index.keys() | files.keys():
        if time.monotonic() >= deadline:
            raise _Blocked("timeout")
        if name.count("/") > 64:
            raise _Blocked("limit")
        for part in (Path(name), *Path(name).parents):
            key = unicodedata.normalize("NFD", str(part)).casefold()
            if spellings.setdefault(key, part) != part:
                raise _Blocked("collision")
    other = [name for name, live in files.items() if name not in index and live[0] != "directory"]
    ignored = {name for name in other if name in ignored_paths or name + "/" in ignored_paths}
    counts = dict(staged=sum(base.get(n) != index.get(n) for n in base.keys() | index.keys()),
                  unstaged=sum(files.get(n, ())[:2] != item for n, item in index.items()),
                  untracked=len(other) - len(ignored), ignored=len(ignored))
    return counts, sorted(ignored)


def _observe(resource, run, deadline, *, inheritance=False):
    meta = resource["meta"]
    root, repo, branch = Path(resource["ref"]), Path(meta["repo"]), meta["branch"]
    probe._canonical(root)
    probe._canonical(repo)
    _operations(root, repo, branch)
    # Reassigning a checkout preserves FETCH_HEAD; its bytes are bound by the receipt.
    with probe._checked_admin(root, repo, branch, observation=True) as checked:
        folder, mount, scan, gitfile, pointer, admin, admin_files, _ = checked
        scan.deadline = deadline
        identity = probe._identity(run, root, repo, branch)
        common = repo / ".git"
        expected = dict(git_common=str(common), git_admin=str(admin),
                        git_common_node=identity["common_node"][:2])
        if identity["admin"] != str(admin) or any(meta.get(k, v) != v for k, v in expected.items()):
            raise _Blocked("identity")
        head = identity["head"]
        # Compare the worktree by bytes, without index refresh or clean/smudge processes.
        if run(probe._git(root, "config", "--includes", "--name-only", "-z", "--get-regexp",
                          r"^(filter\..*\.(clean|process)|extensions\.refstorage)$")) != (1, ""):
            raise _Blocked("unsupported_config")
        base, index = _layers(run, root, head)
        from . import checkout_generated
        raw = probe._read(run, root, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
        untracked = probe._read(run, root, "ls-files", "--others", "--exclude-standard", "-z")
        scan.ignored_roots = checkout_generated.roots(raw, base.keys() | index.keys() | set(untracked.split("\0")))
        files, pointers = scan.tree(folder, mount, algorithm="sha1" if len(head) == 40 else "sha256")
        if pointers != {".git": pointer} or files.pop(".git")[2] != gitfile[2]:
            raise OSError
        counts, ignored = _counts(base, index, files, deadline, set(raw.split("\0")))
        counts["ignored"] += sum(max(0, scan.receipt["worktree:" + name][1] - 1)
                                 for name in ignored if files[name][0] == "ignored_tree")
        if inheritance and ignored:
            categories = set()
            for name in ignored:
                path = Path(name)
                if path.name.startswith(".env") or path.suffix in {".pem", ".key"} or path.name == ".npmrc":
                    categories.add("личная конфигурация")
                elif path.parent.name == "__pycache__" and path.suffix == ".pyc":
                    categories.add("кеш Python")
                else:
                    categories.add("неизвестные данные")
            raise _Blocked("В копии есть ignored: " + ", ".join(sorted(categories)) + ". Нужна сверка.")
        stash = _stash(run, root, common, len(head))
        counts["stash"] = len(stash)
        _operations(root, repo, branch)
        receipt = [resource["id"], identity, admin_files, base, index, files, ignored, stash, counts, scan.receipt]
        digest = hashlib.sha256(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        return dict(state="verified", head=head, dirty=any(counts.values()), digest=digest,
                    counts=counts, operation="")


def require_clean_tree(tree):
    deadline = time.monotonic() + 30
    try:
        snapshot = _observe(tree, _runner(deadline), deadline, inheritance=True)
    except _Blocked as exc:
        raise JobWorktreeConflict(str(exc)) from exc
    except (probe.Keep, _GitFailure, subprocess.SubprocessError) as exc:
        raise JobWorktreeConflict("Не удалось проверить содержимое копии.") from exc
    if snapshot["dirty"]:
        raise JobWorktreeConflict("В копии есть изменения или stash. Копия сохранена.")
    return snapshot["digest"]


def _probe_reason(exc):
    """Classify a private diagnostic without returning filenames or subprocess output."""
    message = str(exc).casefold()
    for reason, markers in (
            ("timeout", ("истекло время проверки",)),
            ("limit", ("бюджет", "слишком много", "глубина")),
            ("metadata", ("acl", "xattr", "resource fork", "флаги файла")),
            ("mount", ("монтирован",)),
            ("identity", ("принадлежит", "владелец", "репозиторий", "путь текущей ветки")),
            ("changed", ("изменил",)),
            ("git_admin", ("git admin",)),
            ("git", ("проверить git", "индекс", "head"))):
        if any(marker in message for marker in markers):
            return reason
    return "unsupported"


def checkout_snapshot(store, job) -> dict:
    """Observe twice, without mutations. Never return partial evidence as clean."""
    result = dict(state="unknown", digest="", head="", dirty=None, counts={}, operation="")
    deadline = time.monotonic() + 120
    try:
        def registration():
            if store.resource_generation(job.id) != (job.uid, job.lifecycle_token):
                raise _Blocked("generation")
            return store.job_worktree(job.id)

        resource = registration()
        if resource is None:
            return {**result, "state": "absent"}
        run = _runner(deadline)
        snapshot = _observe(resource, run, deadline)
        if (snapshot != _observe(resource, run, deadline) or registration() != resource
                or time.monotonic() >= deadline):
            raise _Blocked("changed")
        return snapshot
    except _Blocked as exc:
        return {**result, "state": "blocked", "operation": exc.args[0]}
    except JobWorktreeConflict:
        return {**result, "state": "blocked", "operation": "registration"}
    except subprocess.TimeoutExpired:
        return {**result, "operation": "timeout"}
    except _GitFailure:
        return {**result, "operation": "git"}
    except FileNotFoundError:
        return {**result, "operation": "missing"}
    except PermissionError:
        return {**result, "operation": "access"}
    except probe.Keep as exc:
        if time.monotonic() >= deadline:
            return {**result, "operation": "timeout"}
        return {**result, "state": "blocked", "operation": _probe_reason(exc)}
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, sqlite3.Error):
        return result
