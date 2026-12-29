"""Evidence belongs to the creating job, never to a pathname supplied after close."""
import asyncio
import hashlib
import json
import os

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import (cleanup_proof, cleanup_recovery, closed_cleanup, job_access, jobcleanup,
                      path_purge, resource_inventory, scratch)
from jwu.core.store import Store


@pytest.fixture
def env(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "scratch"
    root.mkdir(mode=0o700)
    monkeypatch.setattr(path_purge, "_roots", lambda: (root,))
    monkeypatch.setattr(path_purge, "_idle", lambda p: None)
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    with Store(tmp_path / "demo.db") as store:
        with store.job_write():
            job = store.create_assigned_job("task", "owner", "fixture")
        yield store, job, root / "arbitrary-результат"


def allocate(env, names=("one.raw", "two.данные")):
    store, job, path = env
    with job_access.actor("owner", job.lifecycle_token):
        rid = scratch.create(store, job.id, "owner", str(path), list(names))
    for name in names:
        (path / name).write_bytes(b"generated\0bytes")
    return rid


def hashes(path):
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest() for f in path.iterdir()}


def seal(env):
    store, job, path = env
    with job_access.actor("owner", job.lifecycle_token):
        return scratch.seal(store, job.id, "owner", str(path), hashes(path))


def close(env):
    store, job, _ = env
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    return store.get_job(job.id)


def lose_row(store, rid):
    with store.conn:
        store.conn.execute("DELETE FROM job_resources WHERE id=?", (rid,))


def apply(store, job, preview):
    return closed_cleanup.cleanup(store, job.id, "owner", dry_run=False,
                                  **{k:preview[k] for k in ("resource_id", "action", "preview_token")})


@pytest.mark.parametrize("missing", [True, False])
def test_fresh_proof_recovery_and_follow(env, missing):
    store, _, path = env
    rid = allocate(env)
    assert seal(env) == seal(env) == rid
    if missing:
        lose_row(store, rid)
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        if missing:
            inventory = resource_inventory.inventory(store, job)
            assert not inventory["items"] and inventory["orphans"][0]["resource_id"] == rid
            assert cleanup_recovery.lookup(inventory, str(path)) == {
                "action": "inspect", "inspect_resource_id": rid, "registered": False}
            assert cleanup_recovery.lookup(inventory, str(path.parent / "foreign"))["action"] == "hold"
            assert cleanup_recovery.inspect_resource(store, job, rid)["advice"]["action"] == "recover"
            preview = closed_cleanup.cleanup(store, job.id, "owner")
            assert not preview["complete"] and preview["action"] == "recover" and preview["can_apply"]
            assert not store.job_resources(job.id)
            result = apply(store, job, preview)
            assert result["recovered"] and not result["complete"] and not result["removed"] and path.is_dir()
            with pytest.raises(ValueError):
                apply(store, job, preview)
        assert not cleanup_proof.missing(store, job)
        assert cleanup_recovery.inspect_resource(store, job, rid)["entries"] == 2
        args = store, job.id, "owner", [rid], cleanup_recovery.scope(store, job)
        proposal = cleanup_recovery.follow(*args)
        assert proposal["can_apply"], proposal
        result = cleanup_recovery.follow(*args, dry_run=False, preview_token=proposal["preview_token"])
        assert result["complete"] and not path.exists(), result
        assert closed_cleanup.cleanup(store, job.id, "owner")["complete"]
        assert not store.job_resources(job.id) and not cleanup_proof.missing(store, job)
        path.mkdir()
        assert cleanup_recovery.inspect_resource(store, job, rid)["state"] == "reappeared"
        assert not cleanup_proof.missing(store, job)


@pytest.mark.parametrize("case", ["unsealed", "replaced", "extra", "hardlink", "symlink", "edited",
                                  "public", "peer", "root", "git", "cwd", "proof"])
