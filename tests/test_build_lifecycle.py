"""A Build chat starts and cleans its own job, including recovery of older direct starts."""
import asyncio
from datetime import datetime
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from jwu import mcp_server as mcp, opencode_log
from jwu.core import (cleanup_recovery, closed_cleanup, job_access, jobcleanup, jobspace,
                      manual_cleanup, path_purge, resource_inventory)
from jwu.core.store import Store
from tests.test_compose_purge import Client
from tests.test_compose_stop import Docker
from tests.test_job_worktree_remove import checkout


@pytest.fixture
def build(tmp_path, monkeypatch):
    home = tmp_path.resolve()
    monkeypatch.setattr(mcp, "db_path", lambda: home / "db")
    monkeypatch.setattr(mcp, "_base_store", None)
    monkeypatch.setattr(mcp, "_stores", {})
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.delenv("JWU_OPENCODE_CLI", raising=False)
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    monkeypatch.setattr(path_purge, "_roots", lambda: (home,))
    with Store(home / "db") as store:
        def call(fn, *, sid="ses_build", **kw):
            meta = {"ai.opencode/sessionID": sid} if sid else {}
            monkeypatch.setattr(mcp, "_request_session_fields", lambda: meta)
            return asyncio.run(fn(workspace="work", **kw))
        yield store, call, home


def test_direct_build_owns_whole_cycle(build):
    store, call, home = build
    with pytest.raises(ValueError):
        call(mcp.jwu_job_start, sid="", task_key="APP-1")
    assert not store.list_jobs()
    start = call(mcp.jwu_job_start, task_key="APP-1")
    assert start["assignment"] == "assigned"
    args = dict(job_id=start["id"], lifecycle_token=start["lifecycle_token"])
    assert call(mcp.jwu_job_inspect, job_id=start["id"])["executor_state"] == "mine"
    with pytest.raises(ValueError):
        call(mcp.jwu_job_add, **args, sid="ses_other", text="foreign")
    output = call(mcp.jwu_job_resource, **args, kind="path", ref=str(home), relation="owned",
                  scratch="allocate", files=["run.log"])
    path = Path(output["ref"])
    (path / "run.log").write_text("result")
    call(mcp.jwu_job_add, **args, text="test", kind="test-pass")
    call(mcp.jwu_job_close, **args, summary="done")
    state = call(mcp.jwu_job_resources, job_id=start["id"])
    assert state["cleanup_access"] == "assigned" and state["items"][0]["meta"]["sealed"]
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step, **args)
    args.update(lifecycle_token=store.get_job(start["id"]).lifecycle_token, action="auto",
                dry_run=False, expected_scope=state["cleanup_scope"])
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step, **args, sid="ses_other")
    assert path.exists() and call(mcp.jwu_closed_cleanup_step, **args)["complete"]
    assert not path.exists()


def test_isolated_run_cleanup_on_failure_and_success(build):
    store, call, home = build
    start = call(mcp.jwu_job_start, title="checks")
    args = dict(job_id=start["id"], lifecycle_token=start["lifecycle_token"])
    for code in (1, 0):
        output = call(mcp.jwu_job_resource, **args, kind="path", ref=str(home), relation="owned", scratch="allocate")
        root = Path(output["ref"])
        run = subprocess.run([sys.executable, "-IB", "-c",
            "from tempfile import TemporaryDirectory\nfrom pathlib import Path\n"
            "with TemporaryDirectory() as tmp:\n print(Path(tmp).parent)\n"
            " for i in range(200): (Path(tmp)/str(i)).touch()\n"
            f" raise SystemExit({code})"], env=dict(os.environ, **output["env"]), capture_output=True, text=True)
        assert run.returncode == code and run.stdout.strip() == str(root)
        assert not list(root.iterdir()) and len(store.job_resources(start["id"])) == 1
        call(mcp.jwu_job_add, **args, text="run", kind="test-fail" if code else "test-pass")
    call(mcp.jwu_job_close, **args, summary="complete")
    state = call(mcp.jwu_job_resources, job_id=start["id"])
    args["lifecycle_token"] = store.get_job(start["id"]).lifecycle_token
    assert call(mcp.jwu_closed_cleanup_step, **args, action="auto", dry_run=False,
                expected_scope=state["cleanup_scope"])["complete"]
    assert not root.exists()


