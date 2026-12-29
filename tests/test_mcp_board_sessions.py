"""Regression: one STDIO server handles the boards of multiple chats."""

import asyncio
import json
import os
import sqlite3
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def serve():
    from jwu import mcp_server as j
    from jwu.core import syncstate
    from jwu.core.store import Store
    from jwu.core.models import Issue

    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            raise AssertionError("Expected cached board")
    sys.addaudithook(offline)
    db = j.db_path()
    assert db.is_relative_to(Path.home())
    db.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / "db-path").write_text(str(db))
    with Store(db) as store:
        store.use_workspace(store.get_workspace_by_slug("work").id)
        run = store.start_sync_run(["mine"])
        store.save_issue_snapshot(run, Issue(key="DEMO-1", summary="Test", status="To Do"), ["mine"])
        store.finish_sync_run(run, {"tasks:mine": 1})
        syncstate.record(store, store.workspace_id)
    j.main()


def test_direct_start_through_shared_server(tmp_path):
    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env.update(HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), JWU_MCP_SHARED="1", JWU_TOOLSTATS="0",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

    async def run():
        server = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                first = {"ai.opencode/sessionID":"ses_build"}
                other = {"ai.opencode/sessionID":"ses_other"}
                async def call(name, meta=first, error=False, **kw):
                    result = await client.call_tool(name, dict(workspace="work", **kw), meta=meta)
                    assert result.isError == error, result.content
                    if not error:
                        return result.structuredContent or json.loads(result.content[0].text)
                await call("jwu_job_start", meta=None, error=True, title="no chat")
                start = await call("jwu_job_start", task_key="DEMO-1")
                assert start["assignment"] == "assigned"
                number = start["id"]
                assert (await call("jwu_job_inspect",job_id=number))["executor_state"] == "mine"
                assert (await call("jwu_job_inspect",meta=other,job_id=number))["executor_state"] == "other"
                args = dict(job_id=number, lifecycle_token=start["lifecycle_token"], summary="fixture")
                await call("jwu_job_close", meta=other, error=True, **args)
                await call("jwu_job_close", **args)
                version = (await call("jwu_job_inspect",job_id=number))["lifecycle_token"]
                assert version != start["lifecycle_token"]
                await call("jwu_closed_cleanup_step",meta=other,error=True,job_id=number,lifecycle_token=version)
                assert (await call("jwu_closed_cleanup_step",job_id=number,lifecycle_token=version))["complete"]
    asyncio.run(run())


def test_cleanup_shared_session_binding(tmp_path):
    from jwu.web.server import Dashboard

    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env.update(HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), JWU_MCP_SHARED="1", JWU_TOOLSTATS="0",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

    async def run():
        server = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                tool = "jwu_cleanup_instructions"
                first = {"ai.opencode/sessionID": "ses_first"}
                second = {"ai.opencode/sessionID": "ses_second"}
                change = {"instructions": "Смотреть только кэши", "previous": ""}

                def result(reply):
                    assert not reply.isError, reply.content
                    return reply.structuredContent or json.loads(reply.content[0].text)

                async def denied(meta, previous=""):
                    assert (await client.call_tool(tool, {}, meta=meta)).isError
                    edit = dict(instructions="Запрещённая правка", previous=previous)
                    assert (await client.call_tool(tool + "_set", edit, meta=meta)).isError

                await denied(first)
                with Dashboard(Path((tmp_path / "db-path").read_text()), ["work"], admin=True, rpc_only=True) as srv:
                    def select(sid, version=""):
                        return srv.dispatch("chat-role", dict(payload=dict(id=sid, version=version,
                                            directory=str(tmp_path) if sid else "", confirmed=True)))

                    role = select("ses_first")
                    for meta in (None, second, {"jwu/sessionID": "ses_first"}):
                        await denied(meta)
                    assert result(await client.call_tool(tool, {}, meta=first)) == {"instructions": ""}
                    saved = result(await client.call_tool(tool + "_set", change, meta=first))
                    assert saved == {"instructions": change["instructions"]}
                    assert (await client.call_tool(tool + "_set", change, meta=first)).isError
                    assert srv.dispatch("view", {"page": "home"})["data"]["role"] == role
                    role = select("ses_second", role["version"])
                    await denied(first, change["instructions"])
                    assert result(await client.call_tool(tool, {}, meta=second)) == saved
                    select(None, role["version"])
                    await denied(second, change["instructions"])
                    assert srv.dispatch("view", {"page": "home"})["data"]["cleanupInstructions"] == change["instructions"]
                    srv.dispatch("chat-role", dict(payload=dict(role="cleanup", previous=change["instructions"],
                                                                  instructions="")))
                    assert srv.dispatch("view", {"page": "home"})["data"]["cleanupInstructions"] == ""

    asyncio.run(run())


