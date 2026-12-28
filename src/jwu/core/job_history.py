"""Guards for local changes that can invalidate job recovery."""

from .models import Job


def delete_confirmed(store, snapshot: Job) -> bool:
    return store.delete_job_without_resources(snapshot.id, expected_uid=snapshot.uid, expected_job=snapshot)


def depends_on_anchor(store, workspace_id: int, *, feature_id: int | None = None) -> bool:
    """Inside the writer transaction. Only worktrees depend on jobs.dir."""
    return store.conn.execute(
        "SELECT 1 FROM jobs j WHERE j.workspace_id=:ws AND (:feature IS NULL OR j.feature_id=:feature) "
        "AND (EXISTS (SELECT 1 FROM job_resources r WHERE r.job_id=j.id AND r.removed_at='' "
        "AND (:feature IS NOT NULL OR r.kind='worktree')) "
        "OR EXISTS (SELECT 1 FROM job_worktree_reservations WHERE job_id=j.id) "
        "OR EXISTS (SELECT 1 FROM job_cleanup_reservations WHERE job_uid=j.id)) LIMIT 1",
        {"ws": workspace_id, "feature": feature_id},
    ).fetchone() is not None
