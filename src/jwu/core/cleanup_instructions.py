"""Installation-wide cleanup notes. They never grant resource permissions."""
import json
from uuid import uuid4

from .job_access import session_key

CHAT_KEY = "dashboard:cleanup"
_NOTES_KEY = "dashboard:cleanup:instructions"


def require_chat(store, caller):
    chat = json.loads(store.get_meta(CHAT_KEY) or "{}").get("id")
    if not chat or not caller or caller != session_key("opencode", chat):
        raise PermissionError("Памятка доступна только назначенному чату очистки OpenCode.")


def read(store):
    return store.get_meta(_NOTES_KEY) or ""


def scope(store, job=None):
    """Changing the role or the notes invalidates cleanup previews, even after reverting text."""
    version = store.get_meta(_NOTES_KEY + ":version") or ""
    if job is not None:
        from .job_decision import cleanup_revision
        if revision := cleanup_revision(store, job):
            version += ":" + revision
    return (store.get_meta(CHAT_KEY) or "", version)


def update(store, instructions, previous, *, caller=None, dashboard_admin=False):
    with store.job_write():
        if not dashboard_admin:
            require_chat(store, caller)
        if not isinstance(instructions, str) or not isinstance(previous, str):
            raise ValueError("Передайте новый и предыдущий текст памятки.")
        if len(instructions) > 4000 or any(not c.isprintable() and c not in "\r\n\t" for c in instructions):
            raise ValueError("До 4000 символов без управляющих знаков.")
        if previous != read(store):
            raise ValueError("Памятка уже изменена. Перечитайте её перед сохранением.")
        if instructions != previous:
            store.conn.executemany("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                                   [(_NOTES_KEY, instructions), (_NOTES_KEY + ":version", uuid4().hex)])
    return {"instructions": instructions}
