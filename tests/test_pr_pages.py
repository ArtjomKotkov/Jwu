"""Bitbucket PR: страницы, полная загрузка и одинаковый контракт интерфейсов."""
import asyncio
import json
from contextlib import nullcontext
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import codemode, reviewhist
from jwu.core.bitbucket import BitbucketClient
from jwu.core.github import GitHubClient
from jwu.core.models import PR, PRComment
from jwu.core.service import Service


def activity(i):
    comment = None
    for j in (2, 1, 0):
        comment = {"id": 3*i+j+1, "text": "т"*200, "author": {"displayName": "Автор"},
                   "comments": [comment] if comment else []}
    act = {"action": "COMMENTED", "comment": comment}
    if i % 2 == 0:
        act["commentAnchor"] = {"path": "a.py", "line": 30}
        lines = [{"line": "x"*40, "destination": k+1} for k in range(30)]
        act["diff"] = {"hunks": [{"segments": [{"lines": lines}]}]}
    return act


def response(path, params=None):
    params = params or {}
    key = path.split("/")[-1]
    if key == "1":
        return {"id": 1, "title": "Тест", "state": "OPEN", "description": "д"*1000,
                "fromRef": {"displayId": "dev", "repository": {"slug": "r", "project": {"key": "P"}}},
                "toRef": {"displayId": "main"}, "properties": {"commentCount": 180}}
    if key == "merge":
        return {"canMerge": True, "conflicted": False}
    if key == "activities":
        if params["start"] == 77:
            return {"values": [activity(i) for i in range(50, 60)], "isLastPage": True}
        return {"values": [activity(i) for i in range(params["limit"])],
                "isLastPage": False, "nextPageStart": 77}
    if key == "commits":
        values = [{"id": f"{i:040x}", "message": "m"*80} for i in range(min(25, params["limit"]))]
        if params.get("start"):
            return {"values": [{"id": "last"}], "isLastPage": True}
        return {"values": values, "isLastPage": False, "nextPageStart": 81}
    assert "build-status" in path
    return {"values": [], "isLastPage": True}


@pytest.fixture
def svc(monkeypatch):
    client = object.__new__(BitbucketClient)
    client.base_url = "https://stub.invalid"
    client._get = Mock(side_effect=response)
    service = object.__new__(Service)
    service.pr_client = client
    service.default_pr_ref = lambda: ("P", "r")
    service.store = Mock()
    service.store.get_notes.return_value = []
    service._task_key_from_pr = lambda p: ""
    service.jobs_for_pr = lambda *a: []
    service.jenkins = None
    service._jenkins_queue = lambda: []
    service._autotests = lambda p: None
    service.review_brief = lambda *a: None
    monkeypatch.setattr(reviewhist, "checked_at", lambda *a: None)
    monkeypatch.setattr(mcp, "_full_svc", lambda w: service)
    monkeypatch.setattr(mcp, "_measure", lambda *a: None)
    monkeypatch.setattr(cli, "_service_with_prs", lambda: nullcontext(service))
    return service


def read(**options):
    return asyncio.run(mcp.jwu_pr(1, **options))


def test_full_and_anchor(svc):
    full = read()
    assert len(full["comments"]) == 180
    assert len(full["commits"]) == 26 and full["commits"][-1]["id"] == "last"
    assert all(meta["complete"] for meta in full["pages"].values())
    assert svc.pr_client._get.call_count == 8
    root, child, leaf = full["comments"][:3]
    assert [(c["thread_id"], c["parent_id"], c["depth"]) for c in (root, child, leaf)] == [
        ("1", None, 0), ("1", "1", 1), ("1", "2", 2)]
    assert (root["context_start"], root["context_end"], root["context_total"]) == (6, 30, 30)
    assert root["context_truncated"] and root["anchor_idx"] == 23
    assert len(root["context"]) == 24 and not leaf["context"] and leaf["line"] == 30


def test_brief_and_query(svc):
    brief = read(brief=True)
    assert brief["comment_count"] == 180 and "comments" not in brief and "builds" not in brief
    assert svc.pr_client._get.call_count == 2
    result = asyncio.run(codemode.run("jwu.pr(1, brief=True)", lambda _: mcp.jwu_pr))
    assert result["result"] == brief
    assert svc.pr_client._get.call_count == 4
    page = asyncio.run(codemode.run("jwu.pr(1, page='threads')", lambda _: mcp.jwu_pr))
    assert "truncated" not in page
    assert len(page["result"]["comments"]) == 15 and page["result"]["next_start"] == 77
    assert svc.pr_client._get.call_count == 5


@pytest.mark.parametrize("page,key,cursor", [("threads", "comments", 77), ("commits", "commits", 81)])
def test_page_cli_and_mcp(svc, page, key, cursor):
    first = read(page=page, limit=1)
    assert first["next_start"] == cursor and not first["complete"]
    assert len(first[key]) == (3 if page == "threads" else 1)
    assert svc.pr_client._get.call_count == 1
    args = ["pr", "1", "--page", page, "--start", str(cursor), "--limit", "10", "--json"]
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.output
    last = json.loads(result.stdout)
    assert last["complete"] and last["next_start"] is None and last[key]
    assert svc.pr_client._get.call_count == 2


