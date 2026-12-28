import asyncio
import sqlite3
from unittest.mock import Mock

import pytest

from jwu import mcp_server as srv
from jwu.core import addons, toolstats
from jwu.core.bitbucket import BitbucketClient
from jwu.core.config import Config
from jwu.core.jira import JiraClient
from jwu.core.models import Issue, PR
from jwu.core.store import Store


def test_catalog_only_hints_checked_readers(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setenv("JWU_TOOLSTATS", "1")
    monkeypatch.setattr(toolstats, "_buffer", [])
    monkeypatch.setattr(toolstats, "start_flusher", lambda *a: None)
    monkeypatch.setattr(addons, "active", lambda: [])
    monkeypatch.setattr(srv, "_cached_readers", {})
    clients = []

    def factory(ws, *, read_only):
        assert read_only
        db = Store(path, ws.id, read_only=read_only)
        clients.append(db)
        jira = Mock(spec=JiraClient)
        jira.issue.return_value = Issue(key="A-1", summary="sample")
        jira.search.return_value = []
        bb = Mock(spec=BitbucketClient)
        bb.pr.return_value = PR(id=1, project="P", repository="r", latest_commit="b" * 40)
        bb.dashboard_prs.return_value = [bb.pr.return_value]
        bb.build_statuses.return_value = []
        bb.pr_tasks.return_value = []
        bb.pr_comments.return_value = []
        bb.pr_commits.return_value = []
        bb.pr_section.return_value = ([], {"complete": True, "next_cursor": None})
        bb.pr_diff.return_value = "diff --git a/x b/x\n"
        return srv.Service(Config(), jira, bb, db, workspace=ws)

    monkeypatch.setattr(srv.Service, "for_workspace", staticmethod(factory))
    monkeypatch.setattr(srv.Service, "builds_for_workspace", staticmethod(lambda *a, **k: factory(*a, **k)))
    pr = dict(pr_id=1, project="P", repo="r")
    calls = {"jwu_tasks": {"jql": "project=A"}, "jwu_task": {"key": "A-1"},
             "jwu_prs": {"with_conflicts": False}, "jwu_pr": pr, "jwu_pr_diff": pr,
             "jwu_pr_tasks": pr, "jwu_builds": pr}
    tools = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    for name in ("jwu_attachments", "jwu_review_queue", "jwu_job_handoff", "jwu_pr_review_history",
                 "jwu_pr_autotests_run", "jwu_plan_step", "jwu_worklog_chain"):
        assert not (tools[name].annotations and tools[name].annotations.readOnlyHint)
    with Store(path) as observer:
        version = observer.conn.execute("PRAGMA data_version").fetchone()[0]
        for name, args in calls.items():
            assert tools[name].annotations.readOnlyHint is True
            asyncio.run(srv.mcp.call_tool(name, dict(args, workspace="work")))
        assert {r[3] for r in toolstats._buffer} == set(calls)
        assert all(row[6] for row in toolstats._buffer)
        assert len(clients) == 2
        with pytest.raises(ValueError, match="slug"):
            asyncio.run(srv.jwu_pr_diff(1, workspace="missing"))
        assert observer.conn.execute("PRAGMA data_version").fetchone()[0] == version
        for db in clients:
            with pytest.raises(sqlite3.OperationalError, match="readonly"):
                db.conn.execute("DELETE FROM job_records")
            db.close()