def test_existing_active_manual_assignment_needs_no_form(build, monkeypatch):
    store, call, _ = build
    job = store.create_job("OLD-1")
    args = dict(job_id=job.id, lifecycle_token=job.lifecycle_token, assign_current=True)
    monkeypatch.setattr(mcp, "_confirm_job", lambda *a: pytest.fail("unexpected form"))
    assert call(mcp.jwu_job_reopen, **args)["assigned"]
    state = call(mcp.jwu_job_inspect, job_id=job.id)
    assert state["executor_state"] == "mine" and state["lifecycle_token"] != job.lifecycle_token
    with pytest.raises(ValueError):
        call(mcp.jwu_job_reopen, sid="ses_else", **args)


@pytest.mark.parametrize("initial", ["active", "manual", "paused", "cancelled"])
def test_continue_in_any_chat_without_previous_session(build, monkeypatch, initial):
    store, call, _ = build
    monkeypatch.setattr(mcp, "_confirm_job", lambda *a: pytest.fail("unexpected form"))
    n = (store.create_job("OLD-1").id if initial == "manual" else
         call(mcp.jwu_job_start, title="fixture", sid="ses_gone")["id"])
    job = store.get_job(n)
    if initial in ("paused", "cancelled"):
        store.transition_job(n, initial, session=job.assigned_session, lifecycle_token=job.lifecycle_token)
    for sid in ("ses_b", "ses_c", "ses_gone"):
        before = store.get_job(n)
        call(mcp.jwu_job_inspect, sid=sid, job_id=n)
        assert store.get_job(n) == before
        opts = dict(job_id=n, sid=sid, lifecycle_token=before.lifecycle_token, assign_current=True)
        assert call(mcp.jwu_job_reopen, **opts)["assigned"]
        active = store.get_job(n)
        assert active.uid == job.uid and active.records[:len(before.records)] == before.records
        assert active.status == "active" and active.assigned_session == job_access.session_key("opencode", sid)
        call(mcp.jwu_job_reopen, **opts)
        assert store.get_job(n) == active
        call(mcp.jwu_job_add, job_id=n, sid=sid, text="continued", lifecycle_token=active.lifecycle_token)
    call(mcp.jwu_job_close, job_id=n, sid="ses_gone", summary="done", lifecycle_token=active.lifecycle_token)
    closed = store.get_job(n)
    for sid in ("ses_b", "ses_c", "ses_gone"):
        res = call(mcp.jwu_job_reopen, job_id=n, sid=sid, lifecycle_token=closed.lifecycle_token, assign_current=True)
        assert res["was"] == "done" and store.get_job(n).status == "done"
        assert call(mcp.jwu_job_resources, job_id=n, sid=sid)["cleanup_executor"] == "mine"
        assert call(mcp.jwu_closed_cleanup_step, job_id=n, sid=sid, lifecycle_token=closed.lifecycle_token,
                    action="auto")["complete"]


def test_three_builds_share_one_run_and_finish_cleanup(build):
    store, call, home = build
    n = call(mcp.jwu_job_start, title="one job")["id"]
    args = dict(job_id=n, lifecycle_token=store.get_job(n).lifecycle_token)
    folder = None
    for sid in ("ses_build", "ses_second", "ses_third", "ses_build"):
        call(mcp.jwu_job_reopen, sid=sid, assign_current=True, **args)
        args["lifecycle_token"] = store.get_job(n).lifecycle_token
        run = call(mcp.jwu_job_resource, **args, sid=sid, kind="path", relation="owned",
                   ref=str(home), scratch="allocate", files=["run.log"] if folder is None else [])
        if folder is None:
            folder = Path(run["ref"])
            (folder / "run.log").write_text("result")
        assert Path(run["ref"]) == folder and (folder / "run.log").read_text() == "result"
    call(mcp.jwu_job_reopen, sid="ses_second", assign_current=True, **args)
    args["lifecycle_token"] = store.get_job(n).lifecycle_token
    call(mcp.jwu_job_add, sid="ses_second", kind="test-pass", text="run passed", **args)
    call(mcp.jwu_job_close, sid="ses_second", summary="finished", request_cleanup=True, **args)
    args["lifecycle_token"] = store.get_job(n).lifecycle_token
    call(mcp.jwu_job_reopen, sid="ses_third", assign_current=True, **args)
    inv = call(mcp.jwu_job_resources, job_id=n, sid="ses_third")
    assert call(mcp.jwu_closed_cleanup_step, sid="ses_third", **args, action="auto", dry_run=False,
                expected_scope=inv["cleanup_scope"])["complete"]
    assert not folder.exists() and store.get_job(n).status == "done"


