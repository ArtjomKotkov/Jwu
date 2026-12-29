"""Single-use approval of an exact job operation, independent of the lifetime of an MCP request."""
import json
import secrets
import time

from . import job_access, jobcleanup


def _state(store, job):
    raw = store.get_workspace_meta(f"completion.{job.uid}")
    return json.loads(raw) if raw else {}


def completion(store, job):
    """The requested outcome is independent of the caller's authority to remove anything."""
    saved = _state(store, job)
    return dict(cleanup=saved.get("cleanup", "unset"), archive=saved.get("archive", "unset"),
                revision=jobcleanup._hash([store.workspace_id, job.uid, job.lifecycle_token, saved]))


def cleanup_revision(store, job):
    return _state(store, job).get("cleanup_revision", "")


def invalidate_previews(store, job):
    saved = _state(store, job)
    saved["cleanup_revision"] = secrets.token_hex(16)
    store.write_workspace_meta_locked(f"completion.{job.uid}", jobcleanup._json(saved))


def paused(store, job):
    return _state(store, job).get("cleanup") == "paused"


def require_cleanup(store, job, revision=None):
    state = _state(store, job)
    if state.get("cleanup") == "paused":
        raise ValueError("Уборка остановлена владельцем. Сохраните ресурсы до нового поручения.")
    if revision is not None and revision != state.get("cleanup_revision", ""):
        raise ValueError("Решение об уборке изменилось. Сверьте новое превью.")


def record_locked(store, job, caller, cleanup, archive, *, closing=False, dry_run=False):
    if not store.conn.in_transaction or not caller or not job_access.is_current(caller, job.lifecycle_token):
        raise ValueError("Для записи решения нужны текущий чат и исходная версия работы.")
    saved = _state(store, job)
    changes = []
    for field, value, label in (("cleanup", cleanup, "Уборка"), ("archive", archive, "Архивация")):
        if value is None:
            continue
        if type(value) is not bool:
            raise ValueError("Решение должно быть логическим значением.")
        status = "requested" if value else "paused"
        target = field == "archive" and value
        if saved.get(field) == status and (not target or saved.get("archive_by") == caller):
            continue
        if closing and value and saved.get(field) == "paused":
            raise ValueError("Для возобновления нужно новое поручение владельца и актуальная версия решения.")
        saved[field] = status
        if target:
            saved["archive_by"] = caller
        saved[field + "_revision"] = secrets.token_hex(16)
        changes.append(label + (": поручена" if value else ": остановлена"))
    if changes and not dry_run:
        store.write_workspace_meta_locked(f"completion.{job.uid}", jobcleanup._json(saved))
        store._insert_job_record(job.id, ". ".join(changes) + ".", kind="decision")


def update(store, number, generation, caller, revision, cleanup, archive, *, dry_run):
    if cleanup is None and archive is None:
        raise ValueError("Укажите решение по уборке или архивированию.")
    with store.job_write():
        job = store.get_job(number)
        if (not job or job.status not in ("active", "done") or not caller or not generation
                or job.lifecycle_token != generation or not job_access.is_current(caller, generation)
                or completion(store, job)["revision"] != revision):
            raise ValueError("Работа или решение изменились. Сверьте состояние.")
        record_locked(store, job, caller, cleanup, archive, dry_run=dry_run)
        return dict(job_id=number, action="decision", applied=not dry_run, completion=completion(store, job))


def archive_requested(store, job, caller):
    saved = _state(store, job)
    return bool(caller and saved.get("archive_by") == caller and saved.get("archive") == "requested")


def resolve(store, number, generation, caller, operation, snapshot, question, read_answer):
    """Return a question immediately. On resumption verify the same snapshot and the original answer."""
    job = store.get_job(number)
    if (not job or job.lifecycle_token != generation or not generation
            or not job_access.is_current(caller, generation) or not caller.startswith("oc-")):
        raise ValueError("Изменилась работа или её исполнитель. Сначала сверьте состояние.")
    if job.assigned_key and (operation != "manual" or job_access.cleanup_session(store, job) != caller):
        raise ValueError("Примите уборку текущим чатом.")
    key = jobcleanup._hash(["job-decision-v1", store.workspace_id, job.uid, generation, caller, operation])
    binding = jobcleanup._hash([store.get_meta("storage:database_id"), key, snapshot, question])
    with store.job_write():
        row = store.conn.execute("SELECT plan,expires_at FROM job_cleanup_previews WHERE token=?", (key,)).fetchone()
        if row:
            saved = json.loads(row["plan"])
            if saved["binding"] != binding or row["expires_at"] <= time.time():
                store.conn.execute("DELETE FROM job_cleanup_previews WHERE token=?", (key,))
                return dict(changed=True, reason="Состав изменился. Прежнее решение неприменимо. Сверьте новое превью.")
            if saved.get("used"):
                return dict(declined=not saved["approved"], consumed=True,
                            reason="Решение уже учтено. Не повторяйте операцию, проверьте состояние.")
        else:
            saved = dict(binding=binding, issued=time.time_ns() // 1_000_000, nonce=secrets.token_hex(6))
            # Keep the pending request through client reconnects. Never use it as a deletion token.
            store.conn.execute("INSERT INTO job_cleanup_previews(token,workspace_id,job_uid,expires_at,plan) "
                               "VALUES(?,?,?,?,?)", (key, store.workspace_id, job.uid, time.time()+86400,
                                                      jobcleanup._json(saved)))
    item, = question["questions"]
    question = {"questions": [dict(item, header=f"{item['header']} · {saved['nonce']}")]}
    answer = read_answer(question, saved["issued"]) if row else "missing"
    if answer == "missing":
        return dict(pending=True, requires_question=True, question=question,
                    reason="Покажите question через одноимённый инструмент без изменений. После ответа повторите этот вызов.")
    if answer is None:
        return dict(pending=True, reason="Ответ ещё не подтверждён. Не создавайте второй вопрос.")

    def consume(target):
        if not target.conn.in_transaction or not job_access.is_current(caller, generation):
            raise ValueError("Решение требует исходного чата и транзакции операции.")
        updated = target.conn.execute("UPDATE job_cleanup_previews SET plan=? WHERE token=? AND plan=? AND expires_at>?",
                                      (jobcleanup._json(dict(saved, used=True, approved=answer is True)),
                                       key, row["plan"], time.time()))
        if updated.rowcount != 1:
            raise ValueError("Решение уже использовано или заменено. Сверьте состояние.")

    if answer is not True:
        with store.job_write():
            consume(store)
        return dict(declined=True, reason="Операция не согласована. Изменений ресурсов нет.")
    return consume
