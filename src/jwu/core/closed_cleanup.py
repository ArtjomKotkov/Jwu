"""One checked operation at a time for the chat that closed an assigned job."""
from __future__ import annotations

import hashlib
import json

from . import cleanup_instructions, cleanup_proof, gitops, job_access, jobreports, job_transfer, resource_inventory


_ORDER = ("compose", "container", "network", "volume", "image", "port", "report", "path", "worktree")


def candidates(rows):
    """Independent targets for inspection. The live preview still decides every operation."""
    kinds = {r["kind"] for r in rows}
    owned = [r for r in rows if resource_inventory._relation(r) == "owned" and r["kind"] in _ORDER]
    result = []
    for row in sorted(owned, key=lambda r: (_ORDER.index(r["kind"]), r["id"])):
        kind = row["kind"]
        if kind == "worktree" and len(rows) != 1:
            continue
        if kind in ("report", "path") and kinds & resource_inventory.DOCKER_KINDS:
            continue
        if kind in ("network", "volume", "image") and kinds & {"compose", "container"}:
            continue
        if kind == "container" and "compose" in kinds:
            continue
        result.append(row)
    return result


def _owner(store, job_id, session):
    job = store.get_job(job_id)
    ws = store.get_workspace(store.workspace_id)
    if (not ws or ws.archived or not job or job.status != "done" or not session
            or not job.assigned_key or job.closing_session != session):
        raise ValueError("Уборка доступна закрывшему назначенную работу чату")
    job_access.require_write(store, job_id, external=True, reconcile_closed=True)
    return job


def _check(store, job_id, session):
    job = _owner(store, job_id, session)
    pending = job_transfer.pending_operations(store, job, session)
    if pending:
        raise ValueError("Незавершённые операции: " + ", ".join(pending))
    return job


def _step(store, job, row, action, *, apply=False, token="", check_paths=None):
    number, rid, kind = job.id, row["id"], row["kind"]
    if action == "reconcile":
        return resource_inventory.reconcile(store, number, [rid], apply=apply, preview_token=token)
    if kind == "compose":
        from . import compose_stop, compose_purge
        run = compose_stop.stop if action == "stop" else compose_purge.purge
    elif kind in resource_inventory.DOCKER_KINDS:
        from . import docker_purge
        run = docker_purge.stop if action == "stop" else docker_purge.purge
    elif kind == "path":
        from . import path_purge
        report = path_purge.purge(store, number, rid, dry_run=not apply, preview_token=token)
        # A simulator archive alone can contain thousands of long filenames.
        # Bound only the display; the receipt still covers the entire directory.
        for field in ("planned", "removed"):
            for entry in report.get(field, []):
                names = entry.get("entries", [])
                if len(names) > 100 or sum(map(len, names)) > 8192:
                    entry.update(entry_count=len(names), entries_digest=_hash(names),
                                 entries_truncated=True, entries=names[:10])
        return report
    elif kind == "report":
        snapshot = jobreports.snapshot(store, job, row, -job.uid)
        if apply:
            if token != _hash(snapshot):
                raise ValueError("Отчёт изменился")
            jobreports.remove(store, job, row, snapshot)
            with store.job_write():
                return jobreports.record_removal(store, job, row, snapshot)
        return dict(preview_token=_hash(snapshot), planned=jobreports.details(row, snapshot))
    elif kind == "worktree":
        try:
            return gitops.worktree_remove(store, row["ref"], delete_branch=False, job_id=number,
                                         resource_id=rid, user_approved=apply, preview_token=token,
                                         check_paths=check_paths)
        except gitops.Blocked as error:
            if error.level == "ask" and not apply:
                return error.to_dict()
            raise ValueError(str(error)) from error
    else:
        raise ValueError("Нужна сверка регистрации ресурса")
    return run(store, number, rid, dry_run=not apply, preview_token=token)