def legacy_messages(job, previous):
    def event(name, stamp, inputs):
        ms = int(datetime.fromisoformat(stamp).timestamp()*1000)
        record = dict(tool="jwu." + name, status="completed", input=dict(workspace="work", **inputs))
        return dict(type="assistant", agent="build", content=[
            dict(type="tool", name="execute", time=dict(ran=ms, completed=ms+1),
                 state=dict(status="completed", metadata=dict(toolCalls=[record])))])
    created = event("jwu_job_start", job.created_at, dict(task_key=job.task_key))
    created["content"][0]["state"]["metadata"]["toolCalls"][0]["result"] = dict(
        workspace="work",id=job.id,lifecycle_token=previous)
    return {"msg_start":created,
            "msg_close":event("jwu_job_close", job.records[-1].ts,
                              dict(job_id=job.id, summary="done", lifecycle_token=previous))}


@pytest.mark.parametrize("case", ["ok", "wrong-generation", "wrong-job", "wrong-workspace", "replay",
                                  "already-closed", "missing-result", "wrong-scope"])
def test_historical_start_and_close(build, monkeypatch, case):
    store, call, home = build
    old = store.create_job("OLD-1")
    store.add_job_resource(old.id, "path", str(home / "gone"), {"relation":"owned"})
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    messages = legacy_messages(job, old.lifecycle_token)
    event = messages["msg_close"]["content"][0]
    if case != "missing-result":
        response = dict(ok=True,job_id=job.id,closed=True,context_notes=[job.task_key],cleanup=None,workspace="work")
        if case == "already-closed":
            response.update(already_closed=True,context_notes=[])
        event["state"]["metadata"]["toolCalls"][0]["result"] = response
    inputs = event["state"]["metadata"]["toolCalls"][0]["input"]
    if case == "wrong-generation":
        inputs["lifecycle_token"] = job.lifecycle_token
    if case == "wrong-job":
        inputs["job_id"] += 1
    if case == "wrong-workspace":
        inputs["workspace"] = "other"
    if case == "replay":
        event["time"]["ran"] += 5000
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fake/opencode")
    monkeypatch.setattr(opencode_log, "_message", lambda cli, sid, mid: messages[mid])
    from jwu import opencode_cleanup
    monkeypatch.setattr(opencode_cleanup, "check_sessions", lambda *args, **kw: None)
    scope = cleanup_recovery.scope(store, job)
    args = dict(job_id=job.id, lifecycle_token=job.lifecycle_token, action="auto",
                expected_scope=scope if case!="wrong-scope" else "stale", source_messages=list(messages))
    if case != "ok":
        if case == "missing-result":
            assert call(mcp.jwu_closed_cleanup_step, **args, dry_run=False)["owner_review"]
        else:
            with pytest.raises(ValueError):
                call(mcp.jwu_closed_cleanup_step, **args, dry_run=False)
        assert not job_access.cleanup_session(store, job) and store.job_resources(job.id)
        return
    assert call(mcp.jwu_closed_cleanup_step, **args)["verified"]
    assert not job_access.cleanup_session(store, job)
    assert call(mcp.jwu_closed_cleanup_step, **args, dry_run=False)["complete"]
    assert store.get_job(job.id).assignment == "manual"
    with pytest.raises(ValueError, match="исходным реестром"):
        call(mcp.jwu_closed_cleanup_step,job_id=job.id,lifecycle_token=job.lifecycle_token,
             action="log",log_ref="/tmp/test.log",source_message="msg_x",result_message="msg_y")
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step, job_id=job.id, lifecycle_token=job.lifecycle_token, sid="ses_else")


