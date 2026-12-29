"""Recover access to the ordinary cleanup queue without inventing an assignment."""
from datetime import datetime
import json

from . import (cleanup_instructions, cleanup_proof, cleanup_recovery, closed_cleanup, compose_inventory, compose_stop,
               docker_purge, job_access, job_transfer, jobcleanup, resource_inventory)
from .jobremoval import Keep


def _job(store, number, generation):
    from .job_decision import require_cleanup
    job = store.get_job(number)
    ws = store.get_workspace(store.workspace_id)
    if (not ws or ws.archived or not job or job.status != "done"
            or not generation or generation != job.lifecycle_token or job_transfer.pending_operations(store, job)
            or cleanup_proof.missing(store, job)):
        raise ValueError("Нужна закрытая работа без потерянных регистраций и незавершённых действий.")
    require_cleanup(store, job)
    return job


def restore(store, number, generation, caller, expected_scope, *, verify=None, approved=False, dry_run=True, consume=None):
    job = _job(store, number, generation)
    if job.assigned_key or not job_access.is_current(caller, generation) or not caller.startswith("oc-"):
        raise ValueError("Нужны исходный чат OpenCode и версия работы.")
    current = job_access.cleanup_session(store, job)
    if current:
        if caller != current:
            raise ValueError("Уборка уже закреплена за другим чатом.")
        return
    scope = cleanup_recovery.scope(store, job)
    rows = store.job_resources(number)
    if (expected_scope != scope or not rows or any(r["meta"].get("owner_verified") for r in rows)
            or not any(resource_inventory._relation(r) == "owned" for r in rows)):
        raise ValueError("Проверьте исходный состав и принадлежность ресурсов.")
    if verify:
        verify(job, store._job_transition_row(number)["previous_lifecycle_token"])
    elif approved is not True:
        raise ValueError("Нужны исходные операции Build либо подтверждение владельца.")
    if dry_run:
        return dict(job_id=number, action="auto", dry_run=True, complete=False, verified=True,
                    order=[r["id"] for r in closed_cleanup.candidates(rows, restored=True)], expected_scope=scope)
    with store.job_write():
        fresh = _job(store, number, generation)
        if (fresh.uid != job.uid or fresh.records != job.records
                or cleanup_recovery.scope(store, fresh) != scope):
            raise ValueError("Работа изменилась во время проверки.")
        if consume:
            consume(store)
        job_access.grant_cleanup(store, fresh, caller)


def _docker(store, job, rows, runner):
    """A full registered container ID pins the daemon and its original named volume."""
    docker = jobcleanup._Docker(runner)
    peers = docker_purge._containers(docker)
    host = [docker.endpoint, docker.daemon, docker.socket]
    start = datetime.fromisoformat(job.created_at)
    verified, evidence, volumes = [], [], {}
    for row in sorted(rows, key=lambda r: r["kind"]):
        rid, kind, ref = row["id"], row["kind"], row["ref"]
        registered = datetime.fromisoformat(row["created_at"])
        meta = dict(relation="owned", docker=host, owner_verified=True)
        if row["meta"] and row["meta"].get("owner_verified") is not True:
            raise ValueError("Для этого объекта нет подтверждаемой старой регистрации.")
        if kind == "container":
            if not jobcleanup._FULL_ID.fullmatch(ref):
                raise ValueError("Нужен исходный полный ID контейнера.")
            meta["container_id"] = ref
            obj, identity, name = docker_purge._target(docker, dict(row, meta=meta), job.uid, peers)
            created = compose_stop._created(obj["Created"])
            if obj["State"]["Status"] != "exited" or not start <= created <= registered:
                raise ValueError("Контейнер не остановлен или создан вне срока регистрации.")
            for mount in obj["Mounts"]:
                if mount["Type"] == "volume":
                    if mount["Name"] in volumes or mount["Driver"] != "local":
                        raise ValueError("Том используется несколькими контейнерами или внешним драйвером.")
                    volumes[mount["Name"]] = ref, created, mount["Source"]
        else:
            if not row["meta"] and ref not in volumes:
                raise ValueError("Нет исходного контейнера, подтверждающего привязку тома.")
            volume = compose_inventory._volume(docker, ref)
            meta["volume_created_at"] = volume["CreatedAt"]
            consumer, bound, source = volumes.get(ref, (None, registered, volume["Mountpoint"]))
            created = compose_stop._created(volume["CreatedAt"])
            if not start <= created <= min(bound, registered) or volume["Mountpoint"] != source:
                raise ValueError("Дата или путь тома не совпадают с исходной привязкой.")
            obj, identity, name = docker_purge._target(docker, dict(row, meta=meta), job.uid,
                                                       [p for p in peers if p["Id"] != consumer])
            if obj != volume:
                raise ValueError("Том изменился во время сверки.")
        meta["owner_fingerprint"] = jobcleanup._hash(obj)
        if row["meta"] and row["meta"] != meta:
            raise ValueError("Неоднозначная регистрация Docker или изменился исходный хост.")
        docker_purge._unique(store, row, identity, name)
        verified.append(dict(row, meta=meta))
        evidence.append(dict(resource_id=rid, kind=kind, ref=ref, name=name, created=created.isoformat(),
                             daemon=docker.daemon, losses=docker_purge._LOSSES[kind]))
    docker.check_daemon()
    return verified, evidence


