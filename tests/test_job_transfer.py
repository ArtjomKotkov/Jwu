import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from jwu.core.job_transfer import transfer
from jwu.core.store import Store


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "transfer.db")
    try:
        with store.job_write():
            job = store.create_assigned_job("PRIVATE-1", "old-owner", "private-title")
        yield store, job
    finally:
        store.close()


def preview(store, job, session="new-owner"):
    return transfer(store, job.id, session=session, lifecycle_token=job.lifecycle_token)


def request(store, job, session="new-owner"):
    return dict(job_id=job.id, session=session, lifecycle_token=job.lifecycle_token, apply=True,
                preview_token=preview(store, job, session)["preview_token"], writers_stopped=True,
                user_approved=True)


def test_cleanup_pause_survives_transfer_and_new_executor_can_resume(env):
    from jwu.core import job_access, job_decision
    store, job = env

    def decide(current, caller, value):
        with job_access.actor(caller, current.lifecycle_token):
            return job_decision.update(store, current.id, current.lifecycle_token, caller,
                                       job_decision.completion(store, current)["revision"],
                                       value, None, dry_run=False)

    decide(job, "old-owner", False)
    transfer(store, **request(store, job))
    current = store.get_job(job.id)
    assert job_decision.paused(store, current)
    with pytest.raises(ValueError):
        decide(job, "old-owner", True)
    assert decide(current, "new-owner", True)["completion"]["cleanup"] == "requested"


def test_other_workspace_launch_cannot_block_or_monitor_transfer(env, monkeypatch):
    from jwu.builtin import claude_workers
    from jwu.core.job_inspect import inspect_job

    store, job = env
    monkeypatch.setattr(claude_workers, "_alive", lambda *_: pytest.fail("unexpected process probe"))
    store.set_meta("worker:old-owner", '{"name":"old-owner","workspace":"other"}')
    assert inspect_job(store, job.id, session="new-owner")["pending"] == []
    assert preview(store, job)["preview_token"]
    for raw in ('{}', 'bad-json', '{"name":"old-owner","workspace":"work","state":"done"}'):
        store.set_meta("worker:old-owner", raw)
        assert inspect_job(store, job.id, session="new-owner")["pending"] == ["worker"]
        with pytest.raises(ValueError, match="воркера"):
            preview(store, job)


def test_transfer_and_return_are_new_generations(env):
    store, job = env
    store.add_job_resource(job.id, "port", "1234", {"secret": "marker"}, session="old-owner")
    resources = store.job_resources(job.id)
    before = store.conn.total_changes
    first = request(store, job)
    assert store.conn.total_changes == before
    result = transfer(store, **first)
    assert result["applied"] and result["resources"] == 1
    assert all(s not in str(result) for s in ("old-owner", "new-owner", "PRIVATE-1", "marker", "private-title"))
    current = store.get_job(job.id)
    assert current.lifecycle_token == result["lifecycle_token"] != job.lifecycle_token
    assert current.assigned_session == "new-owner"
    with pytest.raises(ValueError):
        transfer(store, **first)  # потерян ответ
    with pytest.raises(ValueError):
        store.transition_job(job.id, "paused", lifecycle_token=current.lifecycle_token, session="old-owner")
    assert len(store.get_job(job.id).records) == 1
    transfer(store, **request(store, current, "old-owner"))
    back = store.get_job(job.id)
    assert back.lifecycle_token not in {job.lifecycle_token, current.lifecycle_token}
    assert (back.uid, back.assigned_key, back.assigned_session, back.status) == (
        job.uid, job.assigned_key, "old-owner", "active")
    with pytest.raises(ValueError):
        transfer(store, **first)
    assert len(store.get_job(job.id).records) == 2
    assert store.job_resources(job.id) == resources


@pytest.mark.parametrize("name", ["old-owner", "new-owner"])
def test_paused_worker_still_blocks_both_paths(env, name):
    store, job = env
    store.set_job_status(job.id, "paused")
    store.set_workspace_meta("worker:" + name, "{}")
    opts = dict(lifecycle_token=store.get_job(job.id).lifecycle_token, session="new-owner")
    with pytest.raises(ValueError, match="воркера"):
        store.reopen_job(job.id, assign_current=True, **opts)
    with pytest.raises(ValueError, match="воркера"):
        transfer(store, job.id, allow_initial=True, **opts)