def test_original_chat_consent_and_registry_change(build, monkeypatch):
    store, call, home = build
    old = store.create_job("OLD-1")
    store.add_job_resource(old.id, "path", str(home / "gone"), {"relation":"owned"})
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    job = store.get_job(old.id)
    seen = []
    async def elicit(message, schema):
        seen.append(message)
        return SimpleNamespace(action="accept", data=schema(approve=True))
    ctx = SimpleNamespace(elicit=elicit, session=SimpleNamespace(check_client_capability=lambda _:True))
    monkeypatch.setattr(mcp.mcp, "get_context", lambda:ctx)
    args = dict(job_id=job.id, lifecycle_token=job.lifecycle_token, action="manual")
    preview = call(mcp.jwu_closed_cleanup_step, **args)
    assert preview["access_only"] and not seen
    result = call(mcp.jwu_closed_cleanup_step, **args, dry_run=False, preview_token=preview["preview_token"])
    assert result["restored"] and not seen and store.job_resources(job.id)
    with store.job_write():
        store.conn.execute("UPDATE job_resources SET ref=? WHERE job_id=?", (str(home / "unexpected"), job.uid))
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step, job_id=job.id, lifecycle_token=job.lifecycle_token)


def test_manual_job_continues_in_new_chat_without_history_or_form(build, monkeypatch):
    store, call, home = build
    old = store.create_job("OLD-1")
    store.add_job_resource(old.id, "path", str(home / "gone"), {"relation": "owned"})
    store.close_job(old.id, summary="done", lifecycle_token=old.lifecycle_token)
    args = dict(job_id=old.id, lifecycle_token=store.get_job(old.id).lifecycle_token, sid="ses_new")
    monkeypatch.setattr(opencode_log, "_message", lambda *a: pytest.fail("unexpected history"))
    monkeypatch.setattr(mcp, "_confirm_job", lambda *a: pytest.fail("unexpected menu"))
    call(mcp.jwu_job_reopen, **args, assign_current=True)
    inv = call(mcp.jwu_job_resources, job_id=old.id, sid="ses_new")
    assert inv["cleanup_executor"] == "mine"
    result = call(mcp.jwu_closed_cleanup_step, **args, action="auto", dry_run=False,
                  expected_scope=inv["cleanup_scope"])
    assert result["complete"] and not store.job_resources(old.id)