def _plan(store, number, generation, caller, check_paths, runner):
    if not caller.startswith("oc-"):
        raise PermissionError("Нужна сессия OpenCode.")
    job = _job(store, number, generation)
    executor = job_access.cleanup_session(store, job)
    if executor and executor != caller:
        raise ValueError("Примите работу текущим чатом через jwu_job_reopen с assign_current=true.")
    scope = cleanup_recovery.scope(store, job)
    rows = store.job_resources(number)
    docker = [r for r in rows if r["kind"] in ("container", "volume")
              and (not r["meta"] or r["meta"].get("owner_verified") is True)]
    if (executor or job.assigned_key) and not docker:
        raise ValueError("Полномочия уже восстановлены. Используйте auto.")
    if job.assigned_key and not executor:
        raise ValueError("Примите уборку текущим чатом.")
    tree = store.job_worktree(number)
    plan = dict(action="manual", job_id=number, planned=[], can_apply=False,
                remaining=[r["id"] for r in rows], complete=not rows)
    verified = []
    owned = [r for r in rows if resource_inventory._relation(r) == "owned"]
    if not executor and owned and not any(r["meta"].get("owner_verified") for r in rows) and (
            any(r["kind"] != "worktree" for r in owned) or len(rows) == len(owned)):
        plan["access_only"] = True
        plan["planned"] = [dict(jobcleanup._identity(r), losses={
            "compose": "Остановка и удаление проверенного стенда с его данными и логами.",
            "worktree": "Копия и её Git admin после отдельной проверки потерь. Ветка сохраняется.",
            "port": "Снятие свободной брони.",
            "path": "Проверенные временные файлы.",
        }.get(r["kind"], docker_purge._LOSSES.get(r["kind"], "Подтверждённый ресурс работы."))) for r in owned]
    elif docker:
        if len(docker) > 32 or any(r["kind"] in ("compose", "network", "image") for r in rows):
            raise ValueError("Состав стенда требует отдельной сверки.")
        for row in docker:
            if row["meta"].get("owner_verified") is True:
                check = resource_inventory.reconcile(store, number, [row["id"]], owner=True, runner=runner)
                if check["can_apply"]:
                    plan["planned"] = check["planned"]
                    plan["reconcile"] = check["preview_token"]
                    break
        else:
            verified, plan["planned"] = _docker(store, job, docker, runner)
    elif tree:
        with job_access.closed_checkout(store, number, tree["id"], generation):
            preview = closed_cleanup._step(store, job, tree, "purge", check_paths=check_paths)
        if (preview.get("local_losses") != [] or preview.get("policy") not in ("allow", "ask")
                or not preview.get("preview_token")):
            raise ValueError("Удалять можно только чистую копию без потерь и с действующим допуском Git.")
        plan["planned"] = [dict(preview, kind="worktree")]
    else:
        return plan, job, verified
    if scope != cleanup_recovery.scope(store, _job(store, number, generation)):
        raise ValueError("Изменился состав ручной работы.")
    token = jobcleanup._hash(["manual-v1", scope, caller, verified, plan])
    return dict(plan, can_apply=True, preview_token=token, expected_scope=scope), job, verified


