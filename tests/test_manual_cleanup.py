"""Only synthetic Docker resources, temporary Git checkouts and a simulated owner form."""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu import mcp_server as mcp
from jwu.core import cleanup_instructions, job_access, jobcleanup, jobspace, manual_cleanup
from jwu.core.store import Store
from tests.test_docker_purge import Stand
from tests.test_job_worktree_remove import checkout


SID = "ses_cleanup"
CALLER = job_access.session_key("opencode", SID)


def designate(store):
    store.set_meta(cleanup_instructions.CHAT_KEY, json.dumps({"id": SID}))


@pytest.fixture
def legacy(tmp_path, monkeypatch, request):
    docker = Stand()
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
    with Store(tmp_path / "db") as store:
        designate(store)
        job = store.create_job("legacy")
        now = lambda: datetime.now(timezone.utc).isoformat()
        docker.labels[jobspace.LABEL] = str(job.uid)
        docker.volume["CreatedAt"] = now()
        docker.container.update(Created=now(), Mounts=[dict(Type="volume", Name="data", Driver="local", Source="/srv/data")])
        docker.peers[docker.peer_id] = docker.container
        with store.job_write():
            for kind, ref in (("container", docker.peer_id), ("volume", "data")):
                store._insert_job_resource(job.uid, kind, ref, {})
        mode = getattr(request, "param", None)
        if mode:
            store.add_job_resource(job.id, "port", "22999", {"relation":"owned","name":"fixture"})
        if mode == "assigned":
            store.reopen_job(job.id, session=CALLER, lifecycle_token=job.lifecycle_token, assign_current=True)
            job = store.get_job(job.id)
        store.close_job(job.id, lifecycle_token=job.lifecycle_token, session=job.assigned_session)
        job = store.get_job(job.id)

        def runner(cmd):
            args = cmd[3:]
            if args[:2] == ["container", "rm"]:
                docker.peers.pop(args[2])
            if args[:3] == ["container", "ls", "--all"]:
                return 0, "\n".join(cid+" worker" for cid in docker.peers)
            if args[:2] == ["volume", "ls"]:
                return 0, "" if ["volume", "rm", "data"] in docker.mutations else "data"
            return docker(cmd)
        monkeypatch.setattr(jobcleanup, "_run", runner)
        yield store, job, docker


@pytest.mark.parametrize("case", ["success", "wrong-label", "wrong-time", "shared", "caller", "stale", "changed"])
def test_manual_only_verified_objects(legacy, case):
    store, job, docker = legacy
    args = store, job.id, job.lifecycle_token, CALLER
    if case == "caller":
        with pytest.raises(PermissionError):
            manual_cleanup.run(store, job.id, job.lifecycle_token, "other", check_paths=None)
        return
    if case == "shared":
        docker.add_peer()["Mounts"] = list(docker.container["Mounts"])
    if case == "wrong-label":
        docker.labels[jobspace.LABEL] = "other"
    if case == "wrong-time":
        docker.volume["CreatedAt"] = "2000-01-01T00:00:00Z"
    if case in ("wrong-label", "wrong-time", "shared"):
        with pytest.raises(ValueError):
            manual_cleanup.run(*args, check_paths=None)
        assert not docker.mutations
        return
    plan = manual_cleanup.run(*args, check_paths=None)
    assert not docker.mutations and "secret" not in str(plan)
    assert [r["meta"] for r in store.job_resources(job.id)] == [{}, {}]
    if case == "stale":
        store.set_meta(cleanup_instructions.CHAT_KEY, '{"id":"ses_other"}')
    if case == "changed":
        docker.volume["CreatedAt"] = datetime.now(timezone.utc).isoformat()
    if case != "success":
        with pytest.raises((PermissionError, ValueError)):
            manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
        assert not docker.mutations
        return
    result = manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
    assert result["complete"] and not store.job_resources(job.id)
    assert docker.mutations == [["container", "rm", docker.peer_id], ["volume", "rm", "data"]]
    with pytest.raises(ValueError):
        manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])


