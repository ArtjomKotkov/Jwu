"""Автотесты PR: общая модель, сборки «не тесты», доска и хуки аддонов."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jwu.core import addons, todo
from jwu.core.models import PR, Autotests, BuildStatus
from jwu.core.service import Service
from jwu.core.store import Store

H = 3600_000


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "s.db")
    st.use_workspace(st.get_workspace_by_slug("work").id)
    yield st
    st.close()


def test_cli_mcp_forward_confirmed_revision(monkeypatch):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace
    from typer.testing import CliRunner
    from jwu import mcp_server as srv
    from jwu.cli import main

    calls = []
    head = "a" * 40
    svc = SimpleNamespace(default_pr_ref=lambda: ("P", "r"),
                          run_autotests=lambda *a, **kw: calls.append(kw["expected_head"]) or {"source": "test"})
    monkeypatch.setattr(main, "_builds_service", lambda: nullcontext(svc))
    monkeypatch.setattr(srv, "_builds_svc", lambda workspace: svc)
    monkeypatch.setattr(srv, "_resolve", lambda workspace: SimpleNamespace(slug="work"))
    runner = CliRunner()
    args = ["pr-autotests-run", "5", "--expected-head", head]
    assert runner.invoke(main.app, args, input="n\n").exit_code == 1
    with pytest.raises(ValueError, match="внешнее действие"):
        asyncio.run(srv.jwu_pr_autotests_run(5, head, workspace="work"))
    assert not calls
    assert runner.invoke(main.app, args, input="y\n").exit_code == 0
    asyncio.run(srv.jwu_pr_autotests_run(5, head, user_approved=True, workspace="work"))
    assert calls == [head, head]


def test_summary_texts():
    now = 100 * H
    assert Autotests(state="queued", queued_since=now - 10 * H - 18 * 60_000, typical_ms=2 * H + 52 * 60_000,
                     server_time=now).summary() == "тесты в очереди 10 ч 18 мин · обычно ~2 ч 52 мин"
    assert Autotests(state="not_started").summary() == "тесты не запускали"
    assert Autotests(state="running", build_number=7, remaining_ms=600_000).summary() == "тесты идут #7, осталось ~10 мин"
    assert Autotests(state="failed", finished_at=now - H, server_time=now).summary() == "тесты упали 1 ч назад"
    assert Autotests(state="queued").pending and not Autotests(state="failed").pending


def test_not_tests_builds_do_not_color_pr(store):
    store.set_workspace_settings(store.workspace_id, {Service.NOT_TESTS_SETTING: "*ai-review*"})
    svc = Service.__new__(Service)
    svc.store = store
    pr = PR(id=1, builds=[BuildStatus(state="FAILED", key="x-ai-review"), BuildStatus(state="SUCCESSFUL", key="tests")])
    Service._mark_build_kinds(svc, pr)
    assert [b.kind for b in pr.builds] == ["other", "tests"]
    assert pr.build_state == "SUCCESSFUL"
    only_other = PR(id=2, builds=[BuildStatus(state="FAILED", key="x-ai-review", kind="other")])
    assert only_other.build_state == ""


def _addon(monkeypatch, **hooks):
    fake = addons.Addon(name="fake", module=SimpleNamespace(**hooks))
    monkeypatch.setattr(addons, "active", lambda: [fake])
    return fake


HEAD = "a" * 40


@pytest.fixture
def runner(monkeypatch):
    post = Mock(return_value={"message": "ок"})
    status = Mock(return_value={"state": "not_started"})
    _addon(monkeypatch, pr_autotests=status, pr_autotests_run=post)
    svc = Service.__new__(Service)
    svc.cfg = svc.jenkins = svc.store = None
    pr = PR(id=5, project="P", repository="r", state="OPEN", latest_commit=HEAD)
    svc.pr_client = SimpleNamespace(pr=Mock(return_value=pr), latest_commit=Mock(return_value=HEAD),
                                    build_statuses=Mock(return_value=[]))
    svc.default_pr_ref = lambda: ("P", "r")
    return svc, status, post


def test_autotests_from_addon_and_run(runner):
    svc, status, post = runner
    res = svc.run_autotests(None, None, 5, {"maxfail": 3}, expected_head=HEAD)
    assert res["ok"] and res["source"] == "fake"
    status.assert_called_once()
    post.assert_called_once()
    assert post.call_args.args[2] == {"maxfail": 3}
    assert post.call_args.args[1].autotests.source == "fake"


@pytest.mark.parametrize("kwargs", [{}, {"expected_head": 1}, {"expected_head": " "}, {"expected_head": HEAD[:8]}])
def test_requires_exact_head(runner, kwargs):
    svc, _, post = runner
    with pytest.raises(ValueError, match="expected_head"):
        svc.run_autotests(None, None, 5, **kwargs)
    post.assert_not_called()


@pytest.mark.parametrize("field,value", [("project", "Q"), ("repository", "s"), ("id", 6), ("state", "MERGED")])
def test_requires_exact_open_pr(runner, field, value):
    svc, _, post = runner
    setattr(svc.pr_client.pr.return_value, field, value)
    with pytest.raises(ValueError, match="PR"):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_not_called()


def test_ambiguous_jenkins_pr_blocks_autotest_run(runner):
    from jwu.core.jenkins import QueueRef

    svc, _, post = runner
    refs = {QueueRef.from_item({"task": {"name": "PR-5"}})}
    svc.jenkins = SimpleNamespace(auth=("a", "b"), queued_refs=Mock(return_value=refs))
    with pytest.raises(ValueError, match="очередь Jenkins недоступны"):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_not_called()


@pytest.mark.parametrize("queue", [{"PR-5"}, RuntimeError("offline")])
def test_rechecks_queue(runner, queue):
    import time

    svc, _, post = runner
    svc.jenkins = SimpleNamespace(auth=("a", "b"), queued_refs=Mock(side_effect=[queue]))
    svc._queue_cache = (time.monotonic(), set())
    with pytest.raises(ValueError):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    svc.jenkins.queued_refs.assert_called_once()
    post.assert_not_called()


@pytest.mark.parametrize("status_result", [None, RuntimeError("offline"), {"state": "queued"},
                                            {"state": "running"}, {"state": "bogus"}])
def test_requires_known_idle_status(runner, status_result):
    svc, status, post = runner
    status.side_effect = [status_result]
    with pytest.raises(ValueError):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_not_called()


def test_rechecks_head_and_builds(runner):
    svc, _, post = runner
    svc.pr_client.build_statuses.side_effect = [RuntimeError("offline"), [BuildStatus(state="INPROGRESS")], []]
    svc.pr_client.latest_commit.return_value = "b" * 40
    for reason in ("CI", "выполняются", "expected_head"):
        with pytest.raises(ValueError, match=reason):
            svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_not_called()


@pytest.mark.parametrize("reply", [None, {"errors": ["busy"]}, {"ok": False}, {"success": False}])
def test_trigger_error_never_retried(runner, reply):
    svc, _, post = runner
    post.return_value = reply
    with pytest.raises(ValueError, match="не подтвердил"):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_called_once()


def test_run_without_capable_addon_or_with_error(monkeypatch, runner):
    svc, _, post = runner
    post.side_effect = RuntimeError("плагин ответил 403")
    with pytest.raises(ValueError, match="403"):
        svc.run_autotests(None, None, 5, expected_head=HEAD)
    post.assert_called_once()
    _addon(monkeypatch)
    with pytest.raises(ValueError, match="некому"):
        svc.run_autotests(None, None, 5, expected_head=HEAD)


def test_board_waits_for_queued_tests_and_flags_failed(store):
    store.set_workspace_settings(store.workspace_id, {todo.BUILD_REQUIRED_SETTING: "*"})
    base = PR(id=0, project="P", repository="app", state="OPEN", title="t", source_branch="b", conflicted=False)
    queued = base.model_copy(update={"id": 1, "autotests": Autotests(state="queued", queued_since=1, server_time=2 * H)})
    idle = base.model_copy(update={"id": 2, "autotests": Autotests(state="not_started")})
    red = base.model_copy(update={"id": 3, "autotests": Autotests(state="failed"),
                                  "builds": [BuildStatus(state="SUCCESSFUL", key="t")]})
    run = store.start_sync_run(["prs:mine"])
    for pr in (queued, idle, red):
        store.save_pr_snapshot(run, pr, ["mine"])
    store.finish_sync_run(run, {"prs:mine": 3})
    board = todo.build(store, store.workspace_id, "me", remember=False)
    by_id = {it.pr["id"]: it for it in board.items if it.pr}
    assert 1 not in by_id                                    # в очереди — ждём, не «запустить»
    assert by_id[2].group == "build" and "тесты не запускали" in by_id[2].problems
    assert todo.TESTS_RED in by_id[3].problems
    assert "тесты в очереди" in todo.build_cell(queued, True)


def test_job_brief_drops_journal_keeps_last_and_summary():
    from jwu.core.models import Job, JobRecord, job_brief

    job = Job(id=7, task_key="AB-1", records=[JobRecord(kind="summary", text="итог"), JobRecord(kind="note", text="x" * 500)])
    b = job_brief(job)
    assert "records" not in b and b["records_count"] == 2
    assert b["last"]["kind"] == "note" and len(b["last"]["text"]) == 300 and b["summary"] == "итог"


def test_pending_changes_since(store):
    from jwu.core.models import Delta

    run = store.start_sync_run(["mine"])
    store.add_pending_changes(run, [Delta(key="A-1", kind="new_issue")])
    store.conn.execute("UPDATE pending_changes SET ts = '2020-01-01T00:00:00+00:00'")
    store.add_pending_changes(run, [Delta(key="A-2", kind="new_issue")])
    assert [d.key for d in store.pending_changes()] == ["A-1", "A-2"]
    assert [d.key for d in store.pending_changes(since="2021-01-01T00:00:00+00:00")] == ["A-2"]
