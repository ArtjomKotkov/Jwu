"""Explicit transfer of an active assignment by the local CLI owner."""

import hashlib
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ..builtin.claude_workers import pending_launch
from . import gitpolicy


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def pending_operations(store, job, session=""):
    pending = []
    db = store.conn
    if db.execute("SELECT 1 FROM job_worktree_reservations WHERE job_id=?", (job.uid,)).fetchone():
        pending.append("worktree_registration")
    if db.execute("SELECT 1 FROM job_cleanup_reservations WHERE job_uid=?", (job.uid,)).fetchone():
        pending.append("cleanup")
    if db.execute("SELECT 1 FROM worktree_removals m JOIN job_resources r ON r.ref=m.ref "
                  "WHERE r.job_id=? AND r.kind='worktree' AND r.removed_at=''", (job.uid,)).fetchone():
        pending.append("worktree_removal")
    if pending_launch(store, job, session):
        pending.append("worker")
    # A grant can outlive the session. Never consume, revoke or reissue one here.
    grants = db.execute(
        "SELECT id,status,created_at,expires_at FROM git_grants g WHERE workspace_id=? AND job_id=? AND "
        "(status IN ('requested','granted') OR (status='used' AND NOT EXISTS ("
        "SELECT 1 FROM git_audit a WHERE a.workspace_id=g.workspace_id AND a.job_id=g.job_id "
        "AND a.op=g.op AND a.remote=g.remote AND a.branch=g.branch AND a.detail='допуск #'||g.id "
        "AND a.decision IN ('result:success','result:failed','result:unchanged'))))",
        (store.workspace_id, job.id),
    )
    for grant in grants:
        try:
            stamp = grant["expires_at"] if grant["status"] == "granted" else grant["created_at"]
            if (datetime.fromisoformat(stamp).tzinfo is not None
                    and gitpolicy.grant_status(store, grant["id"])["status"] == "expired"):
                continue
        except (ValueError, TypeError, OverflowError):
            pass  # An unreadable deadline cannot prove expiry.
        pending.append("git_grant")
        break
    return pending


def preserve_results(store, job):
    from . import generated_cleanup, plans
    plans.preserve_progress(store, job)
    generated_cleanup.preserve_legacy_origin(store, job)


def require_idle_executor(store, job, session=""):
    pending = pending_operations(store, job, session)
    if "worker" in pending:
        raise ValueError("Есть регистрация воркера. Сначала отдельно сверьте и завершите его работу.")
    if "git_grant" in pending:
        raise ValueError("Сначала сверьте незавершённый допуск или результат операции Git.")
    return pending


def _valid_name(name):
    return (isinstance(name, str) and bool(name) and name.isprintable()
            and name.strip() == name and name != "без имени")


def _state(store, job_id, session, lifecycle_token, allow_initial):
    workspace = store.get_workspace(store.workspace_id)
    if not workspace or workspace.archived:
        raise ValueError("Текущий workspace недоступен или архивирован.")
    job = store.get_job(job_id)
    resume = job and allow_initial and job.status in ("paused", "cancelled") and job.assignment == "unassigned"
    if not job or (job.status != "active" and not resume) or (job.assignment != "assigned" and not allow_initial):
        raise ValueError("Нужна активная назначенная работа в текущем workspace.")
    if not lifecycle_token or job.lifecycle_token != lifecycle_token:
        raise ValueError("Поколение изменилось. Сверьте назначение и журнал, не повторяйте передачу автоматически.")
    if job.assignment == "assigned" and (not _valid_name(job.assigned_session) or job.assigned_session == session):
        raise ValueError("Нужны известный прежний исполнитель и другой получатель.")
    previous = store.conn.execute("SELECT session,object_key,lifecycle_token FROM job_assignments WHERE job_id=?",
                                  (job.uid,)).fetchone()
    if previous and not job.assigned_key:
        raise ValueError("Проверьте повреждённое назначение.")
    if require_idle_executor(store, job, session):
        raise ValueError("Не завершено создание или уборка ресурса. Сначала сверьте результат.")
    resources = [dict(row) for row in store.conn.execute(
        "SELECT * FROM job_resources WHERE job_id=? ORDER BY id", (job.uid,)
    )]
    if any(row["workspace_id"] != store.workspace_id for row in resources):
        raise ValueError("Ресурс относится к другому workspace.")
    active = [row for row in resources if not row["removed_at"]]
    trees = [row for row in active if row["kind"] == "worktree"]
    if len(trees) > 1:
        raise ValueError("Неоднозначная регистрация рабочей копии.")
    # Bind the path registry across the out-of-transaction ownership check.
    paths = []
    if trees:
        paths = [tuple(row) for row in store.conn.execute(
            "SELECT ref, id, kind FROM job_resources WHERE removed_at='' AND kind IN ('worktree','report') "
            "UNION ALL SELECT ref, job_id, 'reserved' FROM job_worktree_reservations "
            "UNION ALL SELECT ref, attempt, 'removing' FROM worktree_removals ORDER BY 1,2,3"
        )]
    audit = store.conn.execute("SELECT max(id) FROM git_audit WHERE workspace_id=? AND job_id=?",
                               (store.workspace_id, job_id)).fetchone()[0]
    state = _digest(["transfer-v1", str(Path(store.path).absolute()), workspace.id, workspace.slug,
                     workspace.provider, job.uid,
                     job.assigned_key, job.assigned_session, session, job.model_dump(mode="json"),
                     resources, audit, tuple(previous) if previous else None])
    return job, state, _digest(paths), len(active), trees[0] if trees else None


