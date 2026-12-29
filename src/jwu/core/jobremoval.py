"""Snapshot-bound removal for an exact Jwu-managed linked checkout."""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import NamedTuple

from . import bounded_process, gitpolicy, jobspace, linked_worktree, resource_paths

_MAX_LOSS_LIST_BYTES = 32_768
_ADMIN_MESSAGE = "COMMIT_EDITMSG"
_ADMIN_FILES = {"HEAD", "ORIG_HEAD", "commondir", "gitdir", "index", "logs/HEAD", _ADMIN_MESSAGE}
_ADMIN_POINTERS = {"HEAD", "commondir", "gitdir"}
_ADMIN_HISTORY = {"ORIG_HEAD", "logs/HEAD"}
_MOUNT_REASON = "внутри рабочей копии или Git admin найдено отдельное монтирование"
_SNAPSHOT_VERSION = 3
_MAX_LOCAL_HISTORY = 256
_MAIN_REF = "refs/heads/main"


class Keep(Exception):
    """A preflight failed; no removal was attempted."""


class Uncertain(Exception):
    """Git may have removed the checkout; automatic retry is unsafe."""


def require_current_snapshot(expected: dict) -> None:
    if expected.get("version") != _SNAPSHOT_VERSION:
        raise Keep("Превью рабочей копии устарело; нужно новое превью")


def _git(root, *args):
    return ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root), *args]


def _read(runner, root, *args):
    code, out = runner(_git(root, *args))
    if code or len(out) > bounded_process.OUTPUT_LIMIT:
        raise Keep(f"не удалось проверить Git: {' '.join(args[:2])}")
    return out


def _node(path: Path, *, directory: bool) -> list[int]:
    s = path.lstat()
    valid = stat.S_ISDIR(s.st_mode) if directory else stat.S_ISREG(s.st_mode)
    if not valid or s.st_uid != os.geteuid() or s.st_mode & 0o022:
        raise Keep("путь не принадлежит текущему пользователю или доступен для чужой записи")
    return [s.st_dev, s.st_ino, s.st_mode, s.st_uid]


