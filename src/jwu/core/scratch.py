"""Disposable files allocated by the active executor. Existing files are never adopted."""
import json
import os
import re
import secrets
import stat
import unicodedata
from datetime import datetime, timezone

from . import cleanup_proof, job_access, jobcleanup, jobremoval, jobreports, path_purge, resource_paths
from .jobremoval import Keep


def _valid_name(name):
    return (isinstance(name, str) and 0 < len(name.encode()) <= 200
            and not name.casefold().startswith(("jwu-job", "jwu-report-"))
            and re.fullmatch(r"[\w-][\w. -]*", name) and not name.endswith((" ", ".")))


def _owner(store, number, session):
    job_access.require_write(store, number, external=True)
    job = store.get_job(number)
    ws = store.get_workspace(store.workspace_id)
    if (not ws or ws.archived or not job or not job.assigned_key or job.status != "active"
            or not session or job.assigned_session != session):
        raise ValueError("Нужна активная работа, назначенная текущему исполнителю.")
    store._require_job_not_removing(job.id, job.uid)
    return job


def _names(files):
    if (not isinstance(files, list) or not 1 <= len(files) <= 128
            or not all(_valid_name(name) for name in files)
            or len({unicodedata.normalize("NFD", name).casefold() for name in files}) != len(files)):
        raise ValueError("Укажите новый каталог и 1–128 разных простых имён временных файлов.")


def create(store, number, session, ref, files, *, run_root=False):
    path = resource_paths.canonical(ref)
    if not run_root or files != []:
        _names(files)
    with store.job_write():
        job = _owner(store, number, session)
        if not _valid_name(path.name):
            # The unsuffixed jwu-job<UID> belongs to the stand, not the review.
            if (not re.fullmatch(rf"jwu-job{job.id}-[A-Za-z0-9_-]{{8,32}}", path.name)
                    or not all(name.endswith((".diff", ".patch")) for name in files)):
                raise ValueError(f"Для диффов используйте jwu-job{job.id}-<суффикс>, для остальных файлов — простое имя.")
        info = {"relation": "owned", "scratch_id": secrets.token_hex(16), "files": {}}
        if run_root:
            if any(r["meta"].get("run_root") for r in store.job_resources(number)):
                raise Keep("Рабочий временный каталог уже выделен. Перечитайте реестр.")
            info["run_root"] = True
        row = dict(id=0, job_id=number, kind="path", ref=ref, meta=info)
        path_purge._check_location(store, path, row)
        if os.path.lexists(path):
            raise ValueError("Путь уже занят. Выберите новый каталог.")
        # Commit the reservation first. A crash or I/O error must leave a visible
        # blocker, not an untracked directory or a claim on pre-existing files.
        rid = store._insert_job_resource(job.uid, "path", ref, info)
    with store.job_write():
        job = _owner(store, number, session)
        saved = next((r for r in store.job_resources(number) if r["id"] == rid), None)
        if not saved or saved["meta"] != info or saved["ref"] != ref:
            raise Keep("Бронь каталога изменилась.")
        verify_registration(store, job, saved)
        path_purge._check_location(store, path, saved)
        _allocate(path, files, info)
        store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?", (json.dumps(info), rid))
        cleanup_proof.remember(store, job, rid)
    return rid


def _same_directory(node, info):
    # TemporaryDirectory can change the directory ctime between runs. Require
    # birth times for the directory and every allocated file before accepting it.
    return (jobreports._inode(node) == info["directory"]
            and (node.st_ctime_ns == info["directory_ctime"] or
                 info.get("run_root") and info["directory"][2] and all(v[2] for v in info["files"].values())))