@pytest.mark.parametrize("missing", [True, False])
def test_never_delete_an_unproven_object(env, case, missing, monkeypatch):
    store, _, path = env
    rid = allocate(env)
    if case != "unsealed":
        seal(env)
    job = close(env)
    if missing:
        lose_row(store, rid)
    file = path / "one.raw"
    if case == "replaced":
        path.rename(path.parent / "keep")
        path.mkdir(mode=0o700)
    elif case == "extra":
        (path / "work.py").write_text("unsaved")
    elif case == "hardlink":
        os.link(file, path.parent / "keep")
    elif case == "symlink":
        file.rename(path.parent / "keep")
        file.symlink_to(path.parent / "keep")
    elif case == "edited":
        file.write_text("changed")
    elif case == "public":
        path.chmod(0o755)
    elif case == "peer":
        peer = store.create_job("other")
        store.add_job_resource(peer.id, "path", str(file), {"relation":"attached"})
    elif case == "root":
        store.add_workspace_path(store.workspace_id, str(path))
    elif case == "git":
        (path / ".git").mkdir()
    elif case == "cwd":
        def busy(_):
            raise jobcleanup._Keep("busy")
        monkeypatch.setattr(path_purge, "_idle", busy)
    elif case == "proof":
        key = cleanup_proof._prefix(store, job) + str(rid)
        data = json.loads(store.get_meta(key))
        data["binding"] = "stale"
        store.set_meta(key, json.dumps(data))
    with job_access.actor("owner", job.lifecycle_token):
        result = closed_cleanup.cleanup(store, job.id, "owner")
        assert not result["complete"] and not result["can_apply"], result
        assert path.exists()


def test_wrong_actor_and_stale_recovery_preview(env):
    store, job, path = env
    with pytest.raises(ValueError):
        scratch.create(store, job.id, "owner", str(path), ["one"])
    rid = allocate(env)
    seal(env)
    closed = close(env)
    lose_row(store, rid)
    for actor, version in [("other", closed.lifecycle_token), ("owner", job.lifecycle_token)]:
        with job_access.actor(actor, version), pytest.raises(ValueError):
            closed_cleanup.cleanup(store, job.id, actor)
    with job_access.actor("owner", closed.lifecycle_token):
        preview = closed_cleanup.cleanup(store, job.id, "owner")
        assert preview["can_apply"]
        (path / "one.raw").write_text("after preview")
        assert not apply(store, job, preview)["can_apply"]
        assert not store.job_resources(job.id) and path.is_dir()


@pytest.mark.parametrize("files", [[], ["../a"], ["a/b"], [".git"], ["x", "X"], [""], ["a", "a"]])
def test_bad_names_rejected_before_creation(env, files):
    with pytest.raises(ValueError):
        allocate(env, files)
    assert not env[2].exists()


def test_review_directory_uses_job_number_and_normal_cleanup(env):
    store, job, root = env
    path = root.with_name(f"jwu-job{job.id}-aB12_c-9")
    review = store, job, path
    rid = allocate(review, ["full.diff", "changes.patch"])
    assert path.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in path.iterdir())
    with pytest.raises(ValueError):
        allocate(review, ["full.diff"])
    assert seal(review) == rid
    closed = close(review)
    with job_access.actor("owner", closed.lifecycle_token):
        plan = closed_cleanup.cleanup(store, closed.id, "owner")
        assert plan["can_apply"] and apply(store, closed, plan)["complete"]
    assert not path.exists() and not store.job_resources(job.id)


def test_auto_removes_sealed_scratch_and_rejects_changed_remainder(env, monkeypatch):
    store, job, path = env
    allocate(env)
    seal(env)
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        args = store, job.id, "owner"
        expected = cleanup_recovery.scope(store, job)
        assert cleanup_recovery.auto(*args, expected)["dry_run"] and path.exists()
        with monkeypatch.context() as clock:
            from types import SimpleNamespace
            times = iter((0, 61))
            clock.setattr(cleanup_recovery, "time", SimpleNamespace(monotonic=lambda: next(times)))
            paused = cleanup_recovery.auto(*args, expected, dry_run=False)
        assert paused["more"] and not paused["complete"] and path.exists()
        assert cleanup_recovery.auto(*args, paused["expected_scope"], dry_run=False)["complete"]
        assert not path.exists() and not store.job_resources(job.id)
        with pytest.raises(ValueError, match="реестр изменились"):
            cleanup_recovery.auto(*args, expected, dry_run=False)


@pytest.mark.parametrize("folder, files", [
    ("jwu-job{n}", ["review.diff"]),
    ("jwu-job{n}0-abcdefgh", ["review.diff"]),
    ("jwu-job{n}-", ["review.diff"]),
    ("jwu-job{n}-abcdefgh", ["review.diff", "debug.log"]),
    ("jwu-job{n}-abcdefgh", ["../outside.diff"]),
    ("jwu-job{n}-abcdefgh", ["jwu-job1.diff"]),
    ("jwu-report-abcdefgh", ["review.patch"]),
])
def test_reserved_scratch_names_stay_protected(env, folder, files):
    store, job, root = env
    path = root.with_name(folder.format(n=job.id))
    with pytest.raises(ValueError):
        allocate((store, job, path), files)
    assert not path.exists() and not store.job_resources(job.id)


