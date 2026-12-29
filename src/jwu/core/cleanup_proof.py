"""Independent local receipts. Recovery restores a registration, never removes an object."""
import json
import os
import secrets
import sqlite3
import subprocess
import time
from contextlib import ExitStack

from . import cleanup_instructions, jobcleanup, jobreports, recovery_inspect, resource_inventory, resource_paths
from .jobremoval import Keep


def _prefix(store, job):
    return store.workspace_meta_key(f"cleanup.proof.{job.uid}.")


def _binding(store, job):
    # Ownership follows the job across authorized transfers. Session and generation
    # are checked separately by the write gate and by each single-use preview.
    return jobcleanup._hash([store.get_meta("storage:database_id"), store.workspace_id,
                             job.uid, job.id, job.created_at, job.assigned_key])


def record(store, uid, rid):
    header = store.conn.execute("SELECT num FROM jobs WHERE id=? AND workspace_id=?",
                                (uid, store.workspace_id)).fetchone()
    if header:
        remember(store, store.get_job(header["num"]), rid)


def _checkout_nodes(row):
    root = resource_paths.canonical(row["ref"])
    admin = resource_paths.canonical(row["meta"]["git_admin"])
    return [jobreports._inode(p.lstat()) for p in (root, admin, root / ".git", admin / "gitdir")]


def verify_checkout(store, job, row):
    saved = store.get_meta(_prefix(store, job) + str(row["id"]))
    if saved is not None:
        proof = json.loads(saved)
        if (proof.get("nodes") != _checkout_nodes(row) or proof.get("row") != row
                or proof.get("binding") != _binding(store, job)):
            raise Keep("Изменилась идентичность копии.")


def remember(store, job, rid):
    if not store.conn.in_transaction:
        raise ValueError("Подтверждение создания требует транзакции.")
    if job.status != "active" or not job.assigned_session:
        return
    row = next(r for r in store.job_resources(job.id) if r["id"] == rid)
    if resource_inventory._relation(row) != "owned":
        return
    data = dict(row=row, binding=_binding(store, job))
    if row["kind"] == "worktree" and row["meta"].get("git_admin"):
        data["nodes"] = _checkout_nodes(row)
    store.write_workspace_meta_locked(f"cleanup.proof.{job.uid}.{rid}", jobcleanup._json(data))


def matches(store, job, row):
    original = dict(row, meta={k: v for k, v in row["meta"].items() if k not in ("closed_at", "recovered")})
    raw = store.get_meta(_prefix(store, job) + str(row["id"]))
    if not raw:
        return False
    proof = json.loads(raw)
    return proof.get("row") == original and proof.get("binding") == _binding(store, job)


def snapshot(store, job):
    """A concurrent recover must not make a resource disappear between the two reads."""
    def read():
        return store.job_resources(job.id), missing(store, job)
    if store.conn.in_transaction:
        return read()
    with store.conn:
        store.conn.execute("BEGIN")
        return read()


def missing(store, job):
    """Only receipts for this job. A retired row is never a new cleanup candidate."""
    prefix = _prefix(store, job)
    rows = []
    for key, raw in store.meta_items(prefix).items():
        record = json.loads(raw)
        row = record["row"]
        rid = row["id"]
        if (type(rid) is not int or rid < 1 or key != prefix + str(rid) or row["job_id"] != job.id
                or row["removed_at"] or resource_inventory._relation(row) != "owned"):
            raise ValueError("Неоднозначное подтверждение ресурса. Уборка не завершена.")
        current = store.conn.execute("SELECT workspace_id,job_id,kind,ref FROM job_resources WHERE id=?",
                                     (rid,)).fetchone()
        if not current:
            rows.append(row)
        elif tuple(current) != (store.workspace_id, job.uid, row["kind"], row["ref"]):
            raise ValueError("Регистрация с этим номером относится к другому объекту.")
    return sorted(rows, key=lambda r: r["id"])


def brief(rows):
    return [dict(resource_id=r["id"], kind=r["kind"], ref=r["ref"],
                 check="Проверить через inspect_resource_id. Только восстановление регистрации.")
            for r in rows]