def _allocate(path, files, info):
    existing = set(info["files"])
    new_directory = "directory" not in info
    with path_purge._parent(path) as parent:
        native = path_purge._ScratchNative()
        mount = native.mount(parent)
        if new_directory:
            os.mkdir(path.name, 0o700, dir_fd=parent)
        directory = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        created = {}
        try:
            node = os.fstat(directory)
            if (native.mount(directory) != mount or node.st_uid != os.geteuid()
                    or stat.S_IMODE(node.st_mode) != 0o700 or set(os.listdir(directory)) != existing
                    or not new_directory and not _same_directory(node, info)):
                raise Keep("Не подтверждён новый приватный каталог.")
            native.plain_metadata(directory, node, path.name)
            for name in existing:
                with jobremoval._open_node(directory, name, native, mount) as (_, old, _):
                    if jobreports._inode(old) != info["files"][name] or old.st_nlink != 1:
                        raise Keep("Исходный файл заменён.")
            for name in files:
                fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                             0o600, dir_fd=directory)
                try:
                    file = os.fstat(fd)
                    if stat.S_IMODE(file.st_mode) != 0o600 or file.st_nlink != 1 or file.st_uid != os.geteuid():
                        raise Keep("Не подтверждён новый приватный файл.")
                    created[name] = jobremoval._stamp(file)
                    info["files"][name] = jobreports._inode(file)
                finally:
                    os.close(fd)
            final = os.fstat(directory)
            info.update(directory=jobreports._inode(final), directory_ctime=final.st_ctime_ns)
            if (not os.path.samestat(final, path.lstat()) or set(os.listdir(directory)) != existing | set(files)
                    or not os.path.samestat(os.fstat(parent), path.parent.lstat())):
                raise Keep("Изменился каталог во время создания.")
        except OSError:
            if (os.path.samestat(os.fstat(directory), path.lstat())
                    and set(os.listdir(directory)) == existing | set(created)):
                for name, stamp in created.items():
                    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if current.st_size or jobremoval._stamp(current) != stamp:
                        raise Keep("Неполная запись: сохранены изменившиеся файлы.")
                    os.unlink(name, dir_fd=directory)
                if new_directory and os.path.samestat(os.fstat(directory), os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
                    os.rmdir(path.name, dir_fd=parent)
            raise
        finally:
            os.close(directory)


def scan_files(scan, fd, node, mount, row):
    info = row["meta"]
    names = info.get("files")
    if (stat.S_IMODE(node.st_mode) != 0o700 or not isinstance(names, dict) or (not names and not info.get("run_root"))
            or not info.get("directory") or not _same_directory(node, info) or set(os.listdir(fd)) != set(names)):
        raise Keep("Каталог или состав временных файлов изменился.")
    files = {}
    for name, identity in names.items():
        scan.tick()
        with jobremoval._open_node(fd, name, scan.native, mount) as (_, file, _):
            if (jobreports._inode(file) != identity or stat.S_IMODE(file.st_mode) != 0o600
                    or file.st_nlink != 1):
                raise Keep("Временный файл заменён или доступен другим пользователям.")
            key = "worktree:" + name
            files[name], _ = scan.file(fd, name, mount, key=key)
            if scan.receipt[key][0] != jobremoval._stamp(file):
                raise Keep("Файл изменился при проверке.")
    return files


def verify_registration(store, job, row):
    if not cleanup_proof.matches(store, job, row):
        raise Keep("Нет подтверждения создания временных файлов этой работой.")


def _active(store, number, session, ref):
    job = _owner(store, number, session)
    rows = [r for r in store.job_resources(number) if r["kind"] == "path" and r["ref"] == ref]
    if len(rows) != 1 or not rows[0]["meta"].get("scratch_id"):
        raise ValueError("Нужен каталог, созданный Jwu для этой работы.")
    row, = rows
    path = resource_paths.canonical(ref)
    verify_registration(store, job, row)
    path_purge._check_location(store, path, row)
    return job, row, path


def _save(store, job, row, info):
    store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?", (json.dumps(info), row["id"]))
    cleanup_proof.remember(store, job, row["id"])


def extend(store, number, session, ref, files):
    _names(files)
    with store.job_write():
        job, row, path = _active(store, number, session, ref)
        info = row["meta"]
        if (not info.get("directory") or "sealed" in info or path.name.startswith("jwu-job")
                and not all(name.endswith((".diff", ".patch")) for name in files)):
            raise Keep("Для этих файлов нужен новый временный каталог.")
        _names([*info["files"], *files])
        _allocate(path, files, info)
        # Preserve receipts for existing files when the next run adds outputs.
        if "checkpoint" in info:
            info["checkpoint"].pop("digest", None)
        _save(store, job, row, info)
        return row["id"]


def checkpoints(store, job, *, closing=False):
    """Read outside the writer transaction. Never adopt an entry found on disk."""
    if not job or not job.assigned_session or job.status != "active":
        return []
    result = []
    for row in store.job_resources(job.id):
        info = row["meta"]
        if row["kind"] != "path" or not info.get("scratch_id") or "sealed" in info:
            continue
        try:
            verify_registration(store, job, row)
            path = resource_paths.canonical(row["ref"])
            path_purge._check_location(store, path, row)
            with path_purge._parent(path) as parent:
                native = path_purge._ScratchNative()
                with jobremoval._open_node(parent, path.name, native, native.mount(parent), directory=True) as (fd, node, _):
                    if jobreports._inode(node) != info.get("directory") or stat.S_IMODE(node.st_mode) != 0o700:
                        continue
                    names = set(os.listdir(fd))
                    extra = names - info["files"].keys()
                    checkpoint = dict(extra_count=len(extra), missing_count=len(info["files"].keys() - names))
                    if extra or checkpoint["missing_count"]:
                        scan = jobremoval._Scan(native)
                        native.private = True
                        known = {}
                        for name in names & info["files"].keys():
                            file = os.stat(name, dir_fd=fd, follow_symlinks=False)
                            if (not stat.S_ISREG(file.st_mode) or stat.S_IMODE(file.st_mode) != 0o600
                                    or file.st_nlink != 1 or not getattr(file, "st_birthtime", 0)
                                    or jobreports._inode(file) != info["files"][name]):
                                continue
                            item, _ = scan.file(fd, name, native.mount(fd), key=name)
                            if scan.receipt[name][0] == jobremoval._stamp(file):
                                known[name] = jobcleanup._hash([scan.receipt[name], item[2]])
                        checkpoint["known"] = known
            if not extra and not checkpoint["missing_count"]:
                anchor, tree = path_purge._snapshot(path, job, row, sealing=True)
                checkpoint["known"] = {name: jobcleanup._hash([(stamp, meta), sha])
                                       for name, (stamp, meta, sha) in tree.items() if name}
                checkpoint["digest"] = jobcleanup._hash([repr(anchor), tree])
                if closing and (not names or info.get("checkpoint", {}).get("digest") == checkpoint["digest"]):
                    path_purge._idle(path)
                    result.append((row, dict(info, sealed=checkpoint["digest"],
                                             sealed_at=datetime.now(timezone.utc).isoformat())))
                    continue
            if closing:
                saved = info.get("checkpoint", {}).get("known", {})
                checkpoint["verified"] = sorted(n for n, digest in checkpoint["known"].items()
                                                 if saved.get(n) == digest)
            result.append((row, dict(info, checkpoint=checkpoint)))
        except (Keep, OSError, ValueError, KeyError, TypeError, RuntimeError):
            # A failed observation must never turn a previous run into a fresh seal.
            continue
    return result


def save_checkpoints(store, job, observations):
    if observations:
        rows = store.job_resources(job.id)
        for row, info in observations:
            if row in rows and cleanup_proof.matches(store, job, row):
                _save(store, job, row, info)


def seal(store, number, session, ref, hashes):
    job, row, path = _active(store, number, session, ref)
    anchor, tree = path_purge._snapshot(path, job, row, sealing=True)
    if hashes != {name: item[2] for name, item in tree.items() if name}:
        raise ValueError("Состав или SHA-256 не совпадает с указанными результатами.")
    digest = jobcleanup._hash([repr(anchor), tree])
    path_purge._idle(path)
    with store.job_write():
        current = _owner(store, number, session)
        verify_registration(store, current, row)
        if row not in store.job_resources(number):
            raise Keep("Регистрация изменилась.")
        path_purge._check_location(store, path, row)
        path_purge._checked_tree(path, anchor, tree)
        if "sealed" in row["meta"]:
            if row["meta"]["sealed"] != digest:
                raise Keep("Файлы изменились после фиксации. Повторная фиксация запрещена.")
        else:
            info = dict(row["meta"], sealed=digest, sealed_at=datetime.now(timezone.utc).isoformat())
            _save(store, current, row, info)
    return row["id"]


def manage(store, number, session, kind, relation, ref, action, files, hashes):
    if kind != "path" or relation != "owned":
        raise ValueError("Временные файлы требуют kind=path, relation=owned.")
    try:
        if action == "allocate" and hashes is None:
            job = _owner(store, number, session)
            base = resource_paths.canonical(ref)
            if base not in path_purge._roots():
                raise ValueError("Для allocate нужен разрешённый временный корень.")
            roots = [r for r in store.job_resources(number) if r["meta"].get("run_root")]
            if not roots:
                folder = base / f"jwu-run-{job.uid}-{secrets.token_hex(6)}"
                rid = create(store, number, session, str(folder), files if files is not None else [], run_root=True)
            else:
                row, = roots
                folder = resource_paths.canonical(row["ref"])
                if folder.parent != base:
                    raise Keep("У работы уже есть каталог под другим корнем.")
                if files is None or files == []:
                    _, row, folder = _active(store, number, session, str(folder))
                    if ("sealed" in row["meta"] or not row["meta"].get("directory")
                            or not _same_directory(folder.lstat(), row["meta"])
                            or stat.S_IMODE(folder.lstat().st_mode) != 0o700):
                        raise Keep("Рабочая папка изменилась или уже запечатана.")
                    rid = row["id"]
                else:
                    rid = extend(store, number, session, str(folder), files)
            return dict(id=rid, ref=str(folder), env={k: str(folder) for k in ("TMPDIR", "TEMP", "TMP")})
        if action == "create" and hashes is None:
            return create(store, number, session, ref, files)
        if action == "extend" and hashes is None:
            return extend(store, number, session, ref, files)
        if action == "seal" and files is None and isinstance(hashes, dict):
            return seal(store, number, session, ref, hashes)
    except (Keep, OSError) as exc:
        raise ValueError(f"Временный каталог не подтверждён: {exc}") from exc
    raise ValueError("Для scratch=create или extend нужны files, для scratch=seal — hashes.")
