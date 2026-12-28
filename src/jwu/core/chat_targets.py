"""Owner-selected chat addresses. No session discovery, delivery or grants."""

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import config, gitinfo, local_ops, workspaces


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.:-]{0,159}", value):
        raise ValueError("Нужен короткий ID без пробелов, URL и секретов")
    return value


def _digest(*parts) -> str:
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def _identity(path):
    info = path.stat()
    return str(path), info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)


def _private(info, *, directory=False):
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if (not valid or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != (0o700 if directory else 0o600)):
        raise ValueError("Небезопасные права или тип файла назначения")


def _read(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        _private(os.fstat(fd))
        raw = stream.read(1025)
    if len(raw) > 1024:
        raise ValueError("Некорректный файл назначения")
    record = json.loads(raw)
    if (not isinstance(record, dict) or set(record) != {"scope", "session_id", "revision"}
            or not re.fullmatch("[0-9a-f]{64}", str(record["scope"]))
            or not re.fullmatch("[0-9a-f]{32}", str(record["revision"]))):
        raise ValueError("Некорректный формат назначения")
    if record["session_id"] is not None:
        _identifier(record["session_id"])
    return record


@dataclass(frozen=True)
class Selection:
    workspace: str
    component: Path
    client: str
    server: str
    path: Path
    scope: str
    revision: str
    session_id: str | None


def inspect_target(store, component_path, *, client, server) -> Selection:
    _identifier(client)
    _identifier(server)
    if os.name != "posix" or store.path == ":memory:":
        raise ValueError("Нужна локальная БД на POSIX")
    component = Path(component_path)
    if not component.is_absolute() or not component.is_dir() or component.resolve() != component:
        raise ValueError("Укажите точный абсолютный путь компонента")
    hit = workspaces.workspace_for_path(store, component, strict=True)
    if not hit or hit[0].archived:
        raise ValueError("Нет активного контура компонента")
    ws, root = hit
    binding = next((p for p in local_ops.paths(store, ws.id) if p.path == root), None)
    repo = gitinfo.find_repo_root(component)
    expected = repo if repo and repo.is_relative_to(root) else Path(root)
    if not binding or expected != component:
        raise ValueError("Нужен исходный компонент из jwu_resolve_workspace")
    db = Path(store.path).resolve(strict=True)
    folder = config.data_root() / "chat-targets"
    slot = _digest(str(db), client, server, str(component))
    path = folder / (slot + ".json")
    scope = _digest("v1", str(folder.resolve()), slot, _identity(db), ws.id, ws.slug,
                    ws.created_at, binding.id, root, binding.added_at, _identity(component),
                    _identity(component / ".git") if repo == component else None)
    try:
        info = folder.lstat()
    except FileNotFoundError:
        record = None
    else:
        _private(info, directory=True)
        record = _read(path)
    current = record["session_id"] if record and record["scope"] == scope else None
    return Selection(ws.slug, component, client, server, path, scope, _digest(record), current)


def target_for(store, component_path, *, client, server) -> dict | None:
    """Internal lookup. Only trusted_target may supply a result to MCP."""
    try:
        selected = inspect_target(store, component_path, client=client, server=server)
    except (ValueError, TypeError, OSError, RuntimeError, sqlite3.Error):
        return None
    if selected.session_id:
        return {"client": client, "server": server, "session_id": selected.session_id}
    return None


def trusted_target(store, component_path) -> dict | None:
    client = os.getenv("JWU_CHAT_CLIENT")
    server = os.getenv("JWU_CHAT_SERVER")
    if not client or not server:
        return None
    return target_for(store, component_path, client=client, server=server)


def save_target(db, preview: Selection, session_id: str | None):
    """CLI only. Reopen the database after confirmation and serialize writers."""
    import fcntl

    if session_id is not None:
        _identifier(session_id)
    folder = preview.path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    _private(folder.lstat(), directory=True)
    fd = os.open(folder / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+b") as lock:
        _private(os.fstat(fd))
        fcntl.flock(lock, fcntl.LOCK_EX)
        with local_ops.read_database(db) as store:
            current = inspect_target(store, preview.component, client=preview.client, server=preview.server)
            if current != preview:
                raise ValueError("Компонент или назначение изменились. Повторите просмотр")
            if session_id is None and not current.session_id:
                raise ValueError("Нет действующего назначения")
            # Retain a revision after clear so a pre-assignment preview cannot become valid again.
            record = {"scope": current.scope, "session_id": session_id, "revision": os.urandom(16).hex()}
            temp = tempfile.NamedTemporaryFile(dir=folder, delete=False)
            try:
                with temp:
                    temp.write(json.dumps(record).encode())
                    temp.flush()
                    os.fsync(temp.fileno())
                os.replace(temp.name, current.path)
            finally:
                Path(temp.name).unlink(missing_ok=True)
