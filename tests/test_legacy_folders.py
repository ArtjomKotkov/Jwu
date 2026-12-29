"""Synthetic old directory registrations and a downloaded attachment."""
import json
import os
import time
from pathlib import Path

import pytest

from jwu import mcp_server as mcp, opencode_log
from jwu.core import jobremoval, path_purge
from tests.test_build_lifecycle import build


def setup_folder(build, monkeypatch, relation):
    store, call, home = build
    monkeypatch.setattr(path_purge, "_idle", lambda p: None)
    before = time.time_ns() // 1_000_000
    folder = home / "old-private-run"
    folder.mkdir(mode=0o700)
    f = folder / "original file.xlsx"
    f.write_bytes(b"fixture")
    f.chmod(0o600)
    end = time.time_ns() // 1_000_000
    backup = home / "saved" / f.name
    backup.parent.mkdir()
    backup.write_bytes(f.read_bytes())
    backup.chmod(0o600)
    old = store.create_job("SYN-1")
    if relation == "unclassified":
        rid = store.add_job_resource(old.id, "path", str(folder))
    else:
        rid = call(mcp.jwu_job_resource, job_id=old.id, kind="path", ref=str(folder),
                   relation=relation, lifecycle_token=old.lifecycle_token)["id"]
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    args = dict(job_id=job.id, lifecycle_token=job.lifecycle_token)
    call(mcp.jwu_job_reopen, **args, assign_current=True)
    def step(action, **kw):
        return call(mcp.jwu_closed_cleanup_step, **args, action=action, resource_id=rid, **kw)
    return step, job, folder, f, backup, before, end


@pytest.mark.parametrize("relation", ["unclassified", "owned"])
def test_keep_registered_tree_without_creation_proof(build, monkeypatch, relation):
    store, call, _ = build
    step, job, folder, f, backup, *_ = setup_folder(build, monkeypatch, relation)
    child = folder / "nested"
    child.mkdir()
    extra = child / "extra"
    extra.write_bytes(b"preserve")
    extra.chmod(0o666)
    preview = step("retain")
    assert not preview["removed"] and preview["can_apply"]
    extra.write_bytes(b"preserve changed")
    with pytest.raises(ValueError):
        step("retain", dry_run=False, preview_token=preview["preview_token"])
    assert store.job_resources(job.id)
    plan = step("retain")
    out = step("retain", dry_run=False, preview_token=plan["preview_token"])
    assert out["removed"] is False and extra.read_bytes() == b"preserve changed"
    assert f.read_bytes() == backup.read_bytes()
    inv = call(mcp.jwu_job_resources, job_id=job.id)
    assert inv["complete"] and inv["retained"] == [plan["retained"]]
    assert not inv["items"] and not inv["orphans"]


@pytest.mark.parametrize("case", ["attached", "link", "git", "mount", "busy", "other", "replacement"])
def test_retain_refuses_unsafe_registrations(build, monkeypatch, case):
    store, _, home = build
    step, job, folder, f, backup, *_ = setup_folder(build, monkeypatch, "attached" if case == "attached" else "owned")
    if case == "link":
        (folder / "outside").symlink_to(backup)
    if case == "git":
        (folder / "nested/.git").mkdir(parents=True)
    if case == "mount":
        monkeypatch.setattr(path_purge._ScratchNative, "mount", lambda self, fd: os.fstat(fd).st_ino)
    if case == "busy":
        monkeypatch.setattr(path_purge, "_idle", lambda p: (_ for _ in ()).throw(ValueError("busy")))
    if case == "other":
        peer = store.create_job("SYN-2")
        store.add_job_resource(peer.id, "path", str(f), {"relation":"attached"})
    if case == "replacement":
        folder.rename(home / "original")
        folder.mkdir(mode=0o700)
        f.write_bytes(b"other")
    with pytest.raises((ValueError, RuntimeError, jobremoval.Keep)):
        step("retain")
    assert store.job_resources(job.id) and f.exists() and backup.exists()


@pytest.mark.parametrize("case", ["ok", "backup", "changed", "wrong-task", "different", "extra", "time", "wrong-path", "late"])
def test_verified_single_download_with_independent_copy(build, monkeypatch, case):
    store, call, _ = build
    step, job, folder, f, backup, start, end = setup_folder(build, monkeypatch, "owned")
    if not hasattr(f.stat(), "st_birthtime"):
        pytest.skip("requires birth time")
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fake/opencode")
    monkeypatch.setattr("jwu.opencode_cleanup.check_sessions", lambda *a, **kw: None)
    key = "SYN-2" if case == "wrong-task" else job.task_key
    item = dict(id="17", key=key, workspace="work", filename=f.name, path=str(f), bytes=f.stat().st_size)
    data = dict(downloaded=[item], attachments=[dict(id="17", filename=f.name, size=f.stat().st_size)],
                key=key, dest=str(folder))
    args = dict(download=True, key=key, workspace="work", dest=str(folder))
    if case == "wrong-path":
        args["dest"] = "/other"
    meta = dict(truncated=False, toolCalls=[dict(tool="jwu.jwu_attachments", input=args, status="completed")])
    state = dict(status="completed", metadata=meta, content=[dict(type="text", text=json.dumps(data))])
    timing = dict(ran=start, completed=end - (1000 if case == "time" else 0))
    event = dict(type="assistant", agent="build",
                 content=[dict(type="tool", name="execute", state=state, time=timing)])
    monkeypatch.setattr(opencode_log, "_message", lambda *args: event)
    if case == "changed":
        f.write_bytes(b"new")
    if case == "different":
        backup.write_bytes(b"another")
    if case == "extra":
        (folder / "keep").touch()
    def verify(**kw):
        return step("verified", backup_file=str(f if case == "backup" else backup), source_message="msg_input", **kw)
    if case not in ("ok", "late"):
        with pytest.raises((ValueError, RuntimeError, jobremoval.Keep)):
            verify()
        assert f.exists() and backup.exists() and store.job_resources(job.id)
        return
    preview = verify()
    assert preview["files"] == [f.name] and preview["remove_directory"] and not preview["held_count"]
    if case == "late":
        backup.write_bytes(b"changed")
        with pytest.raises(ValueError):
            verify(dry_run=False, preview_token=preview["preview_token"])
        assert f.exists()
        return
    assert verify(dry_run=False, preview_token=preview["preview_token"])["needs_reconcile"]
    assert not folder.exists() and backup.read_bytes() == b"fixture"
    plan = step("next")
    assert plan["action"] == "reconcile"
    assert step("reconcile", dry_run=False, preview_token=plan["preview_token"])["complete"]