def test_no_adoption_or_resealing(env):
    store, job, path = env
    allocate(env)
    with job_access.actor("owner", job.lifecycle_token):
        with pytest.raises(ValueError):
            scratch.manage(store, job.id, "owner", "path", "owned", str(path), "create", ["a"], None)
        with pytest.raises(ValueError):
            scratch.seal(store, job.id, "owner", str(path), {"extra": "fake"})
        seal(env)
        (path / "one.raw").write_text("keep")
        with pytest.raises(ValueError):
            scratch.manage(store, job.id, "owner", "path", "owned", str(path), "seal", None, hashes(path))
    assert len(store.job_resources(job.id)) == 1


def test_interrupted_creation_preserves_reservation(env, monkeypatch):
    store, job, path = env
    original = os.open
    def fail(name, flags, *args, **kw):
        if name == "second" and flags & os.O_CREAT:
            raise OSError("no space")
        return original(name, flags, *args, **kw)
    monkeypatch.setattr(os, "open", fail)
    with pytest.raises(OSError):
        allocate(env, ["first", "second"])
    assert not path.exists()
    row, = store.job_resources(job.id)
    assert not row["meta"]["files"]
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert plan["action"] == "reconcile" and apply(store, job, plan)["complete"]


def test_database_failure_cannot_lose_created_directory(env, monkeypatch):
    store, job, path = env
    original = cleanup_proof.remember
    def fail(store, job, rid):
        if store.job_resources(job.id)[0]["meta"]["files"]:
            raise OSError("no space")
        original(store, job, rid)
    monkeypatch.setattr(cleanup_proof, "remember", fail)
    with pytest.raises(OSError):
        allocate(env)
    assert len(store.job_resources(job.id)) == 1 and path.exists()
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        result = closed_cleanup.cleanup(store, job.id, "owner")
        assert not result["complete"] and not result["can_apply"] and path.exists()


def test_confirmed_transfer_preserves_seal_without_transferring_old_preview(env):
    from jwu.core.job_transfer import transfer
    store, job, path = env
    allocate(env)
    seal(env)
    args = dict(session="recipient", lifecycle_token=job.lifecycle_token)
    token = transfer(store, job.id, **args)["preview_token"]
    transfer(store, job.id, **args, apply=True, preview_token=token, writers_stopped=True, user_approved=True)
    new = store.get_job(job.id)
    store.close_job(new.id, session="recipient", lifecycle_token=new.lifecycle_token)
    closed = store.get_job(job.id)
    with job_access.actor("owner", closed.lifecycle_token), pytest.raises(ValueError):
        closed_cleanup.cleanup(store, job.id, "owner")
    with job_access.actor("recipient", closed.lifecycle_token):
        assert closed_cleanup.cleanup(store, job.id, "recipient")["can_apply"]


def test_blocked_orphan_leaves_independent_actions(env):
    store, job, path = env
    rid = allocate(env)
    seal(env)
    second = store.add_job_resource(job.id, "path", str(path.parent / "gone"),
                                    {"relation":"owned"}, session="owner")
    job = close(env)
    lose_row(store, rid)
    (path / "foreign").write_bytes(b"keep")
    with job_access.actor("owner", job.lifecycle_token):
        blocked = closed_cleanup.cleanup(store, job.id, "owner")
        assert not blocked["can_apply"] and blocked["alternative_ids"] == [second]
        args = store, job.id, "owner", [second], cleanup_recovery.scope(store, job)
        plan = cleanup_recovery.follow(*args)
        result = cleanup_recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"])
        assert not result["complete"] and result["remaining"] == [rid]
        assert not store.job_resources(job.id) and (path / "foreign").read_bytes() == b"keep"


def test_auto_restores_only_witnessed_registration(env):
    store, job, path = env
    rid = allocate(env)
    seal(env)
    job = close(env)
    lose_row(store, rid)
    with job_access.actor("owner", job.lifecycle_token):
        result = cleanup_recovery.auto(store, job.id, "owner", cleanup_recovery.scope(store, job), dry_run=False)
    assert [s["action"] for s in result["steps"]] == ["recover", "purge"]
    assert result["complete"] and not path.exists()


def test_blocked_first_receipt_does_not_hide_second(env):
    store, job, path = env
    first = allocate(env)
    seal(env)
    other = store, job, path.with_name("second")
    second = allocate(other)
    seal(other)
    job = close(env)
    lose_row(store, first)
    lose_row(store, second)
    (path / "unexpected").write_text("keep")
    with job_access.actor("owner",job.lifecycle_token):
        result = cleanup_recovery.auto(store,job.id,"owner",cleanup_recovery.scope(store,job),dry_run=False)
    assert not result["complete"] and result["remaining"] == [first]
    assert path.exists() and not other[2].exists()


