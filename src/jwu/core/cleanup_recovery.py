"""Recovery for one closed job. The helper inspects; only the closing session applies."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
import secrets
import sqlite3
import subprocess
import time
from datetime import datetime

from . import cleanup_instructions, closed_cleanup, gitops, job_access, jobcleanup, jobreports, jobspace, resource_inventory
from .job_transfer import pending_operations


def scope(store, job):
    """Public fingerprint of the exact remaining set, never a credential."""
    from . import cleanup_proof, compose_purge
    rows, orphans = cleanup_proof.snapshot(store, job)
    manifests = [store.get_meta(compose_purge._key(store, job.uid, r["id"])) for r in rows if r["kind"] == "compose"]
    return closed_cleanup._hash(["cleanup-order-v1", store.workspace_id, job.uid, job.lifecycle_token,
                                 rows, manifests, orphans, cleanup_instructions.scope(store, job)])


def check_helper(store, number, caller, completed):
    job = closed_cleanup._owner(store, number, caller)
    if type(completed) is not int or completed + 1 < datetime.fromisoformat(job.created_at).timestamp() * 1000:
        raise ValueError("Результат помощника не относится к этому циклу.")


def record_helper(store, number, caller, mid, result):
    """Keep an idempotent audit note. Helper output never grants cleanup authority."""
    with store.job_write():
        job = closed_cleanup._owner(store, number, caller)
        key = f"cleanup.helper.{job.uid}.{closed_cleanup._hash(mid)}"
        if store.get_workspace_meta(key):
            return
        if result.get("uncertain"):
            status = "нужна сверка исхода"
        elif result.get("complete"):
            status = "реестр пуст"
        elif result.get("steps"):
            status = f"выполнено шагов: {len(result['steps'])}"
        else:
            status = "остаток сохранён для сверки"
        store._insert_job_record(number, f"jwu-job-cleaner завершил разбор. Результат проверки Build: {status}.")
        store.write_workspace_meta_locked(key, status)


_CHECKS = {
    "compose": "Исходный Docker-хост, проект, состав, привязки и потребители. После stop повторить осмотр.",
    "container": "Исходный Docker-хост, ID, метка работы, потребители и состояние. После stop повторить осмотр.",
    "network": "Исходный ID, метка работы, локальная сеть bridge без подключений и потребителей.",
    "volume": "Имя, дата создания, метка работы и отсутствие потребителей, включая остановленные контейнеры.",
    "image": "Исходный ID, метка работы, теги и потребители. Сохранить общие и базовые образы.",
    "port": "Проверить TCP и UDP на IPv4/IPv6 и привязки Docker. Снять только свободную бронь, процессы не трогать.",
    "report": "Готовность, записи в журнале, неизменность и отсутствие открытых файлов отчёта Jwu.",
    "path": "Происхождение, снимок и занятость каталога; при превью также проверить зависимости Docker.",
    "worktree": "Выйти из копии. Нужен verified без staged, unstaged и untracked. Сохранить репозиторий, ветку и stash.",
}


def _after(row, rows, restored=False):
    """Use the same pairwise exclusions as next, including attached and shared peers."""
    return [other["id"] for other in rows if other["id"] != row["id"]
            and row not in closed_cleanup.candidates([row, other], restored=restored)]


def _check_hint(row):
    if row["kind"] == "path":
        if "scratch_id" in row["meta"]:
            return "Проверить регистрацию Jwu, фиксацию, неизменность и занятость временных файлов."
        if os.path.basename(row["ref"]).startswith("review-"):
            return "Для старого ревью нужны present, entries=1 и подтверждение единственного диффа PR."
    return _CHECKS.get(row["kind"], "Нет проверки для этого вида ресурса.")


def _when(row, resuming=False):
    kind, meta = row["kind"], row["meta"]
    if kind == "port":
        return {"free": "reconcile"}
    when = {"absent": "reconcile"}
    # Reconciliation can still prove absence when deletion lacks an original fingerprint.
    if kind in ("network", "image", "container") and not meta.get(kind + "_id"):
        return when
    if ((kind == "volume" and not meta.get("volume_created_at"))
            or (kind == "report" and not meta.get("ready"))
            or (kind == "path" and "scratch_id" in meta and not meta.get("sealed"))):
        return when
    if kind in ("container", "compose"):
        if not resuming:
            when["running"] = "stop"
        when["stopped"] = "purge"
    elif kind in _CHECKS:
        when["present"] = "purge"
    return when


def advice(store, job, items) -> dict:
    """Registry hints only. The inspection order is not a plan or proof of ownership."""
    from . import compose_purge
    rows = [r for r in items if not r.get("removed_at")]
    owner = job_access.cleanup_session(store, job)
    restored = bool(owner and not job.assigned_key)
    ready = {r["id"] for r in closed_cleanup.candidates(rows, restored=restored)}
    inspect, hold = [], []
    dependencies = {}
    for row in rows:
        rid, kind = row["id"], row["kind"]
        relation = resource_inventory._relation(row)
        if relation == "attached":
            reason = "Подключённый ресурс: сохранить, не отсоединять."
        elif job.status == "done" and not job.assigned_key and not owner:
            reason = "По поручению продолжить используйте jwu_job_reopen с assign_current=true."
        elif relation != "owned":
            reason = "Принадлежность работе не доказана."
        elif row.get("shared") is True:
            reason = "Общая регистрация или пересечение с другой бронью."
        elif kind not in _CHECKS:
            reason = "Нет проверки для этого вида ресурса."
        elif job.status != "done" or not owner:
            reason = "Нет текущего исполнителя уборки."
        elif kind in resource_inventory.DOCKER_KINDS and (
                not isinstance(row["meta"].get("docker"), list) or len(row["meta"]["docker"]) != 3):
            reason = "Не зафиксирован исходный Docker-хост."
        elif kind in ("network", "container", "image") and not _stable_id(row):
            reason = "Нет полного исходного ID Docker для сверки."
        else:
            resuming = kind == "compose" and compose_purge.has_manifest(store, job.id, rid)
            check = ("Только подтверждённый остаток сохранённого состава Compose; без повторного stop."
                     if resuming else _check_hint(row))
            when = _when(row, resuming)
            if kind != "port" and "purge" not in when.values():
                check = "Проверить только отсутствие. Для удаления не хватает доказательств. " + check
            # Rows of the same kind have the same blockers, except for the checkout itself.
            if rid not in ready and (kind not in dependencies or kind == "worktree"):
                dependencies[kind] = _after(row, rows, restored)
            inspect.append(dict(inspect_resource_id=rid, kind=kind, after=dependencies.get(kind, []),
                                check=check, when=when))
            continue
        hold.append(dict(resource_id=rid, reason=reason))
    rank = {kind: i for i, kind in enumerate(closed_cleanup._ORDER)}
    inspect.sort(key=lambda entry: (rank[entry["kind"]], entry["inspect_resource_id"]))
    order = [i["inspect_resource_id"] for i in inspect if i["inspect_resource_id"] in ready]
    return dict(read_only=True, order=order,
                inspect=inspect, hold=hold,
                usage="order — очередь осмотра. При shared=null проверить потребителей Docker. "
                      "После снятия зависимостей after перечитать реестр. "
                      "when — возможные действия. Сверить observation.advice; без доказательств удержать. "
                      "Текущий исполнитель "
                      "проверяет превью: follow — один шаг или группа свободных портов, затем свежий next по ID.")


def _stable_id(row):
    value = row["meta"].get(row["kind"] + "_id", row["ref"].removeprefix("sha256:"))
    return isinstance(value, str) and jobcleanup._FULL_ID.fullmatch(value) is not None


def _hint(row, rows, result, restored=False):
    state, kind = result["state"], row["kind"]
    if result["retired"]:
        if state in ("absent", "free"):
            return dict(action="none", reason="Регистрация уже снята.")
        return dict(action="hold", reason="Регистрация снята, отсутствие не подтверждено. Не повторять удаление.")
    action = _when(row, result.get("resuming")).get(state)
    if not action:
        reason = "Общая регистрация или пересечение с бронью." if state == "shared" else _check_hint(row)
        return dict(action="hold", reason=result.get("reason") or reason)
    if kind == "worktree" and state == "present":
        checkout = result["checkout"]
        if checkout["state"] != "verified" or checkout.get("operation"):
            return dict(action="hold", reason="Нет подтверждённого снимка рабочей копии.")
        if any(checkout["counts"].get(k) != 0 for k in ("staged", "unstaged", "untracked")):
            return dict(action="hold", reason="Сначала сохранить изменения кода и неотслеживаемые файлы.")
    active = [r for r in rows if not r["removed_at"]]
    if row not in closed_cleanup.candidates(active, restored=restored):
        return dict(action="wait", after=_after(row, active, restored), reason="После снятия зависимостей повторить осмотр.")
    if state in ("free", "absent"):
        return dict(action="reconcile", reason="Сверить и снять только регистрацию.")
    if state == "running":
        return dict(action="stop", reason="После остановки заново проверить остаток перед purge.")
    if kind == "compose" and not result.get("objects"):
        return dict(action="hold", reason="Нет подтверждённого состава для purge. Повторить сверку отсутствия.")
    if result.get("resuming"):
        return dict(action="purge", reason="Только подтверждённый остаток сохранённого состава Compose.")
    return dict(action=action, reason=_check_hint(row))


def lookup(inventory, ref, *, store=None):
    """Resolve a reported leftover within the job without probing a caller-supplied path."""
    matches = [r for r in inventory["items"] + inventory["orphans"] if r["ref"] == ref]
    if not matches:
        if any(r["ref"] == ref for r in inventory.get("retained", [])):
            return dict(action="hold", retained=True, blocks_cleanup=False,
                        reason="Сохранение зафиксировано. Файлы не удалялись.")
        if store is None or any(r["ref"] == ref for r in store.job_resources(inventory["job_id"], include_removed=True)):
            return dict(action="hold", reason="Была регистрация этой работы. Сверьте отсутствие или подмену.")
        return dict(action="hold", registered=False, blocks_cleanup=False,
                    reason="Нет записи этой работы. Сохраните объект. Одно совпадение имени не блокирует архив.")
    if len(matches) != 1:
        return dict(action="hold", reason="Несколько регистраций с этим именем.")
    row, = matches
    if "resource_id" in row:
        return dict(action="inspect", inspect_resource_id=row["resource_id"], registered=False)
    if resource_inventory._relation(row) != "owned" or row.get("shared") is True:
        return dict(action="hold", reason="Нет подтверждения исключительного владения.")
    return dict(action="inspect", inspect_resource_id=row["id"], registered=True)


def inspect_resource(store, job, resource_id):
    """Live observations only. No preview tokens, commands from the client, or session impersonation."""
    rows = store.job_resources(job.id, include_removed=True)
    row = next((r for r in rows if r["id"] == resource_id), None)
    if not row and job.status == "done" and job.closing_session and job.assigned_key and type(resource_id) is int:
        from . import cleanup_proof
        for candidate in cleanup_proof.missing(store, job):
            if candidate["id"] == resource_id:
                return cleanup_proof.inspect(store, job, candidate)
    if (job.status != "done" or (job.assigned_key and not job.closing_session)
            or type(resource_id) is not int or not row or resource_inventory._relation(row) != "owned"):
        raise ValueError("Нужен собственный ресурс этой закрытой работы")
    result = _observe(store, job, row, rows)
    result["advice"] = (_hint(row, rows, result, not job.assigned_key) if job_access.cleanup_session(store, job) else
                        dict(action="hold", reason="По поручению продолжить примите работу текущим чатом."))
    from .job_decision import paused
    if paused(store, job):
        result["advice"] = dict(action="hold", reason="Уборка остановлена владельцем.")
    return result


def _docker_state(store, job, row):
    """Use only the read-only identity and consumer checks, never a stop/purge preview."""
    from . import docker_purge
    docker = jobcleanup._Docker(jobcleanup._run)
    if row["meta"].get("docker") != [docker.endpoint, docker.daemon, docker.socket]:
        raise jobcleanup._Keep("Текущий Docker-хост не совпадает с записью")
    obj, identity, name = docker_purge._target(docker, row, job.uid, docker_purge._containers(docker))
    docker_purge._unique(store, row, identity, name)
    docker.check_daemon()
    if row["kind"] != "container":
        return "present"
    if not obj["State"]["Running"]:
        return "stopped"
    if obj["Config"].get("StopSignal", "") not in ("", "TERM", "SIGTERM", "15"):
        raise jobcleanup._Keep("Не подтверждён штатный сигнал SIGTERM для остановки.")
    return "running"


def _blocked_reason(kind, error):
    """Never send arbitrary exception text, paths, command arguments or attempt IDs to a helper."""
    message = str(error)
    if message in {
        "Текущий Docker-хост не совпадает с записью",
        "Не подтверждён штатный сигнал SIGTERM для остановки.",
        "Есть другая регистрация, потребитель или неоднозначная привязка Docker.",
        "Нет точной метки работы или ресурс управляется Compose/Swarm.",
        "Нет исходной даты создания тома или том заменён.",
        "порт занят или нельзя проверить IPv4/IPv6 TCP и UDP",
        "порт указан в привязке Docker-контейнера, в том числе остановленного",
        "Временные файлы не зафиксированы или изменились после фиксации.",
        "Не подтверждены исходная работа, исполнитель и версия регистрации.",
        "Нет подтверждения создания временных файлов этой работой.",
        "Пересечение с другим ресурсом или бронью.",
        "Нет исходной идентичности каталога.",
        "Каталог или состав временных файлов изменился.",
        "Временный файл заменён или доступен другим пользователям.",
        "Не подтверждены проект Compose и исходный Docker-хост.",
        "Нет точной метки работы на контейнерах проекта.",
        "Нет исходной идентичности рабочей копии.",
        "Обнаружена другая рабочая копия или бронь.",
        "Изменилась идентичность копии.",
        "Каталог занят другим открытым чатом OpenCode",
        "Сначала перенесите текущий чат в основную папку через session.move",
        "После закрытия появились изменения во временном каталоге.",
        "Каталог занят либо lsof не подтвердил отсутствие открытых файлов и процессов.",
        "Не подтверждён исходный список объектов Compose. Сохраните регистрацию для ручной сверки.",
    }:
        return message
    return {
        "compose": "Не подтверждены состав проекта, привязки или отсутствие сторонних потребителей.",
        "port": "Не подтверждена свобода порта или отсутствие привязки Docker.",
        "worktree": "Git не подтвердил отсутствие выделенной копии и её регистрации.",
        "report": "Не подтверждены готовность, доказательства или неизменность отчёта.",
        "path": "Не подтверждены происхождение, целостность или доступность временного каталога.",
    }.get(kind, "Не удалось подтвердить состояние и исключительное владение ресурсом.")


def _observe(store, job, row, rows):
    resource_id, kind = row["id"], row["kind"]
    result = dict(resource_id=resource_id, kind=kind, retired=bool(row["removed_at"]), read_only=True)
    try:
        if resource_inventory._shared(store, job, row):
            return dict(result, state="shared")
        if kind == "port":
            with ExitStack() as locks:
                resource_inventory._check(store, job, row, None, locks, attempt="", detach=False,
                                          confirm_owned=False, verify_host=False)
            return dict(result, state="free")
        if kind in resource_inventory.PATH_KINDS:
            if not os.path.lexists(row["ref"]):
                resource_inventory._absent_path(store, row, jobcleanup._run)
                return dict(result, state="absent")
            if row["removed_at"]:
                return dict(result, state="reappeared")
            if kind == "worktree":
                from .recovery_inspect import checkout_snapshot
                checkout = checkout_snapshot(store, job)
                return dict(result, state="present", checkout=checkout)
            if kind == "report":
                jobreports.snapshot(store, job, row, -job.uid)
                return dict(result, state="present")
            from . import path_purge
            path = path_purge._guard(store, job, row, rows, observing=True)
            dependents = _after(row, [r for r in rows if not r["removed_at"]], restored=not job.assigned_key)
            if dependents:
                result.update(after=dependents, dependency="Сначала сверьте стенд и его потребителей перед удалением.")
            anchor, tree = path_purge._snapshot(path, job, row)
            result["entries"] = len(tree) - 1
            path_purge._idle(path)
            path_purge._checked_tree(path, anchor, tree)
            return dict(result, state="present")
        if kind in resource_inventory.DOCKER_KINDS:
            from . import compose_purge, compose_stop
            try:
                resource_inventory._absent_docker(row, jobcleanup._run)
                if kind == "compose":
                    compose_purge.verify_absent(store, job, dict(row, removed_at=""), jobcleanup._run)
                return dict(result, state="absent")
            except jobcleanup._Keep as exc:
                if row["removed_at"]:
                    raise
                if kind != "compose":
                    # _absent_docker also raises _Keep on inconclusive probes. Only a positive
                    # listing warrants a separate check of the registered instance and its users.
                    if str(exc) not in {"Объект Docker с исходным ID ещё существует",
                                       "Объект Docker ещё существует", "Образ Docker ещё существует"}:
                        raise
                    return dict(result, state=_docker_state(store, job, row), reason="")
            if not compose_purge.has_manifest(store, job.id, resource_id):
                data = compose_stop.inventory(store, job.id, resource_id)
                if not data["complete"] or data["planned"]:
                    return dict(result, state="running" if data["complete"] else "blocked",
                                reason="" if data["complete"] else _blocked_reason(kind, data["reason"]),
                                containers=len(data["containers"]))
            data = compose_purge.inventory(store, job.id, resource_id)
            return dict(result, state="stopped" if data["complete"] else "blocked",
                        reason="" if data["complete"] else _blocked_reason(kind, data.get("reason")),
                        objects=len(data.get("planned", [])),
                        resuming=data.get("resuming", False))
        return dict(result, state="unknown")
    except _ERRORS + (TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        return dict(result, state="blocked", reason=_blocked_reason(kind, exc))


_ERRORS = (ValueError, jobcleanup._Keep, jobspace.JobSpaceError, gitops.GitOpError, OSError,
           sqlite3.Error, subprocess.SubprocessError)


def auto(store, job_id, session, expected_scope, *, dry_run=True, check_paths=None):
    """Run the existing one-use plans for the closing chat. Never retry a write."""
    from . import cleanup_proof

    job = closed_cleanup._check(store, job_id, session)
    policy = cleanup_instructions.scope(store, job)
    rows, lost = cleanup_proof.snapshot(store, job)
    if type(dry_run) is not bool or (not dry_run and not expected_scope):
        raise ValueError("Состав уборки изменился. Сверьте реестр закрытой работы.")
    if not dry_run and check_paths:
        paths = [r["ref"] for r in rows + lost if r["kind"] == "worktree"]
        if paths:
            check_paths(paths)
    deadline = time.monotonic() + 60
    steps, blocked, stopped = [], {}, set()
    result = dict(job_id=job_id, action="auto", dry_run=dry_run, steps=steps, complete=False)
    while True:
        current = closed_cleanup._check(store, job_id, session)
        current_scope = scope(store, current)
        if ((not steps and expected_scope and current_scope != expected_scope)
                or (current.uid, current.lifecycle_token) != (job.uid, job.lifecycle_token)
                or cleanup_instructions.scope(store, current) != policy or cleanup_proof.snapshot(store, current) != (rows, lost)):
            raise ValueError("Работа или реестр изменились. Сверьте фактический остаток.")
        if pending := closed_cleanup.interruptions(store, current):
            return dict(result, uncertain=True, interrupted=pending, remaining=[r["id"] for r in rows + lost],
                        reason="Сверьте прерванный шаг через next по ID до продолжения автоуборки.")
        available = closed_cleanup.candidates(rows, missing=lost, restored=not job.assigned_key)
        order = [r["id"] for r in available][:128]
        result.update(remaining=[r["id"] for r in rows + lost], blocked=blocked,
                      expected_scope=current_scope, complete=not rows and not lost)
        if dry_run or result["complete"]:
            return dict(result, order=order, orphans=cleanup_proof.brief(lost))
        if time.monotonic() >= deadline:
            return dict(result, more=True)
        for candidate in lost:
            preview = closed_cleanup.cleanup(store, job_id, session, resource_id=candidate["id"],
                                             check_paths=check_paths)
            if preview["can_apply"] and preview["action"] == "recover":
                restored = closed_cleanup.cleanup(store, job_id, session, resource_id=candidate["id"],
                                                  action="recover", dry_run=False, check_paths=check_paths,
                                                  preview_token=preview["preview_token"])
                if not restored.get("recovered"):
                    return dict(result, uncertain=True, reason="Проверьте результат восстановления регистрации.")
                steps.append(dict(resource_id=candidate["id"], action="recover", removed=False))
                rows = sorted([*rows, cleanup_proof._closed_row(candidate)], key=lambda r: r["id"])
                lost = [r for r in lost if r != candidate]
                break
        else:
            candidate = None
        if candidate is not None:
            continue
        if not order:
            return dict(result, orphans=cleanup_proof.brief(lost),
                        reason="Нужна сверка принадлежности, потерянных регистраций или зависимостей.")
        # Retry a failed read once, never an apply. Keep the exact preview for the closer.
        options = dict(order=order, expected_scope=result["expected_scope"], check_paths=check_paths)
        plan = follow(store, job_id, session, **options)
        if (not plan["can_apply"] and available[0]["kind"] == "worktree"
                and plan["blocked"].get(order[0]) == "найдены открытые файлы или процессы в рабочей копии/Git"):
            plan = follow(store, job_id, session, **options)
        blocked = plan["blocked"]
        if not plan["can_apply"]:
            from . import verified_files
            for row in available:
                if row["kind"] != "path" or not row["meta"].get("scratch_id") or row["meta"].get("sealed"):
                    continue
                rid = row["id"]
                paths = check_paths or (lambda paths: None)
                try:
                    if not store.get_workspace_meta(f"cleanup.remainder.{job.uid}.{rid}"):
                        review = verified_files.cleanup(store, job_id, session, rid, evidence=lambda path: {},
                                                        check_paths=paths)
                        if review["can_apply"]:
                            return dict(result, review=review, blocked=blocked,
                                        reason="Сверьте подтверждённые файлы перед выборочной уборкой.")
                    if not lost and all(r["kind"] == "path" for r in rows):
                        preserve = verified_files.retain(store, job_id, session, rid, "", check_paths=paths)
                        return dict(result, preserve=preserve, blocked=blocked,
                                    reason="Проверьте исходные доказательства и решение о сохранении остатка.")
                except _ERRORS as exc:
                    blocked[rid] = str(exc)[:400]
            return dict(result, blocked=blocked, reason=plan["reason"])
        first = plan["planned"][0]
        if not job.assigned_key and first.get("kind") == "path" and first.get("action") == "purge":
            return dict(result, review=plan, reason="Сверьте содержимое старой папки и сохранность нужных данных.")
        if first.get("kind") == "worktree" and (first["preview"].get("local_losses")
                                                or first["preview"].get("policy") == "ask"):
            return dict(result, review=plan, reason="Сверьте превью копии в Build.")
        if first.get("action") == "stop" and first["resource_id"] in stopped:
            return dict(result, reason="Стенд снова запущен. Проверьте, кто его использует.")
        outcome = follow(store, job_id, session, **options, dry_run=False, preview_token=plan["preview_token"])
        steps.extend(outcome["steps"])
        if outcome["uncertain"] or not outcome["steps"]:
            return dict(result, uncertain=True, blocked=outcome["blocked"], remaining=outcome["remaining"],
                        reason="Проверьте результат последнего действия перед продолжением.")
        stopped.update(s["resource_id"] for s in outcome["steps"] if s["action"] == "stop")
        removed = {s["resource_id"] for s in outcome["steps"] if s["removed"]}
        rows = [r for r in rows if r["id"] not in removed]


def follow(store, job_id, session, order, expected_scope, *, dry_run=True, preview_token="", check_paths=None):
    """Pin one destructive step or a group of free ports to the closer's single-use plan."""
    from . import cleanup_proof
    job = closed_cleanup._check(store, job_id, session)
    rows, orphans = cleanup_proof.snapshot(store, job)
    if not expected_scope or expected_scope != scope(store, job):
        raise ValueError("Состав уборки изменился. Перечитайте реестр и обновите план помощника.")
    owned = {r["id"] for r in rows if resource_inventory._relation(r) == "owned"}
    if (not isinstance(order, list) or not order or len(order) > 128
            or any(type(k) is not int or k not in owned for k in order) or len(order) != len(set(order))):
        raise ValueError("Укажите разные ID собственных ресурсов из проверенного реестра")

    def verify():
        current = closed_cleanup._check(store, job_id, session)
        if ((current.uid, current.lifecycle_token) != (job.uid, job.lifecycle_token)
                or store.job_resources(job_id) != rows or scope(store, current) != expected_scope):
            raise ValueError("Снимок уборки изменился. Сверьте остаток до продолжения.")

    token = secrets.token_hex(32) if dry_run else preview_token
    if not jobcleanup._FULL_ID.fullmatch(token):
        raise ValueError("Нужно превью порученной очереди уборки")
    key = closed_cleanup._hash(["cleanup-follow-v1", token, session, expected_scope, order])
    if dry_run:
        available = {r["id"]: r for r in closed_cleanup.candidates(rows, missing=orphans, restored=not job.assigned_key)}
        blocked, selected, release = {}, None, None
        ports = [rid for rid in order if rid in available and available[rid]["kind"] == "port"]
        for rid in order:
            if rid not in available:
                continue
            if available[rid]["kind"] == "port":
                if not ports:
                    continue
                # Reconcile holds the exact free subset through commit and rechecks Docker bindings.
                check = resource_inventory.reconcile(store, job_id, ports)
                blocked.update({i["resource_id"]: i["reason"] for i in check["kept"]})
                free = [i["resource_id"] for i in check["planned"]]
                if check["can_apply"] and free:
                    release = dict(ids=ports, free=free, preview_token=check["preview_token"])
                    break
                ports = []
                continue
            try:
                plan = closed_cleanup.cleanup(store, job_id, session, resource_id=rid, check_paths=check_paths)
            except _ERRORS as exc:
                blocked[rid] = str(exc)[:400]
                continue
            if plan.get("can_apply"):
                selected = plan
                break
            else:
                blocked[rid] = plan.get("reason") or "Нет подтверждённого действия"
        result = dict(job_id=job_id, action="follow", order=order, expected_scope=expected_scope, blocked=blocked,
                      complete=False, remaining=[r["id"] for r in rows + orphans], can_apply=False, steps=[])
        if not (selected or release):
            verify()
            return dict(result, reason="Нет доступного шага. Проверьте блокировки и зависимости.")
        if selected:
            step = {k: selected[k] for k in ("resource_id", "action", "preview_token")}
            result["planned"] = [{k: selected[k] for k in ("resource_id", "kind", "action", "ref", "preview")}]
        else:
            step = None
            result["planned"] = check["planned"]
        now = time.time()
        with store.job_write():
            verify()
            store.conn.execute("DELETE FROM job_cleanup_previews WHERE expires_at <= ?", (now,))
            store.conn.execute("INSERT INTO job_cleanup_previews(token,workspace_id,job_uid,expires_at,plan) "
                               "VALUES(?,?,?,?,?)", (key, store.workspace_id, job.uid, now + 180,
                                jobcleanup._json(dict(step=step, release=release, blocked=blocked))))
        return dict(result, preview_token=token, can_apply=True, expires_at=now + 180)

    with store.job_write():
        verify()
        receipt = store.conn.execute("SELECT plan FROM job_cleanup_previews WHERE token=? AND workspace_id=? "
                                     "AND job_uid=? AND expires_at>?", (key, store.workspace_id, job.uid, time.time())).fetchone()
        if not receipt:
            raise ValueError("План изменился, истёк или уже применён. Сверьте остаток.")
        saved = json.loads(receipt[0])
        store.conn.execute("DELETE FROM job_cleanup_previews WHERE token=?", (key,))
    steps, blocked = [], {int(k): v for k, v in saved["blocked"].items()}
    step, release = saved["step"], saved["release"]
    uncertain = False
    try:
        verify()
        if step:
            rid = step["resource_id"]
            outcome = closed_cleanup.cleanup(store, job_id, session, dry_run=False, check_paths=check_paths, **step)
            detail = outcome.get("result", {})
            if "removed" in outcome:
                steps.append(dict(resource_id=rid, action=step["action"], removed=outcome["removed"]))
            if (outcome.get("reason") or detail.get("reason") or detail.get("uncertain") or detail.get("partial")
                    or not steps or (step["action"] != "stop" and not outcome.get("removed"))):
                blocked[rid] = outcome.get("reason") or detail.get("reason") or "Сверьте результат и регистрацию"
                uncertain = True
        else:
            result = resource_inventory.reconcile(store, job_id, release["ids"], apply=True,
                                                  preview_token=release["preview_token"])
            steps = [dict(resource_id=r["resource_id"], action="reconcile", removed=True) for r in result["removed"]]
    except _ERRORS as exc:
        uncertain = True
        for rid in [step["resource_id"]] if step else release["free"]:
            blocked[rid] = str(exc)[:400]
    # A failed Git removal can leave a reservation. Report it without authorizing another step.
    current = closed_cleanup._owner(store, job_id, session)
    if (current.uid, current.lifecycle_token) != (job.uid, job.lifecycle_token):
        raise ValueError("Версия работы изменилась. Проверьте результат отдельно.")
    pending = pending_operations(store, current, session)
    uncertain = uncertain or bool(pending)
    registered, missing = cleanup_proof.snapshot(store, current)
    remaining = [r["id"] for r in registered + missing]
    return dict(job_id=job_id, steps=steps, blocked=blocked, remaining=remaining, pending=pending,
                complete=not remaining and not uncertain, uncertain=uncertain)
