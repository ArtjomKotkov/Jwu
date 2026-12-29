"""Independently witnessed files in a registered, unsealed private directory."""
from datetime import datetime
import json
import os
import secrets
import stat
import subprocess

from . import (cleanup_proof, cleanup_recovery, closed_cleanup, jobcleanup, jobremoval, jobreports,
               path_purge, resource_inventory, resource_paths)
from .jobremoval import Keep


def _scan(path, job, row, proofs):
    info = row["meta"]
    start = datetime.fromisoformat(job.created_at).timestamp()
    end = datetime.fromisoformat(info["closed_at"]).timestamp()
    checkpoint = info.get("checkpoint", {})
    native = path_purge._ScratchNative()
    scan = jobremoval._Scan(native)
    with path_purge._parent(path) as base:
        root = os.fstat(base)
        mount = native.mount(base)
        with jobremoval._open_node(base, path.name, native, mount, directory=True) as (fd, folder, meta):
            if (stat.S_IMODE(folder.st_mode) != 0o700 or jobreports._inode(folder) != info.get("directory")
                    or not start <= getattr(folder, "st_birthtime", 0) <= folder.st_ctime <= end):
                raise Keep("Изменился каталог или нет исходных сведений о нём.")
            native.private = True
            entries = set(os.listdir(fd))
            if ".git" in {n.casefold() for n in entries} or {"objects", "HEAD"} <= entries:
                raise Keep("Обнаружены данные Git.")
            tree = {"": (jobremoval._stamp(folder), meta, "")}
            for name in sorted(entries & (set(proofs) | set(checkpoint.get("verified", ())))):
                node = os.stat(name, dir_fd=fd, follow_symlinks=False)
                born = getattr(node, "st_birthtime", 0)
                if (not stat.S_ISREG(node.st_mode) or node.st_nlink != 1 or node.st_uid != os.geteuid()
                        or stat.S_IMODE(node.st_mode) != 0o600 or not start <= born <= node.st_ctime <= end
                        or not start <= node.st_mtime <= end):
                    continue
                allocated = bool(info.get("scratch_id") and jobreports._inode(node) == info.get("files", {}).get(name))
                known = allocated and name in checkpoint.get("verified", ())
                recorded = allocated and any(not export and type(a) is int and type(b) is int
                                             and node.st_ctime * 1000 <= a <= b <= end * 1000
                                             for a, b, _, export in proofs.get(name, ()))
                if not (known or recorded) and (name not in proofs or not name.endswith((".diff", ".patch"))
                                  or node.st_size > 8 * 1024 * 1024):
                    continue
                item, raw = scan.file(fd, name, mount, key=name, payload_limit=None if known or recorded else 8 * 1024 * 1024)
                if scan.receipt[name][0] != jobremoval._stamp(node):
                    raise Keep("Файл изменился при сверке.")
                if known:
                    if jobcleanup._hash([scan.receipt[name], item[2]]) != checkpoint["known"][name]:
                        continue
                elif recorded:
                    if not any(not export and node.st_ctime * 1000 <= a <= b <= end * 1000 and sha == item[2]
                               for a, b, sha, export in proofs[name]):
                        continue
                elif not raw.startswith(b"diff --git ") or not any(
                        type(a) is int and type(b) is int and start * 1000 <= a <= born * 1000
                        <= node.st_ctime * 1000 < b + 1 and a <= node.st_mtime * 1000 < b + 1
                        and b <= end * 1000 and sha == item[2] and export for a, b, sha, export in proofs[name]):
                    continue
                tree[name] = (*scan.receipt[name], item[2])
    return (root.st_dev, root.st_ino, mount), tree, entries - tree.keys()


