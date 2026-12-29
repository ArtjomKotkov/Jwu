"""Bind an external operation to its caller and the originally observed job generation."""

from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import json
import re


_actor = ContextVar("job_write_actor", default=None)
_owner_cleanup = ContextVar("owner_cleanup", default=None)


@contextmanager
def closed_checkout(store, number, resource_id, generation, *, consume=None):
    """Owner terminal, one closed registration. This is not an executor assignment."""
    job = store.get_job(number)
    if (not job or job.status != "done" or not generation or job.lifecycle_token != generation
            or not any(r["id"] == resource_id and r["kind"] == "worktree" for r in store.job_resources(number))):
        raise ValueError("Проверьте закрытую работу, версию и номер регистрации копии.")
    marker = _owner_cleanup.set((store, number, job.uid, resource_id, generation, consume))
    try:
        yield
    finally:
        _owner_cleanup.reset(marker)


def owner_for_checkout(store, number, resource_id):
    scope = _owner_cleanup.get()
    if not scope:
        return False
    job = store.get_job(number)
    return bool(job and job.status == "done" and scope[:5] == (store, number, job.uid, resource_id, job.lifecycle_token))


def consume_checkout_decision(store, number, resource_id):
    scope = _owner_cleanup.get()
    if scope and scope[5]:
        if not owner_for_checkout(store, number, resource_id):
            raise ValueError("Изменилась регистрация копии.")
        scope[5](store)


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


def _cleanup_binding(store, job):
    # Removal retires rows. All original identities, including retired ones,
    # must survive unchanged; a replacement or a new registration invalidates access.
    rows = store.job_resources(job.id, include_removed=True)
    data = [store.get_meta("storage:database_id"), store.workspace_id, job.uid, job.lifecycle_token,
            [dict(r, removed_at="") for r in rows]]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def cleanup_origin(store, job):
    if job.assigned_key:
        return job.closing_session
    if job.status != "done" or store is None:
        return ""
    saved = store.get_workspace_meta(f"cleanup.access.{job.uid}")
    if not saved:
        return ""
    permit = json.loads(saved)
    if permit["binding"] != _cleanup_binding(store, job):
        raise ValueError("Состав или версия ручной работы изменились.")
    return permit["session"]


def cleanup_session(store, job):
    original = cleanup_origin(store, job)
    if store is None or job.status != "done":
        return original
    return store.get_workspace_meta(f"cleanup.executor.{job.uid}") or original


def continue_cleanup(store, job, caller, generation, expected_scope=""):
    """Keep the original close available for old receipts. Never reopen or remove anything."""
    if not generation or generation != job.lifecycle_token:
        raise ValueError("Версия работы устарела. Сверьте состояние.")
    if cleanup_session(store, job) == caller:
        return
    from . import cleanup_recovery, job_decision
    if expected_scope and expected_scope != cleanup_recovery.scope(store, job):
        raise ValueError("Состояние уборки изменилось. Сверьте реестр.")
    store.write_workspace_meta_locked(f"cleanup.executor.{job.uid}", caller)
    job_decision.invalidate_previews(store, job)
    store._insert_job_record(job.id, "Текущий чат продолжает уборку завершённой работы.", kind="phase")


def grant_cleanup(store, job, caller):
    """Only after verifying the original close or the client's owner decision."""
    if (not store.conn.in_transaction or job.assigned_key or job.status != "done" or not caller
            or _actor.get() != (caller, job.lifecycle_token) or cleanup_session(store, job)):
        raise ValueError("Нет полномочий на восстановление уборки.")
    store.write_workspace_meta_locked(f"cleanup.access.{job.uid}", json.dumps(
        dict(binding=_cleanup_binding(store, job), session=caller)))
    store._insert_job_record(job.id, "Подтверждено право текущего чата только на уборку исходных регистраций.")


def refresh_legacy_binding(store, job):
    """The checked conversion of old Docker registrations updates metadata, not membership."""
    key = f"cleanup.access.{job.uid}"
    if saved := store.get_workspace_meta(key):
        permit = json.loads(saved)
        permit["binding"] = _cleanup_binding(store, job)
        store.write_workspace_meta_locked(key, json.dumps(permit))


def is_current(session, generation):
    return bool(session and generation and _actor.get() == (session, generation))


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
    if reconcile_closed:
        from .job_decision import require_cleanup
        require_cleanup(store, store.get_job(job_id))
    if row["job_id"] is None:
        if reconcile_closed and row["status"] == "done":
            owner = cleanup_session(store, store.get_job(job_id))
            if owner and (session != owner or not generation):
                raise ValueError("Уборка этой ручной работы закреплена за другим чатом или нет версии.")
        return
    if reconcile_closed and row["status"] == "done":
        if not generation or not session or cleanup_session(store, store.get_job(job_id)) != session:
            raise ValueError("Для сверки после закрытия нужны текущий исполнитель и версия закрытой работы.")
        return
    store.require_job_executor(row["id"], session)
    if not generation or row["status"] != "active":
        raise ValueError("Для записи нужна активная работа и исходный lifecycle_token из осмотра.")


def require_worktree_removal(store, job_id):
    """Assigned copies require an actor even outside the MCP wrapper."""
    scope = _owner_cleanup.get()
    if scope:
        from .job_decision import require_cleanup
        require_cleanup(store, store.get_job(job_id))
        if not owner_for_checkout(store, job_id, scope[3]):
            raise ValueError("Регистрация закрытой работы изменилась.")
        return
    require_write(store, job_id, external=True, reconcile_closed=True)