def _identity(runner, path: Path, repo: Path, branch: str) -> dict:
    _canonical(path)
    _canonical(repo)
    root, gitfile = _node(path, directory=True), _node(path / ".git", directory=False)
    common = repo / ".git"
    common_node = _node(common, directory=True)
    reason = "Git не подтверждает точные путь, репозиторий и ветку связанной копии"
    def shared_runner(cmd):
        code, out = runner(_git(cmd[2], *cmd[3:]))
        return (code, out) if len(out) <= bounded_process.OUTPUT_LIMIT else (2, "")

    try:
        shared = linked_worktree.identify(shared_runner, path, source=repo)
        rows = linked_worktree.entries(shared_runner, repo)
    except linked_worktree.WorktreeIdentityError as exc:
        raise Keep(reason) from exc
    admin = shared.admin
    _canonical(admin)
    _node(admin / "gitdir", directory=False)
    if (shared.common != common or shared.branch != branch or shared.main != repo or path in repo.parents
            or rows[0].path != repo or shared.entry not in rows[1:]
            or any(row.path != path and f"branch refs/heads/{branch}" in row.fields for row in rows)):
        raise Keep(reason)
    head = _read(runner, path, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if head != shared.head or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", head):
        raise Keep(reason)
    if shared.entry.lock is not None or shared.entry.prunable:
        raise Keep("Git-копия заблокирована или её регистрация требует ремонта")
    return {"repo": str(repo), "branch": branch, "head": head, "admin": str(admin),
            "root_node": root, "common_node": common_node, "admin_node": _node(admin, directory=True),
            "gitfile_node": gitfile}


def _entries(raw: str, *, index: bool) -> dict[str, tuple[str, str]]:
    entries = {}
    for entry in filter(None, raw.split("\0")):
        header, sep, name = entry.partition("\t")
        slot = " 0" if index else ""
        kind = " " if index else " blob "
        match = re.fullmatch(rf"(100644|100755|120000){kind}([0-9a-f]{{40}}|[0-9a-f]{{64}}){slot}", header)
        rel = Path(name)
        if (not sep or not match or not name or rel.is_absolute() or str(rel) != name or ".." in rel.parts
                or any(part.casefold() == ".git" for part in rel.parts) or name in entries):
            raise Keep("индекс или HEAD содержит неподтверждённый путь, конфликт или тип файла")
        entries[name] = match.groups()
    return entries


def check_mounts(path: Path, admin: Path | None, *, runner=None, containers_meta=()) -> None:
    """Include stopped containers even if the job never registered a stand."""
    from . import jobcleanup

    if not containers_meta and runner is None and jobcleanup._docker_unconfigured():
        return
    runner = runner or jobcleanup._run
    docker = jobcleanup._Docker(runner)
    if any(meta.get("docker", [])[:2] != [docker.endpoint, docker.daemon] for meta in containers_meta):
        raise Keep("Не подтверждён Docker-хост прежнего стенда.")
    reason = "не удалось проверить монтирования Docker"

    def containers():
        ids = jobcleanup._read(runner, docker.cmd("container", "ls", "-aq", "--no-trunc"), reason).split()
        if len(ids) > 128 or len(set(ids)) != len(ids) or not all(jobcleanup._FULL_ID.fullmatch(i) for i in ids):
            raise Keep(reason)
        return sorted(ids)

    ids = containers()
    for container in docker.inspect("container", *ids) if ids else ():
        if not isinstance(container.get("Mounts"), list):
            raise Keep(reason)
        for mount in container["Mounts"]:
            if not isinstance(mount, dict) or mount.get("Type") not in {"bind", "volume", "tmpfs"}:
                raise Keep(reason)
            if mount["Type"] == "tmpfs":
                continue
            source = mount.get("Source")
            if not isinstance(source, str) or not source.startswith("/"):
                raise Keep(reason)
            for prefix in ("/host_mnt/", "/run/desktop/mnt/host/"):
                if source.startswith(prefix):
                    source = "/" + source[len(prefix):]
            try:
                root = Path(source).resolve()
                for target, label in ((path, "рабочей копии"), (admin, "Git admin")):
                    if target and resource_paths.overlaps(root, target):
                        raise Keep(f"данные из каталога {label} подключены к контейнеру Docker ({mount['Type']})")
            except (ValueError, RuntimeError, OSError) as exc:
                raise Keep(reason) from exc
    if containers() != ids:
        raise Keep(reason)
    docker.check_daemon()


def _assert_idle(path: Path, admin: Path, *, retired_host="") -> None:
    check_mounts(path, admin)
    for target in (path, admin):
        try:
            if retired_host and target == path and sys.platform == "darwin":
                from .docker_handles import stale_readers
                # A concurrent checkout inspection can briefly hold directory FDs.
                # Never exempt it by program name. Require a fresh scan after it leaves.
                for attempt in range(2):
                    scan = bounded_process.run(["/usr/sbin/lsof", "-nP", "-F0pcfatGn", "+D", str(target)],
                                               cwd="/", timeout=20, max_output=32 * 1024 * 1024)
                    retired = bool(scan[1]) and stale_readers(path, scan, retired_host)
                    if retired or not scan[1] or attempt or scan[2] or scan[0] not in (0, 1):
                        break
                    modes = [field for field in scan[1].split(b"\0") if field.startswith(b"a")]
                    if not modes or any(mode != b"ar" for mode in modes):
                        break
                    check_mounts(path, admin)
                if retired:
                    check_mounts(path, admin)
                    continue
            else:
                scan = bounded_process.run(["lsof", "-nP", "-Fpcfan", "+D", str(target)], cwd="/")
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Keep("не удалось проверить открытые файлы и процессы через lsof") from exc
        if scan[1]:
            raise Keep("найдены открытые файлы или процессы в рабочей копии/Git")
        if scan != (1, b"", b""):
            raise Keep("lsof не подтвердил отсутствие открытых файлов и процессов")


def _lock_stamp(path: Path) -> tuple[int, ...]:
    return _stamp(path.lstat())


@contextmanager
def _hold_locks(paths: tuple[Path, ...]):
    """Hold Git writers out until removal; release only locks whose inode we own."""
    owned = {}

    def release(path, identity):
        try:
            if _lock_stamp(path) == identity:
                path.unlink()
        except FileNotFoundError:
            pass  # Git removes the linked admin directory on success.

    with ExitStack() as stack:
        for path in paths:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except OSError as exc:
                raise Keep(f"не удалось получить замок Git: {path.name}") from exc
            try:
                info = os.fstat(fd)
                identity = _stamp(info)
                owned[path] = identity
                stack.callback(release, path, identity)
            finally:
                os.close(fd)
        yield owned


def _ref_locks(runner, path: Path, common: Path, branch: str, head: str, *, owned=None, local_main=False) -> tuple[Path, ...]:
    """Confirm exact files-backend locks for the common repo, even for a packed branch."""
    reason = "не удалось подтвердить файловый формат ссылок Git для удаления"
    code, fmt = runner(_git(path, "rev-parse", "--show-ref-format"))
    if code or fmt.rstrip("\n") != "files":
        raise Keep(reason)

    ref = f"refs/heads/{branch}"
    ref_path, packed = common / ref, common / "packed-refs"
    if (runner(_git(path, "check-ref-format", ref)) != (0, "")
            or _read(runner, path, "symbolic-ref", "--quiet", "--no-recurse", "HEAD").rstrip("\n") != ref
            or runner(_git(path, "symbolic-ref", "--quiet", "--no-recurse", ref)) != (1, "")
            or _read(runner, path, "rev-parse", "--path-format=absolute", "--git-path", ref,
                     "--git-path", "packed-refs").splitlines() != [str(ref_path), str(packed)]):
        raise Keep("не удалось подтвердить стандартный путь текущей ветки Git")
    if _read(runner, path, "rev-parse", "--verify", "HEAD^{commit}").strip() != head:
        raise Keep("текущий коммит ветки Git изменился после проверки")

    targets = [ref_path, packed]
    if local_main:
        main = common / _MAIN_REF
        if (ref == _MAIN_REF or runner(_git(path, "symbolic-ref", "--quiet", "--no-recurse", _MAIN_REF)) != (1, "")
                or _read(runner, path, "rev-parse", "--path-format=absolute", "--git-path", _MAIN_REF).splitlines() != [str(main)]):
            raise Keep("не подтверждена отдельная локальная ветка refs/heads/main")
        targets.append(main)
    locks = []
    try:
        for target in targets:
            _canonical(target)
            try:
                _node(target, directory=False)
            except FileNotFoundError:
                pass  # loose ref or packed-refs need not exist
            lock = target.with_name(target.name + ".lock")
            locks.append(lock)
            try:
                stamp = _lock_stamp(lock)  # includes dangling symlinks
            except FileNotFoundError:
                stamp = None
            if stamp != (owned or {}).get(lock):
                raise Keep(f"найден чужой или изменившийся замок Git: {lock.relative_to(common)}")
            if not lock.parent.is_dir():
                raise Keep("не подтверждён каталог замка текущей ветки Git")
    except (OSError, resource_paths.PathConflict) as exc:
        raise Keep("не удалось проверить блокировки текущей ветки Git") from exc
    return tuple(locks)


def _path_dependency(res, row, *, allow_unclassified=False) -> str:
    """Check both deletion roots, including for callers with their own removal reservation."""
    try:
        peer = resource_paths.canonical(row["ref"])
        if resource_paths.overlaps(resource_paths.canonical(res["ref"]), peer):
            return "путь пересекается с рабочей копией"
        if resource_paths.overlaps(resource_paths.canonical(res["meta"].get("git_admin")), peer):
            return "путь пересекается с Git admin"
    except resource_paths.PathConflict as exc:
        return str(exc)
    try:
        meta = row["meta"] if isinstance(row["meta"], dict) else json.loads(row["meta"])
    except (TypeError, ValueError, RecursionError):
        meta = None
    if allow_unclassified and meta == {}:
        return ""
    if not isinstance(meta, dict) or meta.get("relation") != "owned":
        return "не подтверждена собственная регистрация пути"
    return ""


def check_dependencies(store, job, res: dict, *, previous_stand=None) -> None:
    """Also runs under the registry writer lock; never probe Docker here."""
    from ..builtin.claude_workers import pending_launch

    # pending_operations would include this very removal during revalidation.
    if pending_launch(store, job, ""):
        raise Keep("у работы есть регистрация воркера; сначала сверьте и завершите его работу")
    previous = res["meta"].get("previous_jobs", [])
    if not isinstance(previous, list) or any(type(uid) is not int or uid <= 0 for uid in previous):
        raise Keep("не подтверждена история владельцев копии")
    for uid in previous:
        number = store.job_num(uid)
        inherited = False
        if number is not None:
            prior = store.get_job(number)
            if not prior or prior.uid != uid:
                raise Keep("не подтверждён workspace прежнего владельца копии")
            if pending_launch(store, prior, ""):
                raise Keep("у прежнего владельца копии есть регистрация воркера")
            if previous_stand is not None and job.status == prior.status == "done":
                inherited = any(
                    old["kind"] == "worktree" and old["removed_at"] and old["ref"] == res["ref"]
                    and old["meta"].get("relation") == "owned"
                    and all(old["meta"].get(k) and old["meta"][k] == res["meta"].get(k)
                            for k in ("repo", "branch", "git_admin"))
                    for old in store.job_resources(number, include_removed=True)
                )
        if store.conn.execute("SELECT 1 FROM job_worktree_reservations WHERE job_id=?", (uid,)).fetchone():
            raise Keep("у прежнего владельца копии есть незавершённая резервация")
        for row in store.conn.execute(
            "SELECT id, workspace_id, kind, ref, meta FROM job_resources "
            "WHERE job_id=? AND removed_at='' ORDER BY id", (uid,),
        ):
            if (number is not None and row["workspace_id"] == store.workspace_id
                    and row["kind"] == "report" and not _path_dependency(res, row)):
                continue
            if (inherited and row["workspace_id"] == store.workspace_id
                    and row["kind"] in ("port", "container", "network")):
                meta = json.loads(row["meta"])
                if isinstance(meta, dict) and meta.get("relation") == "owned":
                    if store.conn.execute("SELECT 1 FROM job_cleanup_reservations WHERE resource_id=?",
                                          (row["id"],)).fetchone():
                        raise Keep("идёт уборка прежнего стенда")
                    previous_stand.append(dict(row, meta=meta))
                    continue
            owner = f" (работа №{number})" if number is not None else ""
            raise Keep(f"у прежнего владельца копии{owner} остался ресурс {row['kind']} #{row['id']}")
    if store.conn.execute("SELECT 1 FROM job_worktree_reservations WHERE job_id=?", (job.uid,)).fetchone():
        raise Keep("у работы есть незавершённая резервация рабочей копии")
    blockers = []
    for row in store.conn.execute(
        "SELECT id, workspace_id, kind, ref, meta FROM job_resources "
        "WHERE job_id=? AND id!=? AND removed_at='' ORDER BY id", (job.uid, res["id"]),
    ):
        kind = row["kind"]
        if row["workspace_id"] != store.workspace_id:
            raise Keep("не подтверждён workspace ресурса работы")
        if kind in ("path", "report"):
            from . import job_access
            independent = (kind == "path" and not job.assigned_key
                           and job_access.owner_for_checkout(store, job.id, res["id"]))
            reason = _path_dependency(res, row, allow_unclassified=independent)
            if not reason:
                continue
        elif kind == "compose":
            reason = ("сверьте контейнеры, монтирования и тома Compose на исходном Docker-хосте; "
                      "если проект уже отсутствует, проверьте регистрацию через job reconcile")
        elif kind in ("volume", "container"):
            reason = "проверьте монтирования и потребителей Docker, включая остановленные контейнеры"
        else:
            reason = "не подтверждена независимость от копии"
        blockers.append(f"{kind} #{row['id']}: {reason}")
    if blockers:
        raise Keep("у работы есть ресурсы с неподтверждёнными связями с копией: " + "; ".join(blockers))


def check_previous_stand(rows, hold_ports):
    """Prove independence outside the writer lock. Never retire the previous job's resources."""
    from . import jobcleanup

    docker = jobcleanup._Docker(jobcleanup._run)
    ports = set()
    objects = {"container": set(), "network": set()}
    for row in rows:
        if row["kind"] == "port":
            if not re.fullmatch(r"[1-9][0-9]{0,4}", row["ref"]) or int(row["ref"]) > 65535:
                raise Keep("не подтверждён порт прежнего стенда")
            ports.add(row["ref"])
            continue
        meta = row["meta"]
        host = meta.get("docker")
        if not isinstance(host, list) or len(host) != 3 or host[:2] != [docker.endpoint, docker.daemon]:
            raise Keep("не подтверждён Docker-хост прежнего стенда")
        kind = row["kind"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", row["ref"]):
            raise Keep("не подтверждено имя ресурса прежнего стенда")
        objects[kind].add(row["ref"])
        if kind + "_id" in meta:
            stable = meta[kind + "_id"]
            if not isinstance(stable, str) or not jobcleanup._FULL_ID.fullmatch(stable):
                raise Keep("не подтверждён ID ресурса прежнего стенда")
            objects[kind].add(stable)
    for kind, refs in objects.items():
        if not refs:
            continue
        args = ["--all"] if kind == "container" else []
        template = "{{.ID}} {{.Names}}" if kind == "container" else "{{.ID}} {{.Name}}"
        raw = jobcleanup._read(jobcleanup._run, docker.cmd(kind, "ls", *args, "--no-trunc", "--format", template),
                               "не удалось проверить прежний стенд")
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) != 2 or not jobcleanup._FULL_ID.fullmatch(parts[0]):
                raise Keep("неполный список ресурсов Docker")
            identity, names = parts
            if refs.intersection(names.split(",")) or any(identity.startswith(ref) for ref in refs):
                raise Keep("объект прежнего стенда ещё существует")
    if ports.intersection(map(str, docker.bound_ports())):
        raise Keep("порт прежнего стенда занят Docker")
    if hold_ports is not None:
        for port in sorted(ports):
            hold_ports.enter_context(jobcleanup._hold_free_port(port))
    docker.check_daemon()


def check_registry(store, res: dict) -> None:
    target = "рабочая копия"
    try:
        resource_paths.check_job_removal(store.conn, res["id"], res["ref"])
        if admin := res["meta"].get("git_admin"):
            target = "Git admin"
            resource_paths.check_job_removal(store.conn, res["id"], admin)
    except resource_paths.PathConflict as exc:
        raise Keep(f"{target}: {exc}") from exc


def _canonical(path: Path) -> None:
    resource_paths.canonical(str(path))  # lstat components; never resolve a symlink
    for parent in path.parents:
        s = parent.lstat()
        sticky_root = s.st_uid == 0 and s.st_mode & stat.S_ISVTX
        if (not stat.S_ISDIR(s.st_mode) or s.st_uid not in (0, os.geteuid())
                or (s.st_mode & 0o022 and not sticky_root)):
            raise Keep("родительский каталог допускает подмену пути")


class _DarwinStatfs(ctypes.Structure):
    # Darwin's 64-bit inode ABI (sys/mount.h), on both arm64 and x86_64.
    _fields_ = [
        ("bsize", ctypes.c_uint32), ("iosize", ctypes.c_int32),
        ("blocks", ctypes.c_uint64 * 5), ("fsid", ctypes.c_int32 * 2),
        ("flags_before_names", ctypes.c_uint32 * 4),
        ("fstype", ctypes.c_char * 16), ("mountpoint", ctypes.c_char * 1024),
        ("source", ctypes.c_char * 1024), ("tail", ctypes.c_uint32 * 8),
    ]


class _Native:
    @staticmethod
    def move_exclusive(src, name, dest, target):
        """Atomic same-filesystem rename, never replace a concurrent writer."""
        libc = ctypes.CDLL(None, use_errno=True)
        function, flag = ("renameatx_np", 0x4) if sys.platform == "darwin" else ("renameat2", 1)
        move = getattr(libc, function, None)
        if move is None:
            raise Keep("Платформа не поддерживает атомарный перенос без замены.")
        move.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        if move(src, os.fsencode(name), dest, os.fsencode(target), flag) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code))

    def __init__(self):
        if sys.platform == "darwin" and ctypes.sizeof(ctypes.c_void_p) == 8:
            libc = ctypes.CDLL(None, use_errno=True)
            self.statfs = getattr(libc, "fstatfs$INODE64", libc.fstatfs)
            self.statfs.argtypes = [ctypes.c_int, ctypes.POINTER(_DarwinStatfs)]
            self.xattrs = libc.flistxattr
            self.xattrs.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
            self.xattrs.restype = ctypes.c_ssize_t
            self.getxattr = libc.fgetxattr
            self.getxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t,
                                      ctypes.c_uint32, ctypes.c_int]
            self.getxattr.restype = ctypes.c_ssize_t
            self.acl = libc.acl_get_fd_np
            self.acl.argtypes = [ctypes.c_int, ctypes.c_int]
            self.acl.restype = ctypes.c_void_p
            self.acl_free = libc.acl_free
            self.acl_free.argtypes = [ctypes.c_void_p]
        elif sys.platform != "linux" or not hasattr(os, "listxattr"):
            raise Keep("платформа не позволяет подтвердить границы монтирования и xattrs")

    def mount(self, fd):
        if sys.platform == "linux":
            # st_dev and st_ino can even be identical on both sides of a bind.
            # fdinfo is for this opened object, not a racy pathname lookup.
            data = Path(f"/proc/self/fdinfo/{fd}").read_bytes()
            if match := re.search(rb"(?m)^mnt_id:\s*([0-9]+)$", data):
                return int(match[1])
        else:
            info = _DarwinStatfs()
            if self.statfs(fd, ctypes.byref(info)) == 0 and info.mountpoint:
                return tuple(info.fsid), info.mountpoint
        raise Keep("не удалось подтвердить идентификатор монтирования")

    def allowed_xattrs(self, name):
        return {b"com.apple.provenance", b"com.docker.grpcfuse.ownership"}

    def writable_child(self, name):
        return False

    def plain_metadata(self, fd, node, name, *, internal_links=False):
        provenance = None
        if sys.platform == "linux":
            attrs = os.listxattr(fd)
        else:
            # Pin supported metadata to the descriptor. Reject resource forks.
            allowed = self.allowed_xattrs(name)
            names = ctypes.create_string_buffer(sum(len(k) + 1 for k in allowed))
            size = self.xattrs(fd, names, len(names), 0)
            if size < 0 and ctypes.get_errno() != errno.ERANGE:
                raise Keep(f"не удалось проверить xattrs: {name!r}")
            attrs = size != 0
            if size > 0 and names.raw[size-1:size] == b"\0" and set(names.raw[:size-1].split(b"\0")) <= allowed:
                provenance = {}
                for key in sorted(names.raw[:size-1].split(b"\0")):
                    value = ctypes.create_string_buffer(256)
                    length = self.getxattr(fd, key, value, len(value), 0, 0)
                    if not 0 < length <= len(value):
                        raise Keep(f"не удалось прочитать {key.decode()}: {name!r}")
                    provenance[key.decode()] = value.raw[:length].hex()
                attrs = False
            ctypes.set_errno(0)
            acl = self.acl(fd, 0x100)  # ACL_TYPE_EXTENDED
            if acl:
                self.acl_free(acl)
                raise Keep(f"неподдерживаемый ACL: {name!r}")
            if ctypes.get_errno() != errno.ENOENT:
                raise Keep(f"не удалось проверить ACL: {name!r}")
        if attrs:
            raise Keep(f"неподдерживаемые xattrs или resource fork: {name!r}")
        if getattr(node, "st_flags", 0) or (stat.S_ISREG(node.st_mode) and node.st_nlink != 1 and not internal_links):
            raise Keep(f"неподдерживаемые флаги файла или жёсткие ссылки: {name!r}")
        return provenance


