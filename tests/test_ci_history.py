import json
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from jwu.core import todo
from jwu.core.jenkins import JenkinsClient, JenkinsError
from jwu.core.models import PR, BuildStatus, DevPullRequest, Issue
from jwu.core.service import Service
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "ci.db")
    db.use_workspace(db.get_workspace_by_slug("work").id)
    yield db
    db.close()


def pull(**changes):
    return PR(**{"project": "P", "repository": "r", "id": 1, "source_branch": "feature",
                 "latest_commit": "a" * 40, "conflicted": False, **changes})


def save(db, *prs):
    run = db.start_sync_run(["prs:mine"])
    for pr in prs:
        db.save_pr_snapshot(run, pr, ["mine"])
    db.finish_sync_run(run, {"prs:mine": len(prs)})


def test_independent_sources_batch_and_age(store):
    save(store, pull(builds=[BuildStatus(state="FAILED")], queue_unavailable=True), pull(id=2))
    stamp = (datetime.now(timezone.utc) - timedelta(minutes=9)).isoformat()
    store.conn.execute("UPDATE pr_snapshots SET fetched_at=?", (stamp,))
    save(store, pull(ci_unavailable=True, queue_checked=True, build_queued=True))
    prs = [pull(id=i, ci_unavailable=True, queue_unavailable=True) for i in (1, 2, 1)]
    queries = []
    store.conn.set_trace_callback(queries.append)
    store.attach_ci_history(prs)
    store.conn.set_trace_callback(None)
    assert len(queries) == 1
    assert prs[0].ci_history == prs[2].ci_history
    assert prs[0].ci_history["ci"]["age_seconds"] >= 540
    assert prs[0].ci_history["queue"]["build_queued"]
    assert "красная, 9 мин назад" in prs[0].ci_warning
    assert not prs[0].builds and not prs[0].tests_pending
    assert prs[1].ci_history["ci"]["build_state"] == "" and "queue" not in prs[1].ci_history
    save(store, prs[0])
    assert "ci_history" not in json.loads(store.conn.execute(
        "SELECT fields FROM pr_snapshots ORDER BY id DESC LIMIT 1").fetchone()[0])
    board = todo.build(store, store.workspace_id, "me")
    assert "красная, 9 мин назад" in todo.render_md(board)
    assert not any(i.group in ("move", "build") for i in board.items)


def test_confirmed_empty_stops_search_and_recovery_clears_history(store):
    save(store, pull(builds=[BuildStatus(state="FAILED")], build_queued=True))
    save(store, pull(queue_checked=True))
    pr = pull(ci_unavailable=True, queue_unavailable=True)
    store.attach_ci_history([pr])
    assert pr.ci_history["ci"]["build_state"] == ""
    assert pr.ci_history["queue"]["build_queued"] is False
    pr.ci_unavailable = pr.queue_unavailable = False
    store.attach_ci_history([pr])
    assert not pr.ci_history and not pr.ci_warning


def test_scope_and_branch(store):
    save(store, pull(build_queued=True))
    prs = [pull(ci_unavailable=True, queue_unavailable=True, **change) for change in
           ({"project": "Q"}, {"repository": "other"}, {"id": 2}, {"latest_commit": ""},
            {"latest_commit": "a" * 8}, {"source_branch": "other"})]
    store.attach_ci_history(prs)
    assert all(not p.ci_history for p in prs[:-1])
    assert set(prs[-1].ci_history) == {"ci"}
    store.use_workspace(store.workspace_id + 1)
    store.attach_ci_history(prs)
    assert all(not p.ci_history for p in prs)


def test_queue_empty_requires_valid_response():
    client = Mock()
    client._get_json.return_value = {}
    with pytest.raises(JenkinsError):
        JenkinsClient.queued_refs(client)
    client._get_json.return_value = {"items": []}
    assert JenkinsClient.queued_refs(client) == set()


