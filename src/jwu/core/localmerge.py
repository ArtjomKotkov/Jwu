"""Merge exact local branch tips using native Git worktrees and merge."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import unicodedata
from contextlib import contextmanager, nullcontext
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

    def run(self, *args: str, data: bytes | None = None, **env: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(self.cmd(*args), input=data, stdin=subprocess.DEVNULL if data is None else None,
                                  capture_output=True,
                                  env={**self.env, **env}, timeout=_TIMEOUT)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise go.GitOpError(f"Не удалось выполнить git {args[0]}: {exc}") from exc

    def read(self, *args: str, **kwargs) -> str:
        proc = self.run(*args, **kwargs)
        if proc.returncode:
            raise go.GitOpError(f"git {args[0]}: {_error(proc.stderr)}")
        return os.fsdecode(proc.stdout).rstrip("\n")


def _error(raw: bytes) -> str:
    return raw.decode(errors="replace").strip()[-600:] or "Git не подтвердил результат"


def _runner(cmd: list[str]) -> tuple[int, str]:
    proc = _Git(Path(cmd[2])).run(*cmd[3:])
    return proc.returncode, os.fsdecode(proc.stdout)


def _repo(store, path: str, source: str) -> tuple[_Git, str, int | None]:
    try:
        root = resource_paths.canonical(path)
    except resource_paths.PathConflict as exc:
        raise go.GitOpError(str(exc)) from exc
    ws = store.get_workspace(store.workspace_id)
    registered = {entry.path for entry in ws.paths} if ws and not ws.archived else set()
    resource_id = None
    if (root / ".git").is_file():
        component = go.linked_component(store, root, runner=_runner)
        if not component or component[0] != store.workspace_id:
            raise go.GitOpError("Нужен зарегистрированный репозиторий или его рабочая копия")
        identity = component[1]
        main = identity.main
        job = go._job_of(store, str(root), strict=True)
        resource = store.job_worktree(job) if job else None
        if (identity.root != root or _HEADS + identity.branch != _ref(_Git(root), source)
                or (resource and (resource["ref"] != path or identity.branch != resource["meta"]["branch"]))):
            raise go.GitOpError("Источник не совпадает с зарегистрированной веткой работы или веткой личной копии")
        go.check_linked_origin(_runner, identity)
        root, resource_id = main, resource["id"] if resource else None
    if str(root) not in registered:
        raise go.GitOpError("Нужен зарегистрированный основной репозиторий")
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
    return git, remote, resource_id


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
    try:
        return linked_worktree.entries(_runner, git.root)
    except linked_worktree.WorktreeIdentityError as exc:
        raise go.GitOpError(str(exc)) from exc


def _target_checkout(git: _Git, target: str) -> str:
    # Never choose one of several equivalent/forced checkouts.
    marker = unicodedata.normalize("NFD", f"branch {target}").casefold()
    matches = [r for r in _worktrees(git) if any(unicodedata.normalize("NFD", f).casefold() == marker
                                                for f in r.fields)]
    if not matches:
        return ""
    if len(matches) != 1 or f"branch {target}" not in matches[0].fields:
        raise go.GitOpError("Неоднозначная целевая рабочая копия")
    return str(matches[0].path)


def _primary_id(git, store):
    store.check_worktree_path(git.root, include_paths=True)
    nodes = [git.root.stat(), Path(git.read("rev-parse", "--absolute-git-dir")).stat()]
    return [(s.st_dev, s.st_ino) for s in nodes]


def _checkout_id(store, primary, dest, ref, sha):
    if dest.root == primary.root:
        return _primary_id(dest, store)
    # A linked destination belongs to the same repository, but never take over a job's tree.
    component = go.linked_component(store, dest.root, runner=_runner)
    if not component or component[0] != store.workspace_id or component[1].main != primary.root:
        raise go.GitOpError("Целевая копия не принадлежит исходному репозиторию")
    identity = component[1]
    try:
        store.check_worktree_path(dest.root, include_paths=True)
        store.check_worktree_path(identity.admin, include_paths=True)
    except ValueError as exc:
        raise go.GitOpError(f"Целевая копия занята или изменилась: {exc}") from exc
    if (identity.root != dest.root or identity.entry.lock is not None or identity.head != sha
            or _HEADS + identity.branch != ref):
        raise go.GitOpError("Целевая копия заблокирована или её ветка изменилась")
    go.check_linked_origin(_runner, identity)
    _check_hook(dest, "reference-transaction")
    _check_target_options(dest, identity.branch)
    return identity.nodes


def _clean_target(git: _Git, ref: str, sha: str) -> bool:
    admin = Path(git.read("rev-parse", "--absolute-git-dir"))
    busy = ("index.lock", "HEAD.lock", "MERGE_HEAD", "MERGE_AUTOSTASH", "CHERRY_PICK_HEAD", "REVERT_HEAD",
            "rebase-apply", "rebase-merge", "sequencer", "BISECT_START")
    ref_lock = git.read("rev-parse", "--path-format=absolute", "--git-path", f"{ref}.lock")
    return (not os.path.lexists(ref_lock) and not any(os.path.lexists(admin / name) for name in busy)
            and git.read("symbolic-ref", "--no-recurse", "HEAD") == ref and git.read("rev-parse", "HEAD") == sha
            and not git.read("status", "--porcelain=v1", "-z", "-uall", "--ignore-submodules=none")
            and all(row.startswith("H ") for row in git.read("ls-files", "-v", "-z").split("\0") if row))


def _ancestor(git: _Git, older: str, newer: str) -> bool:
    proc = git.run("merge-base", "--is-ancestor", older, newer)
    if proc.returncode not in (0, 1):
        raise go.GitOpError(f"Не удалось проверить историю веток: {_error(proc.stderr)}")
    return proc.returncode == 0


def _merge_tree(git: _Git, target: str, source: str, resolutions, env) -> tuple[str, list[str]]:
    drivers = git.run("config", "--get-regexp", r"^merge\..*\.driver$")
    if drivers.returncode != 1 or drivers.stderr:
        raise go.GitOpError("Нельзя безопасно проверить слияние: внешние merge-драйверы или ошибка Git config")
    renormalize = git.run("config", "--bool", "--get", "merge.renormalize")
    if (renormalize.returncode, renormalize.stdout, renormalize.stderr) not in ((1, b"", b""), (0, b"false\n", b"")):
        raise go.GitOpError("Нельзя безопасно проверить слияние с merge.renormalize")
    proc = git.run("merge-tree", "--write-tree", "--messages", "-z", target, source, **env)
    stages, sep, notes = os.fsdecode(proc.stdout).partition("\0\0")
    tree, *entries = stages.split("\0")
    if sep and _OID.fullmatch(tree):
        if proc.returncode == 0 and not entries:
            return tree, []
        if proc.returncode == 1 and entries and all("\t" in row for row in entries):
            paths = list(dict.fromkeys(row.split("\t", 1)[1] for row in entries))
            if resolutions is not None:
                if set(resolutions) != set(paths):
                    raise go.GitOpError("Нужны точные решения для всех и только конфликтных путей")
                tree = _resolved_tree(git, tree, entries, notes, resolutions, env)
            return tree, paths
    raise go.GitOpError(f"Git не смог однозначно проверить слияние: {_error(proc.stderr)}")


def _resolved_tree(git, tree, entries, notes, resolutions, env):
    """Overlay explicit regular-file blobs on Git's result using a disposable index."""
    # Accept only Git's one-path content conflicts, not rename/delete/type conflicts or binary warnings.
    messages = notes.removesuffix("\0").split("\0")
    if (len(messages) % 4 or any(n != "1" or kind not in ("Auto-merging", "CONFLICT (contents)")
                                  for n, kind in zip(messages[::4], messages[2::4]))
            or {p for p, k in zip(messages[1::4], messages[2::4]) if k == "CONFLICT (contents)"} != set(resolutions)):
        raise go.GitOpError("Поддерживаются только простые текстовые конфликты содержимого")
    files = {p: {} for p in resolutions}
    for row in entries:
        header, path = row.split("\t", 1)
        mode, oid, stage = header.split()
        if path not in files or mode not in ("100644", "100755") or not _OID.fullmatch(oid):
            raise go.GitOpError("Неподдерживаемый тип конфликтного файла")
        blob = git.run("cat-file", "blob", oid, **env)
        if blob.returncode or b"\0" in blob.stdout:
            raise go.GitOpError("Конфликтный файл не является простым текстом")
        try:
            blob.stdout.decode("utf-8")
        except UnicodeError as exc:
            raise go.GitOpError("Конфликтный файл не в UTF-8") from exc
        files[path][stage] = mode
    _check_hook(git, "post-index-change")
    # A temporary index must not spill sharedindex files into the real Git directory.
    index = ("-c", "core.splitIndex=false")
    git.read(*index, "read-tree", tree, **env)
    for path, modes in files.items():
        if set(modes) != {"1", "2", "3"} or len(set(modes.values())) != 1:
            raise go.GitOpError("Для решения нужны три версии обычного файла одного режима")
        oid = git.read("hash-object", "-w", "--stdin", data=resolutions[path].encode("utf-8"), **env)
        git.read(*index, "update-index", "--cacheinfo", modes["2"], oid, path, **env)
    return git.read(*index, "write-tree", **env)