def _stamp(node):
    return (node.st_dev, node.st_ino, node.st_mode, node.st_uid, node.st_gid, node.st_nlink,
            node.st_size, node.st_mtime_ns, node.st_ctime_ns)


@contextmanager
def _open_node(parent, name, native, mount, *, directory=False):
    observed = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if observed.st_dev != os.fstat(parent).st_dev:
        raise Keep(_MOUNT_REASON)
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(observed.st_mode) or observed.st_uid != os.geteuid()
            or (observed.st_mode & 0o022 and not (directory and native.writable_child(os.fsdecode(name))))):
        raise Keep(f"неподдерживаемый тип или владелец файла/каталога: {os.fsdecode(name)!r}")
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if directory else 0)
    fd = os.open(name, flags, dir_fd=parent)
    try:
        node = os.fstat(fd)
        if native.mount(fd) != mount:
            raise Keep(_MOUNT_REASON)
        if _stamp(node) != _stamp(observed):
            raise Keep("путь изменился во время проверки")
        metadata = native.plain_metadata(fd, node, os.fsdecode(name))
        yield fd, node, metadata
        if (_stamp(os.fstat(fd)) != _stamp(node)
                or _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != _stamp(node)):
            raise Keep("путь изменился во время проверки")
    finally:
        os.close(fd)