def _remove(path, anchor, tree, held, stage, staged, identity, check):
    """Keep staging inside the registration, even after an interrupted move."""
    native = path_purge._ScratchNative()
    with path_purge._parent(path) as base:
        root = os.fstat(base)
        if (root.st_dev, root.st_ino, native.mount(base)) != anchor:
            raise Keep("Изменился временный корень.")
        with jobremoval._anchor(path) as src:
            source = os.fstat(src)
            if (jobremoval._stamp(source) != tree[""][0] or native.mount(src) != anchor[2]
                    or set(os.listdir(src)) != held | (tree.keys() - {""} - staged) | {stage.name}):
                raise Keep("Изменился состав каталога.")
        try:
            with jobremoval._anchor(stage) as dest, jobremoval._anchor(path) as src:
                node = os.fstat(dest)
                if (jobreports._inode(node) != identity or stat.S_IMODE(node.st_mode) != 0o700
                        or node.st_uid != os.geteuid() or set(os.listdir(dest)) != staged
                        or native.mount(dest) != anchor[2] or native.mount(src) != anchor[2]
                        or not os.path.samestat(source, os.fstat(src))):
                    raise Keep("Привязка каталога изменилась.")
                for name in sorted(tree.keys() - {""} - staged):
                    stamp, meta, sha = tree[name]
                    if jobremoval._stamp(os.stat(name, dir_fd=src, follow_symlinks=False)) != stamp:
                        raise Keep("Файл заменён.")
                    native.move_exclusive(src, name, dest, name)
                    moved = jobremoval._stamp(os.stat(name, dir_fd=dest, follow_symlinks=False))
                    if moved[:-1] != stamp[:-1]:
                        raise Keep("Файл изменился при переносе.")
                    tree[name] = moved, meta, sha
                node = os.fstat(dest)
                tree[""] = jobremoval._stamp(node), native.plain_metadata(dest, node, stage.name), ""
            path_purge._idle(stage)
            path_purge._checked_tree(stage, (source.st_dev, source.st_ino, anchor[2]), tree, deleted=[], check=check)
            if not os.path.samestat(path.lstat(), source) or set(os.listdir(path)) != held:
                raise Keep("Изменился остаток каталога.")
            if not held:
                check()
                os.rmdir(path.name, dir_fd=base)
        except (OSError, Keep, ValueError) as exc:
            raise ValueError(f"Операция прервана. Сверьте каталог и сохранённый остаток: {stage}") from exc


def _remainder(path, exclude=()):
    with jobremoval._anchor(path) as fd:
        node = os.fstat(fd)
        names = sorted(set(os.listdir(fd)).difference(exclude))
        if (not names or len(names) > 1024 or node.st_uid != os.geteuid()
                or stat.S_IMODE(node.st_mode) != 0o700 or not os.path.samestat(node, path.lstat())
                or any(not n.isprintable() or n.casefold() == ".git" or n.startswith(".jwu-clean-") for n in names)):
            raise ValueError("Не подтверждён состав сохраняемой папки.")
        children = [(n, jobreports._stamp(os.stat(n, dir_fd=fd, follow_symlinks=False))) for n in names]
        if jobreports._stamp(os.fstat(fd)) != jobreports._stamp(node):
            raise ValueError("Состав папки изменился.")
        return names, jobcleanup._hash([jobreports._stamp(node), children])


def _legacy_remainder(path, row):
    """Inventory only. An old registration never becomes proof of ownership or deletion."""
    names, before = _remainder(path)
    native = path_purge._ScratchNative()
    entries = []

    def visit(fd, prefix, depth):
        children = sorted(os.listdir(fd))
        if depth > 64 or {".git"} & {n.casefold() for n in children} or {"HEAD", "objects"} <= set(children):
            raise ValueError("Обнаружены данные Git или слишком глубокая вложенность.")
        for name in children:
            node = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not name.isprintable() or name.startswith(".jwu-clean-") or len(entries) >= 100000
                    or node.st_uid != os.geteuid() or node.st_dev != root.st_dev
                    or not (stat.S_ISDIR(node.st_mode) or stat.S_ISREG(node.st_mode))):
                raise ValueError("Не удалось сверить остаток временной папки.")
            entries.append((prefix + name, jobreports._stamp(node)))
            if stat.S_ISDIR(node.st_mode):
                child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    if not os.path.samestat(os.fstat(child), node) or native.mount(child) != mount:
                        raise ValueError("Изменился каталог или точка монтирования.")
                    visit(child, prefix + name + "/", depth + 1)
                finally:
                    os.close(child)

    with path_purge._parent(path) as parent, jobremoval._anchor(path) as fd:
        root = os.fstat(fd)
        mount = native.mount(parent)
        if (native.mount(fd) != mount or not os.path.samestat(root, path.lstat())
                or ("directory" in row["meta"] and row["meta"]["directory"] != jobreports._inode(root))):
            raise ValueError("Изменилась регистрация временной папки.")
        visit(fd, "", 0)
    if _remainder(path) != (names, before):
        raise ValueError("Изменился состав папки.")
    return names, jobcleanup._hash([before, entries])


