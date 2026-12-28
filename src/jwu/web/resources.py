"""Dashboard disk usage. Workers receive detached records, never a Store or cursor."""
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from ..core import disk_usage, jobspace
from ..core.config import data_root
from ..core.store import Store
from .safe import text

_INTERVAL = 15 * 60
_NOTE = ("Размер копий и отчётов не гарантирует освобождение места. Требуется отдельное превью уборки. "
         "База, резервные копии и Docker общие.")
_lock = threading.Lock()
_slots = threading.BoundedSemaphore(2)


@dataclass
class _Entry:
    inventory: tuple
    sizes: dict | None = None
    backup: int | None = None
    measured: str = ""
    running: bool = False
    failed: bool = False
    expires: float = 0
    started: float = 0


_cache: dict[tuple, _Entry] = {}


def _inventory(store, ws):
    db = Path(store.path).stat() if store.path != ":memory:" else None
    identity = (db.st_dev, db.st_ino) if db else id(store)
    key = identity, ws.id, ws.slug, ws.created_at
    rows = disk_usage.resource_rows(store, ws.id)
    return key, (tuple(rows), jobspace.jobs_dir(store, ws.id), data_root() / "backups")


def _measure(inventory, stop):
    rows, root, backups = inventory
    sizes = {}
    seen = set()
    for row in rows:
        if stop and stop.is_set():
            return None
        try:
            sizes[row["id"]] = disk_usage.resource_size(row, root, seen)
        except (OSError, ValueError, TypeError):
            sizes[row["id"]] = None
    if stop and stop.is_set():
        return None
    try:
        try:
            backups.lstat()
        except FileNotFoundError:
            return sizes, 0
        return sizes, disk_usage._allocated(backups, seen)
    except (OSError, ValueError):
        return sizes, None


def _worker(key, entry, stop):
    result = None
    try:
        with _slots:
            with _lock:
                if _cache.get(key) is not entry:
                    return
            result = _measure(entry.inventory, stop)
    except Exception:
        # A filesystem failure must not expose paths or trigger retries on every poll.
        pass
    finally:
        with _lock:
            entry.running = False
            if stop and stop.is_set():
                entry.expires = 0
            else:
                entry.expires = time.monotonic() + _INTERVAL
                entry.failed = result is None
                if result is not None:
                    entry.sizes, entry.backup = result
                    entry.measured = datetime.now(timezone.utc).isoformat()


def _lookup(key, inventory, stop=None, *, refresh=False, manual=False):
    with _lock:
        entry = _cache.get(key)
        if entry is None or entry.inventory != inventory:
            entry = _cache[key] = _Entry(inventory)
        now = time.monotonic()
        due = manual or now >= entry.expires or (refresh and now - entry.started >= _INTERVAL)
        if not entry.running and due and not (stop and stop.is_set()):
            entry.running = True
            entry.started = now
            try:
                threading.Thread(target=_worker, args=(key, entry, stop), daemon=True,
                                 name="jwu-resource-sizes").start()
            except RuntimeError:
                entry.running = False
                entry.failed = True
                entry.expires = time.monotonic() + _INTERVAL
        return entry.sizes, entry.backup, entry.measured, entry.running, entry.failed


def warm(dashboard, stop_event):
    """Run in a daemon thread. Close each read transaction before scheduling disk I/O."""
    while not stop_event.is_set():
        for slug in tuple(dashboard.allowed):
            if stop_event.is_set():
                return
            try:
                if not os.path.samestat(dashboard.path.stat(), dashboard.identity):
                    return
                with Store(dashboard.path, read_only=True) as store:
                    store.conn.execute("PRAGMA busy_timeout=1000")
                    store.conn.execute("BEGIN")
                    key, inventory = _inventory(store, dashboard.workspace(store, slug))
                if stop_event.is_set():
                    return
                _lookup(key, inventory, stop_event, refresh=True)
            except (OSError, ValueError, sqlite3.Error):
                continue
        if stop_event.wait(_INTERVAL):
            return


def summary(store, ws, *, paths=False, manual=False):
    key, inventory = _inventory(store, ws)
    sizes, backup, measured, running, failed = _lookup(key, inventory, manual=manual)
    known = [n for n in (sizes or {}).values() if n is not None]
    total = sum(known) if known or sizes == {} else None
    result = dict(bytes=total, measuring=running, measuredAt=measured,
                  partial=failed or sizes is None or len(known) != len(sizes))
    if paths:
        result["paths"] = _paths(inventory, sizes)
        result["backups"] = dict(path=text(inventory[2]), bytes=backup)
        result["databasePath"] = text(store.path)
    return result


def _paths(inventory, sizes):
    # Only paths validated by disk_usage.resource_size during this measurement.
    if sizes is None:
        return []
    return sorted((dict(path=text(row["ref"]), job=row["num"], kind=row["kind"], bytes=sizes[row["id"]])
                   for row in inventory[0] if row["kind"] in ("worktree", "report")
                   and sizes.get(row["id"]) is not None), key=lambda r: -r["bytes"])


def snapshot(store, ws):
    key, inventory = _inventory(store, ws)
    sizes, backup, measured, running, failed = _lookup(key, inventory)
    jobs = {}
    for row in inventory[0]:
        job = jobs.setdefault(row["num"], dict(job_id=row["num"], status=row["status"],
                                                bytes=None, resources=[], unmeasured=[], excluded={}))
        rid = row["id"]
        job["resources"].append(rid)
        size = sizes.get(rid) if sizes is not None else None
        if size is None:
            job["unmeasured"].append(rid)
            if sizes is not None:
                kind = row["kind"]
                job["excluded"][kind] = job["excluded"].get(kind, 0) + 1
        else:
            job["bytes"] = (job["bytes"] or 0) + size
    reusable = (store.conn.execute("PRAGMA freelist_count").fetchone()[0]
                * store.conn.execute("PRAGMA page_size").fetchone()[0])
    installation = dict(database_bytes=store.db_size(), backup_bytes=backup, reusable_db_bytes=reusable)
    note = "Не удалось обновить размеры. " if failed else ""
    if measured and backup is None:
        note += "Размер резервных копий недоступен. "
    return dict(jobs=sorted(jobs.values(), key=lambda job: -(job["bytes"] or 0)), paths=_paths(inventory, sizes),
                installation=installation, note=note + _NOTE, measuring=running, measuredAt=measured)
