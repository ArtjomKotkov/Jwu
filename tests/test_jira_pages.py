"""Страницы Jira: реальные клиент, сервис, CLI и MCP, транспорт заменён."""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core.config import Config
from jwu.core.jira import JiraClient, JiraError
from jwu.core.models import Issue
from jwu.core.service import Service

from .fixtures import jira_issue_raw, jira_search_raw


@pytest.fixture
def service(monkeypatch):
    cfg = Config()
    cfg.support.base_url = "https://support.test"
    cfg.support.project = "SUP"
    cfg.jira.views["mentions"] = "mentions query"
    jira, support = (object.__new__(JiraClient) for _ in range(2))
    jira._get = Mock(side_effect=AssertionError)
    support._get = Mock(side_effect=AssertionError)
    svc = Service(cfg, jira, None, Mock(), support=support)
    svc.store.mention_scan_state.return_value = {}
    svc.get_notes = svc.jobs_for_task = lambda key: []
    svc._resolve_username = lambda: "alice"
    monkeypatch.setattr(cli, "_service_with_jira", lambda: nullcontext(svc))
    monkeypatch.setattr(mcp, "_full_svc", lambda workspace: svc)
    monkeypatch.setattr(mcp, "_snapshot", lambda ws: nullcontext((None, SimpleNamespace(slug="demo"))))
    return svc


def test_daily_worklogs_include_last_page(service):
    service.jira._get.side_effect = [
        {"startAt": 0, "total": 2, "worklogs": [{"id": "1", "author": {"name": "other"}}]},
        {"startAt": 1, "total": 2, "worklogs": [
            {"id": "2", "author": {"name": "alice"}, "started": "2026-09-30T10:00:00.000+0000"}]},
    ]
    assert service.my_worklogs_on(["A-1"], "2026-09-30")["A-1"][0]["id"] == "2"


def test_failed_worklog_read_is_not_an_empty_day(service):
    service.jira._get.side_effect = JiraError("private detail", 403)
    result = asyncio.run(mcp.jwu_worklogs("2026-09-30", ["A-1"], workspace="demo"))
    assert "A-1" in result["_warnings"][0] and "HTTP 403" in result["_warnings"][0]
    assert "private detail" not in str(result)
    assert result == command("worklogs", "A-1", "--on", "2026-09-30")