@pytest.mark.parametrize("via", ["manual", "auto"])
def test_interrupted_docker_requires_new_preview_and_preserves_recreated_volume(legacy, via):
    store, job, docker = legacy
    args = store, job.id, job.lifecycle_token, CALLER
    plan = manual_cleanup.run(*args, check_paths=None)
    docker.fail = True
    with pytest.raises(ValueError):
        manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
    assert docker.mutations == [["container", "rm", docker.peer_id]]
    docker.fail = False
    if via == "auto":
        from jwu.core import cleanup_recovery
        docker.volume["Mountpoint"] = "/different"
        store.reopen_job(job.id, session="new", lifecycle_token=job.lifecycle_token, assign_current=True)
        with job_access.actor("new", job.lifecycle_token):
            result = cleanup_recovery.auto(store, job.id, "new", cleanup_recovery.scope(store, job), dry_run=False)
        assert not result["complete"] and len(docker.mutations) == 1
        assert any(row["kind"] == "volume" for row in store.job_resources(job.id))
        return
    with pytest.raises(ValueError):
        manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
    recovery = manual_cleanup.run(*args, check_paths=None)
    assert recovery["planned"][0]["action"] == "unregister"
    manual_cleanup.run(*args, check_paths=None, approved_token=recovery["preview_token"])
    volume = manual_cleanup.run(*args, check_paths=None)
    docker.volume["Mountpoint"] = "/different"
    with pytest.raises(ValueError):
        manual_cleanup.run(*args, check_paths=None, approved_token=volume["preview_token"])
    assert len(docker.mutations) == 1 and len(store.job_resources(job.id)) == 1


@pytest.mark.parametrize("legacy", ["manual", "assigned"], indirect=True)
def test_mixed_legacy_registry_can_continue_after_assignment(legacy):
    store, job, docker = legacy
    args = store, job.id, job.lifecycle_token, CALLER
    with job_access.actor(CALLER, job.lifecycle_token):
        if not job.assigned_key:
            first = manual_cleanup.run(*args, check_paths=None)
            assert first["access_only"]
            manual_cleanup.run(*args, check_paths=None, approved_token=first["preview_token"])
        plan = manual_cleanup.run(*args, check_paths=None)
        result = manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
        assert len(result["removed"]) == 2
    assert job_access.cleanup_session(store, store.get_job(job.id)) == CALLER
    assert [r["kind"] for r in store.job_resources(job.id)] == ["port"]


@pytest.mark.parametrize("answer", ["accept", "decline", "unsupported"])
def test_owner_form_is_required(legacy, monkeypatch, answer):
    store, job, docker = legacy
    async def elicit(message, schema):
        assert "data" in message and docker.peer_id in message and "secret" not in message
        return SimpleNamespace(action=answer, data=schema(approve=answer == "accept"))
    ctx = SimpleNamespace(elicit=elicit, session=SimpleNamespace(check_client_capability=lambda _: answer!="unsupported"))
    monkeypatch.setattr(mcp.mcp, "get_context", lambda: ctx)
    monkeypatch.setattr(mcp, "_request_session_fields", lambda: {"ai.opencode/sessionID":SID})
    monkeypatch.setattr(mcp, "db_path", lambda: Path(store.path))
    args = dict(workspace="work", job_id=job.id, lifecycle_token=job.lifecycle_token, action="manual")
    plan = asyncio.run(mcp.jwu_closed_cleanup_step(**args))
    args.update(dry_run=False, preview_token=plan["preview_token"])
    if answer == "accept":
        assert asyncio.run(mcp.jwu_closed_cleanup_step(**args))["complete"]
    else:
        with pytest.raises(ValueError):
            asyncio.run(mcp.jwu_closed_cleanup_step(**args))
        assert not docker.mutations and all(not r["meta"] for r in store.job_resources(job.id))


@pytest.mark.parametrize("case", ["clean", "dirty", "assigned"])
def test_owner_only_clean_copy(checkout, case):
    store, repo, _, assigned, _, manual, tree = checkout
    designate(store)
    job = assigned if case == "assigned" else manual
    with job_access.actor("", ""):
        evidence = repo.parent / "evidence"
        evidence.mkdir()
        if case != "assigned":
            with store.job_write():
                store._insert_job_resource(job.uid, "path", str(evidence), {})
        store.close_job(job.id, session="owner" if case=="assigned" else "", lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    path = Path(tree["ref"])
    if case == "dirty":
        (path / "tracked").write_text("unpublished")
    with job_access.actor(CALLER, job.lifecycle_token):
        args = store, job.id, job.lifecycle_token, CALLER
        if case != "clean":
            with pytest.raises(ValueError):
                manual_cleanup.run(*args, check_paths=None)
            assert path.exists()
            return
        plan = manual_cleanup.run(*args, check_paths=None)
        result = manual_cleanup.run(*args, check_paths=None, approved_token=plan["preview_token"])
        assert result["removed"] == [tree["id"]] and not result["complete"]
        assert not path.exists() and evidence.is_dir() and (repo / "tracked").exists()
