import pytest

from jwu.core import jobcleanup, jobspace, resource_inventory
from jwu.core.store import JobWorktreeConflict, Store


@pytest.fixture
def stores(tmp_path, monkeypatch):
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    monkeypatch.setattr(jobspace, "_port_free", lambda port: True)
    with Store(tmp_path / "state.db") as store, Store(store.path, store.workspace_id) as peer:
        yield store, peer


@pytest.fixture
def assigned(stores):
    store, _ = stores
    with store.job_write():
        return store.create_assigned_job("item", "first", "test")


def test_reuse_resources_across_assignment_changes(stores, assigned, tmp_path):
    store, peer = stores
    jid = assigned.id
    ref = str(tmp_path / "data")
    ports = jobspace.allocate_ports(store, jid, ["db"], session="first")
    rid = jobspace.register_resource(store, jid, "path", ref, session="first")
    before = store.job_resources(jid)
    peer.set_job_status(jid, "paused")
    peer.reopen_job(jid, lifecycle_token=peer.get_job(jid).lifecycle_token)
    for session in ("first", "second", ""):
        assert jobspace.allocate_ports(store, jid, ["db"], session=session) == ports
        assert jobspace.register_resource(store, jid, "path", ref, session=session) == rid
        with pytest.raises(jobspace.JobSpaceError):
            jobspace.allocate_ports(store, jid, ["db", "web"], session=session)
        with pytest.raises(jobspace.JobSpaceError):
            jobspace.register_resource(store, jid, "path", ref + "2", session=session)
    peer.reopen_job(jid, lifecycle_token=peer.get_job(jid).lifecycle_token, assign_current=True, session="second")
    with pytest.raises(jobspace.JobSpaceError):
        jobspace.allocate_ports(store, jid, ["web"], session="first")
    assert store.job_resources(jid) == before
    assert jobspace.allocate_ports(store, jid, ["web"], session="second")["web"] != ports["db"]


@pytest.mark.parametrize("session", ["", "second"])
def test_denied_before_external_checks(stores, assigned, tmp_path, monkeypatch, session):
    store, _ = stores
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", pytest.fail)
    monkeypatch.setattr(resource_inventory, "registration_meta", lambda *a, **kw: pytest.fail())
    with pytest.raises(jobspace.JobSpaceError, match="исполнител"):
        jobspace.allocate_ports(store, assigned.id, ["db"], session=session)
    with pytest.raises(jobspace.JobSpaceError, match="исполнител"):
        jobspace.register_resource(store, assigned.id, "path", str(tmp_path), session=session, relation="owned")
    with pytest.raises(jobspace.JobSpaceError, match="исполнител"):
        jobspace.add_worktree(store, assigned, str(tmp_path), session=session, runner=lambda *a: pytest.fail())


@pytest.mark.parametrize("operation", ["ports", "resource", "manual", "git"])
def test_executor_rechecked_at_publication(stores, assigned, tmp_path, monkeypatch, operation):
    store, peer = stores
    args = assigned.id, assigned.uid, str(tmp_path / "copy"), str(tmp_path / "repo"), "topic"

    def change(*a, **kw):
        # Isolate executor changes from the independent generation check.
        with peer.job_write():
            peer.conn.execute("UPDATE job_assignments SET session='second' WHERE job_id=?", (assigned.uid,))
        return True

    if operation == "ports":
        monkeypatch.setattr(jobcleanup, "_docker_unconfigured", change)
        with pytest.raises(jobspace.JobSpaceError, match="исполнител"):
            jobspace.allocate_ports(store, assigned.id, ["db"], session="first")
    elif operation == "resource":
        monkeypatch.setattr(resource_inventory, "registration_meta", lambda *a, **kw: change() and {})
        with pytest.raises(jobspace.JobSpaceError, match="исполнител"):
            jobspace.register_resource(store, assigned.id, "path", args[2], relation="owned", session="first")
    elif operation == "manual":
        with pytest.raises(JobWorktreeConflict, match="исполнител"):
            store.register_job_worktree(assigned.id, args[2], validate=change, session="first")
        assert store.job_worktree(assigned.id) is None
    else:
        with pytest.raises(JobWorktreeConflict, match="исполнител"):
            store.reserve_job_worktree(*args, session="second")
        store.reserve_job_worktree(*args, session="first")
        change()
        with pytest.raises(JobWorktreeConflict, match="исполнител"):
            store.finish_job_worktree(*args, identity_meta={}, note="stale", session="first")
        assert store.job_resources(assigned.id) == []
        rid = store.finish_job_worktree(*args, identity_meta={}, note="ok", session="second")
        assert store.reserve_job_worktree(*args, session="first")["id"] == rid
        assert store.register_job_worktree(assigned.id, args[2], session="first",
                                           validate=lambda row: row["meta"]) == rid
        return
    assert store.job_resources(assigned.id) == []


