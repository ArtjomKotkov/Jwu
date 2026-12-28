from pathlib import Path
import shutil
import subprocess

import pytest

from jwu.core import jobspace
from jwu.core.store import Store


def test_worker_registration_after_confirmation_preserves_job(tmp_path):
    from jwu.core import job_access
    from jwu.core.job_history import delete_confirmed

    with Store(tmp_path / "state.db") as store:
        with store.job_write():
            job = store.create_assigned_job("A-1", "worker", "")
        snapshot = store.get_job(job.id)
        with Store(store.path, store.workspace_id) as peer:
            peer.set_meta("worker:worker", '{"workspace":"work","name":"worker"}')
        with job_access.actor("worker", snapshot.lifecycle_token):
            assert not delete_confirmed(store, snapshot)
        assert store.get_job(job.id) == snapshot


@pytest.mark.parametrize("reserved", [True, False])
def test_job_recovery_keeps_workspace_and_feature_anchors(tmp_path, reserved):
    with Store(tmp_path / "state.db") as store:
        ws = store.workspace_id
        original = jobspace.set_jobs_dir(store, ws, str(tmp_path / "copies"))
        feature = store.create_feature("Тема")
        job = store.create_job("", feature_id=feature.id)
        if reserved:
            store.conn.execute("INSERT INTO job_worktree_reservations VALUES (?,?,?,?)",
                               (job.uid, str(original / "tree"), "/repo", "topic"))
        else:
            store.conn.execute(
                "INSERT INTO job_resources(workspace_id,job_id,kind,ref,meta,created_at,removed_at) "
                "VALUES (?,?,'worktree',?,'{}','','')", (ws, job.uid, str(original / "tree")))
        store.conn.commit()
        assert jobspace.set_jobs_dir(store, ws, str(original)) == original
        with pytest.raises(jobspace.JobSpaceError):
            jobspace.set_jobs_dir(store, ws, str(tmp_path / "new"))
        with pytest.raises(ValueError, match="ресурсы или брони"):
            store.delete_feature(feature.id)
        assert jobspace.jobs_dir(store, ws) == original
        assert store.get_job(job.id).feature_id == feature.id


@pytest.mark.skipif(not shutil.which("node"), reason="Node.js unavailable")
def test_job_and_plan_rendering():
    subprocess.run(["node", "--test", "tests/jobs.test.js", "tests/plan-actions.test.js"],
                   cwd=Path(__file__).resolve().parents[1] / "dashboard", timeout=30, check=True)