def _resume(path, row, attempt):
    """Only the pinned staging directory and files in the saved selection can be resumed."""
    native = path_purge._ScratchNative()
    native.private = True
    stage = path / attempt["stage"]
    held = set(attempt["held"])
    with path_purge._parent(path) as base:
        root = os.fstat(base)
        mount = native.mount(base)
        with jobremoval._open_node(base, path.name, native, mount, directory=True) as (src, folder, meta):
            if jobreports._inode(folder) != row["meta"]["directory"] or stat.S_IMODE(folder.st_mode) != 0o700:
                raise Keep("Каталог попытки заменён.")
            tree = {"": (jobremoval._stamp(folder), meta, "")}
            staged = set()
            remaining = set(os.listdir(src)) - {stage.name}
            if not held <= remaining:
                raise Keep("Проверяемый остаток изменился.")
            if os.path.lexists(stage):
                with jobremoval._open_node(src, stage.name, native, mount, directory=True) as (fd, node, _):
                    if (stat.S_IMODE(node.st_mode) != 0o700 or
                            (attempt["directory"] and jobreports._inode(node) != attempt["directory"])):
                        raise Keep("Промежуточная папка заменена.")
                    staged = set(os.listdir(fd))
                    if staged and not attempt["directory"]:
                        raise Keep("Не подтверждена исходная пустая папка переноса.")
            if remaining & staged or not (remaining - held | staged) <= attempt["files"].keys():
                raise Keep("В попытке появились новые файлы.")
            if not attempt["directory"] and remaining - held != attempt["files"].keys():
                raise Keep("До переноса пропали исходные файлы.")
            for name in (remaining - held) | staged:
                with jobremoval._anchor(stage if name in staged else path) as parent:
                    scan = jobremoval._Scan(native)
                    item, _ = scan.file(parent, name, mount, key=name)
                    stamp, data = scan.receipt[name]
                    if jobcleanup._hash([stamp[:-1], data, item[2]]) != attempt["files"][name]:
                        raise Keep("Содержимое попытки изменилось.")
                    tree[name] = stamp, data, item[2]
    return (root.st_dev, root.st_ino, mount), tree, held, stage, staged