def test_partial_retry_and_bad_cursor(svc):
    def fail(path, params=None):
        if (params or {}).get("start") == 77:
            raise RuntimeError("private")
        data = response(path, params)
        if path.endswith("/commits"):
            data["nextPageStart"] = 0
        return data

    svc.pr_client._get.side_effect = fail
    full = read()
    threads, commits = full["pages"]["threads"], full["pages"]["commits"]
    assert len(full["comments"]) == 150 and len(full["commits"]) == 25
    assert not threads["complete"] and threads["next_start"] == 77
    assert threads["error"] == "RuntimeError" and "private" not in str(threads)
    assert not commits["complete"] and commits["error"] == "invalid_pagination"
    assert commits["retry_start"] == 0 and commits["next_start"] is None


@pytest.mark.parametrize("section,key,cursor,prior,bad", [
    ("threads", "comments", 77, 150, {"values": [activity(60)], "start": 0}),
    ("threads", "comments", 77, 150, {"values": [activity(50), activity(0)]}),
    ("threads", "comments", 77, 150, {"values": [{"action": "COMMENTED", "comment": {"id": 3}}]}),
    ("commits", "commits", 81, 25, {"values": [{"id": "0"*40}]}),
    ("commits", "commits", 81, 25, {"values": [], "isLastPage": False, "nextPageStart": 90}),
])
def test_bad_second_page_preserves_previous_results(svc, section, key, cursor, prior, bad):
    def get(path, params=None):
        if (params or {}).get("start") == cursor:
            return {"isLastPage": True, **bad}
        return response(path, params)

    svc.pr_client._get.side_effect = get
    full = read()
    meta = full["pages"][section]
    assert len(full[key]) == prior
    assert not meta["complete"] and meta["retry_start"] == cursor
    assert meta["error"] == "invalid_pagination" and meta["next_start"] is None


@pytest.mark.parametrize("section,key,bad", [
    ("commits", "commits", {"start": 0, "values": [{"id": "x"}]}),
    ("commits", "commits", {"values": [{"id": "x"}, {"id": "x"}]}),
    ("threads", "comments", {"values": [activity(0), activity(0)]}),
    ("threads", "comments", {"values": [{"id": 1, "action": "OPENED"}]*2}),
])
def test_bad_single_page_cli_mcp(svc, section, key, bad):
    svc.pr_client._get.side_effect = None
    svc.pr_client._get.return_value = {"isLastPage": True, **bad}
    page = read(page=section, start=17)
    assert not page["complete"] and not page[key] and page["retry_start"] == 17
    result = CliRunner().invoke(cli.app, ["pr", "1", "--page", section, "--start", "17", "--json"])
    assert json.loads(result.stdout) == page


def test_commit_identity_without_start_metadata(svc):
    svc.pr_client._get.side_effect = None
    svc.pr_client._get.return_value = {
        "values": [{"id": "abcdef01", "displayId": "abcdef0"},
                   {"id": "abcdef02", "displayId": "abcdef0"}, {"displayId": "1234567"}],
        "isLastPage": True,
    }
    page = read(page="commits", start=17)
    assert page["complete"] and len(page["commits"]) == 3


def test_activity_page_without_threads(svc):
    svc.pr_client._get.side_effect = None
    svc.pr_client._get.return_value = {"values": [{"action": "OPENED"}], "isLastPage": False,
                                        "nextPageStart": 17}
    data = read(page="threads")
    assert data["comments"] == [] and data["next_start"] == 17 and not data["complete"]


def test_missing_continuation_keeps_current_page(svc):
    svc.pr_client._get.side_effect = None
    svc.pr_client._get.return_value = {"values": [activity(1)], "isLastPage": False}
    data = read(page="threads", start=12)
    assert len(data["comments"]) == 3
    assert data["retry_start"] == 12 and not data["complete"] and data["error"]


@pytest.mark.parametrize("options", [{"brief": True, "page": "threads"}, {"page": "other"},
                                    {"limit": 1}, {"page": "threads", "start": -1},
                                    {"page": "commits", "limit": 101}])
def test_invalid_selection(svc, options):
    with pytest.raises(ValueError):
        read(**options)
    svc.pr_client._get.assert_not_called()


def test_github_unchanged(svc):
    github = Mock(spec=GitHubClient)
    github.pr.return_value = PR(id=1)
    github.pr_comments.return_value = [PRComment(id="2")]
    github.pr_commits.return_value = []
    svc.pr_client = github
    for options in ({"brief": True}, {"page": "threads"}, {"page": "commits"}):
        with pytest.raises(ValueError, match="Bitbucket"):
            read(**options)
    github.pr.assert_not_called()
    data = read()
    assert "pages" not in data and "thread_id" not in data["comments"][0]