@pytest.mark.parametrize("status", ["paused", "cancelled", "done"])
def test_only_reuse_when_inactive(stores, tmp_path, status):
    store, peer = stores
    job = store.create_job("T-1")
    ports = jobspace.allocate_ports(store, job.id, ["db"])
    path = str(tmp_path / "data")
    rid = store.add_job_resource(job.id, "path", path)
    before = store.job_resources(job.id)
    peer.set_job_status(job.id, status, lifecycle_token=job.lifecycle_token)
    assert store.add_job_resource(job.id, "path", path) == rid
    assert jobspace.allocate_ports(store, job.id, ["db"]) == ports
    with pytest.raises(jobspace.JobSpaceError):
        jobspace.allocate_ports(store, job.id, ["db", "web"])
    with pytest.raises(JobWorktreeConflict):
        store.add_job_resource(job.id, "path", str(tmp_path / "other"))
    with pytest.raises(JobWorktreeConflict):
        store.reserve_job_worktree(job.id, job.uid, str(tmp_path / "copy"), str(tmp_path / "repo"), "topic")
    with pytest.raises(JobWorktreeConflict):
        store.register_job_worktree(job.id, str(tmp_path / "copy"), validate=lambda _: pytest.fail())
    assert store.job_resources(job.id) == before
    assert jobcleanup.preview(store, job.id, session="")["planned"] == []


@pytest.mark.parametrize("status", ["paused", "cancelled", "done"])
def test_reservation_protects_publication_and_allows_legacy_recovery(stores, tmp_path, status):
    store, peer = stores
    for legacy in (False, True):
        job = store.create_job(f"T-{int(legacy)}")
        args = job.id, job.uid, str(tmp_path / f"copy{job.id}"), str(tmp_path / "repo"), "topic"
        store.reserve_job_worktree(*args)
        with pytest.raises(JobWorktreeConflict, match="резервацию"):
            peer.set_job_status(job.id, status, lifecycle_token=job.lifecycle_token)
        assert peer.get_job(job.id).lifecycle_token == job.lifecycle_token
        if legacy:
            # Simulate a reservation persisted before status transitions were guarded.
            with peer.conn:
                peer.conn.execute("UPDATE jobs SET status=? WHERE id=?", (status, job.uid))
            with pytest.raises(JobWorktreeConflict, match="изменилась"):
                store.finish_job_worktree(*args, identity_meta={}, note="stale", lifecycle_token=job.lifecycle_token)
        with pytest.raises(JobWorktreeConflict):
            store.finish_job_worktree(*args[:-1], "wrong", identity_meta={}, note="wrong")
        rid = store.finish_job_worktree(*args, identity_meta={}, note="registered")
        if not legacy:
            peer.set_job_status(job.id, status, lifecycle_token=job.lifecycle_token)
        assert store.reserve_job_worktree(*args)["id"] == rid
        assert store.get_job(job.id).status == status
        assert [r.text for r in store.get_job(job.id).records] == ["registered"]


@pytest.mark.parametrize("replace", [True, False])
@pytest.mark.parametrize("operation", ["ports", "resource", "reserve"])
def test_generation_change_before_publication(stores, tmp_path, monkeypatch, replace, operation):
    store, peer = stores
    job = store.create_job("T-1")

    def change():
        if replace:
            assert peer.delete_job(job.id)
            other = peer.create_job("T-2")
            assert other.id == job.id and other.uid != job.uid
        else:
            peer.set_job_status(job.id, "paused")
            peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
        return True

    if operation == "ports":
        monkeypatch.setattr(jobcleanup, "_docker_unconfigured", change)
        with pytest.raises(jobspace.JobSpaceError, match="изменилась"):
            jobspace.allocate_ports(store, job.id, ["db"])
    elif operation == "resource":
        monkeypatch.setattr(resource_inventory, "registration_meta", lambda *a, **kw: change() and {})
        with pytest.raises(jobspace.JobSpaceError, match="изменилась"):
            jobspace.register_resource(store, job.id, "path", str(tmp_path / "data"), relation="owned")
    else:
        change()
        with pytest.raises(JobWorktreeConflict, match="изменилась"):
            store.reserve_job_worktree(job.id, job.uid, str(tmp_path / "copy"), str(tmp_path / "repo"),
                                       "topic", job.lifecycle_token)
    assert store.job_resources(job.id) == []
    assert store.job_worktree(job.id) is None


def test_manual_validation_guards_new_slot_and_rechecks_existing(stores, tmp_path):
    store, peer = stores
    job = store.create_job("T-1")
    ref = str(tmp_path / "copy")
    meta = {"repo": str(tmp_path / "repo"), "branch": "topic"}

    def validate(current):
        if current is None:
            with pytest.raises(JobWorktreeConflict, match="резервацию"):
                peer.set_job_status(job.id, "paused")
        else:
            peer.set_job_status(job.id, "paused")
            peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
        return meta

    rid = store.register_job_worktree(job.id, ref, validate=validate)
    with pytest.raises(JobWorktreeConflict, match="изменилась"):
        store.register_job_worktree(job.id, ref, validate=validate)
    assert store.job_worktree(job.id)["id"] == rid