def retain(store, number, caller, rid, ref, *, check_paths, dry_run=True, preview_token=""):
    """Release only the obligation to clean up. No file is moved, adopted or deleted."""
    if (type(dry_run) is not bool or dry_run == bool(preview_token)
            or (rid is None) == (not ref) or (rid is not None and type(rid) is not int)):
        raise ValueError("Нужен ID проверенного остатка либо точный путь отдельного диффа и превью.")
    job = closed_cleanup._check(store, number, caller)
    scope = cleanup_recovery.scope(store, job)
    active, lost = cleanup_proof.snapshot(store, job)
    if lost or closed_cleanup.interruptions(store, job) or any(r["kind"] != "path" for r in active):
        raise ValueError("Сначала сверьте остальные ресурсы и потерянные регистрации.")
    snapshot = _remainder
    if rid is not None:
        row = next((r for r in active if r["id"] == rid), None)
        if not row or resource_inventory._relation(row) not in ("owned", "unclassified"):
            raise path_purge.JobSpaceError("Нужна регистрация временной папки этой работы.")
        rows = store.job_resources(number, include_removed=True)
        key = f"cleanup.remainder.{job.uid}.{rid}"
        saved = store.get_workspace_meta(key)
        if row["meta"].get("sealed"):
            raise ValueError("Для запечатанной папки нужна обычная сверка.")
        if not row["meta"].get("scratch_id") and not saved:
            folder = resource_paths.canonical(row["ref"])
            path_purge._check_location(store, folder, row)
            snapshot = lambda path: _legacy_remainder(path, row)
        else:
            _, row, rows = path_purge._target(store, number, rid)
            folder = path_purge._guard(store, job, row, rows, verified_files=True)
        if not saved and row["meta"].get("scratch_id"):
            _, tree, held = _scan(folder, job, row, {})
            if len(tree) != 1 or not held:
                raise ValueError("Сначала уберите подтверждённые файлы.")
    else:
        if not job.assigned_key:
            raise ValueError("Восстановленные полномочия ограничены исходным реестром.")
        path = resource_paths.canonical(ref)
        folder = path.parent
        file = path.lstat()
        if (active or path.suffix not in (".diff", ".patch") or not stat.S_ISREG(file.st_mode)
                or file.st_uid != os.geteuid() or file.st_nlink != 1 or stat.S_IMODE(file.st_mode) != 0o600
                or not path.name.isprintable() or not folder.name.isprintable()
                or store.conn.execute("SELECT 1 FROM job_resources WHERE ref IN (?,?)", (ref, str(folder))).fetchone()):
            raise ValueError("Ожидается отдельный внешний дифф после штатной уборки.")
        row = dict(id=0, kind="path", ref=str(folder), meta={})
        rows = []
        path_purge._check_location(store, folder, row)
    names, digest = snapshot(folder)
    if (rid is not None and saved and saved != digest) or (rid is None and names != [path.name]):
        raise ValueError("Изменился состав сохранённых файлов.")
    check_paths([str(folder)])
    path_purge._idle(folder)
    path_purge._docker(folder, job, rows, None, names)
    item = dict(ref=ref or str(folder), resource_id=rid, count=len(names), state="retained", digest=digest)
    receipt = "cleanup.retained." + str(job.uid) + "." + jobcleanup._hash(item["ref"])
    if store.get_workspace_meta(receipt):
        raise ValueError("Сохранение уже записано.")
    token = jobcleanup._hash(["retain", scope, caller, item, digest])
    if dry_run:
        return dict(action="retain", can_apply=True, preview_token=token, retained=item, files=names, removed=False)
    with store.job_write():
        current = closed_cleanup._check(store, number, caller)
        if (preview_token != token or cleanup_recovery.scope(store, current) != scope
                or snapshot(folder) != (names, digest) or store.get_workspace_meta(receipt)):
            raise ValueError("Снимок изменился.")
        path_purge._check_location(store, folder, row)
        if rid is not None:
            if store.get_workspace_meta(key) != saved:
                raise ValueError("Не подтверждён сохранённый остаток.")
            changed = store.conn.execute("UPDATE job_resources SET removed_at=datetime('now') "
                                         "WHERE id=? AND job_id=? AND workspace_id=? AND removed_at=''",
                                         (rid, job.uid, store.workspace_id))
            if changed.rowcount != 1:
                raise ValueError("Изменилась регистрация.")
            store.conn.execute("DELETE FROM meta WHERE key=?", (store.workspace_meta_key(key),))
        store.write_workspace_meta_locked(receipt, json.dumps(item))
        store._insert_job_record(number, f"Сохранено на месте без удаления: {item['ref']} ({len(names)}). "
                                 "Принадлежность содержимого не подтверждена. Исключено из дальнейшей уборки.")
    return dict(action="retain", retained=item, removed=False, recheck=True)