def test_owner_profile_keeps_local_progress_across_chats(tmp_path):
    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env.update(HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), JWU_MCP_SHARED="1", JWU_TOOLSTATS="0",
               JWU_LOCAL_PLAN_PROGRESS="1", PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))

    async def run():
        server = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()
                async def call(tool, caller="ses_first", **args):
                    return await client.call_tool("jwu_" + tool, {"workspace": "work", **args},
                                                  meta={"ai.opencode/sessionID": caller} if caller else None)

                assert not (await call("plan_create", title="Local")).isError
                assert not (await call("plan_step_add", plan="PLAN-1", title="One")).isError
                reply = await call("plan", key="PLAN-1")
                scope = (reply.structuredContent or json.loads(reply.content[0].text))["scope_digest"]
                args = dict(step="PLAN-1/1", expected_scope=scope)
                assert (await call("plan_progress", caller=None, **args, status="doing")).isError
                assert (await call("plan_progress", step="PLAN-1/1", expected_scope="stale", status="doing")).isError
                assert not (await call("plan_progress", **args, status="doing")).isError
                assert not (await call("plan_progress", caller="ses_second", **args, status="review")).isError
                assert (await call("plan_progress", caller="ses_second", **args, access="reassign")).isError
                assert (await call("plan_progress", **args, access="revoke")).isError
                report = tmp_path / "result.txt"
                report.write_text("session change verified")
                assert not (await call("plan_progress", **args, status="done",
                                       evidence=[dict(kind="tests",text="fixture",ref=str(report))])).isError
    asyncio.run(run())


def test_progress_without_approval_or_binding(tmp_path):
    env = {k: os.environ[k] for k in ("PATH", "LANG") if k in os.environ}
    env.update(HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), JWU_MCP_SHARED="1", JWU_TOOLSTATS="0",
               PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    async def run():
        server = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()

                async def call(tool, caller="ses_demo", **args):
                    return await client.call_tool(tool, {"workspace": "work", **args},
                                                  meta={"ai.opencode/sessionID": caller} if caller else None)

                async def scope(key):
                    reply = await call("jwu_plan", key=key)
                    assert not reply.isError, reply.content
                    return (reply.structuredContent or json.loads(reply.content[0].text))["scope_digest"]

                for key in ("PLAN-1", "PLAN-2"):
                    assert not (await call("jwu_plan_create", title=key)).isError
                    assert not (await call("jwu_plan_step_add", plan=key, title="step")).isError
                    args = dict(step=key + "/1", expected_scope=await scope(key))
                    assert (await call("jwu_plan_progress", caller=None, **args, status="doing")).isError
                    assert (await call("jwu_plan_progress", **args, status="doing")).isError
                    assert (await call("jwu_plan_progress", caller="ses_other", **args, status="review")).isError
                    for changes in (dict(status="doing"), dict(status="done", force=True), dict(title="edit"),
                                    dict(evidence=[{"kind":"owner", "text":"ok", "ref":"/tmp"}])):
                        assert (await call("jwu_plan_progress", **args, **changes)).isError
                    assert not (await call("jwu_plan_edit", plan=key, goal="changed")).isError
                    ev = [{"kind":"review", "text":"ok", "ref":"https://example.invalid/check"}]
                    assert (await call("jwu_plan_progress", **args, status="done", evidence=ev)).isError
                    args["expected_scope"] = await scope(key)
                    assert (await call("jwu_plan_progress", **args, status="done", evidence=ev)).isError
                    plan = await call("jwu_plan", key=key)
                    assert not plan.isError
                    assert (plan.structuredContent or json.loads(plan.content[0].text))["steps"][0]["status"] == "todo"

    asyncio.run(run())


