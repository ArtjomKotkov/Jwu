"""Synthetic native MCP forms and transactional progress permissions."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

from jwu.core import plans
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "synthetic.db") as db:
        db.use_workspace(db.get_workspace_by_slug("work").id)
        for title in ("First", "Second"):
            plan = plans.create_plan(db, title)
            plans.add_step(db, plan.key, "Parent")
            plans.add_step(db, plan.key, "Child", key="1а", parent="1")
            plans.add_step(db, plan.key, "Owner", executor="owner")
        yield db


def test_permissions_and_rollback(store):
    ref = "PLAN-1/1а"
    digest = plans.view(store, "PLAN-1")["scope_digest"]
    offer = plans.progress_preview(store, ref, "a", expected_scope=digest)
    assert len(offer.available) == 2 and "Child" in offer.message

    def record(session="a", target=ref, workspace="work", status="doing", **kwargs):
        return plans.record_session_progress(store, target, session, workspace=workspace,
                                             expected_scope=digest, status=status, **kwargs)

    for args in ({}, {"session": "b"}, {"workspace": "other"}, {"target": "PLAN-2/1а"},
                 {"target": "PLAN-1/2"}, {"status": "done"}, {"status": "todo"}):
        with pytest.raises(plans.PlanError):
            record(**args, **({"approved": offer} if args else {}))
    assert plans.progress_preview(store, ref, "a", expected_scope=digest) == offer
    assert record(approved=offer)["step_position"] == 1
    with pytest.raises(plans.PlanError):
        record(session="b", status="review")
    with pytest.raises(plans.PlanError):
        record(target="PLAN-1/1")
    assert record(status="review")["status"] == "review"
    other = plans.progress_preview(store, "PLAN-1/1", "b", expected_scope=digest)
    assert len(other.available) == 1
    record(session="b", target="PLAN-1/1", approved=other)


@pytest.mark.parametrize("change", [dict(model="m"), dict(where="branch"), dict(est="2h")])
def test_edit_during_confirmation(store, change):
    ref = "PLAN-1/1а"
    digest = plans.view(store, "PLAN-1")["scope_digest"]
    offer = plans.progress_preview(store, ref, "a", expected_scope=digest)
    with Store(store.path) as editor:
        editor.use_workspace(store.workspace_id)
        plans.update_step(editor, ref, **change)
    for scope in (digest, plans.view(store, "PLAN-1")["scope_digest"]):
        with pytest.raises(plans.PlanError):
            plans.record_session_progress(store, ref, "a", workspace="work", expected_scope=scope,
                                          status="doing", approved=offer)
    assert plans.get_step(store, ref)[1].status == "todo"


def test_assigned_job_is_checked_before_offer_and_under_writer_lock(store):
    with store.job_write():
        job = store.create_assigned_job("demo", "a", "Synthetic")
    ref = "PLAN-1/1а"
    plans.update_step(store, ref, links={"jobs": [job.id]})
    digest = plans.view(store, "PLAN-1")["scope_digest"]
    with pytest.raises(ValueError, match="исполнителю"):
        plans.progress_preview(store, ref, "b", expected_scope=digest)
    offer = plans.progress_preview(store, ref, "a", expected_scope=digest)
    with store.job_write():
        store.conn.execute("UPDATE job_assignments SET session='b' WHERE job_id=?", (job.uid,))
    with pytest.raises(ValueError, match="исполнителю"):
        plans.record_session_progress(store, ref, "a", workspace="work", expected_scope=digest,
                                      status="doing", approved=offer)
    assert plans.get_step(store, ref)[1].status == "todo"
    approved = plans.progress_preview(store, ref, "b", expected_scope=digest)
    plans.record_session_progress(store, ref, "b", workspace="work", expected_scope=digest,
                                  status="doing", approved=approved)
    for access in ("reassign", "revoke"):
        with pytest.raises(ValueError, match="исполнителю"):
            plans.progress_preview(store, ref, "a", expected_scope=digest, access=access)


@pytest.mark.parametrize("linked", [True, False])
def test_local_plan_continues_across_sessions_but_remembers_revocation(store, linked):
    ref = "PLAN-1/1а"
    if linked:
        with store.job_write():
            job = store.create_assigned_job("demo", "a", "Synthetic")
        plans.update_step(store, ref, links={"jobs": [job.id]})
    options = dict(expected_scope=plans.view(store, "PLAN-1")["scope_digest"], local=True)
    def preview(who, access=""):
        return plans.progress_preview(store, ref, who, access=access, **options)
    def record(who, **kw):
        return plans.record_session_progress(store, ref, who, workspace="work", **options, **kw)
    record("a", status="doing", approved=preview("a"))
    if linked:
        store.reopen_job(job.id, session="b", lifecycle_token=job.lifecycle_token, assign_current=True)
    assert preview("b") is None
    record("b", status="review")
    if linked:
        store.close_job(job.id, session="b", lifecycle_token=store.get_job(job.id).lifecycle_token)
    assert preview("c") is None
    record("c", approved=preview("c", "revoke"))
    assert preview("b").available[0][2] and not preview("b").legacy_approval
    with pytest.raises(plans.PlanError):
        record("b", status="done")


def test_legacy_approval_requires_same_scope(store):
    with store.job_write():
        job = store.create_assigned_job("demo", "a", "Synthetic")
    ref = "PLAN-1/1а"
    plans.update_step(store, ref, links={"jobs": [job.id]})
    scope = plans.view(store, "PLAN-1")["scope_digest"]
    offer = plans.progress_preview(store, ref, "a", expected_scope=scope)
    plans.record_session_progress(store, ref, "a", workspace="work", expected_scope=scope,
                                  status="doing", approved=offer)
    for caller in ["b", "c"]:
        store.reopen_job(job.id, session=caller, lifecycle_token=store.get_job(job.id).lifecycle_token,
                         assign_current=True)
    assert plans.progress_preview(store, ref, "c", expected_scope=scope, local=True) is None
    store.close_job(job.id, session="c", lifecycle_token=store.get_job(job.id).lifecycle_token)
    assert plans.progress_preview(store, ref, "c", expected_scope=scope, local=True) is None
    plans.update_step(store, ref, detail="new requirements")
    new = plans.view(store, "PLAN-1")["scope_digest"]
    assert not plans.progress_preview(store, ref, "b", expected_scope=new, local=True).legacy_approval


def test_transfer_rechecks_owner_and_last_decision(store):
    ref = "PLAN-1/1а"
    digest = plans.view(store, "PLAN-1")["scope_digest"]

    def preview(session, access="reassign"):
        return plans.progress_preview(store, ref, session, expected_scope=digest, access=access)

    def apply(session, approved=None, **changes):
        return plans.record_session_progress(store, ref, session, workspace="work", expected_scope=digest,
                                             approved=approved, **changes)

    apply("a", preview("a", ""), status="doing")
    stale = preview("c")
    transfer = preview("b")
    with pytest.raises(plans.PlanError):
        apply("b", transfer, status="review")
    with pytest.raises(plans.PlanError):
        apply("c", transfer)
    assert apply("b", transfer)["status"] == "doing"
    with pytest.raises(plans.PlanError):
        apply("a", status="review")
    with pytest.raises(plans.PlanError):
        apply("c", stale)
    apply("a", preview("a"))
    with pytest.raises(plans.PlanError):
        apply("c", stale)  # A → B → A must also invalidate the original offer.
    apply("c", preview("c", "revoke"))
    for session in ("a", "c"):
        with pytest.raises(plans.PlanError):
            apply(session, status="review")
    assert apply("c", preview("c", ""), status="review")["status"] == "review"


@pytest.mark.parametrize("busy_status", ["doing", "review"])
def test_doing_rechecks_busy_files_after_confirmation(store, busy_status):
    target, other = "PLAN-1/1а", "PLAN-2/1а"
    for ref in (target, other):
        plans.update_step(store, ref, links={"files": ["common.py"]})
    digest = plans.view(store, "PLAN-1")["scope_digest"]
    offer = plans.progress_preview(store, target, "a", expected_scope=digest)
    assert target in [item["step"] for item in plans.next_steps(store, "PLAN-1")]
    with Store(store.path) as second:
        second.use_workspace(store.workspace_id)
        plans.update_step(second, other, status=busy_status)
    assert target not in [item["step"] for item in plans.next_steps(store, "PLAN-1")]
    with pytest.raises(plans.PlanError, match="common.py"):
        plans.record_session_progress(store, target, "a", workspace="work", expected_scope=digest,
                                      status="doing", approved=offer)
    assert plans.progress_preview(store, target, "a", expected_scope=digest) == offer
    with pytest.raises(plans.PlanError, match="common.py"):
        plans.update_step(store, target, status="doing", force=True)
    plans.update_step(store, other, status="doing")  # No self-conflict.
    plans.update_step(store, other, status="todo")
    plans.update_step(store, target, status="doing")


@pytest.mark.parametrize("forms", [False, True])
def test_shared_mcp_permissions(tmp_path, forms):
    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env.update(HOME=str(tmp_path), XDG_CONFIG_HOME=str(tmp_path / "cfg"), XDG_DATA_HOME=str(tmp_path / "data"),
               JWU_MCP_SHARED="1", JWU_TOOLSTATS="0", PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    server = StdioServerParameters(command=sys.executable, env=env,
                                   args=["-B", str(Path(__file__).with_name("test_mcp_board_sessions.py")), "serve"])
    messages = []

    async def answer(ctx, params):
        messages.append(params.message)
        if len(messages) in (1, 3):
            return types.ElicitResult(action="cancel")
        if len(messages) > 3:
            return types.ElicitResult(action="accept", content={"approve": True})
        return types.ElicitResult(action="accept", content={"approve": True, "include_listed": True})

    async def run():
        async with stdio_client(server) as streams:
            async with ClientSession(*streams, elicitation_callback=answer if forms else None) as client:
                await client.initialize()

                async def call(tool, who="ses_test", **kwargs):
                    return await client.call_tool("jwu_plan" + tool, dict(workspace="work", **kwargs),
                                                  meta={"ai.opencode/sessionID": who} if who else None)

                assert not (await call("_create", title="Synthetic")).isError
                for key in ("1", "2"):
                    assert not (await call("_step_add", plan="PLAN-1", key=key, title="Test " + key)).isError
                response = await call("", key="PLAN-1")
                assert not response.isError, response.content
                view = response.structuredContent or json.loads(response.content[0].text)
                args = dict(step="PLAN-1/1", expected_scope=view["scope_digest"], status="doing")
                assert (await call("_progress", who=None, **args)).isError
                assert (await call("_step", **args)).isError
                assert (await call("_progress", **args)).isError
                if not forms:
                    assert not messages
                    return
                result = await call("_progress", **args)
                assert not result.isError, result.content
                assert len(messages) == 2 and "Test 2" in messages[0]
                args["step"] = "PLAN-1/2"
                assert (await call("_progress", who="ses_other", **args)).isError
                assert not (await call("_progress", **args)).isError
                assert len(messages) == 2
                del args["status"]
                assert (await call("_progress", who="ses_other", access="reassign", status="review", **args)).isError
                assert (await call("_progress", who="ses_other", access="reassign", **args)).isError
                assert "Отозвать" in messages[-1] and "Test 1" not in messages[-1]
                assert (await call("_progress", who="ses_other", status="review", **args)).isError
                assert not (await call("_progress", who="ses_other", access="reassign", **args)).isError
                assert (await call("_progress", status="review", **args)).isError
                assert not (await call("_progress", who="ses_other", status="review", **args)).isError
                assert not (await call("_progress", access="revoke", **args)).isError
                assert len(messages) == 5
                args["step"] = "PLAN-1/1"
                assert not (await call("_progress", status="review", **args)).isError
                assert len(messages) == 5

    asyncio.run(run())
