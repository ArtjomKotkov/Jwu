"""Independent cleanup and archive decisions on a shared installation."""
from pathlib import Path

import pytest

from jwu import mcp_server as mcp
from jwu.core import (cleanup_recovery, compose_purge, job_access, job_decision, jobspace,
                      path_purge, resource_inventory)
from jwu.core.store import Store
from tests.test_build_lifecycle import build
from tests.test_compose_purge import state, stand_env, preview, apply
from tests.test_path_purge import state as path_state


def change(call, job, **kw):
    state = call(mcp.jwu_job_inspect, job_id=job.id)
    return call(mcp.jwu_closed_cleanup_step, job_id=job.id, lifecycle_token=job.lifecycle_token,
                action="decision", expected_scope=state["completion"]["revision"], dry_run=False, **kw)


def test_archive_can_be_revoked_without_cancelling_cleanup(build):
    store, call, root = build
    start = call(mcp.jwu_job_start, title="direct")
    args = dict(job_id=start["id"], lifecycle_token=start["lifecycle_token"])
    folder = Path(call(mcp.jwu_job_resource, **args, kind="path", relation="owned", ref=str(root),
                       scratch="allocate")["ref"])
    close = dict(**args, summary="done", request_cleanup=True, request_archive=True)
    call(mcp.jwu_job_close, **close)
    job = store.get_job(start["id"])
    inv = call(mcp.jwu_job_resources, job_id=job.id)
    assert inv["completion"]["cleanup"] == inv["completion"]["archive"] == "requested"
    assert not inv["archive_ready"]
    change(call, job, sid="ses_other", request_archive=False)
    assert call(mcp.jwu_job_close, **close)["already_closed"]
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step, job_id=job.id, lifecycle_token=job.lifecycle_token,
             action="decision", dry_run=False, request_archive=True, expected_scope=inv["completion"]["revision"])
    result = call(mcp.jwu_closed_cleanup_step, job_id=job.id, lifecycle_token=job.lifecycle_token,
                  action="auto", expected_scope=inv["cleanup_scope"], dry_run=False)
    assert result["complete"] and not folder.exists()
    state = call(mcp.jwu_job_resources, job_id=job.id)
    assert not state["archive_ready"] and state["completion"]["archive"] == "paused"
    change(call, job, request_archive=True)
    call(mcp.jwu_job_reopen, job_id=job.id, sid="ses_other", assign_current=True, lifecycle_token=job.lifecycle_token)
    assert call(mcp.jwu_job_resources, job_id=job.id)["archive_ready"]
    assert not call(mcp.jwu_job_resources, job_id=job.id, sid="ses_other")["archive_ready"]
    change(call, job, sid="ses_other", request_archive=True)
    assert call(mcp.jwu_job_resources, job_id=job.id, sid="ses_other")["archive_ready"]
    assert not call(mcp.jwu_job_resources, job_id=job.id)["archive_ready"]


def test_old_retry_cannot_take_cleanup_back(build):
    store, call, home = build
    job = store.create_job("OLD-1")
    store.add_job_resource(job.id, "path", str(home / "gone"), {"relation":"owned"})
    store.close_job(job.id, summary="done", lifecycle_token=job.lifecycle_token)
    args = dict(job_id=job.id, lifecycle_token=store.get_job(job.id).lifecycle_token, assign_current=True)
    first = call(mcp.jwu_job_resources, job_id=job.id)["cleanup_scope"]
    call(mcp.jwu_job_reopen, **args, expected_scope=first)
    call(mcp.jwu_job_reopen, **args, expected_scope=first)
    previous = call(mcp.jwu_job_resources, job_id=job.id)["cleanup_scope"]
    call(mcp.jwu_job_reopen, **args, sid="ses_other", expected_scope=previous)
    with pytest.raises(ValueError, match="реестр"):
        call(mcp.jwu_job_reopen, **args, expected_scope=first)
    assert call(mcp.jwu_job_resources, job_id=job.id, sid="ses_other")["cleanup_executor"] == "mine"