def test_empty_current_session_can_be_assigned_once(env):
    from jwu.core.job_inspect import inspect_job
    store, job = env
    with store.job_write():
        store.conn.execute("UPDATE job_assignments SET session='' WHERE job_id=?", (job.uid,))
    assert inspect_job(store, job.id, session="new-owner")["assignment_reason"] == "empty_session"
    opts = dict(lifecycle_token=job.lifecycle_token, session="new-owner", assign_current=True)
    store.reopen_job(job.id, **opts)
    current = store.get_job(job.id)
    assert current.lifecycle_token != job.lifecycle_token and current.assigned_session == "new-owner"
    store.reopen_job(job.id, **opts)
    assert store.get_job(job.id).lifecycle_token == current.lifecycle_token


def test_grant_cannot_cross_generation(env):
    from jwu.core import gitpolicy as gp
    store, job = env
    params = dict(op="tag", remote="a/b", branch="topic", job_id=job.id)
    grant = gp.request_grant(store, **params)
    gp.answer_grant(store, grant["id"], allow=True, via="cli")
    assert gp.available_grant(store, **params)
    store.set_job_status(job.id, "paused")
    assert not gp.available_grant(store, **params)
    with pytest.raises(ValueError, match="допуск"):
        store.reopen_job(job.id, lifecycle_token=store.get_job(job.id).lifecycle_token,
                         assign_current=True, session="new-owner")


@pytest.mark.parametrize("change", [
    {"session": "third"}, {"session": ""}, {"session": "old-owner"}, {"session": "без имени"},
    {"preview_token": ""}, {"writers_stopped": False}, {"user_approved": False}, {"writers_stopped": "yes"},
])
def test_precise_consent(env, change):
    store, job = env
    with pytest.raises(ValueError):
        transfer(store, **(request(store, job) | change))
    assert store.get_job(job.id) == job


@pytest.mark.parametrize("status", ["paused", "cancelled", "done", "manual", "unassigned"])
def test_only_active_assigned(env, status):
    store, job = env
    if status == "manual":
        job = store.create_job("", "manual")
    else:
        store.set_job_status(job.id, "paused" if status == "unassigned" else status)
        if status == "unassigned":
            store.set_job_status(job.id, "active")
    with pytest.raises(ValueError):
        preview(store, store.get_job(job.id))


def test_same_number_and_token_in_other_workspace(env):
    store, job = env
    args = request(store, job)
    store.use_workspace(store.create_workspace("second").id)
    with store.job_write():
        other = store.create_assigned_job(job.assigned_key, job.assigned_session, job.title)
        store.conn.execute("UPDATE jobs SET lifecycle_token=? WHERE id=?", (job.lifecycle_token, other.uid))
        store.conn.execute("UPDATE job_assignments SET lifecycle_token=? WHERE job_id=?",
                           (job.lifecycle_token, other.uid))
    assert other.id == job.id
    with pytest.raises(ValueError):
        transfer(store, **args)
    assert not store.get_job(other.id).records


def test_delete_cannot_follow_transfer(env):
    from jwu.core import job_access

    store, job = env
    args = request(store, job)
    with job_access.actor("old-owner", job.lifecycle_token):
        transfer(store, **args)
        assert not store.delete_job_without_resources(job.id, expected_uid=job.uid)
    current = store.get_job(job.id)
    assert current.assigned_session == "new-owner" and len(current.records) == 1
    with job_access.actor("old-owner", current.lifecycle_token):
        assert not store.delete_job(job.id)
    with job_access.actor("new-owner", current.lifecycle_token):
        assert store.delete_job(job.id)