def _preview_tree(git: _Git, target: str, source: str, resolutions) -> tuple[str, list[str]]:
    objects = git.read("rev-parse", "--path-format=absolute", "--git-path", "objects")
    with tempfile.TemporaryDirectory(prefix="jwu-local-merge-") as tmp:
        info = Path(tmp) / "info"
        info.mkdir()
        (info / "alternates").write_bytes(os.fsencode(objects) + b"\n")
        env = dict(GIT_OBJECT_DIRECTORY=tmp, GIT_INDEX_FILE=str(Path(tmp) / "index"))
        return _merge_tree(git, target, source, resolutions, env)


def _check_hook(git: _Git, event: str) -> None:
    # --git-path honors core.hooksPath, including relative paths. Never run a
    # hook to test for it or redirect hooksPath to make the transaction pass.
    hook = Path(git.read("rev-parse", "--path-format=absolute", "--git-path", f"hooks/{event}"))
    if not hook.is_absolute():
        raise go.GitOpError(f"Не удалось определить путь хука {event}")
    try:
        mode = hook.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise go.GitOpError(f"Не удалось проверить хук {event}: {exc}") from exc
    else:
        if not stat.S_ISREG(mode) or os.access(hook, os.X_OK):
            raise go.GitOpError(f"Локальное слияние запрещено: обнаружен хук {event}")
    # Newer Git also supports hooks declared entirely in configuration. Fail
    # closed on an event declaration rather than guessing which command runs.
    configured = git.run("config", "--get-regexp", r"^hook\..*\.event$", f"^{event}$")
    if (configured.returncode, configured.stdout, configured.stderr) != (1, b"", b""):
        raise go.GitOpError(f"Настроен хук {event} или не удалось проверить конфигурацию Git")


