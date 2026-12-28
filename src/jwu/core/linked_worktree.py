"""Identity and verified removal of Git linked worktrees."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass
from pathlib import Path


class WorktreeIdentityError(ValueError):
    pass


def _read(runner, root: Path, *args: str) -> str:
    code, out = runner(["git", "-C", str(root), *args])
    if code or not out:
        raise WorktreeIdentityError(f"Git не подтвердил рабочую копию: {root}")
    return out.rstrip("\n")


def _resolve(path: Path, *, strict: bool = False) -> Path:
    try:
        return path.resolve(strict=strict)
    except (OSError, RuntimeError, ValueError) as exc:
        raise WorktreeIdentityError(f"Не удалось подтвердить путь рабочей копии: {path}") from exc


def common_dir(runner, root: Path) -> Path:
    path = Path(_read(runner, root, "rev-parse", "--path-format=absolute", "--git-common-dir"))
    if not path.is_absolute():
        raise WorktreeIdentityError(f"Git не подтвердил общий репозиторий: {root}")
    return _resolve(path, strict=True)


@dataclass(frozen=True)
class Entry:
    path: Path
    fields: tuple[str, ...]

    @property
    def lock(self) -> str | None:
        return next((f[7:] for f in self.fields if f == "locked" or f.startswith("locked ")), None)

    @property
    def prunable(self) -> bool:
        return any(f == "prunable" or f.startswith("prunable ") for f in self.fields)


def entries(runner, root: Path) -> list[Entry]:
    raw = _read(runner, root, "worktree", "list", "--porcelain", "-z")
    if not raw.endswith("\0\0"):
        raise WorktreeIdentityError(f"Git не подтвердил список рабочих копий: {root}")
    out = []
    for record in raw[:-2].split("\0\0"):
        path_field, *fields = record.split("\0")
        path = Path(path_field.removeprefix("worktree "))
        if not path_field.startswith("worktree ") or not path.is_absolute():
            raise WorktreeIdentityError(f"Git не подтвердил путь рабочей копии: {root}")
        out.append(Entry(path, tuple(fields)))
    return out


def root_path(path: Path) -> Path:
    """Normalize parent spelling, but don't treat a symlink at the target as a checkout."""
    if not path.is_absolute() or not stat.S_ISDIR(path.lstat().st_mode):
        raise WorktreeIdentityError(f"Путь {path} не является корнем рабочей копии")
    return _resolve(path, strict=True)


def verify_removed(runner, repo: Path, source: Path, admin: Path, common: Path, common_node) -> None:
    # lstat also catches a replacement dangling symlink. Only ENOENT proves absence.
    for path in (source, admin):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise WorktreeIdentityError(f"После удаления остался путь {path}")
    rows = entries(runner, repo)
    if (common_dir(runner, repo) != common or _node(common, stat.S_ISDIR) != tuple(common_node[:2])
            or rows[0].path != repo or any(_resolve(row.path) == source for row in rows[1:])):
        raise WorktreeIdentityError("Git не подтвердил отсутствие рабочей копии в исходном репозитории")


def remove_registered(runner, repo: Path, source: Path, admin: Path, common_node,
                      branch: str, head: str, *, force: bool) -> int:
    """Caller holds its reservation and decides if a nonzero exit can be retried."""
    cmd = ["git", "-C", str(repo), "--no-optional-locks", "-c", "core.fsmonitor=false",
           "-c", "core.untrackedCache=false", "-c", "protocol.allow=never", "worktree", "remove"]
    if force:
        cmd.append("--force")
    code, _ = runner([*cmd, "--", str(source)])
    if not code:
        verify_removed(runner, repo, source, admin, repo / ".git", common_node)
        if _read(runner, repo, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}") != head:
            raise WorktreeIdentityError("Git не подтвердил сохранение ветки")
    return code


def _node(path: Path, mode) -> tuple[int, int]:
    st = path.lstat()
    if not mode(st.st_mode):
        raise WorktreeIdentityError(f"Не подтверждён файл или каталог рабочей копии: {path}")
    return st.st_dev, st.st_ino


def _pointer(path: Path, prefix: bytes = b"") -> Path:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise WorktreeIdentityError(f"Не подтверждён обычный файл рабочей копии: {path}")
        raw = file.read(65537).rstrip(b"\r\n")
    if len(raw) >= 65536 or not raw.startswith(prefix) or not raw[len(prefix):]:
        raise WorktreeIdentityError(f"Не подтверждена связь Git с рабочей копией: {path}")
    return _resolve(path.parent / os.fsdecode(raw[len(prefix):]), strict=True)


@dataclass(frozen=True)
class Identity:
    root: Path
    main: Path
    common: Path
    admin: Path
    branch: str
    head: str
    entry: Entry
    nodes: tuple[tuple[int, int], ...]

    def registration_meta(self) -> dict:
        # The common directory is the second verified node in identify().
        return {"git_admin": str(self.admin), "git_common": str(self.common),
                "git_common_node": list(self.nodes[1])}


def identify(runner, path: Path, *, source: Path | None = None, detached: bool = False) -> Identity:
    """Require canonical root, reciprocal pointers, and one live entry in the common repository."""
    reason = f"Git не подтвердил связь с рабочей копией {path}"
    try:
        root = root_path(path)
        top = Path(_read(runner, root, "rev-parse", "--show-toplevel"))
        dotgit = root / ".git"
        common = common_dir(runner, root)
        admin = Path(_read(runner, root, "rev-parse", "--absolute-git-dir"))
        if (top != root or admin.parent != common / "worktrees" or admin != _resolve(admin, strict=True)
                or _pointer(dotgit, b"gitdir: ") != admin or _pointer(admin / "gitdir") != dotgit):
            raise WorktreeIdentityError(reason)
        if source is not None:
            repo = root_path(source)
            if (Path(_read(runner, repo, "rev-parse", "--show-toplevel")) != repo
                    or common_dir(runner, repo) != common):
                raise WorktreeIdentityError(f"Репозиторий рабочей копии не совпадает: {path}")
        code, ref = runner(["git", "-C", str(root), "symbolic-ref", "--quiet", "--no-recurse", "HEAD"])
        ref = ref.rstrip("\n")
        prefix = "refs/heads/"
        if not code and ref.startswith(prefix) and len(ref) > len(prefix):
            branch, marker = ref[len(prefix):], f"branch {ref}"
        elif (code, ref) == (1, "") and detached:
            branch, marker = "", "detached"
        else:
            raise WorktreeIdentityError(f"Git не подтвердил ветку рабочей копии: {path}")
        head = _read(runner, root, "rev-parse", "--verify", "HEAD")
        main, *linked = entries(runner, root)
        matches = [row for row in linked if _resolve(row.path) == root]
        main_path = _resolve(main.path)
        if (main_path == root or len(matches) != 1 or matches[0].path != root
                or matches[0].prunable or marker not in matches[0].fields or f"HEAD {head}" not in matches[0].fields):
            raise WorktreeIdentityError(reason)
        nodes = tuple(_node(node, mode) for node, mode in ((root, stat.S_ISDIR), (common, stat.S_ISDIR),
                      (admin, stat.S_ISDIR), (dotgit, stat.S_ISREG), (admin / "gitdir", stat.S_ISREG)))
        return Identity(root, main_path, common, admin, branch, head, matches[0], nodes)
    except OSError as exc:
        raise WorktreeIdentityError(reason) from exc