def _hash(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def cleanup(store, job_id, session, *, action="next", resource_id=None, preview_token="", dry_run=True,
            check_paths=None):
    """Always derive the next target from live registrations. No batch deletion on a stale list."""
    job = _check(store, job_id, session)
    rows, orphans = cleanup_proof.snapshot(store, job)
    if resource_id is not None and type(resource_id) is not int:
        raise ValueError("Нужен номер регистрации ресурса")
    if type(dry_run) is not bool:
        raise ValueError("Нужно логическое значение dry_run.")
    choices = candidates(rows + orphans)
    lost = next((r for r in orphans if resource_id in (None, r["id"])), None)
    if lost:
        if not dry_run and (action != "recover" or not preview_token or resource_id is None):
            raise ValueError("Для восстановления нужны точный ID и превью.")
        if action not in ("next", "recover"):
            raise ValueError("Сначала проверьте потерянные регистрации.")
        result = cleanup_proof.recover(store, job, lost, session, dry_run=dry_run,
                                       preview_token=preview_token, check_paths=check_paths)
        result["alternative_ids"] = [r["id"] for r in choices if r != lost]
        return result
    if action == "recover":
        raise ValueError("Потерянная регистрация не найдена. Перечитайте реестр.")
    remaining = [{"id": r["id"], "kind": r["kind"], "relation": resource_inventory._relation(r)}
                 for r in rows + orphans]
    result = dict(job_id=job_id, remaining=remaining, complete=not remaining, can_apply=False)
    if not remaining:
        return result
    if not choices:
        return dict(result, reason="Остались подключённые или неподтверждённые ресурсы либо их зависимости.")
    row = choices[0] if resource_id is None else next((r for r in choices if r["id"] == resource_id), None)
    if row is None:
        raise ValueError("Ресурс недоступен или ещё нужен другим шагам уборки")
    rid, kind = row["id"], row["kind"]
    result["alternative_ids"] = [r["id"] for r in choices if r["id"] != rid]
    if action not in ("next", "stop", "purge", "reconcile"):
        raise ValueError("Неизвестное действие уборки")
    if not dry_run and (not preview_token or resource_id != rid or action == "next"):
        raise ValueError("Для применения нужны точные resource_id, action и preview_token")
    if action == "stop" and kind not in ("compose", "container"):
        raise ValueError("Остановка требует регистрацию контейнера или Compose")
    result.update(resource_id=rid, kind=kind, ref=row["ref"])
    if check_paths and kind in resource_inventory.PATH_KINDS:
        check_paths([row["ref"]])
    blocked = ""
    if action == "next":
        missing = resource_inventory.reconcile(store, job_id, [rid])
        blocked = next((item["reason"] for item in missing["kept"]), "")
        action = "reconcile" if missing["can_apply"] else "stop" if kind in ("compose", "container") else "purge"
        if kind == "compose" and action == "stop":
            from . import compose_purge
            if compose_purge.has_manifest(store, job_id, rid):
                action = "purge"
    result["action"] = action
    if kind == "port" and action != "reconcile":
        return dict(result, reason=blocked or "Порт ещё занят или проверка Docker недоступна")
    if action != "reconcile" and resource_inventory._shared(store, job, row):
        return dict(result, reason="Пересечение с другим ресурсом или бронью")
    before = [store.workspace_id, job.uid, job.lifecycle_token, session, rows, orphans, cleanup_instructions.scope(store)]
    if not dry_run:
        digest, _, inner = preview_token.partition(":")
        if not inner or digest != _hash(["closed-cleanup-v1", before, rid, action, inner]):
            raise ValueError("Снимок уборки изменился. Получите новый.")
    else:
        inner = ""
    if dry_run or kind in ("worktree", "report"):
        preview = _step(store, job, row, action, check_paths=check_paths)
    else:
        # The operation validates its original, possibly time-limited token.
        preview = {"preview_token": inner}
    if action == "stop" and dry_run and preview.get("already_stopped"):
        result["action"] = action = "purge"
        preview = _step(store, job, row, action)
    if not dry_run and inner != preview.get("preview_token"):
        raise ValueError("Состояние изменилось после превью уборки")
    inner = preview.get("preview_token")
    result["preview"] = {k: v for k, v in preview.items() if k not in ("preview_token", "ask_user", "retry")}
    if not inner or not preview.get("can_apply", True):
        return dict(result, reason=preview.get("reason") or "Предпросмотр не разрешает действие")
    if kind == "worktree" and action == "purge":
        if preview.get("policy") not in ("allow", "ask"):
            return dict(result, reason="Нужен отдельный допуск Git")
        if any(v["types"] != ["ignored"] for v in preview["local_losses"]):
            return dict(result, reason="Есть изменения кода или неотслеживаемые файлы. Сначала сохраните их.")
    digest = _hash(["closed-cleanup-v1", before, rid, action, inner])
    if dry_run:
        return dict(result, preview_token=digest + ":" + inner, can_apply=True)
    if (_check(store, job_id, session).uid != job.uid
            or rows != store.job_resources(job_id) or orphans != cleanup_proof.missing(store, job)
            or before[-1] != cleanup_instructions.scope(store)):
        raise ValueError("Снимок уборки изменился. Получите новый.")
    outcome = _step(store, job, row, action, apply=True, token=inner, check_paths=check_paths)
    if (action == "purge" and kind not in ("worktree", "report")
            and (outcome.get("applied") or outcome.get("needs_reconcile")) and not outcome.get("reason")):
        check = resource_inventory.reconcile(store, job_id, [rid])
        if check["can_apply"]:
            resource_inventory.reconcile(store, job_id, [rid], apply=True, preview_token=check["preview_token"])
    current, lost = cleanup_proof.snapshot(store, job)
    removed = not any(r["id"] == rid for r in current)
    if removed and kind == "worktree" and action == "purge":
        with store.job_write():
            _check(store, job_id, session)
            store._insert_job_record(job_id, f"Убрана рабочая копия #{rid}, ветка сохранена.",
                                     branch=outcome.get("branch", ""), commit=outcome.get("head", ""))
    if kind in resource_inventory.DOCKER_KINDS and action in ("stop", "purge"):
        with store.job_write():
            _check(store, job_id, session)
            count = len(outcome.get("stopped") or outcome.get("removed") or []) if kind == "compose" else int(
                bool(outcome.get("applied") or outcome.get("stopped")))
            store._insert_job_record(job_id, f"Уборка {kind} #{rid}: {action}, подтверждено объектов: {count}. "
                                     + ("Требуется сверка." if outcome.get("reason") else ""))
    remaining = [r["id"] for r in current + lost]
    return dict(job_id=job_id, action=action, resource_id=rid, removed=removed, complete=not remaining,
                remaining=remaining, result=outcome)
