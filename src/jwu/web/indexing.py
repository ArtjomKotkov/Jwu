"""Dashboard cache for explicit, local Graphify operations."""
import json
import logging
import os
import sqlite3
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path

from ..addon_api import WorkspaceState, graph_checkout
from ..core import addons
from ..core.store import Store

_lock = threading.Lock()
_running = {}
_empty = dict(status="unknown", indexed_at=None, checked_at=None, files=None, error=None)


def _binding(ws, folder):
    return [ws.created_at, ws.slug, folder.id, folder.added_at, folder.path]


def _key(folder):
    return f"dashboard:index:{folder.id}"


def snapshot(store, ws):
    """Last completed checks only; never discover providers or walk repositories here."""
    if store.workspace_id != ws.id or ws.archived:
        raise ValueError("Недоступный workspace")
    result = {}
    for folder in ws.paths:
        binding = _binding(ws, folder)
        state = _empty.copy()
        try:
            data = json.loads(store.get_workspace_meta(_key(folder)) or "{}")
        except ValueError:
            data = {}
        if isinstance(data, dict) and data.get("binding") == binding:
            state.update({k: data[k] for k in state if isinstance(data.get(k), str)})
            if type(data.get("files")) is int:
                state["files"] = data["files"]
        with _lock:
            active = _running.get(folder.path)
            state["running"] = active[1] if active and active[0] == (store.path, ws.id, binding) else None
        result[folder.path] = state
    return result


def _verify(store, binding):
    ws = store.get_workspace(store.workspace_id)
    if ws and not ws.archived:
        for folder in ws.paths:
            if _binding(ws, folder) == binding:
                return folder
    raise ValueError("Привязка папки изменилась")


def _identity(root):
    info = root.lstat()
    if not stat.S_ISDIR(info.st_mode) or root.resolve(strict=True) != root:
        raise ValueError("Папка подменена")
    return info.st_dev, info.st_ino


def _run(store, binding, identity, op):
    provider = addons.get("graphify")
    if not provider or not provider.has("query_graph"):
        return {"status": "error", "error": "Graphify отключён или не установлен"}
    index = provider.module.index
    home = index.home()
    if (home / "graphify.disabled").exists():
        return {"status": "error", "error": "Graphify отключён"}
    root = Path(binding[-1])
    state = WorkspaceState(store)

    def context():
        _verify(store, binding)
        if _identity(root) != identity:
            raise ValueError("Папка изменилась")
        ctx = graph_checkout(state, root)
        if Path(ctx.root) != root or _identity(root) != identity:
            raise ValueError("Корень репозитория изменился")
        return ctx

    # Use the same offline engine as query_graph, with a guarded checkout callback
    # on every revalidation, including the one immediately before replacement.
    meta, _ = index.get_graph(context, status=op == "check")
    target = home / "indexes" / (index.digest(os.fsencode(root)) + ".json")
    try:
        info = target.lstat()
    except FileNotFoundError:
        if meta["current"] or op == "build":
            raise ValueError("Индекс исчез")
        return {"status": "missing"}
    if not stat.S_ISREG(info.st_mode) or target.resolve(strict=True) != target:
        raise ValueError("Подмена индекса")
    # Graphify reports zero bytes for stale indexes too. A cache hit never
    # rewrites the file, so checking or reusing it preserves its actual date.
    return dict(status="ready" if meta["current"] else "stale", files=meta.get("files"),
                indexed_at=datetime.fromtimestamp(info.st_mtime, timezone.utc).isoformat())


def _worker(database, wid, binding, identity, op):
    path = binding[-1]
    try:
        with Store(database, wid) as store:
            try:
                result = _run(store, binding, identity, op)
            except BlockingIOError:
                result = dict(status="error", error="Индекс занят")
            except Exception:
                result = dict(status="error", error="Не удалось проверить папку или выполнить Graphify")
            result.update(binding=binding, checked_at=datetime.now(timezone.utc).isoformat())
            store.conn.execute("BEGIN IMMEDIATE")
            folder = _verify(store, binding)
            if result["status"] == "error":
                previous = snapshot(store, store.get_workspace(wid))[path]
                result.update(indexed_at=previous["indexed_at"], files=previous["files"])
            store.set_workspace_meta(_key(folder), json.dumps(result))
    except Exception:
        logging.getLogger(__name__).warning("Не удалось сохранить состояние индекса workspace %s", wid)
    finally:
        with _lock:
            _running.pop(path, None)


def warm(dashboard, stop):
    """Check missing folders once; revisit a dynamic scope for new registrations."""
    while not stop.is_set():
        _warm_once(dashboard, stop)
        if not dashboard.all_active or stop.wait(15 * 60):
            return


def _warm_once(dashboard, stop):
    for slug in dashboard.allowed:
        try:
            if stop.is_set() or not os.path.samestat(dashboard.path.stat(), dashboard.identity):
                return
            with Store(dashboard.path, read_only=True) as store:
                ws = dashboard.workspace(store, slug)
                states = snapshot(store, ws)
                for folder in ws.paths:
                    if stop.is_set():
                        return
                    if states[folder.path]["checked_at"]:
                        continue
                    try:
                        identity = _identity(Path(folder.path))
                    except (OSError, ValueError):
                        continue
                    binding = _binding(ws, folder)
                    with _lock:
                        if folder.path in _running or len(_running) >= 2:
                            continue
                        _running[folder.path] = ((store.path, ws.id, binding), "check")
                    _worker(store.path, ws.id, binding, identity, "check")
        except (OSError, ValueError, sqlite3.Error):
            continue


def start(store, ws, payload, *, session):
    """The server supplies its owner session separately from the untrusted payload."""
    if not session or store.workspace_id != ws.id or ws.archived or store.path in ("", ":memory:"):
        raise ValueError("Недоступный workspace или сеанс")
    if not isinstance(payload, dict) or set(payload) != {"path", "op"} or payload["op"] not in ("check", "build"):
        raise ValueError("Некорректная операция с индексом")
    path, op = payload["path"], payload["op"]
    folder = next((p for p in ws.paths if p.path == path), None)
    if not folder:
        raise ValueError("Папка не привязана")
    binding = _binding(ws, folder)
    _verify(store, binding)
    try:
        identity = _identity(Path(path))
    except (OSError, RuntimeError) as exc:
        raise ValueError("Папка недоступна") from exc
    with _lock:
        if path in _running:
            raise ValueError("Операция с индексом уже выполняется")
        if len(_running) >= 2:
            raise ValueError("Дождитесь завершения текущих операций")
        _running[path] = ((store.path, ws.id, binding), op)
        try:
            threading.Thread(target=_worker, args=(store.path, ws.id, binding, identity, op),
                             name="dashboard-index", daemon=True).start()
        except RuntimeError as exc:
            _running.pop(path)
            raise ValueError("Не удалось запустить проверку") from exc
    return {"ok": True}