def _download_snapshot(folder, row, job, receipt, backup_file):
    """A single private download, its recorded execution and an independent, byte-identical copy."""
    name, size, start, end, key = receipt
    backup = resource_paths.canonical(backup_file)
    if (not job.task_key or key != job.task_key or not name.isprintable() or name in ("", ".", "..")
            or "/" in name or name.casefold() == ".git" or name.startswith(".jwu-clean-")
            or backup.name != name or resource_paths.overlaps(folder, backup)
            or type(size) is not int or size <= 0 or not 0 < start <= end
            or end > int(datetime.fromisoformat(row["created_at"]).timestamp() * 1000) + 1):
        raise Keep("Нет отдельной копии исходного вложения.")
    native = path_purge._ScratchNative()
    scan = jobremoval._Scan(native)
    with path_purge._parent(folder) as parent:
        base = os.fstat(parent)
        mount = native.mount(parent)
        with jobremoval._open_node(parent, folder.name, native, mount, directory=True) as (fd, node, meta):
            if (jobreports._inode(node) != row["meta"].get("directory") or stat.S_IMODE(node.st_mode) != 0o700
                    or os.listdir(fd) != [name]):
                raise Keep("Изменился каталог загрузки.")
            file = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (not stat.S_ISREG(file.st_mode) or file.st_nlink != 1 or file.st_size != size
                    or stat.S_IMODE(file.st_mode) != 0o600
                    or any(not start <= getattr(n, "st_birthtime", 0)*1000 <= n.st_ctime*1000 < end+1
                           for n in (node, file))):
                raise Keep("Не подтверждена исходная загрузка.")
            item, _ = scan.file(fd, name, mount, key=name)
            tree = {"": (jobremoval._stamp(node), meta, ""), name: (*scan.receipt[name], item[2])}
    _check_backup(backup, item[2])
    return (base.st_dev, base.st_ino, mount), tree, set()


def _check_backup(backup, digest):
    native = path_purge._ScratchNative()
    with path_purge._parent(backup) as parent:
        item, _ = jobremoval._Scan(native).file(parent, backup.name, native.mount(parent), key=backup.name)
        if item[2] != digest:
            raise Keep("Сохранённая копия не совпадает с вложением.")


