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
    from jwu.core.models import Issue

    def offline(event, args):
        if event in ("socket.connect", "socket.getaddrinfo"):
            raise AssertionError("Expected cached board")
    sys.addaudithook(offline)
    db = j.db_path()
    assert db.is_relative_to(Path.home())
    db.parent.mkdir(parents=True, exist_ok=True)
    (Path.home() / "db-path").write_text(str(db))
    with j.Store(db) as store:
        store.use_workspace(store.get_workspace_by_slug("work").id)
        run = store.start_sync_run(["mine"])
        store.save_issue_snapshot(run, Issue(key="DEMO-1", summary="Test", status="To Do"), ["mine"])
        store.finish_sync_run(run, {"tasks:mine": 1})
    j.main()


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
                take = {"numbers": [point["n"]], "keys": [point["key"]]}
                assert a["refreshed"] is None and a["points"] is None
                assert not (await call("jwu_todo_take", "ses_B", **take))["taken"]
                await call("jwu_todo_take", "ses_B", session=a["session"], error=True, **take)
                await call("jwu_todo_take", "ses_B", for_worker=a["session"], error=True, **take)
                await call("jwu_todo_take", "ses_B", error=True, numbers=take["numbers"])
                await call("jwu_todo", "ses_B", refresh=True, error=True)
                legacy = await call("jwu_todo", session="Legacy-Worker", refresh=False)
                b = await call("jwu_todo", "ses_B")
                assert a["session"] != b["session"] and legacy["session"] == "Legacy-Worker"
                assert (await call("jwu_todo", refresh=False))["session"] == legacy["session"]
                assert (await call("jwu_todo", "ses_A"))["session"] == a["session"]
                other_host = await call("jwu_todo", "ses_A", key="jwu/sessionID")
                assert other_host["session"] not in {a["session"], b["session"], legacy["session"]}
                wrong = await call("jwu_todo_take", "ses_B", numbers=take["numbers"], keys=["OTHER-1"])
                assert not wrong["taken"] and wrong["skipped"]
                attempts = await asyncio.gather(*(call("jwu_todo_take", chat, **take)
                                                  for chat in ("ses_A", "ses_B")))
                assert sorted(len(r["taken"]) for r in attempts) == [0, 1]
                winner = next(r["session"] for r in attempts if r["taken"])
                shown = await call("jwu_todo", "ses_B")
                assert next(i for i in shown["items"] if i["key"] == point["key"])["taken"]["session"] == winner
                with sqlite3.connect((tmp_path / "db-path").read_text()) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE task_key='DEMO-1'").fetchone() == (1,)
                    for name in (a["session"], b["session"]):
                        assert conn.execute("SELECT COUNT(*) FROM meta WHERE key LIKE ?",
                                            ("%:todo:board:" + name,)).fetchone() == (1,)

    asyncio.run(test())


if __name__ == "__main__":
    serve()
