"""Bind an external operation to its caller and the originally observed job generation."""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import re


_actor = ContextVar("job_write_actor", default=None)
_owner_cleanup = ContextVar("owner_cleanup", default=None)


@contextmanager
def closed_checkout(store, number, resource_id, generation):
    """Owner terminal, one closed registration. This is not an executor assignment."""
    job = store.get_job(number)
    if (not job or job.status != "done" or not generation or job.lifecycle_token != generation
            or not any(r["id"] == resource_id and r["kind"] == "worktree" for r in store.job_resources(number))):
        raise ValueError("Проверьте закрытую работу, версию и номер регистрации копии.")
    marker = _owner_cleanup.set((store, number, job.uid, resource_id, generation))
    try:
        yield
    finally:
        _owner_cleanup.reset(marker)


def owner_for_checkout(store, number, resource_id):
    scope = _owner_cleanup.get()
    if not scope:
        return False
    job = store.get_job(number)
    return bool(job and job.status == "done" and scope == (store, number, job.uid, resource_id, job.lifecycle_token))


@contextmanager
def actor(session: str, lifecycle_token: str):
    marker = _actor.set((session, lifecycle_token))
    try:
        yield
    finally:
        _actor.reset(marker)


def session_key(client: str, value: str) -> str:
    prefix = {"opencode": "oc", "mcp": "mcp"}.get(client)
    if not prefix or not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,160}", value):
        raise ValueError("Некорректный ID сессии MCP")
    return prefix + "-" + hashlib.sha256(value.encode()).hexdigest()[:24]


def executor_state(job, session):
    if job.status == "done":
        return "closed"
    if job.assignment != "assigned":
        return job.assignment
    if not session:
        return "unknown"
    return "mine" if session == job.assigned_session else "other"


def require_write(store, job_id, *, external=False, reconcile_closed=False):
    """Trusted internal calls retain their own transaction and authority checks."""
    current = _actor.get()
    if current is None and not external:
        return
    session, generation = current or ("", "")
    row = store.conn.execute(
        "SELECT j.id,j.status,j.lifecycle_token,a.job_id FROM jobs j "
        "LEFT JOIN job_assignments a ON a.job_id=j.id WHERE j.workspace_id=? AND j.num=?",
        (store.workspace_id, job_id),
    ).fetchone()
    if not row:
        raise ValueError("Работа не найдена в этом workspace")
    if generation and generation != row["lifecycle_token"]:
        raise ValueError("Версия работы устарела. Повторите осмотр и согласование.")
    if row["job_id"] is None:
        return
    if reconcile_closed and row["status"] == "done":
        if not generation or not session or store.get_job(job_id).closing_session != session:
            raise ValueError("Для сверки после закрытия нужны прежний исполнитель и версия закрытой работы.")
        return
    store.require_job_executor(row["id"], session)
    if not generation or row["status"] != "active":
        raise ValueError("Для записи нужна активная работа и исходный lifecycle_token из осмотра.")


def require_worktree_removal(store, job_id):
    """Assigned copies require an actor even outside the MCP wrapper."""
    scope = _owner_cleanup.get()
    if scope:
        if not owner_for_checkout(store, job_id, scope[3]):
            raise ValueError("Регистрация закрытой работы изменилась.")
        return
    require_write(store, job_id, external=True, reconcile_closed=True)