def test_live_status_keeps_current_fields_separate(store):
    save(store, pull(builds=[BuildStatus(state="SUCCESSFUL")], queue_checked=True))
    client, jenkins = Mock(), Mock()
    client.pr.side_effect = lambda *args: pull()
    client.build_statuses.side_effect = TimeoutError
    jenkins.queued_refs.return_value = set()
    service = Service(Mock(), None, client, store, jenkins)
    service._autotests = Mock(return_value=None)
    service.review_brief = Mock(return_value=None)
    result = service.pr_ci("P", "r", 1)
    assert result["queue_checked"] and not result["queue_unavailable"]
    assert result["ci_unavailable"] and not result["build_state"] and not result["builds"]
    assert result["ci_history"]["ci"]["build_state"] == "SUCCESSFUL"
    assert "зелёная" in result["ci_warning"]


def test_task_builds_batch_scope_and_unknown_head(store):
    save(store, pull(builds=[BuildStatus(state="FAILED")]),
         pull(repository="other", builds=[BuildStatus(state="SUCCESSFUL")]), pull(id=2))
    client = Mock()
    client.latest_commit.side_effect = ["a" * 40, "a" * 40, TimeoutError, "new", "a" * 40]
    client.build_statuses.side_effect = [TimeoutError, TimeoutError, TimeoutError, []]
    svc = Service(Mock(), None, client, store, Mock())
    issue = Issue(key="P-1", pull_requests=[
        DevPullRequest(id=str(n), status="OPEN", url=f"https://github.com/P/{repo}/pull/{n}")
        for n, repo in [(1, "r"), (1, "other"), (2, "r"), (3, "r"), (4, "r"), (5, "r")]
    ])
    queries = []
    store.conn.set_trace_callback(queries.append)
    builds, status = svc.task_builds(issue)
    store.conn.set_trace_callback(None)
    assert len(queries) == 1 and client.latest_commit.call_count == 5 and client.build_statuses.call_count == 4
    assert not svc.jenkins.mock_calls
    assert builds == {"4": []} and not status["4"]["ci_unavailable"]
    assert status["P/r#1"]["ci_history"]["ci"]["build_state"] == "FAILED"
    assert status["P/other#1"]["ci_history"]["ci"]["build_state"] == "SUCCESSFUL"
    assert status["2"]["ci_unavailable"] and not status["2"]["commit"] and not status["2"]["ci_history"]
    assert status["3"]["commit"] == "new" and not status["3"]["ci_history"]
    assert "5" not in status


def test_task_cli_mcp_empty_failure_and_success(store, monkeypatch):
    import asyncio
    from contextlib import nullcontext
    from typer.testing import CliRunner
    from jwu import mcp_server
    from jwu.cli import main

    issue = Issue(key="P-1", pull_requests=[
        DevPullRequest(id=str(i), status="OPEN", url=f"https://bb/projects/P/repos/r/pull-requests/{i}")
        for i in range(1, 4)
    ])
    client = Mock()
    client.latest_commit.side_effect = lambda project, repo, n: str(n)
    client.build_statuses.side_effect = [[], TimeoutError, [BuildStatus(state="FAILED", name="test")]] * 3
    svc = Service(Mock(), Mock(), client, store)
    svc.issue = Mock(return_value=issue)
    svc.get_notes = svc.jobs_for_task = Mock(return_value=[])
    monkeypatch.setattr(main, "_service_with_jira", lambda: nullcontext(svc))
    monkeypatch.setattr(mcp_server, "_full_svc", lambda ws: svc)
    output = []
    monkeypatch.setattr(main, "_emit_json", output.append)
    runner = CliRunner()
    assert runner.invoke(main.app, ["task", issue.key, "--json"]).exit_code == 0
    result = asyncio.run(mcp_server.jwu_task(issue.key))
    assert result == output[0]
    assert result["pr_builds"]["1"] == [] and "2" not in result["pr_builds"]
    assert result["pr_builds_status"]["2"]["ci_unavailable"]
    assert result["pr_builds"]["3"][0]["name"] == "test"
    rendered = runner.invoke(main.app, ["task", issue.key])
    assert rendered.exit_code == 0, rendered.output
    text = rendered.output
    assert text.count("CI недоступен") == text.count("Сборок на последнем коммите нет") == 1