@contextmanager
def _anchor(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


class _Scan:
    def __init__(self, native):
        self.native = native
        self.receipt = {}
        self.ignored_roots = set()
        self.observation = False
        self.deadline = time.monotonic() + 10

    def tick(self):
        if time.monotonic() >= self.deadline:
            raise Keep("истекло время проверки содержимого")

    def file(self, parent, name, mount, *, algorithm=None, payload_limit=None, key):
        with _open_node(parent, name, self.native, mount) as (fd, node, metadata):
            # Only Git control records are buffered. Ordinary files are streamed
            # in fixed-size chunks and checked against the scan deadline.
            if payload_limit is not None and node.st_size > payload_limit:
                raise Keep("слишком большой служебный файл Git admin")
            raw = hashlib.sha256()
            blob = hashlib.new(algorithm, f"blob {node.st_size}\0".encode()) if algorithm else None
            payload = bytearray() if payload_limit is not None else None
            self.receipt[key] = _stamp(node), metadata
            left = node.st_size
            while left:
                chunk = os.read(fd, min(65536, left))
                if not chunk:
                    raise Keep("файл изменился во время проверки")
                self.tick()
                left -= len(chunk)
                raw.update(chunk)
                if blob is not None:
                    blob.update(chunk)
                if payload is not None:
                    payload.extend(chunk)
            if os.read(fd, 1):
                raise Keep("файл изменился во время проверки")
            mode = "100755" if node.st_mode & stat.S_IXUSR else "100644"
            return (mode, blob.hexdigest() if blob else "", raw.hexdigest()), bytes(payload) if payload is not None else None

    def tree(self, folder, mount, *, admin=False, algorithm=None, prefix="", depth=0, owned=None):
        if depth > 64:
            raise Keep("превышена глубина проверки содержимого")
        files, pointers = {}, {}
        with os.scandir(folder) as entries:
            for entry in entries:
                self.tick()
                name = prefix + entry.name
                if admin and name in (owned or {}):
                    with _open_node(folder, entry.name, self.native, mount) as (_, node, _):
                        if _stamp(node) != owned[name] or node.st_size:
                            raise Keep(f"замок Git изменился: {name!r}")
                    continue
                key = ("admin:" if admin else "worktree:") + name
                known_dir = name in {"logs", "refs"}
                if admin and name not in _ADMIN_FILES and not known_dir and not (self.observation and name == "FETCH_HEAD"):
                    raise Keep(f"неподдерживаемые данные Git admin: {name!r}")
                if not admin and entry.name.casefold() == ".git" and name != ".git":
                    raise Keep(f"вложенные или неоднозначные данные Git: {name!r}")
                if entry.is_dir(follow_symlinks=False):
                    if not admin and name in self.ignored_roots:
                        from . import checkout_generated
                        info = checkout_generated.snapshot(folder, entry.name, self.native, mount, self.deadline)
                        self.receipt[key] = info
                        files[name] = ("ignored_tree", "", info[0])
                        continue
                    if (admin and not known_dir) or name == ".git":
                        raise Keep(f"неподдерживаемый каталог: {name!r}")
                    with _open_node(folder, entry.name, self.native, mount, directory=True) as (child, node, metadata):
                        self.receipt[key] = _stamp(node), metadata
                        more, raw = self.tree(child, mount, admin=admin, algorithm=algorithm,
                                              prefix=name + "/", depth=depth + 1, owned=owned)
                    files[name] = ("directory", "", "")
                    files.update(more)
                    pointers.update(raw)
                else:
                    if admin and known_dir:
                        raise Keep(f"неподдерживаемый файл Git admin: {name!r}")
                    payload_limit = None
                    if name == ".git" or (admin and name in _ADMIN_POINTERS):
                        payload_limit = 65536
                    elif admin and (name in _ADMIN_HISTORY or name == _ADMIN_MESSAGE):
                        payload_limit = 131072
                    files[name], raw = self.file(folder, entry.name, mount, algorithm=algorithm,
                                                 payload_limit=payload_limit, key=key)
                    if raw is not None:
                        pointers[name] = raw
        return files, pointers


def _admin(scan, path, common, branch, pointer, *, owned=None):
    reason = "не подтверждены стандартные указатели отдельной рабочей копии Git"
    if not pointer.startswith(b"gitdir: ") or not pointer.endswith(b"\n"):
        raise Keep(reason)
    raw = os.fsdecode(pointer[8:-1])
    admin = Path(raw)
    if str(admin) != raw or admin.name == ".." or admin.parent != common / "worktrees":
        raise Keep(reason)
    native = scan.native
    with _anchor(common) as shared:
        mount = native.mount(shared)
        with _open_node(shared, "worktrees", native, mount, directory=True) as (parent, _, parent_meta):
            with _open_node(parent, admin.name, native, mount, directory=True) as (folder, _, metadata):
                scan.receipt["admin:"] = parent_meta, metadata
                admin_locks = {lock.name: stamp for lock, stamp in (owned or {}).items() if lock.parent == admin}
                files, pointers = scan.tree(folder, mount, admin=True, owned=admin_locks)
    payloads = {name: pointers.pop(name) for name in (*_ADMIN_HISTORY, _ADMIN_MESSAGE) if name in pointers}
    if (pointers != {"HEAD": b"ref: refs/heads/" + os.fsencode(branch) + b"\n", "commondir": b"../..\n",
                     "gitdir": os.fsencode(path / ".git") + b"\n"} or "index" not in files):
        raise Keep(reason)
    return admin, files, payloads


def _ignored(runner, path, candidates, deadline):
    ignored = set()
    # Check only observed paths; ls-files --others would recurse through the
    # checkout again without a mount guard. --quiet avoids quoted filenames.
    for name in candidates:
        if time.monotonic() >= deadline:
            raise Keep("превышен бюджет классификации ignored и untracked")
        status, output = runner(_git(path, "check-ignore", "--no-index", "--quiet", "--", "./" + name))
        if status not in (0, 1) or output:
            raise Keep("не удалось отличить ignored от untracked")
        if status == 0:
            ignored.add(name.removesuffix("/"))
    return ignored


def _content(runner, path, head, files, admin_files, gitfile, deadline):
    if runner(_git(path, "config", "--includes", "--name-only", "-z", "--get-regexp",
                   r"^filter\..*\.(clean|process)$")) != (1, ""):
        raise Keep("есть внешние Git-фильтры или настройки фильтров не подтверждены")
    tags = _read(runner, path, "ls-files", "-v", "-z").split("\0")
    if any(entry and not entry.startswith("H ") for entry in tags):
        raise Keep("индекс содержит непроверяемые записи (sparse/assume-unchanged)")
    index = _entries(_read(runner, path, "ls-files", "--stage", "-z"), index=True)
    base = _entries(_read(runner, path, "ls-tree", "-rz", head), index=False)
    parents = {str(parent) for name in index for parent in Path(name).parents}
    candidates = [name + ("/" if file[0] == "directory" else "") for name, file in files.items()
                  if name not in index and (file[0] != "directory" or name not in parents)]
    ignored = _ignored(runner, path, candidates, deadline)
    losses = []
    for name in sorted(base.keys() | index.keys() | files.keys()):
        staged, committed, live = index.get(name), base.get(name), files.get(name)
        types = []
        if staged != committed:
            types.append("staged")
        if staged != (live[:2] if live else None):
            if staged is not None:
                types.append("unstaged")
            elif live is not None and (live[0] != "directory" or name not in parents):
                types.append("ignored" if name in ignored else "untracked")
        if types:
            losses.append({"path": name, "types": types})
    git_admin = [{"path": name, "sha256": data[2]} for name, data in sorted(admin_files.items()) if data[2]]
    if len(json.dumps(losses, ensure_ascii=True)) > _MAX_LOSS_LIST_BYTES:
        raise Keep("перечень локальных потерь слишком велик, чтобы показать его целиком")
    receipt = json.dumps([head, base, index, files, losses, git_admin, gitfile],
                         sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"local_losses": losses, "git_admin_files": git_admin, "gitfile_sha256": gitfile,
            "loss_digest": hashlib.sha256(receipt).hexdigest()}


def check_policy(store, snapshot: dict) -> list[str]:
    if not snapshot.get("server"):
        raise Keep("Не подтверждён сервер Git; нужно новое превью")
    decision = gitpolicy.decide(gitpolicy.load_existing(store), "worktree",
                                remote=snapshot["remote"], branch=snapshot["branch"], where="job",
                                server=snapshot["server"])
    if decision.level not in {"allow", "ask"}:
        raise Keep(f"Git-политика worktree: {decision.level} ({decision.rule})")
    stamp = [decision.level, decision.rule]
    if "policy" in snapshot and snapshot["policy"] != stamp:
        raise Keep("Git-политика изменилась после превью")
    return stamp


def _policy_origin(runner, path):
    # The policy key always comes from the same configured origin. Looking it
    # up locally proves nothing about publication of a commit.
    why = "не удалось подтвердить origin для Git-политики"
    raw = _read(runner, path, "remote", "get-url", "--all", "origin").splitlines()
    if len(raw) != 1:
        raise Keep(why)
    url, = raw
    if not re.fullmatch(r"(?:https://[^/@\s]+/[^\s?#]+|ssh://[^/\s]+/[^\s?#]+|[^@:/\s]+@[^:/\s]+:[^\s?#]+)", url):
        raise Keep(why)
    if not (slug := gitpolicy.remote_slug(url)):
        raise Keep(why)
    return url, {"remote": slug, "server": gitpolicy.remote_server(url),
                 "origin_hash": hashlib.sha256(os.fsencode(url)).hexdigest()}


def _remote_snapshot(runner, path: Path, common: Path, branch: str, head: str, tips: list[str]) -> dict:
    """Use the live exact origin branch, not a possibly stale tracking ref."""
    why = "не удалось подтвердить, что коммит сохранён в удалённой ветке origin"
    url, policy_origin = _policy_origin(runner, path)
    options = ("-c", "protocol.allow=never", "-c", "protocol.https.allow=always", "-c", "protocol.ssh.allow=always",
               "-c", "http.sslVerify=true", "-c", "http.followRedirects=false",
               "-c", "core.sshCommand=ssh -oBatchMode=yes -oStrictHostKeyChecking=yes")
    if _read(runner, path, *options, "ls-remote", "--get-url", "--", url).splitlines() != [url]:
        raise Keep(why)
    ref = f"refs/heads/{branch}"
    code, out = runner(_git(path, *options, "ls-remote", "--exit-code", "--refs", "--", url, ref))
    oid, sep, remote_ref = out.rstrip("\n").partition("\t")
    if code or not sep or remote_ref != ref:
        raise Keep(why)
    _check_history(runner, path, common, head, tips, oid, why)
    return {**policy_origin, "remote_ref": ref, "remote_head": oid}


def _check_history(runner, path, common, head, tips, oid, why):
    try:
        (common / "info/grafts").lstat()
    except FileNotFoundError:
        pass
    else:
        raise Keep(why)
    if (not re.fullmatch(rf"[0-9a-f]{{{len(head)}}}", oid)
            or _read(runner, path, "rev-parse", "--is-shallow-repository").strip() != "false"
            or runner(_git(path, "cat-file", "-t", oid)) != (0, "commit\n")
            or runner(_git(path, "rev-list", "--max-count=1", *tips, f"^{oid}", "--")) != (0, "")):
        raise Keep(why)


def _proof(runner, path, local, local_main):
    common = Path(local["repo"]) / ".git"
    head, tips = local["head"], local["history"]
    if not local_main:
        return _remote_snapshot(runner, path, common, local["branch"], head, tips)
    if local["local_losses"]:
        raise Keep("проверка по main разрешена только для копии без локальных потерь")
    # Stashes are shared; do not guess their owner or treat them as integrated.
    if runner(_git(path, "for-each-ref", "--format=%(refname)", "refs/stash")) != (0, ""):
        raise Keep("найден stash или его отсутствие не подтверждено")
    _, policy_origin = _policy_origin(runner, path)
    oid = _read(runner, path, "show-ref", "--verify", "--hash", _MAIN_REF).strip()
    # A revision walk alone need not report non-commit operands. The raw
    # object IDs in the checkout's history must themselves name commits.
    if _read(runner, path, "rev-parse", "--revs-only", *(tip + "^{commit}" for tip in tips)).splitlines() != tips:
        raise Keep("не все указатели локальной истории подтверждены как коммиты")
    _check_history(runner, path, common, head, tips, oid, "HEAD или история копии не подтверждены в локальном main")
    return {**policy_origin, "main_ref": _MAIN_REF, "main_head": oid}


def _history(payloads: dict[str, bytes], head: str) -> list[str]:
    """Only discard reflog/ORIG_HEAD when their commits are recoverable too."""
    why = "не удалось подтвердить локальную историю отдельной рабочей копии"
    tips = {head}
    oid = re.compile(rb"[0-9a-f]{%d}" % len(head))
    for name in sorted(_ADMIN_HISTORY & payloads.keys()):
        payload = payloads[name]
        if payload and not payload.endswith(b"\n"):
            raise Keep(why)
        for line in payload.splitlines():
            raw = line.split(b" ", 2)[:2] if name == "logs/HEAD" else [line]
            if (name == "logs/HEAD" and len(raw) != 2) or not all(oid.fullmatch(x) for x in raw):
                raise Keep(why)
            tips.update(os.fsdecode(x) for x in raw if x.strip(b"0"))
            if len(tips) > _MAX_LOCAL_HISTORY:
                raise Keep(why)
    return sorted(tips)


class _CheckedAdmin(NamedTuple):
    folder: int
    mount: object
    scan: _Scan
    gitfile: tuple[str, str, str]
    pointer: bytes
    admin: Path
    admin_files: dict
    payloads: dict[str, bytes]


@contextmanager
def _checked_admin(path, repo, branch, *, owned=None, observation=False):
    _canonical(path)
    _canonical(repo)
    common = repo / ".git"
    _node(common, directory=True)
    native = _Native()
    scan = _Scan(native)
    scan.observation = observation
    with _anchor(path.parent) as parent:
        mount = native.mount(parent)
        with _open_node(parent, path.name, native, mount, directory=True) as (folder, _, metadata):
            scan.receipt["worktree:"] = metadata
            gitfile, pointer = scan.file(folder, ".git", mount, payload_limit=65536, key="worktree:.git")
            # Do not let Git read an unverified admin directory or config.worktree.
            admin, admin_files, payloads = _admin(scan, path, common, branch, pointer, owned=owned)
            yield _CheckedAdmin(folder, mount, scan, gitfile, pointer, admin, admin_files, payloads)


def _inspect(store, job, res, runner, *, owned=None, local_main=False) -> dict:
    from .job_decision import cleanup_revision
    if res["meta"].get("relation") != "owned":
        raise Keep("Подключённая или неизвестная рабочая копия не удаляется")
    path, branch = Path(res["ref"]), res["meta"]["branch"]
    repo = resource_paths.canonical(res["meta"]["repo"])
    jobs_dir = jobspace.jobs_dir(store, store.workspace_id)
    if jobs_dir is None or path != jobs_dir.resolve(strict=True) / jobspace.worktree_name(repo, job, res["meta"]):
        raise Keep("копия не в штатном каталоге Jwu для этой работы")
    parent = _node(path.parent, directory=True)
    check_dependencies(store, job, res)
    check_registry(store, res)
    if store.job_worktree(job.id) != res:
        raise Keep("не подтверждена единственная регистрация копии в этой работе")
    with _checked_admin(path, repo, branch, owned=owned) as checked:
        from . import cleanup_proof
        cleanup_proof.verify_checkout(store, job, res)
        folder, mount, scan, gitfile, pointer, admin, admin_files, payloads = checked
        identity = _identity(runner, path, repo, branch)
        if (Path(identity["admin"]) != admin or res["meta"].get("git_admin") != str(admin)
                or res["meta"].get("git_common") != str(repo / ".git")
                or res["meta"].get("git_common_node") != identity["common_node"][:2]):
            raise Keep("регистрация отдельной рабочей копии изменилась")
        if _ADMIN_MESSAGE in payloads:
            # Ordinary git commit leaves this file behind. A different message
            # may be a draft; don't dispose of it as reconstructible metadata.
            obj = _read(runner, path, "cat-file", "commit", identity["head"])
            _, divider, message = obj.partition("\n\n")
            if not divider or os.fsencode(message) != payloads[_ADMIN_MESSAGE]:
                raise Keep("содержимое COMMIT_EDITMSG не совпадает с сообщением HEAD; возможен черновик")
        algorithm = "sha1" if len(identity["head"]) == 40 else "sha256"
        files, pointers = scan.tree(folder, mount, algorithm=algorithm)
        if pointers != {".git": pointer} or files.pop(".git")[2] != gitfile[2]:
            raise Keep("указатель отдельной рабочей копии изменился")
        details = _content(runner, path, identity["head"], files, admin_files, gitfile[2], scan.deadline)
    _ref_locks(runner, path, repo / ".git", branch, identity["head"], owned=owned, local_main=local_main)
    _assert_idle(path, admin)
    # Own lock creation changes the admin root timestamps, not the verified file entries.
    nodes = json.dumps(scan.receipt, sort_keys=True, separators=(",", ":")).encode("ascii")
    return {"version": _SNAPSHOT_VERSION, **identity, "parent_node": parent, "cleanup_revision": cleanup_revision(store, job),
            "admin_parent_node": _node(admin.parent, directory=True), **details,
            "nodes_digest": hashlib.sha256(nodes).hexdigest(), "history": _history(payloads, identity["head"])}


_CHECK_ERRORS = (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError,
                 subprocess.TimeoutExpired, sqlite3.Error)


def snapshot(store, job, res, runner, local_main=False) -> dict:
    """Bind recovery to one exact source; never fall back when rechecking it."""
    try:
        local = _inspect(store, job, res, runner, local_main=local_main)
        proof = _proof(runner, Path(res["ref"]), local, local_main)
        return {**local, **proof, "policy": check_policy(store, {**local, **proof})}
    except _CHECK_ERRORS as exc:
        raise Keep("не удалось подтвердить читаемый снимок рабочей копии") from exc


def confirm_paths_absent(res: dict, expected: dict) -> None:
    """Unlike lexists(), distinguish absence from an inaccessible path."""
    try:
        source, admin = Path(res["ref"]), Path(expected["admin"])
        common = Path(expected["repo"]) / ".git"
        _canonical(common)
        if admin.parent != common / "worktrees" or _node(common, directory=True) != expected["common_node"]:
            raise Keep("исходный репозиторий изменился; удаление не подтверждено")
        for path, parent_key in ((source, "parent_node"), (admin, "admin_parent_node")):
            _canonical(path.parent)
            try:
                parent_node = _node(path.parent, directory=True)
            except FileNotFoundError:
                if path == admin:
                    # Git removes the empty worktrees directory after its last entry.
                    continue
                raise
            if parent_node != expected[parent_key]:
                raise Keep("родительский каталог изменился; удаление не подтверждено")
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            raise Keep("исходный путь или Git admin остался либо появился снова")
    except _CHECK_ERRORS as exc:
        raise Keep("не удалось подтвердить отсутствие исходного пути и Git admin") from exc


def remove(store, job, runner, res: dict, expected: dict, *, user_approved: bool, discard_local_changes: bool) -> None:
    from .job_decision import require_cleanup
    require_current_snapshot(expected)
    started = False
    try:
        source, repo, admin = Path(res["ref"]), Path(expected["repo"]), Path(expected["admin"])
        common, branch, head = repo / ".git", expected["branch"], expected["head"]
        with _checked_admin(source, repo, branch) as checked:
            current = _identity(runner, source, repo, branch)
            if checked.admin != admin or any(current[k] != expected[k] for k in current):
                raise Keep("идентичность рабочей копии изменилась после превью")
            local_main = expected.get("main_ref") == _MAIN_REF
            refs = _ref_locks(runner, source, common, branch, head, local_main=local_main)
        with _hold_locks((*refs, admin / "index.lock", admin / "HEAD.lock")) as owned:
            # Network check first; don't introduce a network wait between the
            # last local scan/idle check and the recursive Git command.
            proof = _proof(runner, source, expected, local_main)
            local = _inspect(store, job, res, runner, owned=owned, local_main=local_main)
            policy = check_policy(store, expected)
            if {**local, **proof, "policy": policy} != expected:
                raise Keep("состояние, история или перечень локальных потерь изменились после превью")
            losses = bool(local["local_losses"])
            if losses and not (user_approved and discard_local_changes):
                raise Keep("нужно отдельное подтверждение показанного перечня локальных потерь")
            if policy[0] == "ask" and not user_approved:
                raise Keep("нужно явное согласие по Git-политике")
            if any(_lock_stamp(lock) != stamp for lock, stamp in owned.items()):
                raise Keep("замки Git изменились во время проверки")
            require_cleanup(store, job, expected["cleanup_revision"])
            # Point-in-time checks are not isolation against other OS programs.
            started = True
            code = linked_worktree.remove_registered(runner, repo, source, admin, expected["common_node"],
                                                     branch, head, force=losses)
            if code:
                raise Keep("Git не подтвердил полное удаление рабочей копии")
            confirm_paths_absent(res, expected)
    except (Keep, *_CHECK_ERRORS) as exc:
        if started:
            raise Uncertain(f"удаление не подтверждено: {source}; {exc}; нужна ручная сверка без повтора") from exc
        if isinstance(exc, Keep):
            raise
        raise Keep("не удалось подтвердить состояние рабочей копии перед удалением") from exc
