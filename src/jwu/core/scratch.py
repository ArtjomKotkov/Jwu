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


def create(store, number, session, ref, files):
    path = resource_paths.canonical(ref)
    if (not isinstance(files, list) or not 1 <= len(files) <= 128
            or not all(_valid_name(name) for name in files)
            or len({unicodedata.normalize("NFD", name).casefold() for name in files}) != len(files)):
        raise ValueError("Укажите новый каталог и 1–128 разных простых имён временных файлов.")
    with store.job_write():
        job = _owner(store, number, session)
        if not _valid_name(path.name):
            # The unsuffixed jwu-job<UID> belongs to the stand, not the review.
            if (not re.fullmatch(rf"jwu-job{job.id}-[A-Za-z0-9_-]{{8,32}}", path.name)
                    or not all(name.endswith((".diff", ".patch")) for name in files)):
                raise ValueError(f"Для диффов используйте jwu-job{job.id}-<суффикс>, для остальных файлов — простое имя.")
        info = {"relation": "owned", "scratch_id": secrets.token_hex(16), "files": {},
                "creator": jobcleanup._hash([job.lifecycle_token, session])}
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


def _allocate(path, files, info):
    with path_purge._parent(path) as parent:
        native = path_purge._ScratchNative()
        mount = native.mount(parent)
        os.mkdir(path.name, 0o700, dir_fd=parent)
        directory = os.open(path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        created = {}
        try:
            node = os.fstat(directory)
            if (native.mount(directory) != mount or node.st_uid != os.geteuid()
                    or stat.S_IMODE(node.st_mode) != 0o700 or os.listdir(directory)):
                raise Keep("Не подтверждён новый приватный каталог.")
            native.plain_metadata(directory, node, path.name)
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
            if (not os.path.samestat(final, path.lstat()) or set(os.listdir(directory)) != set(files)
                    or not os.path.samestat(os.fstat(parent), path.parent.lstat())):
                raise Keep("Изменился каталог во время создания.")
        except OSError:
            if (os.path.samestat(os.fstat(directory), path.lstat())
                    and set(os.listdir(directory)) == set(created)):
                for name, stamp in created.items():
                    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if current.st_size or jobremoval._stamp(current) != stamp:
                        raise Keep("Неполная запись: сохранены изменившиеся файлы.")
                    os.unlink(name, dir_fd=directory)
                if os.path.samestat(os.fstat(directory), os.stat(path.name, dir_fd=parent, follow_symlinks=False)):
                    os.rmdir(path.name, dir_fd=parent)
            raise
        finally:
            os.close(directory)


def scan_files(scan, fd, node, mount, row):
    info = row["meta"]
    names = info.get("files")
    if (stat.S_IMODE(node.st_mode) != 0o700 or jobreports._inode(node) != info.get("directory")
            or node.st_ctime_ns != info.get("directory_ctime") or not isinstance(names, dict)
            or not names or set(os.listdir(fd)) != set(names)):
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


def seal(store, number, session, ref, hashes):
    job = _owner(store, number, session)
    rows = [r for r in store.job_resources(number) if r["kind"] == "path" and r["ref"] == ref]
    if len(rows) != 1 or not rows[0]["meta"].get("scratch_id"):
        raise ValueError("Нужен каталог, созданный Jwu для этой работы.")
    row, = rows
    if row["meta"].get("creator") != jobcleanup._hash([job.lifecycle_token, session]):
        raise Keep("Фиксировать временные результаты может только создавший их исполнитель.")
    path = resource_paths.canonical(ref)
    verify_registration(store, job, row)
    path_purge._check_location(store, path, row)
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
            store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?", (json.dumps(info), row["id"]))
            cleanup_proof.remember(store, current, row["id"])
    return row["id"]


def manage(store, number, session, kind, relation, ref, action, files, hashes):
    if kind != "path" or relation != "owned":
        raise ValueError("Временные файлы требуют kind=path, relation=owned.")
    try:
        if action == "create" and hashes is None:
            return create(store, number, session, ref, files)
        if action == "seal" and files is None and isinstance(hashes, dict):
            return seal(store, number, session, ref, hashes)
    except (Keep, OSError) as exc:
        raise ValueError(f"Временный каталог не подтверждён: {exc}") from exc
    raise ValueError("Для scratch=create нужны files, для scratch=seal — hashes.")