def _checkout(store, job, tree):
    if not tree:
        return "absent", ""
    from .recovery_inspect import checkout_snapshot

    store.check_worktree_path(tree["ref"], resource_id=tree["id"])
    snapshot = checkout_snapshot(store, job)
    digest = snapshot.get("digest")
    if snapshot.get("state") != "verified" or not isinstance(digest, str) or not digest.strip():
        reason = snapshot.get("operation") or "unknown"
        raise ValueError(f"Состояние зарегистрированной копии не подтверждено ({reason}). Передача запрещена.")
    return "verified", digest


def transfer(store, job_id: int, *, session: str, lifecycle_token: str, apply: bool = False,
             preview_token: str = "", user_approved: bool = False, writers_stopped: bool = False,
             allow_initial: bool = False, consume=None) -> dict:
    """session comes from trusted local context. Stopping all writers is an owner attestation.

    A lost response requires reading the current assignment and journal, never replaying approval.
    """
    if not _valid_name(session):
        raise ValueError("Не определён новый исполнитель.")
    if apply and (apply is not True or user_approved is not True or writers_stopped is not True or not preview_token):
        raise ValueError("Нужны превью, согласие владельца и подтверждение прекращения всех записей.")
    if store.conn.in_transaction and apply:
        raise ValueError("Передача требует отдельной транзакции.")
    if store.conn.in_transaction:
        job, state, registry, count, tree = _state(store, job_id, session, lifecycle_token, allow_initial)
    else:
        with store.conn:
            store.conn.execute("BEGIN")
            job, state, registry, count, tree = _state(store, job_id, session, lifecycle_token, allow_initial)
    checkout, digest = _checkout(store, job, tree)
    token = _digest([state, registry, checkout, digest])
    result = dict(job_id=job_id, applied=False, checkout=checkout, resources=count,
                  lifecycle_token=lifecycle_token, preview_token=token)
    if not apply:
        return result
    if token != preview_token:
        raise ValueError("Превью устарело. Сверьте работу и заново согласуйте передачу.")
    with store.job_write():
        if _state(store, job_id, session, lifecycle_token, allow_initial)[1:3] != (state, registry):
            raise ValueError("Работа изменилась во время осмотра. Передача отменена.")
        if consume:
            consume(store)
        if job.status != "active":
            changed = store._update_job_status(job_id, "active")
            new_token = store.resource_generation(job_id)[1]
        else:
            preserve_results(store, job)
            new_token = uuid4().hex
            changed = store.conn.execute(
                "UPDATE jobs SET previous_lifecycle_token=lifecycle_token, lifecycle_token=? "
                "WHERE workspace_id=? AND id=? AND num=? AND status='active' AND lifecycle_token=?",
                (new_token, store.workspace_id, job.uid, job_id, lifecycle_token),
            ).rowcount
        if job.assignment == "manual":
            assigned = store.conn.execute(
                "INSERT INTO job_assignments(job_id,session,object_key,lifecycle_token) VALUES(?,?,?,?)",
                (job.uid, session, f"manual-job:{job.uid}", new_token))
        elif job.assignment == "unassigned":
            assigned = store.conn.execute(
                "UPDATE job_assignments SET session=?, lifecycle_token=? WHERE job_id=? AND object_key=? "
                "AND (lifecycle_token<>? OR session='')",
                (session, new_token, job.uid, job.assigned_key, lifecycle_token))
        else:
            assigned = store.conn.execute(
                "UPDATE job_assignments SET session=?, lifecycle_token=? "
                "WHERE job_id=? AND session=? AND object_key=? AND lifecycle_token=?",
                (session, new_token, job.uid, job.assigned_session, job.assigned_key, lifecycle_token))
        if changed != 1 or assigned.rowcount != 1:
            raise ValueError("Назначение изменилось. Передача отменена.")
        note = "Работа передана другому исполнителю." if job.assignment == "assigned" else "Назначен исполнитель."
        if job.status != "active":
            note = f"Работа возобновлена (была {job.status}). " + note
        store._insert_job_record(job_id, note + " Владелец подтвердил прекращение записи.", kind="phase")
    return {**result, "applied": True, "lifecycle_token": new_token}