def _observe(store, job, row):
    if not matches(store, job, row):
        raise Keep("Не подтверждены исходная работа, исполнитель и версия регистрации.")
    if resource_inventory._shared(store, job, row):
        raise Keep("Пересечение с другим ресурсом или бронью.")
    if row["kind"] in ("container", "network", "image", "volume"):
        from . import docker_purge
        return docker_purge.recovery_identity(store, job, row)
    if row["kind"] == "port":
        with ExitStack() as locks:
            resource_inventory._check(store, job, row, None, locks, attempt="", detach=False,
                                      confirm_owned=False, verify_host=False)
        return {"state": "free"}
    if row["kind"] == "compose":
        from . import compose_stop, jobspace
        docker = jobcleanup._Docker(jobcleanup._run)
        if (row["ref"] != jobspace.compose_project(job.uid)
                or row["meta"].get("docker") != [docker.endpoint, docker.daemon, docker.socket]):
            raise Keep("Не подтверждены проект Compose и исходный Docker-хост.")
        peers = {k: v for k, v in compose_stop._containers(docker).items()
                 if v["labels"].get(compose_stop._PROJECT) == row["ref"]}
        if not peers:
            resource_inventory._absent_docker(row, jobcleanup._run)
            return {"state": "absent"}
        if compose_stop._project_labels(peers, row["ref"], str(job.uid)).get(jobspace.LABEL) != str(job.uid):
            raise Keep("Нет точной метки работы на контейнерах проекта.")
        docker.check_daemon()
        return {"state": "present", "identity": jobcleanup._hash(peers)}
    if row["kind"] not in ("path", "report", "worktree"):
        raise Keep("Нет независимой проверки этого ресурса.")
    path = resource_paths.canonical(row["ref"])
    resource_inventory._check_paths(store, row)
    if not os.path.lexists(path):
        resource_inventory._absent_path(store, row, jobcleanup._run)
        return {"state": "absent"}
    if row["kind"] == "worktree":
        from . import jobspace
        verify_checkout(store, job, row)
        meta = row["meta"]
        if not all(meta.get(k) for k in ("repo", "branch", "git_admin", "git_common", "git_common_node")):
            raise Keep("Нет исходной идентичности рабочей копии.")
        repo = resource_paths.canonical(meta["repo"])
        jobspace._require_workspace_repo(store, repo)
        if path == repo or store.job_worktree(job.id) or store.worktree_reservation(job.uid):
            raise Keep("Обнаружена другая рабочая копия или бронь.")
        identity = jobspace._checked_worktree(path, repo, meta["branch"], recovery_inspect._runner(time.monotonic() + 15))
        if any(meta.get(k) != v for k, v in identity.registration_meta().items()):
            raise Keep("Изменилась идентичность копии.")
        return {"state": "present", "identity": identity.head}
    if row["kind"] == "report":
        jobreports.snapshot(store, job, row, -job.uid)
    else:
        from . import path_purge
        if not row["meta"].get("directory"):
            raise Keep("Нет исходной идентичности каталога.")
        candidate = _closed_row(row)
        path_purge._guard(store, job, candidate, store.job_resources(job.id))
        anchor, tree = path_purge._snapshot(path, job, candidate)
        path_purge._idle(path)
        path_purge._checked_tree(path, anchor, tree)
        return {"state": "present", "identity": jobcleanup._hash([repr(anchor), tree])}
    return {"state": "present"}


def _closed_row(row):
    if row["kind"] in ("container", "network", "image", "volume"):
        return dict(row, meta=dict(row["meta"], recovered=True))
    if row["kind"] != "path":
        return row
    return dict(row, meta=dict(row["meta"], closed_at=row["meta"].get("sealed_at", row["created_at"])))


_ERRORS = (Keep, ValueError, OSError, KeyError, TypeError, RuntimeError, sqlite3.Error,
           subprocess.SubprocessError, recovery_inspect._Blocked)


def inspect(store, job, row):
    from . import cleanup_recovery, job_decision

    result = dict(resource_id=row["id"], kind=row["kind"], read_only=True, registered=False)
    try:
        observed = _observe(store, job, row)
        advice = (dict(action="hold", reason="Уборка остановлена владельцем.") if job_decision.paused(store, job)
                  else dict(action="recover"))
        return dict(result, state=observed["state"], advice=advice)
    except _ERRORS as exc:
        return dict(result, state="blocked", reason=cleanup_recovery._blocked_reason(row["kind"], exc),
                    advice={"action": "hold"})


def recover(store, job, row, session, *, dry_run, preview_token, check_paths):
    from . import closed_cleanup

    rid = row["id"]
    result = dict(job_id=job.id, action="recover", resource_id=rid, kind=row["kind"], ref=row["ref"],
                  complete=False, can_apply=False, removed=False)
    scope = [job.lifecycle_token, cleanup_instructions.scope(store, job), resource_inventory._registry(store)]
    try:
        if row["kind"] in resource_inventory.PATH_KINDS and check_paths:
            check_paths([row["ref"]])
        observation = _observe(store, job, row)
    except _ERRORS as exc:
        from . import cleanup_recovery
        return dict(result, reason=cleanup_recovery._blocked_reason(row["kind"], exc))
    digest = jobcleanup._hash(["recover-v1", scope, store.workspace_id, job.uid, session, row, observation])
    token = secrets.token_hex(32) if dry_run else preview_token
    if not isinstance(token, str) or not jobcleanup._FULL_ID.fullmatch(token):
        raise ValueError("Нужно точное превью восстановления.")
    key = jobcleanup._hash(["recover-v1", token])
    with resource_inventory.registration_guard(store, row["kind"]), store.job_write():
        current = closed_cleanup._check(store, job.id, session)
        if (current.uid != job.uid or scope != [current.lifecycle_token, cleanup_instructions.scope(store, current),
                                               resource_inventory._registry(store)]
                or row not in missing(store, current) or not matches(store, current, row)):
            raise ValueError("Состав или привязка изменились. Сверьте остаток заново.")
        now = time.time()
        if dry_run:
            store.conn.execute("DELETE FROM job_cleanup_previews WHERE expires_at<=?", (now,))
            store.conn.execute("INSERT INTO job_cleanup_previews(token,workspace_id,job_uid,expires_at,plan) "
                               "VALUES(?,?,?,?,?)", (key, store.workspace_id, job.uid, now + 180, digest))
            return dict(result, can_apply=True, preview_token=token, preview=dict(
                state=observation["state"], action="restore_registration", deletes=False))
        used = store.conn.execute("DELETE FROM job_cleanup_previews WHERE token=? AND workspace_id=? "
                                  "AND job_uid=? AND expires_at>? AND plan=?",
                                  (key, store.workspace_id, job.uid, now, digest))
        if used.rowcount != 1:
            raise ValueError("Превью устарело или уже использовано.")
        store.conn.execute("INSERT INTO job_resources(id,workspace_id,job_id,kind,ref,meta,created_at) "
                           "VALUES(?,?,?,?,?,?,?)", (rid, store.workspace_id, job.uid, row["kind"], row["ref"],
                                                    jobcleanup._json(_closed_row(row)["meta"]), row["created_at"]))
        store._insert_job_record(job.id, f"Восстановлена регистрация #{rid} по подтверждению создания. Удаления не было.")
    registered, lost = snapshot(store, job)
    return dict(result, recovered=True, remaining=[r["id"] for r in registered + lost])
