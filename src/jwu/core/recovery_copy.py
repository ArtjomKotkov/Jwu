"""Owner CLI only. Copy existing blobs, never stage from the source filesystem.

The caller must exclude direct writers to the target. Git's index.lock excludes
cooperating Git writers only. An interrupted publication leaves a private
index.lock directory with originals and a manifest for manual reconciliation.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from . import gitpolicy, job_access, jobremoval, linked_worktree
from .job_transfer import pending_operations


class CopyError(ValueError):
    pass


def _require(ok, message="Состояние копии неоднозначно или изменилось. Нужна новая сверка."):
    if not ok:
        raise CopyError(message)


def _git(root, *args, data=None, index=None, codes=(0,)):
    env = dict(PATH=os.environ.get("PATH", os.defpath), LC_ALL="C",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    env.update(GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="",
               GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0")
    if index:
        env["GIT_INDEX_FILE"] = str(index)
    p = subprocess.run(["git", "-C", str(root), "-c", "core.fsmonitor=false",
                        "-c", "core.hooksPath=/dev/null",
                        "-c", "core.untrackedCache=false", *args],
                       env=env, input=data, capture_output=True, timeout=15)
    _require(p.returncode in codes and not p.stderr, "Git не подтвердил состояние копии.")
    return p.stdout


def _runner(cmd):
    return 0, _git(cmd[2], *cmd[3:]).decode()


_SENSITIVE = re.compile(
    rb"secret|password|passwd|credential|token|api[-_ ]?key|private[-_ ]?key|authorization|"
    rb"(?:access|signing|auth|session)[-_ ]?key|(?:pwd|pass|key)\s*[:=]|xox[baprs]-|glpat-|"
    rb"bearer\s|://[^/\s]+:[^/\s]+@|AKIA[A-Z0-9]{16}|gh[pousr]_|github_pat_|sk-[a-z0-9]{12}|"
    rb"-----BEGIN |[a-z0-9+/=_-]{48,}", re.I)
_LIMIT = 8 << 20


def _selection(paths):
    _require(type(paths) is list and 0 < len(paths) <= 32, "Выберите от 1 до 32 файлов.")
    selected = {}
    for item in paths:
        _require(type(item) is str)
        layer, sep, name = item.partition(":")
        if not sep:
            layer, name = "both", item
        _require(layer in ("both", "staged", "worktree", "untracked")
                 and len(name) <= 512 and name.casefold() not in {p.casefold() for p in selected}
                 and all(re.fullmatch(r"[\w][\w. -]*", part) and not part.endswith((" ", "."))
                         for part in name.split("/"))
                 and not _SENSITIVE.search(name.encode())
                 and not re.search(r"(?i)(^|/)(id_[^/]+|env|keyring|auth|cookies)(\.|$)|"
                                  r"\.(pem|key|pfx|p12|jks|env|db|sqlite|kdbx|der)$", name),
                 "Небезопасный путь, слой или повтор выбора.")
        selected[name] = layer
    return dict(sorted(selected.items()))


def _binding(store, ids, session):
    ws = store.get_workspace(store.workspace_id)
    _require(ws and not ws.archived and session and session.strip() == session and session != "manual",
             "Укажите workspace и сессию назначенного исполнителя цели (JWU_SESSION_NAME).")
    rows = []
    for number in ids:
        row = store._job_transition_row(number)
        resource = store.job_worktree(number)
        _require(row and resource and resource["meta"].get("relation") == "owned"
                 and resource["meta"]["repo"] in {p.path for p in ws.paths})
        _require(not pending_operations(store, store.get_job(number)),
                 "Сначала сверьте незавершённые операции и ресурсы обеих работ.")
        store.check_worktree_path(resource["ref"], resource_id=resource["id"], include_paths=True)
        if number == ids[1]:
            _require(row["status"] == "active" and store.conn.execute(
                "SELECT 1 FROM job_assignments WHERE job_id=? AND session=? AND lifecycle_token=?",
                (row["id"], session, row["lifecycle_token"])).fetchone(),
                "Цель должна быть активной работой текущего исполнителя.")
            store.require_job_executor(row["id"], session)
            job_access.require_write(store, number)
        rows.append((row["id"], row["lifecycle_token"], row["status"], resource))
    return ((store.workspace_id, ws.slug), str(Path(store.path).resolve()), session, rows,
            gitpolicy.load_existing(store))


def _identity(resource, locked=False):
    meta = resource["meta"]
    root = Path(resource["ref"])
    ident = linked_worktree.identify(_runner, root, source=Path(meta["repo"]))
    _require(ident.root == root and str(ident.main) == meta["repo"] and ident.branch == meta["branch"]
             and ident.entry.lock is None and all(meta.get(k) == v for k, v in ident.registration_meta().items()))
    for entry in ident.admin.iterdir():
        if entry.name == "index.lock" and locked:
            continue
        _require(not entry.name.endswith(".lock") and entry.name not in {
            "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "REBASE_HEAD", "BISECT_START",
            "rebase-apply", "rebase-merge", "sequencer", "AUTO_MERGE", "MERGE_AUTOSTASH"},
            "Обнаружена блокировка или незавершённая операция Git.")
    _require(not _git(root, "config", "--name-only", "--get-regexp",
                      r"^(filter\..*\.(clean|process|smudge)|core\.(sparsecheckout|splitindex)|"
                      r"extensions\.(worktreeconfig|partialclone)|remote\..*\.promisor)$", codes=(0, 1)),
             "Фильтры и нестандартные рабочие копии не поддерживаются.")
    _require(not _git(root, "rev-parse", "--shared-index-path").strip(),
             "Разделённый индекс не поддерживается.")
    return ident


def _entries(root, *, tree=False, index=None):
    raw = (_git(root, "ls-tree", "-rz", "HEAD") if tree else
           _git(root, "ls-files", "--stage", "-v", "-z", index=index))
    result = {}
    for entry in raw.decode().split("\0"):
        if not entry:
            continue
        fields, name = entry.split("\t", 1)
        if tree:
            mode, kind, oid = fields.split()
            _require(kind == "blob")
        else:
            tag, mode, oid, stage = fields.split()
            _require(tag == "H" and stage == "0", "Конфликт или скрывающий флаг индекса.")
        _require(mode in ("100644", "100755") and name not in result,
                 "Ссылки, подмодули и нестандартный индекс не поддерживаются.")
        result[name] = (mode, oid)
    return result


def _stamp(st):
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns


def _read(path, *, parent=None, limit=_LIMIT, replacing=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    except FileNotFoundError:
        return None
    try:
        st = os.fstat(fd)
        _require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1 and st.st_size <= limit
                 and not st.st_mode & 0o7000, "Нужен небольшой обычный файл без ссылок.")
        if replacing:
            _require(st.st_uid == os.geteuid(), "Файл цели принадлежит другому пользователю.")
            try:
                jobremoval._Native().plain_metadata(fd, st, "target")
            except jobremoval.Keep:
                raise CopyError("Не удалось безопасно сохранить атрибуты или ACL цели.") from None
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(limit + 1)
        _require(len(data) == st.st_size and _stamp(st) == _stamp(os.fstat(fd))
                 and _stamp(st) == _stamp(os.stat(path, dir_fd=parent, follow_symlinks=False)))
        return _stamp(st), data
    finally:
        os.close(fd)


def _parent(stack, root, name):
    fd = None
    for part in (root, *name.split("/")[:-1]):
        fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        stack.callback(os.close, fd)
        if part != root:
            _require(".git" not in os.listdir(fd), "Вложенная рабочая копия.")
    return fd, name.split("/")[-1]


def _blob(file, head):
    if file is None:
        return None
    stamp, data = file
    h = hashlib.sha1() if len(head) == 40 else hashlib.sha256()
    h.update(f"blob {len(data)}\0".encode())
    h.update(data)
    return ("100755" if stamp[2] & 0o100 else "100644", h.hexdigest())


def _check_tree(ident, expected):
    """Compare actual bytes, including ignored and stat-cache-hidden collisions."""
    seen = set()
    total = 0

    def fail(exc):
        raise exc

    for folder, dirs, files, fd in os.fwalk(ident.root, onerror=fail):
        for name in dirs:
            _require(name != ".git" and stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode))
        for name in files:
            rel = str((Path(folder) / name).relative_to(ident.root))
            if rel == ".git":
                continue
            _require(rel in expected, "В цели есть посторонние или игнорируемые файлы.")
            file = _read(name, parent=fd, limit=64 << 20)
            _require(file and _blob(file, ident.head) == expected[rel], "Рабочее дерево цели изменено.")
            total += len(file[1])
            _require(total <= 512 << 20)
            seen.add(rel)
    _require(seen == expected.keys(), "В цели отсутствуют файлы.")


def _safe_blob(root, entry):
    if entry is None:
        return None
    mode, oid = entry
    _require(int(_git(root, "cat-file", "-s", oid)) <= _LIMIT)
    data = _git(root, "cat-file", "blob", oid)
    _require(not _SENSITIVE.search(data), "Подозрение на секрет. Копирование запрещено.")
    return mode, data


@dataclass
class _Plan:
    source: linked_worktree.Identity
    target: linked_worktree.Identity
    base: dict
    index: dict
    tree: dict
    files: dict
    originals: dict
    source_state: tuple
    target_index: tuple
    layers: list
    token: str


def _check_intent(ident):
    # Intent-to-add looks like the empty blob in ls-files --stage.
    def changes(visibility):
        return _git(ident.root, "diff", "--cached", "--name-only", "-z", "--no-renames",
                    "--no-ext-diff", "--no-textconv", visibility, "HEAD", "--")

    _require(changes("--ita-visible-in-index") == changes("--ita-invisible-in-index"),
             "Незавершённое добавление в индекс.")


def _source(ident, selected):
    raw = _read(ident.admin / "index", limit=64 << 20)
    _require(raw)
    index = _entries(ident.root)
    _check_intent(ident)
    files = {}
    with ExitStack() as stack:
        for name in selected:
            fd, leaf = _parent(stack, ident.root, name)
            files[name] = _read(leaf, parent=fd)
    _require(_read(ident.admin / "index", limit=64 << 20) == raw)
    return raw, index, files


def _plan(binding, selected, locked=False):
    *_, rows, policy = binding
    src = _identity(rows[0][-1])
    dst = _identity(rows[1][-1], locked)
    _require(src.common == dst.common and src.head == dst.head and src.branch != dst.branch
             and src.admin != dst.admin and src.root != dst.root and src.root not in dst.root.parents
             and dst.root not in src.root.parents and src.nodes[0] != dst.nodes[0]
             and dst.nodes[0][0] == dst.nodes[2][0])
    origins = [_git(root, "remote", "get-url", "origin").decode().strip()
               for root in (src.root, dst.root, src.main)]
    remote = gitpolicy.remote_slug(origins[0])
    _require(remote and len(set(origins)) == 1)
    for op in ("add", "git:update-index"):
        decision = gitpolicy.decide(policy, op, remote=remote, branch=dst.branch, where="job")
        _require(decision.level in ("allow", "ask"), "Политика Git не разрешает подготовку изменений.")
    for ident in (src, dst):
        _require(not _git(ident.root, "check-ignore", "--no-index", "-z", "--stdin",
                          data=b"".join(n.encode() + b"\0" for n in selected), codes=(0, 1)),
                 "Игнорируемые файлы переносить нельзя.")
    base = _entries(dst.root, tree=True)
    target_index = _read(dst.admin / "index", limit=64 << 20, replacing=True)
    _require(target_index and _entries(dst.root) == base, "Индекс цели не чист.")
    _check_intent(dst)
    _check_tree(dst, base)
    source_state = _source(src, selected)
    _, staged, working = source_state
    index, tree = base.copy(), base.copy()
    files, originals, layers = {}, {}, []
    for name, layer in selected.items():
        old, new = base.get(name), staged.get(name)
        raw = working[name]
        live = _blob(raw, src.head)
        untracked = new is None and live is not None
        _require(not untracked or layer == "untracked" or layer == "staged",
                 "Новый файл требует явного выбора untracked:путь.")
        _require(layer != "untracked" or untracked)
        _require(layer != "worktree" or old == new, "Рабочая версия зависит от индекса. Выберите оба слоя.")
        _require(layer != "staged" or old != new)
        _require(old != new or new != live, "Выбран неизменённый файл.")
        _safe_blob(dst.root, old)
        cached = _safe_blob(src.root, new)
        if raw and layer != "staged":
            _require(not _SENSITIVE.search(raw[1]), "Подозрение на секрет. Копирование запрещено.")
        final = new if layer == "staged" else live
        if new is None:
            index.pop(name, None)
        else:
            index[name] = new
        if final is None:
            tree.pop(name, None)
        else:
            tree[name] = final
        with ExitStack() as stack:
            fd, leaf = _parent(stack, dst.root, name)
            originals[name] = _read(leaf, parent=fd, replacing=True)
            _require(_blob(originals[name], dst.head) == old)
            if originals[name]:
                _require(originals[name][0][0] == dst.nodes[2][0])
        if old != final:
            files[name] = cached if layer == "staged" else ((live[0], raw[1]) if raw else None)
        layers.append(dict(path=name, selection=layer, staged=old != new, worktree=new != final and new is not None,
                           untracked=new is None and final is not None, deleted=final is None))
    digest = hashlib.sha256()
    for part in (binding, origins, src, dst, selected, base, source_state[1]):
        digest.update(repr(part).encode() + b"\0")
    for file in (target_index, source_state[0], *working.values(), *originals.values()):
        digest.update(repr(file and file[0]).encode() + b"\0")
        if file:
            digest.update(hashlib.sha256(file[1]).digest())
    return _Plan(src, dst, base, index, tree, files, originals, source_state, target_index, layers, digest.hexdigest())


def _write(path, data, mode=0o600):
    with path.open("xb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def _prepare(plan, lock):
    changes = {}
    for name, file in plan.files.items():
        candidate = lock / f"new-{len(changes)}"
        if file:
            original = plan.originals[name]
            mode = stat.S_IMODE(original[0][2]) if original else 0o600
            mode = mode | 0o100 if file[0] == "100755" else mode & ~0o111
            _write(candidate, file[1], mode)
        changes[name] = candidate if file else None
    if plan.index != plan.base:
        candidate = lock / "candidate"
        _write(candidate, plan.target_index[1])
        records = []
        for name in plan.originals:
            mode, oid = plan.index.get(name, ("0", "0" * len(plan.target.head)))
            records.append(f"{mode} {oid}\t{name}\0".encode())
        _git(plan.target.root, "update-index", "-z", "--index-info", data=b"".join(records), index=candidate)
        candidate.chmod(stat.S_IMODE(plan.target_index[0][2]))
        _require(_entries(plan.target.root, index=candidate) == plan.index)
        changes[None] = candidate
    _write(lock / "manifest", json.dumps({"head": plan.target.head, "paths": list(changes),
                                          "preview_token": plan.token}).encode())
    return changes


def _install(fd, leaf, original, candidate, backup, journal):
    _require(_read(leaf, parent=fd, limit=64 << 20, replacing=True) == original)
    if original and candidate:
        _require(os.stat(leaf, dir_fd=fd, follow_symlinks=False).st_gid == candidate.lstat().st_gid,
                 "Перенос изменил бы группу файла цели.")
    # Register rollback before the rename: interruption may follow the syscall immediately.
    journal.append((fd, leaf, backup, original, None))
    if original:
        os.rename(leaf, backup, src_dir_fd=fd)
        moved = _read(backup, limit=64 << 20)
        _require(moved[0][:-1] == original[0][:-1] and moved[1] == original[1])
    if candidate:
        expected = _read(candidate, limit=64 << 20)
        # Record the intended inode before linking; a signal may arrive after either syscall.
        journal[-1] = (fd, leaf, backup, original, expected)
        try:
            os.link(candidate, leaf, dst_dir_fd=fd, follow_symlinks=False)
        finally:
            if candidate.exists():
                candidate.unlink()
        installed = _read(leaf, parent=fd, limit=64 << 20)
        _require(installed and installed[0][:-1] == expected[0][:-1] and installed[1] == expected[1])
        journal[-1] = (fd, leaf, backup, original, installed)


def _rollback(journal):
    for fd, leaf, backup, original, installed in reversed(journal):
        if original and not backup.exists():
            _require(_read(leaf, parent=fd, limit=64 << 20) == original)
            continue
        if installed and (live := _read(leaf, parent=fd, limit=64 << 20)):
            _require(live[0][:-1] == installed[0][:-1] and live[1] == installed[1])
            aside = backup.with_suffix(".undo")
            os.rename(leaf, aside, src_dir_fd=fd)
            moved = _read(aside, limit=64 << 20)
            if moved[0][:-1] != installed[0][:-1] or moved[1] != installed[1]:
                os.link(aside, leaf, dst_dir_fd=fd, follow_symlinks=False)
                raise CopyError("Цель изменена извне.")
        if original:
            os.link(backup, leaf, dst_dir_fd=fd, follow_symlinks=False)
            backup.unlink()
        restored = _read(leaf, parent=fd, limit=64 << 20)
        _require((not original and not restored) or
                 (original and restored and restored[0][:-1] == original[0][:-1] and restored[1] == original[1]))


def _verify_journal(journal):
    for fd, leaf, backup, original, installed in journal:
        _require(_read(leaf, parent=fd, limit=64 << 20) == installed)
        if original:
            saved = _read(backup, limit=64 << 20)
            _require(saved and saved[0][:-1] == original[0][:-1] and saved[1] == original[1])


def _publish(store, ids, session, binding, selected, plan):
    dst = plan.target
    lock = dst.admin / "index.lock"
    lock.mkdir(mode=0o700)
    node = lock.lstat()
    retain = False
    try:
        changes = _prepare(plan, lock)
        _require(_plan(binding, selected, True).token == plan.token)
        with ExitStack() as stack:
            journal = []
            try:
                with store.job_write():
                    _require(_binding(store, ids, session) == binding)
                    for n, (name, candidate) in enumerate(changes.items()):
                        if name is None:
                            fd, leaf = _parent(stack, dst.admin, "index")
                            original = plan.target_index
                        else:
                            fd, leaf = _parent(stack, dst.root, name)
                            original = plan.originals[name]
                        _install(fd, leaf, original, candidate, lock / f"old-{n}", journal)
                _require(_entries(dst.root) == plan.index)
                _check_tree(dst, plan.tree)
                _require(_source(plan.source, selected) == plan.source_state
                         and _identity(binding[3][0][-1]) == plan.source
                         and _identity(binding[3][1][-1], True) == dst
                         and _binding(store, ids, session) == binding)
                _verify_journal(journal)
                with store.job_write():
                    _require(_binding(store, ids, session) == binding)
                    store._insert_job_record(
                        ids[1], f"Перенесены изменения из работы №{ids[0]}: "
                        f"{len(selected)} файлов, снимок {plan.token[:16]}. Требуется проверка.",
                        kind="phase", commit=plan.source.head, branch=dst.branch)
            except BaseException:
                try:
                    _rollback(journal)
                except BaseException:
                    retain = True
                    raise CopyError("Цель изменена извне или откат неполный. Сохранён index.lock; нужна ручная сверка.") from None
                raise
    finally:
        if not retain:
            _require(os.path.samestat(node, lock.lstat()))
            paths = list(lock.iterdir())
            _require(all(re.fullmatch(r"manifest|candidate|new-\d+|old-\d+(?:\.undo)?", path.name)
                         and stat.S_ISREG(path.lstat().st_mode) for path in paths),
                     "В index.lock есть неизвестные данные; нужна ручная сверка.")
            for path in paths:
                path.unlink()
            lock.rmdir()


def copy_changes(store, source_id: int, target_id: int, paths: list[str], *, session: str,
                 preview_token: str = "", user_approved: bool = False, apply: bool = False) -> dict:
    """Plain path = both tracked layers; staged:, worktree:, untracked: narrow the selection.

    untracked: also reproduces an underlying staged deletion, visible in the preview.
    A successful apply grants no rights to either job and creates no commits or refs.
    """
    ids = source_id, target_id
    _require(all(type(n) is int and n > 0 for n in ids) and source_id != target_id
             and type(session) is str and type(apply) is bool)
    selected = _selection(paths)
    try:
        binding = _binding(store, ids, session)
        plan = _plan(binding, selected)
        _require(binding == _binding(store, ids, session))
        if apply:
            _require(user_approved is True and type(preview_token) is str and preview_token == plan.token
                     and not store.conn.in_transaction and not store.conn.execute("PRAGMA query_only").fetchone()[0],
                     "Нужны актуальное превью и отдельное подтверждение.")
            _publish(store, ids, session, binding, selected, plan)
        return dict(ok=True, applied=apply, workspace=binding[0][1], source_id=source_id, target_id=target_id,
                    head=plan.source.head, files=plan.layers, preview_token=plan.token)
    except CopyError:
        raise
    except Exception:
        raise CopyError("Копирование не подтверждено. Сверьте обе копии и блокировку индекса цели.") from None
