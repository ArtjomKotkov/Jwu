"""Сверка одной старой ссылки. Запись выполняет владелец ссылки в той же транзакции."""

import hashlib
import json
import platform
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import db_path
from .store import Store


@contextmanager
def link_review_store(workspace: str, *, apply: bool):
    """Превью не запускает обслуживание БД или регистрацию сессии."""
    if not workspace:
        raise ValueError("Для сверки нужен точный workspace")
    with Store(db_path(), read_only=not apply) as store:
        ws = store.get_workspace_by_slug(workspace)
        if not ws or ws.archived or ws.slug != workspace:
            raise ValueError("Нужен точный slug активного workspace")
        store.use_workspace(ws.id)
        yield store


def review_job_link(store, *, target, title, number, previous_uid, snapshot, decision,
                    apply=False, preview_token="", user_approved=False, assignment_key=None):
    if decision not in ("confirm", "reject"):
        raise ValueError("Выберите confirm или reject")
    if apply and (not user_approved or not store.conn.in_transaction or not preview_token):
        raise ValueError("Нужны превью и согласие на точное решение")
    ws = store.get_workspace(store.workspace_id)
    if not ws or ws.archived:
        raise ValueError("Нужен активный workspace")
    job = store.get_job(number) if number else None
    if job and previous_uid == job.uid:
        raise ValueError("Связь уже подтверждена")
    if decision == "confirm" and (not job or previous_uid is not None):
        raise ValueError("Работа отсутствует или номер принадлежит другому циклу")
    if assignment_key:
        active = [j for j in store.list_jobs(status="active") if j.assigned_key == assignment_key]
        if decision == "confirm" and job.assigned_key and job.assigned_key != assignment_key:
            raise ValueError("Работа назначена другому вопросу")
        if any(decision == "reject" or j.uid != job.uid for j in active):
            raise ValueError("Вопрос занят — сначала сверьте активное назначение")
    candidate = None
    if job:
        candidate = {"number": job.id, "title": job.title, "task_key": job.task_key,
                     "status": job.status, "created_at": job.created_at, "assignment": job.assigned_key}
    plan = {"workspace": ws.slug, "target": target, "title": title, "number": number,
            "candidate": candidate, "decision": decision, "other_cycle": previous_uid is not None}
    origin = [platform.node(), str(Path(store.path).resolve()), ws.id]
    cycle = [job.uid, job.lifecycle_token] if job else None
    payload = json.dumps([origin, plan, snapshot, previous_uid, cycle], sort_keys=True, ensure_ascii=False)
    token = hashlib.sha256(payload.encode()).hexdigest()
    if apply and token != preview_token:
        raise ValueError("Снимок изменился — требуется новое превью")
    audit = {"at": datetime.now(timezone.utc).isoformat(), "number": number, "previous_uid": previous_uid,
             "candidate_uid": job.uid if job else None, "decision": decision, "preview_token": token}
    return {**plan, "preview_token": token, "applied": apply}, audit