def _check_target_options(git, branch):
    options = git.run("config", "--get-all", f"branch.{branch}.mergeOptions")
    if options.returncode != 1 or options.stderr:
        raise go.GitOpError("Не поддерживаются индивидуальные mergeOptions целевой ветки")


@contextmanager
def _temporary_checkout(git: _Git, rev: str):
    # 'worktree add' without --force arbitrates ownership of an unoccupied branch.
    with tempfile.TemporaryDirectory(prefix="jwu-local-merge-") as temp:
        path = Path(temp).resolve() / "checkout"
        git.read("worktree", "add", "--no-guess-remote", "--", str(path), rev)
        try:
            yield _Git(path)
        finally:
            git.read("worktree", "remove", "--force", "--", str(path))


def _check_commit_options(git):
    # commit-tree must not silently skip a required hook or signature.
    for event in ("pre-merge-commit", "pre-commit", "prepare-commit-msg", "commit-msg", "post-commit"):
        _check_hook(git, event)
    sign = git.run("config", "--bool", "--get", "commit.gpgsign")
    if (sign.returncode, sign.stdout, sign.stderr) not in ((1, b"", b""), (0, b"false\n", b"")):
        raise go.GitOpError("Для подписанного слияния используйте jwu_git merge")


def _prepare(git, source, target, tree, resolutions, message):
    """Rebuild the approved tree in the real object store without checking out files."""
    _check_commit_options(git)
    with tempfile.TemporaryDirectory(prefix="jwu-merge-index-") as tmp:
        actual, _ = _merge_tree(git, target, source, resolutions, {"GIT_INDEX_FILE": str(Path(tmp) / "index")})
    if actual != tree:
        raise go.GitOpError("Дерево или родители коммита отличаются от превью")
    sha = git.read("commit-tree", tree, "-p", target, "-p", source, "-m", message)
    if not _OID.fullmatch(sha) or git.read("show", "-s", "--format=%T %P", sha).split() != [tree, target, source]:
        raise go.GitOpError("Дерево или родители коммита отличаются от превью")
    return sha


