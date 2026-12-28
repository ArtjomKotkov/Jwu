"""Local, non-authorizing inspection for a single job."""
from collections import Counter
from pathlib import Path
import sqlite3
import subprocess
import time

from . import job_access, job_summary
from .job_transfer import pending_operations


def _registration_check(store, job):
    from . import jobspace, recovery_inspect
    from .checkout_recovery import _state, _observe

    pending = store.worktree_reservation(job.uid)
    if not pending or not pending[1]:
        return False
    ref, source, branch = pending
    try:
        repo = Path(source)
        root = jobspace.jobs_dir(store, store.workspace_id)
        if not root or str(root.resolve() / jobspace.worktree_name(repo, job)) != ref:
            return False
        if store.get_meta(store.checkout_receipt_key(job.uid)):
            _, current, target, receipt, attempt = _state(store, job.id, job.lifecycle_token)
            return _observe(current, target, receipt, attempt)[0] == "register"
        if not job.prs or store.checkout_attempt(job.uid):
            return False
        jobspace._require_workspace_repo(store, repo)
        store.check_worktree_path(ref, reservation_uid=job.uid)
        if Path(ref).exists() or Path(ref).is_symlink():
            return False
        return jobspace._inherit_tree(store, job, repo, branch, Path(ref), pending,
                                      recovery_inspect._runner(time.monotonic() + 10), job.assigned_session,
                                      inspect_only=True)
    except (ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError, recovery_inspect._Blocked):
        return False


def inspect_job(store, job_id: int, *, session: str) -> dict:
    from .recovery_inspect import checkout_snapshot

    job = store.get_job(job_id)
    if job is None:
        raise ValueError("Работа не найдена в этом workspace")
    executor = job_access.executor_state(job, session)
    resources = store.job_resources(job_id)
    counts = Counter(r["kind"] for r in resources)
    pending = pending_operations(store, job, session)
    checkout = checkout_snapshot(store, job)
    verified = checkout["state"] == "verified"
    projection = job_summary.summary(job, head=checkout.get("head", "") if verified else "")
    # References suffice for inspection. Free text and resource paths belong to scoped detail reads.
    evidence = {}
    for key in ("result", "checks", "blocker", "next_action"):
        field = projection[key]
        evidence[key] = {
            "state": field["state"], "omitted": field["omitted"],
            "items": [{k: record[k] for k in ("id", "kind", "revision", "suite_id") if k in record}
                      for record in field["items"]],
        }
    if not verified or checkout.get("dirty") is not False:
        if evidence["checks"]["state"] == "observed":
            evidence["checks"]["state"] = "unknown"
        evidence["next_action"]["state"] = "unknown"
    if pending or executor != "mine":
        evidence["next_action"]["state"] = "unknown"
    if job.status == "done":
        action = "closed"
    elif (executor == "mine" and job.status == "active" and "worktree_registration" in pending
          and set(pending) <= {"worktree_registration", "git_grant"}
          and _registration_check(store, job)):
        action = "verify_registration"
    elif pending or checkout["state"] in ("blocked", "unknown"):
        action = "reconcile"
    elif job.status in ("paused", "cancelled") and executor == "manual":
        action = "review_manual_reopen"
    elif job.status in ("paused", "cancelled") or executor == "unassigned":
        action = "review_reopen"
    elif executor in ("other", "unknown"):
        action = "inspect_only"
    elif executor == "manual":
        action = "verify_exclusive_access"
    elif not verified:
        action = "verify_checkout"
    else:
        action = "verify_writers"
    extra = {}
    if executor == "unassigned":
        row = store.conn.execute("SELECT lifecycle_token FROM job_assignments WHERE job_id=?", (job.uid,)).fetchone()
        extra["assignment_reason"] = "empty_session" if row and row[0] == job.lifecycle_token else "old_generation"
    if "worktree_registration" in pending and action != "verify_registration":
        extra["recovery_hint"] = ("Владельцу: остановите прежние записи и проверьте превью job recover-registration "
                                  "с исходным поколением. Не создавайте новую копию.")
    elif checkout["state"] in ("blocked", "unknown"):
        extra["recovery_hint"] = "Сверьте причину остановки проверки копии и повторите job inspect до передачи."
    elif action == "review_manual_reopen":
        extra["recovery_hint"] = "Согласуйте возобновление ручной работы через job reopen без смены исполнителя."
    elif action == "review_reopen":
        extra["recovery_hint"] = "Согласуйте назначение текущего чата или выберите чат в терминале владельца."
    elif executor == "other" and action == "inspect_only":
        extra["recovery_hint"] = "Владелец может выбрать получателя через job transfer --choose."
    return {
        **extra,
        "workspace": store.get_workspace(store.workspace_id).slug, "job_id": job.id,
        "status": job.status, "lifecycle_token": job.lifecycle_token, "executor_state": executor,
        "interruption_cause": "unknown", "last_record_id": job.records[-1].id if job.records else None,
        "records_count": len(job.records), "checkout": checkout, "evidence": evidence,
        "content_verified": False,
        "resources": dict(counts), "resource_availability": "not_probed",
        "pending": pending, "external_outcome": "not_verified", "next_check": action,
        **({"registration_hint": "Для согласованных правок один раз повтори jwu_job_worktree с исходными "
            "workspace, job_id, repo, branch и lifecycle_token. Jwu сверит копию. При отказе остановись."}
           if action == "verify_registration" else {}),
    }
