"""Owner reconciliation of an interrupted checkout. Never run Git writes or change the executor."""
import subprocess
import time
from pathlib import Path

from . import jobspace, linked_worktree, recovery_inspect, resource_paths
from .job_transfer import _digest, pending_operations


def remove_closed(store, number, resource_id, generation, *, preview_token=""):
    """One owner-confirmed operation; all Git policy and loss checks remain in gitops."""
    from . import gitops, job_access, gitgrant
    with job_access.closed_checkout(store, number, resource_id, generation):
        tree = store.job_worktree(number)
        if not tree or tree["id"] != resource_id:
            raise ValueError("Рабочая копия изменилась.")
        try:
            return gitops.worktree_remove(store, tree["ref"], job_id=number, resource_id=resource_id,
                                         delete_branch=False, user_approved=bool(preview_token),
                                         preview_token=preview_token, notify=gitgrant.notify)
        except gitops.Blocked as error:
            if error.level != "ask" or preview_token:
                raise
            return error.to_dict()


def _state(store, number, token):
    ws = store.get_workspace(store.workspace_id)
    job = store.get_job(number)
    if not ws or ws.archived or not job or job.status != "active" or not token or job.lifecycle_token != token:
        raise ValueError("Нужны активная работа и её исходное поколение.")
    pending = store.worktree_reservation(job.uid)
    if not pending or not pending[1]:
        raise ValueError("Нет брони создания копии Git.")
    attempt = store.checkout_attempt(job.uid)
    receipt = store.get_meta(store.checkout_receipt_key(job.uid))
    if not attempt and not receipt:
        raise ValueError("Нет доказательства исходной попытки. Требуется ручная сверка.")
    if set(pending_operations(store, job)) - {"worktree_registration", "git_grant"}:
        raise ValueError("Сначала завершите работу воркера или уборку.")
    ref, source, branch = pending
    root, repo = resource_paths.canonical(ref), resource_paths.canonical(source)
    jobspace._require_workspace_repo(store, repo)
    if (root.name != jobspace.worktree_name(repo, job) or not branch
            or (attempt and (attempt["generation"] != token or attempt["target"] != list(pending)
                             or attempt["nodes"] != jobspace._checkout_nodes(repo, root)))):
        raise ValueError("Бронь не соответствует исходной попытке.")
    store.check_worktree_path(ref, reservation_uid=job.uid, include_paths=True)
    store._check_not_removing_path(ref)
    assignment = store.conn.execute("SELECT * FROM job_assignments WHERE job_id=?", (job.uid,)).fetchone()
    state = _digest([store.get_meta("storage:database_id"), ws.model_dump(mode="json"), job.model_dump(mode="json"),
                     tuple(assignment) if assignment else None, pending, receipt, attempt, store.job_resources(number)])
    return state, job, pending, receipt, attempt


def _observe(job, pending, receipt, attempt):
    ref, source, branch = pending
    root, repo = Path(ref), Path(source)
    run = recovery_inspect._runner(time.monotonic() + 15)
    try:
        root.lstat()
    except FileNotFoundError:
        rows = linked_worktree.entries(run, repo)
        if receipt or rows[0].path != repo or any(row.path.resolve() == root for row in rows):
            raise ValueError("Копия отсутствует, но Git или квитанция подтверждают её создание.")
        return "release_empty", "", None
    identity = jobspace._checked_worktree(root, repo, branch, run)
    if (identity.root != root or identity.main != repo or identity.entry.lock is not None or identity.entry.prunable
            or (attempt and identity.head != attempt["head"])
            or (receipt and receipt != jobspace._receipt(job, identity, attempt))):
        raise ValueError("Идентичность копии или исходный HEAD изменились.")
    return "register", jobspace._receipt(job, identity, attempt), identity


def recover(store, job_id, *, lifecycle_token, apply=False, preview_token="", writers_stopped=False,
            user_approved=False):
    state, job, pending, receipt, attempt = _state(store, job_id, lifecycle_token)
    try:
        action, proof, identity = _observe(job, pending, receipt, attempt)
    except (recovery_inspect._Blocked, recovery_inspect._GitFailure, subprocess.SubprocessError) as exc:
        raise ValueError("Git не подтвердил состояние брони. Повторите осмотр.") from exc
    if identity:
        store.check_worktree_path(identity.admin, include_paths=True)
        store._check_not_removing_path(str(identity.admin))
    token = _digest([state, action, proof])
    ref, repo, branch = pending
    preview = dict(job_id=job_id, action=action, ref=ref, repo=repo, branch=branch, applied=False,
                   head=identity.head if identity else "", grant_id=attempt and attempt["grant"],
                   receipt_verified=bool(receipt), preview_token=token)
    if not apply:
        return preview
    if writers_stopped is not True or user_approved is not True or preview_token != token:
        raise ValueError("Нужны актуальное превью, остановка прежних записей и согласие владельца.")
    with store.worktree_write():
        if _state(store, job_id, lifecycle_token)[0] != state:
            raise ValueError("Снимок изменился. Повторите сверку.")
        if identity:
            store.check_worktree_path(identity.admin, include_paths=True)
            store._check_not_removing_path(str(identity.admin))
            nodes = [Path(ref), identity.common, identity.admin, Path(ref) / ".git", identity.admin / "gitdir"]
            if tuple((s.st_dev, s.st_ino) for s in (node.lstat() for node in nodes)) != identity.nodes:
                raise ValueError("Копия изменилась при сверке.")
        else:
            try:
                Path(ref).lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Путь уже занят.")
        store.conn.execute("DELETE FROM job_worktree_reservations WHERE job_id=?", (job.uid,))
        store.conn.execute("DELETE FROM meta WHERE key=?", (store.checkout_receipt_key(job.uid),))
        if identity:
            meta = dict(identity.registration_meta(), repo=repo, branch=branch, relation="owned")
            store._record_job_resource(job.uid, "worktree", ref, meta)
        store._settle_checkout(job.id, job.uid, pending, "success" if identity else "failed")
        store._insert_job_record(job.id, "Владелец подтвердил остановку записей. " +
                                 ("Регистрация копии восстановлена." if identity else "Снята пустая бронь копии."))
    return {**preview, "applied": True}
