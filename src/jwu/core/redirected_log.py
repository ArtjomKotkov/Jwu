"""One unregistered output verified against its original execution and checkout."""
from datetime import datetime
import os
import re
import stat
import subprocess

from . import (bounded_process, cleanup_instructions, cleanup_proof, closed_cleanup, jobcleanup,
               jobremoval, jobreports, path_purge, resource_paths)


def cleanup(store, number, caller, ref, source_id, result_id, *, execution, check_paths, dry_run=True, preview_token=""):
    job = closed_cleanup._check(store, number, caller)
    if not job.assigned_key:
        raise ValueError("Восстановленные полномочия ограничены исходным реестром.")
    path = resource_paths.canonical(ref)
    review = path.suffix in (".diff", ".patch") and not result_id
    target = path.parent if review else path
    if review:
        # A missing label is allowed. A conflicting one is not evidence for this job.
        prs = re.findall(r"(?:^|[-_.])pr(\d+)(?=[-_.])", target.name, re.I)
        jobs = re.findall(r"(?:^|[-_.])job(\d+)(?=[-_.])", target.name, re.I)
        if (any(sum(str(pr.pr_id) == n for pr in job.prs) != 1 for n in prs)
                or any(n not in (str(job.id), str(job.uid)) for n in jobs)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", path.name)):
            raise ValueError("Метка диффа противоречит работе или связанному PR.")
    elif (not path.name.endswith(".log") or not result_id
          or not re.search(rf"(?:^|[-_.])(?:jwu-)?job(?:{job.uid}|{job.id})(?:[-_.])", path.name)):
        raise ValueError("Не подтверждён лог фонового запуска работы.")
    if (not re.fullmatch(r"[A-Za-z0-9_./-]+", ref)
            or target.parent not in path_purge._roots() or cleanup_proof.snapshot(store, job) != ([], [])):
        raise ValueError("Нужен отдельный результат под временным корнем после штатной уборки.")
    if type(dry_run) is not bool or dry_run == bool(preview_token):
        raise ValueError("Сначала получите превью конкретного лога.")
    try:
        cwd, start, end, run = execution()
        tree, = [r for r in store.job_resources(job.id, include_removed=True) if r["kind"] == "worktree"
                 and (r["ref"] == cwd or (review and cwd is None))
                 and r["meta"].get("relation") == "owned" and r["removed_at"]]
        if not (type(start) is int and type(end) is int and
                datetime.fromisoformat(tree["created_at"]).timestamp() <= start / 1000 <= end / 1000
                <= datetime.fromisoformat(tree["removed_at"]).timestamp()):
            raise ValueError("Запуск вне срока владения копией.")
        if review and isinstance(run, dict) and not (
                datetime.fromisoformat(tree["created_at"]).timestamp() <= run["start"] / 1000
                <= run["end"] / 1000 <= datetime.fromisoformat(tree["removed_at"]).timestamp()):
            raise ValueError("Второй запуск вне срока владения копией.")
        row = dict(id=0, kind="path", ref=str(target), meta={})
        path_purge._check_location(store, target, row)
        def check_registry():
            if store.get_workspace_meta(f"cleanup.retained.{job.uid}." + jobcleanup._hash(ref)):
                raise ValueError("Сохранение этого файла уже зафиксировано.")
            if store.conn.execute("SELECT 1 FROM job_resources WHERE ref IN (?,?) LIMIT 1", (ref, str(target))).fetchone():
                raise ValueError("Для зарегистрированного объекта используйте сверку реестра.")
        check_registry()
        check_paths([str(target)])
        jobremoval.check_mounts(target, None)
        if review:
            path_purge._idle(target)
        elif bounded_process.run(["lsof", "-nP", "-Fpcfan", "--", ref], cwd="/") != (1, b"", b""):
            raise ValueError("Не подтверждено отсутствие открытых дескрипторов лога.")
        native = jobremoval._Native()
        with path_purge._parent(path) as parent:
            scan = jobremoval._Scan(native)
            node = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
            birth = getattr(node, "st_birthtime", 0)
            if (not stat.S_ISREG(node.st_mode) or node.st_nlink != 1 or stat.S_IMODE(node.st_mode) != 0o600
                    or not start <= birth * 1000 <= node.st_ctime * 1000 < end + 1
                    or not start <= node.st_mtime * 1000 < end + 1):
                raise ValueError("Не подтверждены время создания, неизменность или приватность лога.")
            folder = os.fstat(parent)
            info, raw = scan.file(parent, path.name, native.mount(parent), key="log",
                                  payload_limit=8 * 1024 * 1024 if review else None)
            if review and (stat.S_IMODE(folder.st_mode) != 0o700 or folder.st_uid != os.geteuid()
                           or not start <= getattr(folder, "st_birthtime", 0) * 1000 <= folder.st_ctime * 1000 < end + 1
                           or os.listdir(parent) != [path.name]
                           or not (raw.startswith(b"diff --git ") or b"\ndiff --git " in raw)
                           or (isinstance(run, dict) and (node.st_size, info[2]) != (run["size"], run["sha"]))
                           or (not isinstance(run, dict) and info[2] != run)):
                raise ValueError("Не подтверждены исходный каталог или SHA-256 диффа.")
            if review:
                with path_purge._parent(target) as base:
                    root = os.fstat(base)
                    anchor = root.st_dev, root.st_ino, native.mount(base)
                    if native.mount(parent) != anchor[2]:
                        raise ValueError("Каталог диффа расположен на другом монтировании.")
                    receipt = {"": (jobremoval._stamp(folder), native.plain_metadata(parent, folder, target.name), ""),
                               path.name: (*scan.receipt["log"], run)}
            policy = cleanup_instructions.scope(store, job)
            token = jobcleanup._hash([store.workspace_id, job.uid, job.lifecycle_token, caller, policy, tree,
                                      ref, source_id, result_id, run, start, end, scan.receipt, jobreports._stamp(node),
                                      jobreports._stamp(folder) if review else None])
            result = dict(job_id=number, action="artifact" if review else "log", ref=ref, bytes=node.st_size, dry_run=dry_run)
            if review:
                result.update(directory=str(target), sha256=info[2])
            if dry_run:
                return dict(result, can_apply=True, preview_token=token)
        with store.job_write():
            current = closed_cleanup._check(store, number, caller)
            path_purge._check_location(store, target, row)
            check_registry()
            if (preview_token != token or current.uid != job.uid or cleanup_instructions.scope(store, current) != policy
                    or cleanup_proof.snapshot(store, job) != ([], [])
                    or not os.path.samestat(path.parent.lstat(), folder)
                    or jobremoval._stamp(node) != jobremoval._stamp(path.lstat())):
                raise ValueError("Изменился снимок результата или работы.")
            if review:
                from .generated_cleanup import remove_staged
                remove_staged(target, anchor, receipt, native)
            else:
                with path_purge._parent(path) as parent:
                    if not os.path.samestat(os.fstat(parent), folder):
                        raise ValueError("Изменился каталог лога.")
                    os.unlink(path.name, dir_fd=parent)
            if os.path.lexists(target):
                raise ValueError("Не подтверждено отсутствие временного результата.")
            store._insert_job_record(number, f"Убран подтверждённый результат запуска {source_id}: {node.st_size} байт.")
        return dict(result, removed=True)
    except (OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError, jobremoval.Keep) as exc:
        raise ValueError("Не удалось подтвердить запуск, привязку или отсутствие потребителей лога.") from exc
