"""Recovery for one closed job. The helper inspects; only the closing session applies."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
import secrets
import sqlite3
import subprocess
import time

from . import cleanup_instructions, closed_cleanup, gitops, jobcleanup, jobreports, jobspace, resource_inventory
from .job_transfer import pending_operations


def scope(store, job):
    """Public fingerprint of the exact remaining set, never a credential."""
    from . import compose_purge
    rows = store.job_resources(job.id)
    manifests = [store.get_meta(compose_purge._key(store, job.uid, r["id"])) for r in rows if r["kind"] == "compose"]
    return closed_cleanup._hash(["cleanup-order-v1", store.workspace_id, job.uid, job.lifecycle_token,
                                 rows, manifests, cleanup_instructions.scope(store)])


def inspect_resource(store, job, resource_id):
    """Live observations only. No preview tokens, commands from the client, or session impersonation."""
    rows = store.job_resources(job.id, include_removed=True)
    row = next((r for r in rows if r["id"] == resource_id), None)
    if (job.status != "done" or not job.closing_session or not job.assigned_key
            or type(resource_id) is not int or not row or resource_inventory._relation(row) != "owned"):
        raise ValueError("Нужен собственный ресурс этой закрытой работы")
    kind = row["kind"]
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
            path = path_purge._guard(store, job, row, rows)
            anchor, tree = path_purge._snapshot(path, job, row)
            path_purge._idle(path)
            path_purge._checked_tree(path, anchor, tree)
            return dict(result, state="present", entries=len(tree) - 1)
        if kind in resource_inventory.DOCKER_KINDS:
            from . import compose_purge, compose_stop
            try:
                resource_inventory._absent_docker(row, jobcleanup._run)
                if kind == "compose":
                    compose_purge.verify_absent(store, job, dict(row, removed_at=""), jobcleanup._run)
                return dict(result, state="absent")
            except jobcleanup._Keep:
                if row["removed_at"] or kind != "compose":
                    raise
            if not compose_purge.has_manifest(store, job.id, resource_id):
                data = compose_stop.inventory(store, job.id, resource_id)
                if not data["complete"] or data["planned"]:
                    return dict(result, state="running" if data["complete"] else "blocked",
                                reason=data["reason"], containers=len(data["containers"]))
            data = compose_purge.inventory(store, job.id, resource_id)
            return dict(result, state="stopped" if data["complete"] else "blocked",
                        reason=data.get("reason", ""), objects=len(data.get("planned", [])),
                        resuming=data.get("resuming", False))
        return dict(result, state="unknown")
    except _ERRORS as exc:
        return dict(result, state="blocked", reason=str(exc)[:400])


_ERRORS = (ValueError, jobcleanup._Keep, jobspace.JobSpaceError, gitops.GitOpError, OSError,
           sqlite3.Error, subprocess.SubprocessError)


def follow(store, job_id, session, order, expected_scope, *, dry_run=True, preview_token="", check_paths=None):
    """Pin one destructive step or a group of free ports to the closer's single-use plan."""
    job = closed_cleanup._check(store, job_id, session)
    rows = store.job_resources(job_id)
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
        available = {r["id"]: r for r in closed_cleanup.candidates(rows)}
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
                      complete=False, remaining=[r["id"] for r in rows], can_apply=False, steps=[])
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
    remaining = [r["id"] for r in store.job_resources(job_id)]
    return dict(job_id=job_id, steps=steps, blocked=blocked, remaining=remaining, pending=pending,
                complete=not remaining and not uncertain, uncertain=uncertain)