def run(store, number, generation, caller, *, check_paths, approved_token="", runner=None, consume=None):
    """approved_token is supplied only by the server after the owner accepts its form."""
    runner = runner or jobcleanup._run
    try:
        plan, job, verified = _plan(store, number, generation, caller, check_paths, runner)
    except PermissionError:
        raise
    except (Keep, KeyError, TypeError, OSError) as exc:
        raise ValueError("Не удалось подтвердить привязку стенда и отсутствие других потребителей.") from exc
    if not approved_token:
        return plan
    if not plan["can_apply"] or approved_token != plan["preview_token"]:
        raise ValueError("Снимок ручной работы изменился.")
    removed = []
    role = cleanup_instructions.scope(store, job)
    if cleanup_recovery.scope(store, _job(store, number, generation)) != plan["expected_scope"]:
        raise ValueError("Снимок ручной работы изменился.")
    if plan.get("access_only"):
        restore(store, number, generation, caller, plan["expected_scope"], approved=True, dry_run=False, consume=consume)
        return dict(job_id=number, action="manual", restored=True, removed=[], complete=False,
                    remaining=plan["remaining"], expected_scope=plan["expected_scope"])
    if plan.get("reconcile"):
        rid = plan["planned"][0]["resource_id"]
        resource_inventory.reconcile(store, number, [rid], owner=True, runner=runner, apply=True,
                                     preview_token=plan["reconcile"], consume=consume)
        removed.append(rid)
    elif verified:
        # Persist only the confirmed identities so an interrupted removal cannot
        # turn a newly created volume with the same name into the original one.
        with store.job_write():
            current = _job(store, number, generation)
            if (job_access.cleanup_session(store, current) not in ("", caller)
                    or cleanup_recovery.scope(store, current) != plan["expected_scope"]):
                raise ValueError("Изменился реестр ручной работы.")
            if consume:
                consume(store)
            for row in verified:
                store.conn.execute("UPDATE job_resources SET meta=? WHERE id=? AND job_id=? AND removed_at=''",
                                    (json.dumps(row["meta"]), row["id"], job.uid))
            job_access.refresh_legacy_binding(store, current)
            store._insert_job_record(number, "Владелец подтвердил проверенные регистрации Docker: " +
                                     ", ".join(str(r["id"]) for r in verified))
        for row in verified:
            if role != cleanup_instructions.scope(store, job):
                raise ValueError("Во время уборки изменились правила.")
            rid = row["id"]
            opts = dict(stopping=False, manual=(job.uid, generation, row, role))
            proposal = docker_purge._operate(store, number, rid, True, "", runner, **opts)
            if not proposal["can_apply"]:
                raise ValueError(proposal["reason"])
            result = docker_purge._operate(store, number, rid, False, proposal["preview_token"], runner, **opts)
            if not result["applied"]:
                raise ValueError(result["reason"])
            args = store, number, [rid]
            check = resource_inventory.reconcile(*args, owner=True, runner=runner)
            if not check["can_apply"]:
                raise ValueError("Сверьте исход удаления и оставшиеся регистрации.")
            resource_inventory.reconcile(*args, owner=True, runner=runner, apply=True, preview_token=check["preview_token"])
            removed.append(rid)
    else:
        item, = plan["planned"]
        rid = item["resource_id"]
        with job_access.closed_checkout(store, number, rid, generation, consume=consume):
            result = closed_cleanup._step(store, job, store.job_worktree(number), "purge", apply=True,
                                          token=item["preview_token"], check_paths=check_paths)
        if not result.get("resource_retired"):
            raise ValueError("Проверьте результат удаления копии и её регистрацию.")
        removed.append(rid)
    remaining = [r["id"] for r in store.job_resources(number)]
    return dict(action="manual", job_id=number, removed=removed, remaining=remaining,
                complete=not remaining and not cleanup_proof.missing(store, job))