def test_mixed_registry_releases_only_owned_port(build):
    store, _, home = build
    caller = job_access.session_key("opencode","ses_work")
    job = store.create_job("OLD-1")
    port = next(p for p in range(22774,22874) if jobspace._port_free(p))
    store.add_job_resource(job.id,"port",str(port),dict(name="web",relation="owned"))
    keep = store.add_job_resource(job.id,"path",str(home/"attached"),dict(relation="attached"))
    store.close_job(job.id,summary="done",lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    with job_access.actor(caller,job.lifecycle_token):
        plan = manual_cleanup.run(store,job.id,job.lifecycle_token,caller,check_paths=None)
        assert [r["kind"] for r in plan["planned"]] == ["port"]
        manual_cleanup.run(store,job.id,job.lifecycle_token,caller,check_paths=None,approved_token=plan["preview_token"])
        result = cleanup_recovery.auto(store,job.id,caller,cleanup_recovery.scope(store,job),dry_run=False)
        assert not result["complete"] and result["remaining"] == [keep]


def test_unknown_external_path_does_not_trap_restored_checkout(checkout,monkeypatch):
    store,repo,_,_,_,manual,tree = checkout
    caller = job_access.session_key("opencode","ses_old")
    monkeypatch.setattr(jobcleanup,"_docker_unconfigured",lambda:True)
    external = repo.parent/"unclassified"
    external.mkdir()
    with job_access.actor("",""):
        keep = store.add_job_resource(manual.id,"path",str(external))
        port = next(p for p in range(22774,22874) if jobspace._port_free(p))
        store.add_job_resource(manual.id,"port",str(port),dict(name="web",relation="owned"))
        store.close_job(manual.id,summary="done",lifecycle_token=manual.lifecycle_token)
    job = store.get_job(manual.id)
    with job_access.actor(caller,job.lifecycle_token):
        plan = manual_cleanup.run(store,job.id,job.lifecycle_token,caller,check_paths=None)
        assert [r["kind"] for r in plan["planned"]] == ["worktree","port"]
        manual_cleanup.run(store,job.id,job.lifecycle_token,caller,check_paths=None,approved_token=plan["preview_token"])
        result = cleanup_recovery.auto(store,job.id,caller,cleanup_recovery.scope(store,job),dry_run=False)
        if "review" in result:
            p = result["review"]
            assert p["planned"][0]["resource_id"] == tree["id"]
            result = cleanup_recovery.follow(store,job.id,caller,p["order"],p["expected_scope"],
                                              preview_token=p["preview_token"],dry_run=False)
        assert result["remaining"] == [keep] and external.exists() and not Path(tree["ref"]).exists()


def test_helper_event_checked_before_write_and_audit_failure_does_not_replay(build, monkeypatch):
    from jwu import opencode_cleanup
    store, call, home = build
    start = call(mcp.jwu_job_start,task_key="APP-3")
    args = dict(job_id=start["id"],lifecycle_token=start["lifecycle_token"])
    call(mcp.jwu_job_resource,**args,kind="path",relation="owned",scratch="allocate",ref=str(home))
    call(mcp.jwu_job_close,**args,summary="done")
    job = store.get_job(start["id"])
    args.update(lifecycle_token=job.lifecycle_token,expected_scope=cleanup_recovery.scope(store,job),
                cleaner_message="msg_event",dry_run=False,action="auto")
    monkeypatch.setattr(opencode_cleanup,"cleaner_result",lambda *a:0)
    with pytest.raises(ValueError):
        call(mcp.jwu_closed_cleanup_step,**args)
    assert store.job_resources(job.id)
    monkeypatch.setattr(opencode_cleanup,"cleaner_result",lambda *a:int(datetime.now().timestamp()*1000))
    def fail(*args):
        raise RuntimeError("interrupted audit")
    monkeypatch.setattr(cleanup_recovery,"record_helper",fail)
    result = call(mcp.jwu_closed_cleanup_step,**args)
    assert result["complete"] and not result["helper_recorded"] and not store.job_resources(job.id)


def test_cleaner_requires_actual_inventory_of_same_job(monkeypatch):
    import json
    from jwu import opencode_cleanup
    monkeypatch.setenv("JWU_OPENCODE_CLI","/fixture/opencode")
    event = dict(type="synthetic",time=dict(created=30),
                 metadata=dict(source="subagent",agent="jwu-job-cleaner",state="completed",childID="ses_child"))
    monkeypatch.setattr(opencode_log,"_message",lambda *args:event)
    probe = dict(type="tool",name="jwu_jwu_job_resources",time=dict(completed=20),
                 state=dict(status="completed",input=dict(workspace="work",job_id=1)))
    monkeypatch.setattr(opencode_cleanup.bounded_process,"run",
                        lambda *a,**kw:(0,json.dumps({"data":[{"content":[probe]}]}).encode(),b""))
    args = "ses_build",job_access.session_key("opencode","ses_build"),"msg_complete","work"
    assert opencode_cleanup.cleaner_result(*args,1) == 30
    with pytest.raises(ValueError):
        opencode_cleanup.cleaner_result(*args,2)


@pytest.mark.parametrize("anchor", ["feature","title"])
def test_history_non_issue_anchor(monkeypatch,anchor):
    from jwu.opencode_cleanup import job_history
    job = SimpleNamespace(id=1,task_key="",title="local",feature_id=3 if anchor=="feature" else None,
                          feature_key="HOME-3",created_at="2026-01-01T00:00:00+00:00",
                          records=[SimpleNamespace(kind="summary",ts="2026-01-02T00:00:00+00:00",text="done")])
    messages = legacy_messages(job,"old")
    start = messages["msg_start"]["content"][0]["state"]["metadata"]["toolCalls"][0]["input"]
    start["title"] = job.title
    if job.feature_id:
        start["feature"] = job.feature_key
    messages["msg_close"]["content"][0]["state"]["metadata"]["toolCalls"][0]["result"] = dict(
        ok=True,workspace="work",job_id=job.id,closed=True,context_notes=[])
    monkeypatch.setenv("JWU_OPENCODE_CLI","/fixture/opencode")
    monkeypatch.setattr(opencode_log,"_message",lambda cli,sid,mid:messages[mid])
    job_history("ses_build",job_access.session_key("opencode","ses_build"),"work",job,"old",list(messages))
    messages["msg_start"]["content"][0]["state"]["metadata"]["toolCalls"][0]["result"]["id"] += 1
    with pytest.raises(ValueError, match="старт"):
        job_history("ses_build",job_access.session_key("opencode","ses_build"),"work",job,"old",list(messages))


def test_legacy_compose_ports_path_and_checkout(checkout, monkeypatch):
    """Real SQLite and linked Git checkout. Only a simulated Docker daemon can receive writes."""
    store, repo, _, _, _, manual, tree = checkout
    root = Path(tree["ref"])
    caller = job_access.session_key("opencode", "ses_build")
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(path_purge, "_roots", lambda: (repo.parent,))
    monkeypatch.setattr(path_purge, "_idle", lambda p: None)
    folder = repo.parent / jobspace.compose_project(manual.uid)
    folder.mkdir(mode=0o700)
    override = folder / "override.yml"
    for f in (root / "compose.yml", root / "db.conf", override):
        f.write_text("fixture")
    docker = Docker(manual, root, override)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda p: docker.socket)
    client = Client(SimpleNamespace(docker=docker, job=manual))
    local = jobcleanup._run
    def runner(cmd):
        if cmd[0] == "git":
            return local(cmd)
        if cmd[3:5] == ["inspect","--type"]:
            return 0, "[]"
        if cmd[3:5] == ["container","ls"] and "--format" in cmd:
            return 0, ""
        return client(cmd)
    monkeypatch.setattr(jobcleanup, "_run", runner)
    with job_access.actor("", ""):
        jobspace.register_resource(store, manual.id, "path", str(folder), relation="owned")
        rid = jobspace.register_resource(store, manual.id, "compose", client.project, relation="owned", runner=runner)
        for port in ("22771","22772","22773"):
            store.add_job_resource(manual.id, "port", port, {"name":"fixture","relation":"owned"})
        store.close_job(manual.id, summary="done", lifecycle_token=manual.lifecycle_token)
    job = store.get_job(manual.id)
    scope = cleanup_recovery.scope(store, job)
    assert not resource_inventory.inventory(store,job)["advice"]["order"]
    assert cleanup_recovery.inspect_resource(store,job,rid)["state"] == "stopped"
    with job_access.actor(caller,job.lifecycle_token):
        with pytest.raises(ValueError):
            closed_cleanup.cleanup(store,job.id,caller)
        store.reopen_job(job.id, session=caller, lifecycle_token=job.lifecycle_token, assign_current=True,
                         expected_scope=scope)
        scope = cleanup_recovery.scope(store, job)
        assert resource_inventory.inventory(store,job)["advice"]["order"][0] == rid
        result = cleanup_recovery.auto(store,job.id,caller,scope,dry_run=False)
        assert client.removals and not result["complete"], result
        review = result["review"]
        assert review["planned"][0]["kind"] == "path"
        cleanup_recovery.follow(store, job.id, caller, review["order"], review["expected_scope"],
                                dry_run=False, preview_token=review["preview_token"])
        assert [r["kind"] for r in store.job_resources(job.id)] == ["worktree"], result
        assert not folder.exists() and (root / "db.conf").exists()
        result = cleanup_recovery.auto(store,job.id,caller,cleanup_recovery.scope(store,job),dry_run=False)
        assert "изменения кода" in str(result["blocked"])
        for f in (root / "compose.yml", root / "db.conf"):
            f.unlink()
        plan = closed_cleanup.cleanup(store,job.id,caller)
        assert plan["can_apply"], plan
        assert closed_cleanup.cleanup(store,job.id,caller,action=plan["action"],resource_id=tree["id"],
                                      dry_run=False,preview_token=plan["preview_token"])["complete"]
        assert not root.exists() and repo.is_dir()