def cleanup(store, number, caller, rid, *, evidence, check_paths, dry_run=True, preview_token="",
            download=None, backup_file=""):
    from . import job_decision
    if type(rid) is not int or type(dry_run) is not bool or dry_run == bool(preview_token):
        raise ValueError("Укажите ID каталога. Для применения нужно точное превью.")
    job = closed_cleanup._check(store, number, caller)
    key = f"cleanup.attempt.{job.uid}.{rid}"
    saved = store.get_workspace_meta(key)
    attempt = json.loads(saved) if saved else None
    revision = job_decision.cleanup_revision(store, job)
    scope = cleanup_recovery.scope(store, job)
    _, row, rows = path_purge._target(store, number, rid)
    binding = jobcleanup._hash([store.get_meta("storage:database_id"), store.workspace_id, job.uid,
                               job.lifecycle_token, row])
    if attempt:
        from .job_access import cleanup_origin
        old = jobcleanup._hash([store.workspace_id, job.uid, job.lifecycle_token, cleanup_origin(store, job), row])
        if attempt["action"] != "verified" or attempt["binding"] not in (binding, old):
            raise ValueError("Сначала сверьте исход прерванного шага.")
    if row["meta"].get("sealed") or not row["meta"].get("closed_at"):
        raise ValueError("Требуется незапечатанный временный каталог с датой закрытия.")
    try:
        if download:
            path = resource_paths.canonical(row["ref"])
            path_purge._check_location(store, path, row)
            if (row["meta"].get("scratch_id") or any(not r["removed_at"] and r["id"] != rid for r in rows)
                    or cleanup_proof.missing(store, job)):
                raise Keep("Сначала сверьте остальные ресурсы.")
        else:
            path = path_purge._guard(store, job, row, rows, verified_files=True)
        if attempt and attempt.get("backup", "") != backup_file:
            raise Keep("Для продолжения нужна та же сохранённая копия.")
        if attempt:
            anchor, tree, held, stage, staged = _resume(path, row, attempt)
        else:
            if download:
                anchor, tree, held = _download_snapshot(path, row, job, download(path), backup_file)
            else:
                anchor, tree, held = _scan(path, job, row, evidence(path))
            stage = path / (".jwu-clean-" + secrets.token_hex(12))
            staged = set()
        names = sorted(tree.keys() - {""})
        result = dict(action="verified", resource_id=rid, ref=str(path), files=names,
                      held_count=len(held), remove_directory=not held, can_apply=False, resuming=bool(attempt))
        if not names and held and not attempt:
            if not dry_run:
                raise ValueError("Снимок изменился. Подтверждённых файлов больше нет.")
            return dict(result, reason="Нет файлов с подтверждённым исходным снимком.",
                        can_retain=bool(held and row["meta"].get("scratch_id")))
        check_paths([str(path)])
        host = path_purge._docker(path, job, rows, None, tree)
        path_purge._idle(path)
        remainder = _remainder(path, [*names, stage.name]) if held else None
        token = jobcleanup._hash([scope, caller, rid, repr(anchor), tree, remainder, host, saved, sorted(staged), backup_file])
        if download:
            result["backup_file"] = backup_file
        if dry_run:
            return dict(result, can_apply=True, preview_token=token)
        with store.job_write():
            current = closed_cleanup._check(store, number, caller)
            if (token != preview_token or cleanup_recovery.scope(store, current) != scope
                    or store.get_workspace_meta(key) != saved):
                raise ValueError("Снимок изменился. Получите новое превью.")
            if download:
                path_purge._check_location(store, path, row)
            else:
                path_purge._guard(store, current, row, rows, verified_files=True)
            if not attempt:
                if jobremoval._stamp(path.lstat()) != tree[""][0]:
                    raise Keep("Каталог изменился.")
                attempt = dict(resource_id=rid, action="verified", kind="path", binding=binding,
                               stage=stage.name, directory=None, held=sorted(held),
                               files={n:jobcleanup._hash([tree[n][0][:-1], *tree[n][1:]]) for n in names})
                if download:
                    attempt["backup"] = backup_file
                saved = json.dumps(attempt)
                store.write_workspace_meta_locked(key, saved)
        if not attempt["directory"]:
            with store.job_write():
                current = closed_cleanup._check(store, number, caller)
                if store.get_workspace_meta(key) != saved or cleanup_recovery.scope(store, current) != scope:
                    raise ValueError("Изменилась попытка переноса.")
                with jobremoval._anchor(path) as fd:
                    if jobremoval._stamp(os.fstat(fd)) != tree[""][0]:
                        raise Keep("Каталог заменён.")
                    if not os.path.lexists(stage):
                        os.mkdir(stage.name, mode=0o700, dir_fd=fd)
                    with jobremoval._anchor(stage) as dest:
                        node = os.fstat(dest)
                        if (node.st_uid != os.geteuid() or stat.S_IMODE(node.st_mode) != 0o700
                                or os.listdir(dest) or path_purge._ScratchNative().mount(dest) != anchor[2]):
                            raise Keep("Не удалось подтвердить пустую папку переноса.")
                        attempt["directory"] = jobreports._inode(node)
                    stamp = jobremoval._stamp(os.fstat(fd))
                    tree[""] = stamp, *tree[""][1:]
                saved = json.dumps(attempt)
                store.write_workspace_meta_locked(key, saved)
        def check():
            job_decision.require_cleanup(store, job, revision)
            if download and names:
                _check_backup(resource_paths.canonical(backup_file), tree[names[0]][2])

        if os.path.lexists(stage):
            _remove(path, anchor, tree, held, stage, staged, attempt["directory"], check)
        elif names:
            raise Keep("Не подтверждён исход перемещения.")
        elif not held and jobremoval._stamp(path.lstat()) == tree[""][0]:
            check()
            path.rmdir()
        with store.job_write():
            current = closed_cleanup._check(store, number, caller)
            if store.get_workspace_meta(key) != saved or cleanup_recovery.scope(store, current) != scope:
                raise ValueError("Сверьте результат прерванного шага.")
            if held:
                remaining, stamp = _remainder(path)
                if set(remaining) != held:
                    raise ValueError("Изменился остаток. Сверьте фактический результат.")
                store.write_workspace_meta_locked(f"cleanup.remainder.{job.uid}.{rid}", stamp)
            elif os.path.lexists(path):
                raise Keep("Не подтверждено отсутствие каталога.")
            closed_cleanup._finish(store, key)
            store._insert_job_record(number, f"Сверка каталога №{rid}: удалено файлов {len(names)}, сохранено {len(held)}.")
        return dict(result, removed=names, needs_reconcile=not held, complete=False)
    except (OSError, Keep, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise ValueError("Не подтверждены исходные файлы или отсутствие потребителей.") from exc
