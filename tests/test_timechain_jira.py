"""Service → JiraClient, изолированный HTTP и локальный журнал."""

import httpx
import pytest

from jwu.core.config import Config
from jwu.core.jira import JiraClient
from jwu.core.service import Service
from jwu.core.store import Store


ROW = {"id": "1", "author": {"name": "other"}}
MATCH = {"id": "3", "author": {"name": "me"}, "timeSpentSeconds": 3600,
         "started": "2026-09-30T10:00:00.000+0000"}


@pytest.fixture
def jira(tmp_path):
    pages = {0: {"startAt": 0, "total": 0, "worklogs": []}}
    offsets, posts, replies = [], [], []

    def handle(request):
        if request.url.path.endswith("/myself"):
            return httpx.Response(200, json={"name": "me"})
        if request.url.path.endswith("/search"):
            return httpx.Response(200, json={"startAt": 0, "total": 0, "issues": []})
        assert request.url.path == "/rest/api/2/issue/A-1/worklog"
        if request.method == "GET":
            offset = int(request.url.params.get("startAt", 0))
            offsets.append(offset)
            return httpx.Response(200, json=pages[offset])
        posts.append(request)
        reply = replies.pop(0)
        if isinstance(reply, httpx.HTTPError):
            raise reply
        return reply

    def run(**kwargs):
        return service.worklog_chain([{"key": "A-1", "time": "1h"}], start="10:00",
                                     day="2026-09-30", tz="UTC", **kwargs)

    url = "https://jira.invalid"
    with httpx.Client(base_url=url + "/rest", transport=httpx.MockTransport(handle)) as client:
        tracker = JiraClient(url, client=client, session_login=("test", "test"))
        with Service(Config(), tracker, None, Store(tmp_path / "state.db")) as service:
            yield run, pages, offsets, posts, replies


def test_duplicate_on_last_page_blocks_post(jira):
    run, pages, offsets, posts, _ = jira
    for offset, row in enumerate([ROW, dict(ROW, id="2"), MATCH]):
        pages[offset] = {"startAt": offset, "maxResults": 50, "total": 3, "worklogs": [row]}
    result = run(dry_run=False)
    assert offsets == [0, 1, 2] and not posts
    assert result["checks"][0]["status"] == "existing"
    assert result["checks"][0]["matches"] == ["3"]


def test_incomplete_first_page_blocks_post(jira):
    run, pages, _, posts, _ = jira
    pages[0] = {"total": 1, "worklogs": []}
    assert run(dry_run=False)["failed"] and not posts


@pytest.mark.parametrize("bad", [
    {"startAt": 0}, {"startAt": 2}, {"startAt": True}, {"total": 3}, {"total": 1},
    {"worklogs": []}, {"worklogs": [ROW]}, {"worklogs": [dict(ROW, id=1)]},
    {"worklogs": [dict(ROW, id="2"), MATCH]}, {"maxResults": 0}, {"isLast": False},
    {"startAt": None}, {"total": None}, {"worklogs": None},
])
def test_invalid_page_stops_before_post(jira, bad):
    run, pages, offsets, posts, _ = jira
    pages[0] = {"startAt": 0, "total": 2, "worklogs": [ROW]}
    pages[1] = {"startAt": 1, "total": 2, "worklogs": [dict(ROW, id="2")], **bad}
    result = run(dry_run=False)
    assert result["failed"] and not result["checks"]
    assert offsets == [0, 1] and not posts


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
def test_rejection_allows_new_preview_and_separate_write(jira, status):
    run, pages, offsets, posts, replies = jira
    pages[0] = {"startAt": 0, "total": 2, "worklogs": [ROW]}
    pages[1] = {"startAt": 1, "total": 2, "worklogs": [dict(ROW, id="2")]}
    replies.extend([httpx.Response(status, json={"errorMessages": ["invalid"]}),
                    httpx.Response(201, json=MATCH)])
    failure = run(dry_run=False)
    assert failure["checks"][0]["status"] == "rejected"
    assert str(status) in failure["failed"]["error"] and not failure["written"]
    preview = run()
    assert preview["checks"][0]["status"] == "new" and not preview["failed"]
    assert len(posts) == 1
    assert run(dry_run=False)["checks"][0]["worklog_id"] == "3"
    assert len(posts) == 2 and offsets == [0, 1] * 3


@pytest.mark.parametrize("error", [httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError])
def test_connection_failure_allows_new_preview_and_separate_write(jira, error):
    run, _, _, posts, replies = jira
    replies.extend([error("offline"), httpx.Response(201, json=MATCH)])
    failure = run(dry_run=False)
    assert failure["checks"][0]["status"] == "not_sent"
    assert "Соединение с Jira не установлено" in failure["failed"]["error"] and not failure["written"]
    assert run()["checks"][0]["status"] == "new" and len(posts) == 1
    assert run(dry_run=False)["checks"][0]["worklog_id"] == "3" and len(posts) == 2


def test_rejection_does_not_bypass_a_new_match(jira):
    run, pages, _, posts, replies = jira
    replies.append(httpx.Response(403))
    assert run(dry_run=False)["checks"][0]["status"] == "rejected"
    pages[0] = {"startAt": 0, "total": 1, "worklogs": [MATCH]}
    assert run(dry_run=False)["checks"][0]["status"] == "existing"
    assert len(posts) == 1


@pytest.mark.parametrize("reply", [408, 429, 500, 503, 201, httpx.ReadTimeout("lost"), httpx.WriteTimeout("lost"),
                                   httpx.RemoteProtocolError("lost")])
def test_uncertain_result_requires_reconciliation(jira, reply):
    run, pages, _, posts, replies = jira
    replies.append(httpx.Response(reply, json={}) if isinstance(reply, int) else reply)
    assert run(dry_run=False)["checks"][0]["status"] == "unknown"
    assert run(dry_run=False)["failed"]
    pages[0] = {"startAt": 0, "total": 2, "worklogs": [ROW]}
    pages[1] = {"startAt": 1, "total": 2, "worklogs": [MATCH]}
    assert run()["checks"][0]["matches"] == ["3"]
    assert run(dry_run=False, reconcile_id="3")["checks"][0]["status"] == "confirmed"
    assert len(posts) == 1
