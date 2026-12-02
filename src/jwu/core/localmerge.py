"""Merge exact local branch tips without checking out or updating a working tree."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import stat
import subprocess
import tempfile
import unicodedata
from contextlib import ExitStack, contextmanager
from pathlib import Path

from . import gitops as go, gitpolicy as gp, linked_worktree, resource_paths

_HEADS = "refs/heads/"
_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_TIMEOUT = 60


class _Git:
    def __init__(self, root: Path):
        self.root = root
        # Ambient Git state must not redirect the repository, index or objects.
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="", GIT_OPTIONAL_LOCKS="0",
                        GIT_TERMINAL_PROMPT="0", GIT_GRAFT_FILE=os.devnull, LC_ALL="C")

    def cmd(self, *args: str) -> list[str]:
        return ["git", "--no-replace-objects", "-c", "advice.graftFileDeprecated=false", "-C", str(self.root), *args]

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self.cmd(*args), stdin=subprocess.DEVNULL, capture_output=True,
                                  env={**self.env, **env}, timeout=_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise go.GitOpError(f"Не удалось выполнить git {args[0]}: {exc}") from exc

    def read(self, *args: str) -> str:
        proc = self.run(*args)
        if proc.returncode:
            raise go.GitOpError(f"git {args[0]}: {_error(proc.stderr)}")
        return os.fsdecode(proc.stdout).rstrip("\n")


def _error(raw: bytes) -> str:
    return raw.decode(errors="replace").strip()[-600:] or "Git не подтвердил результат"


def _repo(store, path: str) -> tuple[_Git, str]:
    try:
        root = resource_paths.canonical(path)
    except resource_paths.PathConflict as exc:
        raise go.GitOpError(str(exc)) from exc
    ws = store.get_workspace(store.workspace_id)
    if not ws or ws.archived or not any(entry.path == str(root) for entry in ws.paths):
        raise go.GitOpError("Укажи точный зарегистрированный корень репозитория в выбранном воркспейсе")
    git = _Git(root)
    if git.read("rev-parse", "--show-toplevel") != str(root):
        raise go.GitOpError("Путь не является корнем зарегистрированного Git-репозитория")
    if _worktrees(git)[0].path != root:
        raise go.GitOpError("Укажи основной зарегистрированный репозиторий, не связанную рабочую копию")
    # get-url reads only local config (including insteadOf) for the existing policy identity.
    origin = git.run("remote", "get-url", "origin")
    if origin.returncode not in (0, 2):
        raise go.GitOpError(f"Не удалось определить политику репозитория: {_error(origin.stderr)}")
    remote = gp.remote_slug(os.fsdecode(origin.stdout).rstrip("\n")) if origin.returncode == 0 else ""
    return git, remote


def _ref(git: _Git, branch: str) -> str:
    if not branch.startswith(_HEADS):
        if branch.startswith(("refs/", "-")) or branch in ("HEAD", "@") or _OID.fullmatch(branch):
            raise go.GitOpError("Укажи точное имя локальной ветки (refs/heads/…), не ревизию или remote")
        branch = _HEADS + branch
    if "\0" in branch or git.run("check-ref-format", branch).returncode:
        raise go.GitOpError(f"Некорректное имя локальной ветки: {branch!r}")
    return branch


def _tip(git: _Git, ref: str) -> str:
    # No DWIM, peeling, or following a symbolic branch to a different ref.
    stdout = git.read("for-each-ref", "--format=%(refname)%00%(objectname)%00%(objecttype)%00%(symref)", "--", ref)
    for row in stdout.split("\n"):
        name, *data = row.split("\0")
        if name == ref:
            if len(data) == 3 and data[1:] == ["commit", ""] and _OID.fullmatch(data[0]):
                return data[0]
            break
    raise go.GitOpError(f"Не найдена прямая локальная ветка с коммитом: {ref!r}")


def _worktrees(git: _Git) -> list[linked_worktree.Entry]:
    def run(cmd: list[str]) -> tuple[int, str]:
        proc = git.run(*cmd[3:])
        return proc.returncode, os.fsdecode(proc.stdout)

    try:
        return linked_worktree.entries(run, git.root)
    except linked_worktree.WorktreeIdentityError as exc:
        raise go.GitOpError(str(exc)) from exc


def _checkout(rows: list[linked_worktree.Entry], target: str) -> str:
    # Be conservative on case/Unicode-folding filesystems.
    marker = unicodedata.normalize("NFD", f"branch {target}").casefold()
    return next((str(r.path) for r in rows if any(unicodedata.normalize("NFD", f).casefold() == marker
                                                 for f in r.fields)), "")


@contextmanager
def _lock_checkouts(git: _Git, rows: list[linked_worktree.Entry], source: str):
    """Keep normal checkout/index writers out until the prepared ref update commits."""
    fmt = git.read("rev-parse", "--show-ref-format")
    if fmt == "--show-ref-format":  # Older versions only implement the files backend.
        setting = git.run("config", "--get", "extensions.refstorage")
        if setting.returncode == 1 and not setting.stdout and not setting.stderr:
            fmt = "files"
    if fmt != "files":
        raise go.GitOpError("Не удалось подтвердить файловый формат ссылок Git для безопасного слияния")
    common = git.read("rev-parse", "--path-format=absolute", "--git-common-dir")
    with ExitStack() as locks:
        try:
            for row in rows:
                wt = _Git(row.path)
                if (row.prunable or wt.read("rev-parse", "--show-toplevel") != str(row.path)
                        or wt.read("rev-parse", "--path-format=absolute", "--git-common-dir") != common):
                    raise go.GitOpError(f"Не удалось подтвердить рабочую копию {row.path}")
                admin = Path(wt.read("rev-parse", "--absolute-git-dir"))
                if (not admin.is_absolute() or admin != admin.resolve()
                        or not stat.S_ISREG((admin / "HEAD").lstat().st_mode)):
                    raise go.GitOpError(f"Не удалось подтвердить каталог Git рабочей копии {row.path}")
                # A files-backend transaction verifies the main checkout's
                # HEAD itself when it verifies that checkout's source ref.
                transaction_owns_head = row.path == git.root and f"branch {source}" in row.fields
                for name in (("index.lock",) if transaction_owns_head else ("index.lock", "HEAD.lock")):
                    path = admin / name
                    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    try:
                        identity = os.fstat(fd)
                        locks.callback(_release_lock, path, identity)
                    finally:
                        os.close(fd)
                if any(os.path.lexists(admin / name) for name in ("rebase-merge", "rebase-apply", "BISECT_START")):
                    raise go.GitOpError(f"В рабочей копии {row.path} идёт rebase или bisect")
        except OSError as exc:
            raise go.GitOpError(f"Не удалось безопасно заблокировать рабочие копии: {exc}") from exc
        yield


def _release_lock(path: Path, identity: os.stat_result) -> None:
    try:
        if os.path.samestat(path.lstat(), identity):
            path.unlink()
    except FileNotFoundError:
        pass


def _ancestor(git: _Git, older: str, newer: str) -> bool:
    proc = git.run("merge-base", "--is-ancestor", older, newer)
    if proc.returncode not in (0, 1):
        raise go.GitOpError(f"Не удалось проверить историю веток: {_error(proc.stderr)}")
    return proc.returncode == 0


def _merge_tree(git: _Git, target: str, source: str, **env: str) -> tuple[str, list[str]]:
    drivers = git.run("config", "--get-regexp", r"^merge\..*\.driver$")
    if drivers.returncode != 1 or drivers.stderr:
        raise go.GitOpError("Нельзя безопасно проверить слияние: внешние merge-драйверы или ошибка Git config")
    renormalize = git.run("config", "--bool", "--get", "merge.renormalize")
    if (renormalize.returncode, renormalize.stdout, renormalize.stderr) not in ((1, b"", b""), (0, b"false\n", b"")):
        raise go.GitOpError("Нельзя безопасно проверить слияние с merge.renormalize")
    proc = git.run("merge-tree", "--write-tree", "--name-only", "--no-messages", "-z", target, source, **env)
    fields = os.fsdecode(proc.stdout).split("\0")
    tree, *paths = fields[:-1] if fields[-1] == "" else ("",)
    if _OID.fullmatch(tree):
        if proc.returncode == 0 and not paths:
            return tree, []
        if proc.returncode == 1 and paths and all(paths):
            return "", list(dict.fromkeys(paths))
    raise go.GitOpError(f"Git не смог однозначно проверить слияние: {_error(proc.stderr)}")


def _preview_tree(git: _Git, target: str, source: str) -> tuple[str, list[str]]:
    objects = git.read("rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="jwu-local-merge-") as tmp:
        info = Path(tmp) / "info"
        info.mkdir()
        (info / "alternates").write_bytes(os.fsencode(objects) + b"\n")
        return _merge_tree(git, target, source, GIT_OBJECT_DIRECTORY=tmp)


def _check_ref_hooks(git: _Git) -> None:
    # --git-path honors core.hooksPath, including relative paths. Never run a
    # hook to test for it or redirect hooksPath to make the transaction pass.
    hook = Path(git.read("rev-parse", "--path-format=absolute", "--git-path", "hooks/reference-transaction"))
    if not hook.is_absolute():
        raise go.GitOpError("Не удалось определить путь хука reference-transaction")
    try:
        mode = hook.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise go.GitOpError(f"Не удалось проверить хук reference-transaction: {exc}") from exc
    else:
        if not stat.S_ISREG(mode) or os.access(hook, os.X_OK):
            raise go.GitOpError("Локальное слияние запрещено: обнаружен хук reference-transaction")
    # Newer Git also supports hooks declared entirely in configuration. Fail
    # closed on an event declaration rather than guessing which command runs.
    configured = git.run("config", "--get-regexp", r"^hook\..*\.event$", "^reference-transaction$")
    if (configured.returncode, configured.stdout, configured.stderr) != (1, b"", b""):
        raise go.GitOpError("Настроен хук reference-transaction или не удалось проверить конфигурацию Git")


def _ref_update(git: _Git, rows: list[linked_worktree.Entry], source: str, target: str,
                source_sha: str, target_sha: str, result_sha: str) -> None:
    def send(proc, commands: str) -> None:
        proc.stdin.write(os.fsencode(commands))
        proc.stdin.flush()

    def expect(proc, phase: str) -> None:
        if not select.select([proc.stdout], [], [], _TIMEOUT)[0] or proc.stdout.readline() != f"{phase}: ok\n".encode():
            raise go.GitOpError("Git не подтвердил транзакцию веток")

    committing = False
    with _lock_checkouts(git, rows, source), tempfile.TemporaryFile() as errors:
        _check_ref_hooks(git)
        try:
            with subprocess.Popen(git.cmd("update-ref", "-m", f"jwu local merge {source}", "--stdin"),
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors,
                                  env=git.env, bufsize=0) as proc:
                try:
                    send(proc, f"start\noption no-deref\nverify {source} {source_sha}\n"
                         f"option no-deref\nupdate {target} {result_sha} {target_sha}\nprepare\n")
                    expect(proc, "start")
                    expect(proc, "prepare")
                    # Checking just the old OID can accept a symref with the same peeled OID.
                    if _tip(git, source) != source_sha or _tip(git, target) != target_sha:
                        raise go.GitOpError("SHA или тип локальной ветки изменился")
                    latest = _worktrees(git)
                    if latest != rows or _checkout(latest, target):
                        raise go.GitOpError("Список или состояние рабочих копий изменилось")
                    committing = True
                    send(proc, "commit\n")
                    expect(proc, "commit")
                    proc.stdin.close()
                    if proc.wait(timeout=_TIMEOUT):
                        raise go.GitOpError("Git не завершил транзакцию веток")
                finally:
                    if proc.poll() is None:
                        # EOF aborts a prepared transaction and releases Git's own ref locks.
                        proc.stdin.close()
                        try:
                            proc.wait(timeout=2)
                        except subprocess.TimeoutExpired:
                            proc.kill()
        except (go.GitOpError, OSError, subprocess.TimeoutExpired) as exc:
            errors.seek(0)
            detail = errors.read(32768)
            state = ("Не подтверждён итог записи — сначала проверь целевую ветку"
                     if committing else "Ветки не обновлены — повтори превью")
            raise go.GitOpError(f"{state}: {_error(detail) if detail else exc}") from exc


def _gate(ctx: go.Ctx, ops: list[str], user_approved: bool, detail: str) -> None:
    def priority(op: str) -> int:
        level = gp.decide(ctx.policy, op, remote=ctx.remote, branch=ctx.branch, where=ctx.where).level
        if level == "deny":
            return 0
        if level == "ask" and not user_approved:
            return 1
        if level == "grant" and not gp.available_grant(ctx.store, remote=ctx.remote, branch=ctx.branch, op=op,
                                                      head=ctx.head, policy=ctx.policy, detail=detail):
            return 2
        return 3

    for op in sorted(ops, key=priority):
        go.gate(ctx, op, user_approved=user_approved, detail=detail)


def local_merge(store, path, source, target, *, dry_run=True, expected_source="", expected_target="", expected_plan="",
                user_approved=False, notify=None) -> dict:
    """Preview/apply from the canonical registered repo. Only the target ref may change."""
    git, remote = _repo(store, path)
    src, dst = _ref(git, source), _ref(git, target)
    source_sha, target_sha = _tip(git, src), _tip(git, dst)
    if not dry_run and (expected_source, expected_target) != (source_sha, target_sha):
        raise go.GitOpError("Нужны полные совпадающие SHA обеих веток из свежего превью")
    source_branch, target_branch = src[len(_HEADS):], dst[len(_HEADS):]
    result = {"ok": True, "path": str(git.root), "dry_run": dry_run, "changed": False,
              "source": source_branch, "target": target_branch, "source_ref": src, "target_ref": dst,
              "source_sha": source_sha, "target_sha": target_sha,
              "expected_source": source_sha, "expected_target": target_sha,
              "conflicts": [], "checkout": "", "result_sha": ""}
    tree = ""
    if _ancestor(git, source_sha, target_sha):
        result.update(kind="already-up-to-date", result_sha=target_sha)
    elif _ancestor(git, target_sha, source_sha):
        result.update(kind="fast-forward", result_sha=source_sha)
    else:
        if git.read("rev-parse", "--is-shallow-repository") != "false":
            raise go.GitOpError("История неполная; трёхстороннее локальное слияние не проверено")
        tree, conflicts = _preview_tree(git, target_sha, source_sha)
        if conflicts:
            result.update(ok=False, kind="conflict", conflicts=conflicts)
        else:
            result.update(kind="merge", tree=tree)
    # Canonical, versioned snapshot shared by CLI and MCP, not an authorization token.
    snapshot = ["local-merge-v1", str(Path(store.path).resolve()), store.workspace_id, str(git.root),
                src, dst, source_sha, target_sha, result["kind"], tree]
    result["plan_id"] = hashlib.sha256(json.dumps(snapshot, separators=(",", ":")).encode("ascii")).hexdigest()
    if not dry_run and expected_plan != result["plan_id"]:
        raise go.GitOpError("Нужен точный expected_plan из свежего превью этих веток")
    if not result["ok"] or result["kind"] == "already-up-to-date":
        return result
    rows = _worktrees(git)
    if checkout := _checkout(rows, dst):
        return {**result, "ok": False, "blocked": "target-checked-out", "checkout": checkout}
    _check_ref_hooks(git)
    if dry_run:
        return result

    # Judge the branch being written, in the canonical repo, not the caller's checkout/HEAD.
    if (_tip(git, src), _tip(git, dst)) != (source_sha, target_sha):
        raise go.GitOpError("SHA веток изменились — повтори превью")
    ctx = go.Ctx(store, path, str(git.root), remote, target_branch, target_sha, "main",
                 gp.load_existing(store))  # Local grant request only; never call the external notifier.
    detail = (f"{gp.LOCAL_MERGE_GRANT_PREFIX}{src} ({source_sha}) → {dst} ({target_sha}); "
              f"{result['kind']}{' tree ' + tree if tree else ''}; {git.root}")
    _gate(ctx, ["local_merge", "commit"] if tree else ["local_merge"], user_approved, detail)
    if tree:
        _check_ref_hooks(git)
        checked_tree, _ = _merge_tree(git, target_sha, source_sha)
        if checked_tree != tree:
            raise go.GitOpError("Результат слияния изменился — повтори превью")
        result_sha = git.read("commit-tree", tree, "-p", target_sha, "-p", source_sha,
                              "-m", f"Merge branch '{source_branch}' into {target_branch}")
        if not _OID.fullmatch(result_sha):
            raise go.GitOpError("Git не подтвердил SHA merge-коммита")
    else:
        result_sha = source_sha
    _ref_update(git, rows, src, dst, source_sha, target_sha, result_sha)
    return {**result, "changed": True, "result_sha": result_sha}
