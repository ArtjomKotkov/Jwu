"""OpenCode shortcuts. No job assignment, message delivery or access grants."""
import json
import re
from uuid import uuid4

from . import cleanup_instructions, workspaces


def _key(ws):
    return f"dashboard:orchestrator:{ws.id}:{ws.created_at}" if ws else cleanup_instructions.CHAT_KEY


def selection(store, ws):
    raw = store.get_meta(_key(ws))
    return json.loads(raw) if raw else {"id": None, "version": ""}


def valid_candidate(candidate):
    if not isinstance(candidate, dict):
        return False
    sid, directory = candidate.get("id"), candidate.get("directory")
    if (not isinstance(sid, str) or not re.fullmatch(r"ses_[a-zA-Z0-9_-]{1,128}", sid)
            or not isinstance(directory, str) or not directory.startswith("/")
            or len(directory) > 4096 or not directory.isprintable()):
        return False
    return True


def job_chat_matches(store, ws, candidate):
    """Only job navigation requires the chat directory to belong to the job workspace."""
    if not valid_candidate(candidate):
        return False
    match = workspaces.workspace_for_path(store, candidate["directory"])
    return bool(match and match[0].id == ws.id and not match[0].archived)


def save(store, ws, payload):
    if not ws and set(payload) == {"role", "instructions", "previous"} and payload["role"] == "cleanup":
        return cleanup_instructions.update(store, payload["instructions"], payload["previous"], dashboard_admin=True)
    if set(payload) != {"id", "directory", "version", "confirmed"} or payload["confirmed"] is not True:
        raise ValueError
    with store.job_write():
        if ws:
            current = store.get_workspace(ws.id)
            if (not current or current.archived or current.slug != ws.slug or current.created_at != ws.created_at
                    or store.workspace_id != ws.id):
                raise PermissionError
        old = selection(store, ws)
        if payload["version"] != old["version"]:
            raise ValueError("Чат уже изменён. Обновите страницу.")
        if payload["id"] is not None:
            if not valid_candidate(payload):
                raise PermissionError
        elif not old["id"] or payload["directory"]:
            raise ValueError
        new = {"id": payload["id"], "version": uuid4().hex}
        store.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (_key(ws), json.dumps(new)))
    return new