@gp.audited_operation
def local_merge(store, path, source, target, *, dry_run=True, expected_source="", expected_target="", expected_plan="",
                user_approved=False, resolutions: dict[str, str] | None = None, notify=None) -> dict:
    """Preview/apply a local merge in the verified checkout holding the target branch."""
    if resolutions is not None and (not isinstance(resolutions, dict) or not resolutions or any(
            not isinstance(k, str) or not isinstance(v, str) or "\0" in v for k, v in resolutions.items())):
        raise go.GitOpError("resolutions: нужен непустой объект {конфликтный путь: итоговый текст UTF-8}")
    git, remote, rid = _repo(store, path, source)
    def check_source():
        if rid is not None:
            from .job_access import require_write

            job = go._job_of(store, path, strict=True)
            if job is None:
                raise go.GitOpError("Регистрация источника изменилась")
            require_write(store, job)

    if not dry_run:
        check_source()
    src, dst = _ref(git, source), _ref(git, target)
    source_sha, target_sha = _tip(git, src), _tip(git, dst)
    if not dry_run and (expected_source, expected_target) != (source_sha, target_sha):
        raise go.GitOpError("Нужны полные совпадающие SHA обеих веток из свежего превью")
    source_branch, target_branch = src[len(_HEADS):], dst[len(_HEADS):]
    result = {"ok": True, "path": path, "repository": str(git.root), "dry_run": dry_run, "changed": False,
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
        tree, conflicts = _preview_tree(git, target_sha, source_sha, resolutions)
        result.update(conflicts=conflicts)
        if conflicts and resolutions is None:
            result.update(ok=False, kind="conflict")
        else:
            _check_commit_options(git)
            result.update(kind="merge", tree=tree)
    if resolutions is not None:
        if not result["conflicts"]:
            raise go.GitOpError("У плана нет конфликтных путей для resolutions")
        result["resolutions"] = resolutions

    checkout = _target_checkout(git, dst)
    dest_git = _Git(Path(checkout)) if checkout and checkout != str(git.root) else git
    result.update(checkout=checkout, mode="checkout" if checkout else "temporary-worktree")
    identity = []
    if result["kind"] != "already-up-to-date":
        _check_hook(git, "reference-transaction")
        _check_target_options(git, target_branch)
        if checkout:
            identity = _checkout_id(store, git, dest_git, dst, target_sha)
            if not _clean_target(dest_git, dst, target_sha):
                result.update(ok=False, blocked="target-dirty-or-busy")
    snapshot = ["local-merge-v4", str(Path(store.path).resolve()), store.workspace_id, path, rid, str(git.root),
                src, dst, source_sha, target_sha, result["kind"], result["mode"], checkout, identity,
                result.get("blocked"), result["conflicts"], tree]
    result["plan_id"] = hashlib.sha256(json.dumps(snapshot, separators=(",", ":")).encode("ascii")).hexdigest()
    if not dry_run and expected_plan != result["plan_id"]:
        raise go.GitOpError("Нужен точный expected_plan из свежего превью этих веток")
    if dry_run or not result["ok"] or result["kind"] == "already-up-to-date":
        return result

    policy = gp.load_existing(store)
    ctx = go.Ctx(store, path, str(git.root), remote, target_branch, target_sha, "main", policy,
                 notify=notify, server=go._policy_server(policy, _runner, str(git.root), remote))
    detail = (f"{gp.LOCAL_MERGE_GRANT_PREFIX}{src} ({source_sha}) → {dst} ({target_sha}); "
              f"{result['kind']}; {git.root}; {result['mode']}; plan {result['plan_id']}")
    checks = [("local_merge", target_branch)]
    if tree:
        checks.append(("commit", target_branch))
    go.gate_all(ctx, checks, user_approved=user_approved, detail=detail)

    def recheck():
        check_source()
        main, current_remote, resource = _repo(store, path, source)
        if ((main.root, current_remote, resource) != (git.root, remote, rid)
                or gp.load_existing(store) != policy
                or go._policy_server(policy, _runner, str(main.root), current_remote) != ctx.server):
            raise go.GitOpError("Репозиторий или привязка работы изменились")
        if (_tip(git, src), _tip(git, dst)) != (source_sha, target_sha):
            raise go.GitOpError("Ветки не обновлены: изменились SHA")
        if _target_checkout(git, dst) != checkout:
            raise go.GitOpError("Состояние рабочих копий изменилось; повтори превью")
        if checkout:
            if (_checkout_id(store, git, dest_git, dst, target_sha) != identity
                    or not _clean_target(dest_git, dst, target_sha)):
                raise go.GitOpError("Целевая рабочая копия изменилась или занята")
        _check_hook(git, "reference-transaction")

    recheck()
    result_sha = source_sha
    if tree:
        result_sha = _prepare(git, source_sha, target_sha, tree, resolutions,
                              f"Merge branch '{source_branch}' into {target_branch}")
        recheck()
    destination = nullcontext(dest_git) if checkout else _temporary_checkout(git, target_branch)
    with destination as dest:
        _check_hook(dest, "reference-transaction")
        if (_target_checkout(git, dst) != str(dest.root)
                or (checkout and _checkout_id(store, git, dest, dst, target_sha) != identity)
                or not _clean_target(dest, dst, target_sha)
                or _tip(git, src) != source_sha or _tip(git, dst) != target_sha):
            raise go.GitOpError("Репозиторий изменился перед применением; повтори превью")
        _check_target_options(dest, target_branch)
        try:
            dest.read("merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", result_sha)
            if _tip(git, dst) != result_sha or not _clean_target(dest, dst, result_sha):
                raise go.GitOpError("Git не подтвердил чистый checkout на ожидаемом коммите")
        except go.GitOpError as exc:
            raise go.GitOpError(f"Итог не подтверждён: проверь {dst}, HEAD, индекс и файлы; {exc}") from exc
    return {**result, "changed": True, "result_sha": result_sha}