def test_lost_old_path_is_held_not_silently_completed(env):
    store, job, path = env
    path.mkdir()
    (path / "unclassified").write_text("keep")
    rid = store.add_job_resource(job.id, "path", str(path), {"relation":"owned"}, session="owner")
    job = close(env)
    lose_row(store, rid)
    with job_access.actor("owner", job.lifecycle_token):
        assert not store.delete_job(job.id)
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert not plan["complete"] and not plan["can_apply"] and path.exists()


def test_registry_and_missing_receipts_share_a_snapshot(env, monkeypatch):
    store, _, _ = env
    rid = allocate(env)
    seal(env)
    job = close(env)
    lose_row(store, rid)
    with job_access.actor("owner", job.lifecycle_token), Store(store.path, store.workspace_id) as peer:
        preview = closed_cleanup.cleanup(peer, job.id, "owner")
        original = cleanup_proof.missing
        def interleave(current, closed):
            monkeypatch.setattr(cleanup_proof, "missing", original)
            assert apply(peer, job, preview)["recovered"]
            return original(current, closed)
        monkeypatch.setattr(cleanup_proof, "missing", interleave)
        registered, lost = cleanup_proof.snapshot(store, job)
        assert not registered and [r["id"] for r in lost] == [rid]
        assert not closed_cleanup.cleanup(store, job.id, "owner")["complete"]


def test_recovery_pins_generation_and_closing_chat(env):
    store, job, path = env
    rid = allocate(env)
    seal(env)
    job = close(env)
    lose_row(store, rid)
    with job_access.actor("owner", job.lifecycle_token):
        preview = closed_cleanup.cleanup(store, job.id, "owner")
    # A closed job is terminal. Simulate a replaced snapshot, not a legal reopen.
    with store.conn:
        store.conn.execute("UPDATE jobs SET lifecycle_token='different' WHERE id=?", (job.uid,))
        store.conn.execute("UPDATE job_assignments SET session='recipient' WHERE job_id=?", (job.uid,))
    with job_access.actor("recipient", store.get_job(job.id).lifecycle_token):
        with pytest.raises(ValueError):
            closed_cleanup.cleanup(store, job.id, "recipient", resource_id=rid, action="recover",
                                   preview_token=preview["preview_token"], dry_run=False)
        assert not store.job_resources(job.id) and path.exists()
        fresh = closed_cleanup.cleanup(store, job.id, "recipient")
        assert fresh["action"] == "recover" and fresh["can_apply"]


def test_recover_free_port_is_registration_only(env):
    import socket
    store, job, _ = env
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        rid = store.add_job_resource(job.id, "port", str(sock.getsockname()[1]), {"relation":"owned"}, session="owner")
        job = close(env)
        lose_row(store, rid)
        with job_access.actor("owner", job.lifecycle_token):
            busy = closed_cleanup.cleanup(store, job.id, "owner")
            assert not busy["complete"] and not busy["can_apply"]
    with job_access.actor("owner", job.lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert plan["action"] == "recover" and plan["can_apply"]
        assert apply(store, job, plan)["recovered"]
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert plan["action"] == "reconcile" and apply(store, job, plan)["complete"]


def test_mcp_and_cli_use_same_proof(env, monkeypatch):
    store, job, path = env
    ws = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, "_resolve", lambda workspace: ws)
    monkeypatch.setattr(mcp, "_store_only", lambda workspace: store)
    monkeypatch.setattr(mcp, "_executor_session", lambda: "owner")
    params = dict(job_id=job.id, kind="path", ref=str(path), workspace=ws.slug, relation="owned",
                  scratch="create", files=["first.bin"])
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_job_resource(**params))
    result = asyncio.run(mcp.jwu_job_resource(**params, lifecycle_token=job.lifecycle_token))
    assert result["ok"] and not result.get("warning")
    (path / "first.bin").write_text("demo")
    monkeypatch.setenv("JWU_SESSION_NAME", "owner")
    monkeypatch.setenv("JWU_LIFECYCLE_TOKEN", job.lifecycle_token)
    monkeypatch.setenv("JWU_DB_PATH", str(store.path))
    cmd = ["-W", ws.slug, "job", "resource", str(job.id), "--kind", "path", "--relation", "owned",
           "--ref", str(path), "--scratch", "seal", "--hashes", json.dumps(hashes(path))]
    reply = CliRunner().invoke(cli.app, cmd)
    assert reply.exit_code == 0, (reply.output, reply.exception)
    assert store.job_resources(job.id)[0]["meta"]["sealed"]