def command(*args):
    result = CliRunner().invoke(cli.app, [*args, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.stdout)


def card():
    raw = jira_issue_raw(comments=[{"id": 1}], attachments=[{"id": 1, "filename": "a.png"}])
    raw["fields"]["comment"].update(startAt=0, total=3, maxResults=1)
    return raw


@pytest.mark.parametrize("total,starts", [(0, [0]), (49, [0]), (50, [0]), (51, [0, 50]), (101, [0, 50, 100])])
def test_search_boundaries(service, total, starts):
    def get(path, params):
        start = params["startAt"]
        rows = [jira_issue_raw(key=f"P-{i}") for i in range(start, min(start + 50, total))]
        return jira_search_raw(rows, total=total, start_at=start)

    service.jira._get.side_effect = get
    full = asyncio.run(mcp.jwu_tasks(jql="test"))
    assert [c.kwargs["params"]["startAt"] for c in service.jira._get.call_args_list] == starts
    assert len(full) == total and full == command("tasks", "--jql", "test")
    items, offset = [], 0
    while offset is not None:
        page = asyncio.run(mcp.jwu_tasks(jql="test", offset=offset))
        assert page["total"] == total and page["offset"] == offset
        items.extend(page["items"])
        offset = page["next"]
    assert [i["key"] for i in items] == [i["key"] for i in full]
    assert all("comments" not in i for i in items)


def test_server_limit_and_query(service):
    def get(path, params):
        if path.endswith("/search"):
            assert params["maxResults"] == 50
            return jira_search_raw([jira_issue_raw()], start_at=2, total=8, max_results=1)
        if path.endswith("/comment"):
            return {"comments": [{"id": "3"}], "startAt": 2, "total": 3}
        assert "description" not in params["fields"] and "comment" not in params["fields"]
        return jira_issue_raw()

    service.jira._get.side_effect = get
    result = asyncio.run(mcp.jwu_query(
        "a = jwu.tasks(jql='test', offset=2, limit=50)\n"
        "b = jwu.task('PROJ-1', brief=True)\n"
        "c = jwu.task('PROJ-1', comments_offset=2)\n[a, b, c]"
    ))
    assert result["ok"], result
    assert service.jira._get.call_count == 3
    a, b, c = result["result"]
    assert a["next"] == 3 and a == command("tasks", "--jql", "test", "--offset", "2")
    assert b == command("task", "PROJ-1", "--brief") and "comments" not in b
    assert c == command("task", "PROJ-1", "--comments-offset", "2") and c["next"] is None


def test_full_card_follows_real_page_size_and_links_images(service):
    def get(path, params):
        if path.endswith("/comment"):
            start = params["startAt"]
            return {"startAt": start, "total": 3, "comments": [{"id": start + 1, "body": "!a.png!"}]}
        return {} if "dev-status" in path else card()

    service.jira._get.side_effect = get
    full = asyncio.run(mcp.jwu_task("PROJ-1"))
    assert service.jira._get.call_count == 6
    assert [c["id"] for c in full["comments"]] == ["1", "2", "3"]
    assert full["attachments"][0]["referenced_by"] == ["2", "3"]
    assert "comments_incomplete" not in full and full == command("task", "PROJ-1")


@pytest.mark.parametrize("tail", [
    JiraError("down"), {"startAt": 0, "total": 3, "comments": [{"id": 2}]},
    {"startAt": 1, "total": 3, "comments": []},
    {"startAt": 1, "total": 3, "comments": [{"id": 1}]},
    {"startAt": 1, "total": 4, "comments": [{"id": 2}]},
])
def test_partial_visible_and_mentions_retry(service, tail):
    service.jira._get.side_effect = [card(), tail, {}, {}, {}, jira_search_raw([card()]), card(), tail]
    full = asyncio.run(mcp.jwu_task("PROJ-1"))
    assert full["comments_incomplete"] == {"received": 1, "total": 3, "next": 1}
    assert full["comments"][0]["id"] == "1"
    failures = set()
    service.collect_mentions(failures=failures)
    assert failures == {"mentions"}
    service.store.set_mention_scans.assert_called_once_with([])


@pytest.mark.parametrize("paged", [False, True])
def test_mentions_card_failure_is_visible_in_cli_and_mcp(service, paged):
    candidates = jira_search_raw([
        jira_issue_raw(comments=[{"id": 1, "body": "[~alice]"}]),
        jira_issue_raw(key="PROJ-2"),
    ])
    service.jira._get.side_effect = [candidates, JiraError("card unavailable")] * 2
    with pytest.raises(JiraError, match="card unavailable"):
        asyncio.run(mcp.jwu_tasks(view="mentions", limit=2 if paged else None))
    args = ["tasks", "--view", "mentions", "--json"]
    result = CliRunner().invoke(cli.app, args + (["--limit", "2"] if paged else []))
    assert result.exit_code == 1 and "card unavailable" in result.output
    service.store.set_mention_scans.assert_not_called()


def test_failed_mentions_does_not_save_partial_snapshot(service):
    candidates = jira_search_raw([jira_issue_raw(comments=[{"id": 1, "body": "[~alice]"}]),
                                  jira_issue_raw(key="PROJ-2")])
    service.jira._get.side_effect = [candidates, JiraError("down")]
    failures = set()
    assert service._sync_tasks(2, ["mentions"], failures) == {}
    assert failures == {"tasks:mentions"}
    service.store.save_issue_snapshot.assert_not_called()


def test_mentions_pages_advance_by_candidates(service):
    service.jira._get.side_effect = [
        jira_search_raw([jira_issue_raw()], total=2), jira_issue_raw(),
        jira_search_raw([card()], total=2, start_at=1), card(),
        {"startAt": 1, "total": 3, "comments": [{"id": 2}, {"id": 3, "body": "[~alice]"}]},
    ]
    first = service.tasks("mentions", limit=1)
    assert first["items"] == [] and first["next"] == 1 and first["pagination"] == "candidates"
    last = service.tasks("mentions", offset=first["next"], limit=1)
    assert last["items"][0]["key"] == "PROJ-1" and last["next"] is None


@pytest.mark.parametrize("count", [0, 9, 10, 11])
def test_support_comment_pages(service, count):
    def get(path, params):
        assert path == "/api/2/issue/SUP-1/comment"
        start = params["startAt"]
        assert params["maxResults"] == 10
        return {"startAt": start, "total": count,
                "comments": [{"id": i, "body": "я" * 500} for i in range(start, min(start + 10, count))]}

    service.support._get.side_effect = get
    offset, items = 0, []
    while offset is not None:
        page = asyncio.run(mcp.jwu_task("SUP-1", comments_offset=offset))
        items.extend(page["items"])
        offset = page["next"]
    assert [c["id"] for c in items] == list(map(str, range(count)))
    assert all(c["body"] == "я" * 500 for c in items)
    service.support._get.side_effect = [jira_issue_raw(key="SUP-1")]
    assert command("task", "SUP-1", "--brief")["key"] == "SUP-1"
    service.jira._get.assert_not_called()


def test_invalid_pages_and_github(service):
    with pytest.raises(ValueError):
        service.tasks(jql="q", offset=-1)
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_task("P-1", comments_limit=0))
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_task("P-1", brief=True, comments_offset=0))
    service.jira._get.assert_not_called()
    service.jira._get.side_effect = [jira_search_raw([], total=1)]
    with pytest.raises(JiraError):
        service.tasks(jql="q", limit=10)
    service.tasks_client = Mock()
    service.tasks_client.search.return_value = [Issue(key="GH-1")]
    assert asyncio.run(mcp.jwu_tasks(jql="q"))[0]["key"] == "GH-1"
    with pytest.raises(ValueError, match="GitHub"):
        asyncio.run(mcp.jwu_tasks(jql="q", limit=1))
    with pytest.raises(ValueError, match="GitHub"):
        asyncio.run(mcp.jwu_task("GH-1", brief=True))