@pytest.mark.parametrize("status", ["granted", "requested"])
def test_expired_grant_does_not_block_transfer_or_mutate_audit(env, status):
    store, job = env
    with store.job_write():
        store.conn.execute("INSERT INTO git_grants(workspace_id,job_id,status,remote,branch,op,created_at,expires_at) "
                           "VALUES(?,?,?,'r','b','push','2000-01-01T00:00:00+00:00','2000-01-02T00:00:00+00:00')",
                           (store.workspace_id, job.id, status))
    before = store.conn.total_changes
    args = request(store, job)
    assert store.conn.total_changes == before
    assert transfer(store, **args)["applied"]
    assert store.conn.execute("SELECT status FROM git_grants").fetchone()[0] == status


@pytest.mark.parametrize("change", ["journal", "resource", "creating", "checking", "removing", "worker",
                                    "requested", "granted", "used"])
def test_changes_and_unfinished_operations(env, change):
    store, job = env
    args = request(store, job)
    if change == "journal":
        store.add_job_record(job.id, "changed")
    elif change == "resource":
        store.add_job_resource(job.id, "port", "5555", session="old-owner")
    elif change == "worker":
        store.set_workspace_meta("worker:old-owner", "{}")
    else:
        with store.job_write():
            if change == "creating":
                store.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, 'p', 'r', 'b')", (job.uid,))
            elif change in ("checking", "removing"):
                store.conn.execute("INSERT INTO job_cleanup_reservations VALUES (1, ?, ?, 'a', 1, 0, ?, '{}')",
                                   (store.workspace_id, job.uid, change))
            else:
                store.conn.execute("INSERT INTO git_grants(workspace_id,job_id,status,remote,branch,op,created_at) "
                                   "VALUES(?,?,?,'r','b','push','')", (store.workspace_id, job.id, change))
    with pytest.raises(ValueError):
        transfer(store, **args)
    assert store.get_job(job.id).assigned_session == "old-owner"


def test_checkout_rechecked_outside_lock_and_race_during_inspection(env, monkeypatch, tmp_path):
    store, job = env
    tree = tmp_path / "tree"
    tree.mkdir()
    store.add_job_resource(job.id, "worktree", str(tree), {"repo": str(tmp_path / "repo"), "branch": "topic"},
                           session="old-owner")
    snapshot = {"state": "verified", "digest": "one"}
    peer = Store(store.path, workspace_id=store.workspace_id)

    def inspect(db, current):
        assert current.uid == job.uid and not db.conn.in_transaction
        if snapshot.get("race"):
            peer.add_job_record(job.id, "changed during inspection")
        return snapshot

    monkeypatch.setitem(sys.modules, "jwu.core.recovery_inspect", SimpleNamespace(checkout_snapshot=inspect))
    try:
        args = request(store, job)
        for state, digest in [("unknown", "one"), ("absent", "one"), ("blocked", "one"),
                              ("verified", ""), ("verified", "two")]:
            snapshot.update(state=state, digest=digest)
            with pytest.raises(ValueError):
                transfer(store, **args)
        snapshot.update(digest="one", race=True)
        with pytest.raises(ValueError):
            transfer(store, **args)
        assert store.get_job(job.id).assigned_session == "old-owner"
        snapshot.clear()
        snapshot.update(state="verified", digest="one")
        assert transfer(store, **request(store, job))["applied"]
    finally:
        peer.close()


def test_journal_failure_rolls_back(env, monkeypatch):
    store, job = env

    def fail(*args, **kwargs):
        raise RuntimeError("journal")

    monkeypatch.setattr(store, "_insert_job_record", fail)
    with pytest.raises(RuntimeError, match="journal"):
        transfer(store, **request(store, job))
    assert store.get_job(job.id) == job


def test_two_connections_one_winner(env):
    store, job = env
    start = Barrier(2)

    def run(name):
        peer = Store(store.path, workspace_id=store.workspace_id)
        try:
            args = request(peer, job, name)
            start.wait(timeout=5)
            try:
                transfer(peer, **args)
            except ValueError:
                return None
            return name
        finally:
            peer.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [name for name in pool.map(run, ["one", "two"]) if name]
    current = store.get_job(job.id)
    assert winners == [current.assigned_session]
    assert len(current.records) == 1