def test_empty_job_needs_no_cleanup_permission_to_archive_own_chat(build):
    store, call, _ = build
    old = store.create_job("OLD-1")
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    change(call, job, request_cleanup=False, request_archive=True)
    inv = call(mcp.jwu_job_resources, job_id=job.id)
    assert inv["complete"] and inv["archive_ready"] and inv["cleanup_access"] == "manual"
    assert not call(mcp.jwu_job_resources, job_id=job.id, sid="ses_other")["archive_ready"]


def test_manual_pause_survives_restart_and_invalidates_existing_previews(build, monkeypatch):
    store, call, root = build
    old = store.create_job("OLD-1")
    store.add_job_resource(old.id, "path", str(root / "gone"), {"relation":"owned"})
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    opts = dict(job_id=job.id, lifecycle_token=job.lifecycle_token, action="manual", sid="ses_other")
    plan = call(mcp.jwu_closed_cleanup_step, **opts)
    assert plan["access_only"]
    change(call, job, request_cleanup=False)
    with Store(store.path) as reopened:
        snapshot = resource_inventory.inventory(reopened, reopened.get_job(job.id))
        assert snapshot["completion"]["cleanup"] == "paused" and not snapshot["advice"]["order"]
    with pytest.raises(ValueError, match="остановлена"):
        call(mcp.jwu_closed_cleanup_step, **opts, dry_run=False, preview_token=plan["preview_token"])
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fake/opencode")
    assert change(call, job, request_cleanup=True, sid="ses_other")["applied"]
    with pytest.raises(ValueError, match="превью"):
        call(mcp.jwu_closed_cleanup_step, **opts, dry_run=False, preview_token=plan["preview_token"])
    assert not job_access.cleanup_session(store, job) and store.job_resources(job.id)


def test_manual_stop_can_be_resolved_without_previous_chat(build, monkeypatch):
    store, call, _ = build
    old = store.create_job("OLD-2")
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    change(call, job, request_archive=False)
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fake/opencode")
    monkeypatch.setattr(mcp, "_confirm_job", lambda *a: pytest.fail("unexpected form"))
    assert change(call, job, sid="ses_new", request_archive=True)["applied"]
    assert call(mcp.jwu_job_resources, job_id=job.id, sid="ses_new")["archive_ready"]
    assert not job_access.cleanup_session(store, job)


def test_stale_close_cannot_clear_stop(build):
    store, call, _ = build
    start = call(mcp.jwu_job_start, title="direct")
    job = store.get_job(start["id"])
    change(call, job, request_cleanup=False)
    with pytest.raises(ValueError):
        call(mcp.jwu_job_close, job_id=job.id, lifecycle_token=job.lifecycle_token,
             summary="late", request_cleanup=True)
    assert store.get_job(job.id).status == "active"


def test_stop_during_compose_removal_keeps_remaining_objects(state):
    s = state
    def stop(*_):
        with Store(s.store.path) as peer:
            job_decision.update(peer, s.job.id, s.job.lifecycle_token, "owner",
                                job_decision.completion(peer, s.job)["revision"], False, None, dry_run=False)
    plan = preview(s)
    s.client.on_remove = stop
    result = apply(s, plan)
    assert not result["success"] and len(s.client.removals) == 1
    assert compose_purge.has_manifest(s.store, s.job.id, s.rid)
    assert not preview(s)["can_apply"]


def test_folder_is_observable_while_compose_blocks_deletion(path_state):
    store, job, rid, path, docker = path_state
    stand = jobspace.register_resource(store, job.id, "compose", jobspace.compose_project(job.uid),
                                       relation="owned", session="owner", runner=docker)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    observation = cleanup_recovery.inspect_resource(store, job, rid)
    assert observation["state"] == "present" and observation["entries"] == 4
    assert observation["after"] == [stand] and observation["advice"]["action"] == "wait"
    with job_access.actor("owner",job.lifecycle_token):
        assert not path_purge.purge(store,job.id,rid,runner=docker)["can_apply"]
    assert (path / "run.sh").exists()
