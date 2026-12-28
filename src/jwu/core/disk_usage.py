"""Учёт выделенных блоков без обхода произвольных путей из журнала работ."""

import json
import os
import re
import stat
import tempfile
import time
from pathlib import Path

from . import jobreports, jobspace, resource_paths
from .config import data_root
from .maintenance import AUTO_PRUNE_DAYS, DAILY_BACKUPS_KEEP


def _allocated(path, seen, record=None):
    root = resource_paths.canonical(str(path))
    device = root.lstat().st_dev
    total = 0

    def failed(exc):
        raise exc

    if not root.is_dir():
        raise ValueError("нет каталога")
    for directory, _, files, fd in os.fwalk(root, onerror=failed, follow_symlinks=False):
        if os.fstat(fd).st_dev != device:
            raise ValueError("вложенная файловая система")
        for name in files:
            node = os.stat(name, dir_fd=fd, follow_symlinks=False)
            key = node.st_dev, node.st_ino
            if stat.S_ISREG(node.st_mode) and key not in seen:
                total += node.st_blocks * 512
                seen.add(key)
                if record:
                    record(Path(directory) / name, node)
    return total


def _installation(store, seen):
    root = data_root()
    temp = Path(tempfile.gettempdir()).resolve() / "jwu"
    sizes = {}
    missing = []
    legacy = {"count": 0, "bytes": 0, "oldest_days": None, "newest_days": None}
    now = time.time()

    def record(path, node):
        category = group
        if group == "backups":
            category = ("daily" if re.fullmatch(r".+\.bak-\d{4}-\d{2}-\d{2}", path.name) else
                        "pre_migration" if ".pre-v" in path.name else
                        "archives" if path.name.endswith((".tar.gz", ".tgz")) else "other_backups")
        elif group == "graphify" and path.is_relative_to(root / "graphify/indexes"):
            category = "graph_indexes"
        elif group == "patches" and path.suffix == ".patch" and path.parent.parent == root / "git-backups":
            category = "legacy_patches"
            days = max(0, int((now - node.st_mtime) / 86400))
            legacy["count"] += 1
            legacy["bytes"] += node.st_blocks * 512
            for key, fn in (("oldest_days", max), ("newest_days", min)):
                legacy[key] = days if legacy[key] is None else fn(legacy[key], days)
        elif group == "attachments" and not path.is_relative_to(temp / "attachments"):
            category = "legacy_temp"
        sizes[category] = sizes.get(category, 0) + node.st_blocks * 512

    for group, folder in (("backups", root / "backups"), ("patches", root / "git-backups"),
                          ("workers", root / "workers"), *(("worker_service", p) for p in root.glob("*-worker")),
                          ("graphify", root / "graphify"), ("attachments", temp)):
        try:
            folder.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            missing.append(group)
            continue
        try:
            _allocated(folder, seen, record)
        except (OSError, ValueError):
            missing.append(group)

    for key, suffix in (("database", ""), ("wal", "-wal"), ("shm", "-shm")):
        sizes[key] = 0
        if store.path == ":memory:":
            continue
        try:
            node = Path(store.path + suffix).lstat()
            if not stat.S_ISREG(node.st_mode):
                missing.append(key)
            elif (node.st_dev, node.st_ino) not in seen:
                sizes[key] = node.st_blocks * 512
                seen.add((node.st_dev, node.st_ino))
        except FileNotFoundError:
            pass
        except OSError:
            missing.append(key)
    backups = sum(sizes.get(k, 0) for k in ("daily", "pre_migration", "archives", "other_backups"))
    return {"database_bytes": store.db_size(), "backup_bytes": None if "backups" in missing else backups,
            "allocated_bytes": sizes, "unmeasured": missing, "legacy_patches": legacy,
            "reusable_db_bytes": store.conn.execute("PRAGMA freelist_count").fetchone()[0]
            * store.conn.execute("PRAGMA page_size").fetchone()[0]}


def resource_rows(store, wid):
    return store.conn.execute(
        "SELECT r.id,r.kind,r.ref,r.meta,j.id AS uid,j.num,j.status FROM job_resources r "
        "JOIN jobs j ON j.id=r.job_id AND j.workspace_id=r.workspace_id "
        "WHERE r.workspace_id=? AND r.removed_at='' ORDER BY j.num,r.id", (wid,)).fetchall()


def resource_size(row, root, seen):
    if row["kind"] == "port":
        return 0
    path = Path(row["ref"])
    meta = json.loads(row["meta"])
    if not isinstance(meta, dict) or meta.get("relation") == "attached":
        raise ValueError("неподтверждённая принадлежность")
    if row["kind"] == "report":
        if (path.parent != jobreports._temp_root()
                or not re.fullmatch(rf"jwu-report-{row['uid']}-[a-z0-9_]+", path.name)
                or meta.get("directory") != jobreports._inode(path.lstat())):
            raise ValueError("не подтверждён отчёт")
    elif (row["kind"] != "worktree" or not root or path.parent != root
          or not re.search(rf"-job{jobspace.tree_uid(row['uid'], meta)}(?:-|$)", path.name)):
        raise ValueError("не подтверждена копия")
    return _allocated(path, seen)


def breakdown(store):
    wid = store.workspace_id
    root = jobspace.jobs_dir(store, wid)
    seen = set()
    jobs = {}
    rows = resource_rows(store, wid)
    for r in rows:
        item = jobs.setdefault(r["num"], {"job_id": r["num"], "status": r["status"], "bytes": 0,
                                           "unmeasured": [], "resources": []})
        item["resources"].append(r["id"])
        try:
            item["bytes"] += resource_size(r, root, seen)
        except (OSError, ValueError):
            item["unmeasured"].append(r["id"])
    return {
        "workspace": store.get_workspace(wid).slug,
        "jobs": sorted(jobs.values(), key=lambda j: -j["bytes"]),
        "job_bytes": sum(j["bytes"] for j in jobs.values()),
        "closed_job_bytes": sum(j["bytes"] for j in jobs.values() if j["status"] in ("done", "cancelled")),
        "snapshots": store.snapshot_usage(AUTO_PRUNE_DAYS),
        "retention": {"snapshot_days": AUTO_PRUNE_DAYS, "daily_backups": DAILY_BACKUPS_KEEP},
        "installation": _installation(store, seen),
        "note": "Размер копий и отчётов не гарантирует освобождение места. Требуется отдельное превью уборки. "
                "База, резервные копии и Docker общие. Удалённые строки SQLite освобождают страницы для повторного использования.",
    }