def test_board_identity_in_shared_mcp(tmp_path):
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = {key: value for key, value in os.environ.items() if not key.startswith("JWU_")}
    env.update(HOME=str(tmp_path), XDG_DATA_HOME=str(tmp_path / "data"),
               XDG_CONFIG_HOME=str(tmp_path / "config"), PYTHONPATH=src)

    async def test():
        server = StdioServerParameters(command=sys.executable, args=["-B", __file__, "serve"], env=env)
        async with stdio_client(server) as streams:
            async with ClientSession(*streams) as client:
                await client.initialize()

                async def call(tool, who=None, *, key="ai.opencode/sessionID", error=False, **arguments):
                    meta = {key: who} if who is not None else None
                    reply = await client.call_tool(tool, {"workspace": "work", **arguments}, meta=meta)
                    assert bool(reply.isError) == error, reply.content
                    if not error:
                        return reply.structuredContent or json.loads(reply.content[0].text)

                a = await call("jwu_todo", "ses_A")
                point = next(i for i in a["items"] if i["key"] == "DEMO-1")
                take = {"numbers": [point["n"]], "keys": [point["key"]], "revisions": [point["revision"]]}
                assert a["refreshed"] is None and a["points"] is None
                assert not (await call("jwu_todo_take", "ses_B", **take))["taken"]
                await call("jwu_todo_take", "ses_B", session=a["session"], error=True, **take)
                await call("jwu_todo_take", "ses_B", for_worker=a["session"], error=True, **take)
                await call("jwu_todo_take", "ses_B", error=True, numbers=take["numbers"])
                await call("jwu_todo", "ses_B", refresh=True, error=True)
                legacy = await call("jwu_todo", session="Legacy-Worker", refresh=False)
                b = await call("jwu_todo", "ses_B")
                assert a["session"] != b["session"] and legacy["session"] == "Legacy-Worker"
                assert (await call("jwu_todo", refresh=False))["session"] == ""
                assert (await call("jwu_todo", "ses_A"))["session"] == a["session"]
                other_host = await call("jwu_todo", "ses_A", key="jwu/sessionID")
                assert other_host["session"] not in {a["session"], b["session"], legacy["session"]}
                await call("jwu_todo_take", "ses_B", error=True, numbers=take["numbers"], keys=take["keys"])
                wrong = await call("jwu_todo_take", "ses_B", **{**take, "keys": ["OTHER-1"]})
                assert not wrong["taken"] and wrong["skipped"]
                stale = await call("jwu_todo_take", "ses_B", **{**take, "revisions": ["stale"]})
                assert not stale["taken"] and stale["skipped"]
                other = next(i for i in b["items"] if i["key"] == point["key"])
                attempts = await asyncio.gather(*(call("jwu_todo_take", chat, keys=[i["key"]],
                                                        revisions=[i["revision"]])
                                                  for chat, i in (("ses_A", point), ("ses_B", other))))
                assert sorted(len(r["taken"]) for r in attempts) == [0, 1]
                winner = next(r["session"] for r in attempts if r["taken"])
                shown = await call("jwu_todo", "ses_B")
                assert next(i for i in shown["items"] if i["key"] == point["key"])["taken"]["session"] == winner
                with sqlite3.connect((tmp_path / "db-path").read_text()) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE task_key='DEMO-1'").fetchone() == (1,)
                    assert not conn.execute("SELECT key FROM meta WHERE key LIKE '%:todo:board:%' "
                                            "OR key LIKE 'session:%'").fetchall()

    asyncio.run(test())


if __name__ == "__main__":
    serve()
