"""Доска /jwu-todo, атомарный выбор, инструкции, порты."""

import json

import pytest

from jwu.core import guides, jobspace, local_ops, syncstate, todo
from jwu.core.models import PR, BuildStatus, Issue, Reviewer
from jwu.core.store import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "s.db")
    s.use_workspace(s.get_workspace_by_slug("work").id)
    yield s
    s.close()


def _pr(pid, title, *, conflicted=False, failed=False, needs_work=False, tasks_open=0, author="bob"):
    return PR(id=pid, title=title, project="P", repository="r", state="OPEN", author=author,
              conflicted=conflicted, tasks_open=tasks_open,
              reviewers=[Reviewer(name="rev", display_name="Ревьюер", status="NEEDS_WORK" if needs_work else "UNAPPROVED")],
              builds=[BuildStatus(state="FAILED", key="b", name="b", url="")] if failed else [])


def _seed(store):
    run = store.start_sync_run(["mine", "prs:mine", "prs:review"])
    for issue in (
        Issue(key="AB-1", summary="Конфликт", status="In Review", priority="Critical"),
        Issue(key="AB-2", summary="Правки", status="In Review", priority="Major"),
        Issue(key="AB-3", summary="Вернули", status="DEFECT", priority="Blocker"),
        Issue(key="AB-4", summary="Не начата", status="Selected for Development", priority="Minor"),
        Issue(key="AB-5", summary="В работе", status="In Progress", priority="Minor"),
        Issue(key="AB-6", summary="Важная, не начата", status="To Do", priority="Critical"),
        Issue(key="AB-7", summary="Уже на ревью", status="In Review", priority="Blocker"),
    ):
        store.save_issue_snapshot(run, issue, ["mine"])
    store.save_pr_snapshot(run, _pr(1, "AB-1: конфликт", conflicted=True, failed=True), ["mine"])
    store.save_pr_snapshot(run, _pr(2, "AB-2: правки", conflicted=True, needs_work=True), ["mine"])
    store.save_pr_snapshot(run, _pr(3, "AB-7: ждёт", ), ["mine"])
    store.save_pr_snapshot(run, _pr(9, "B-1: чужой", author="alice"), ["review"])
    store.finish_sync_run(run, {"tasks:mine": 7, "prs:mine": 3, "prs:review": 1})
    syncstate.record(store, store.workspace_id)


@pytest.mark.parametrize("status", ["active", "paused", "done", "cancelled"])
def test_manual_and_todo_respect_cycles(store, status):
    _seed(store)
    ws = store.workspace_id
    def row():
        return next(i for i in todo.build(store, ws, "me").items if i.key == "AB-3")
    old = row()
    first, _, _ = local_ops.start_job(store, task_key=old.key)
    if status != "active":
        store.set_job_status(first.id, status)
    assert not todo.take(store, ws, "me", **select(old))["taken"]
    result = todo.take(store, ws, "me", **select(row()))
    if status in ("active", "paused"):
        assert result["skipped"][0]["job_id"] == first.id
        with pytest.raises(ValueError, match="продолжить"):
            local_ops.start_job(store, task_key=old.key)
    else:
        assert result["taken"][0]["job_id"] != first.id


def test_take_only_fresh_selection(store):
    _seed(store)
    ws = store.workspace_id
    rows = {i.key: i for i in todo.build(store, ws, "me").items}
    todo.mark_dirty(store, issue="AB-3")
    assert todo.take(store, ws, "me", **select(rows["AB-3"]))["skipped"][0]["action"] == "refresh"
    assert todo.take(store, ws, "me", **select(rows["AB-5"]))["taken"]
    syncstate.record(store, ws, failed=["mine"])
    assert todo.take(store, ws, "me", **select(rows["AB-6"]))["skipped"][0]["action"] == "refresh"


def test_take_requires_new_selection_after_next_snapshot(store):
    _seed(store)
    ws = store.workspace_id
    old = todo.build(store, ws, "me").items[0]
    syncstate.record(store, ws)
    assert not todo.take(store, ws, "me", **select(old))["taken"]
    assert not store.list_jobs()


@pytest.mark.parametrize("failed,allowed,blocked", [
    ("tasks:mine", "P/r#9", "AB-5"),
    ("prs:mine", "P/r#9", "AB-5"),
    ("prs:review", "AB-5", "P/r#9"),
])
def test_partial_sync_only_blocks_dependent_actions(store, failed, allowed, blocked):
    _seed(store)
    ws = store.workspace_id
    store.set_workspace_meta("sync:state", "")
    syncstate.record(store, ws, failed=[failed], sections=["tasks:mine", "prs:mine", "prs:review"])
    board = todo.build(store, ws, "me")
    rows = {row.key: row for row in board.items}
    assert not board.stale and "Не обновились" in todo.render_md(board)
    assert todo.take(store, ws, "me", **select(rows[blocked]))["skipped"][0]["action"] == "refresh"
    assert todo.take(store, ws, "me", **select(rows[allowed]))["taken"]


def test_fresh_section_cannot_revive_expired_review(store):
    _seed(store)
    ws = store.workspace_id
    store.set_workspace_meta("sync:state", json.dumps({"success": "2000-01-01T00:00:00+00:00"}))
    syncstate.record(store, ws, failed=["mentions"], sections=["tasks:mine", "prs:mine", "mentions"])
    rows = {row.key: row for row in todo.build(store, ws, "me").items}
    assert todo.take(store, ws, "me", **select(rows["P/r#9"]))["skipped"][0]["action"] == "refresh"
    assert todo.take(store, ws, "me", **select(rows["AB-5"]))["taken"]


@pytest.mark.parametrize("change_head", [False, True])
def test_worker_during_daemon_sync_checks_exact_issue_and_pr(store, monkeypatch, change_head):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core import daemon
    from jwu.core.service import Service
    _seed(store)
    monkeypatch.setattr(daemon, "pass_in_progress", lambda s: "running")
    ws = store.workspace_id
    item = next(i for i in todo.build(store, ws, "me", session="S").items if i.key == "P/r#1")
    calls = []
    def refresh(entries):
        calls.extend(entries)
        if change_head:
            pr = next(p for p in store.latest_prs() if p.id == 1)
            pr.latest_commit = "b" * 40
            store.save_pr_snapshot(store.start_sync_run(["point"]), pr, ["mine"])
        return {"refreshed": ["AB-1", "P/r#1"], "failed": []}
    monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(SimpleNamespace(refresh_points=refresh)))
    result = todo.take(store, ws, "me", session="S", **select(item))
    assert calls == [dict(kind="issue", key="AB-1"), dict(kind="pr", project="P", repo="r", id=1)]
    assert bool(result["taken"]) != change_head
    if change_head:
        assert "HEAD" in result["skipped"][0]["reason"]
    assert len(store.list_jobs()) == int(not change_head)


@pytest.mark.parametrize("syncing", [True, False])
@pytest.mark.parametrize("change", ["none", "push", "offline", "wrong_pr", "closed", "other", "sync_done", "expired"])
def test_take_dirty_pr_checks_only_its_dependencies(store, monkeypatch, syncing, change):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core.service import Service

    _seed(store)
    ws = store.workspace_id
    pr = next(p for p in store.latest_prs() if p.id == 2)
    pr.source_branch, pr.target_branch, pr.latest_commit = "topic", "main", "a" * 40
    store.save_pr_snapshot(store.start_sync_run(["point"]), pr, ["mine"])
    if syncing:
        store.start_sync_run(["mine", "prs:mine"])
    if change == "expired":
        store.set_workspace_meta("sync:state", json.dumps({"success": "2000-01-01T00:00:00+00:00"}))
    row = next(i for i in todo.build(store, ws, "me").items if i.key == "P/r#2")
    assert row.group == "fixes"
    if change != "expired":
        todo.mark_dirty(store, branch=("p/R", "main"))
        todo.mark_dirty(store, pr=("P", "r", 1))
    calls = []
    with Store(store.path, ws) as db:
        def fetch(project, repo, pid, *, with_merge):
            assert not with_merge
            assert not store.conn.in_transaction
            calls.append((project, repo, pid))
            if change == "offline":
                raise OSError
            if change == "wrong_pr":
                return pr.model_copy(update={"id": 1})
            if change == "closed":
                return pr.model_copy(update={"state": "MERGED"})
            if change == "sync_done":
                syncstate.record(db, ws)
            if change in ("push", "other"):
                todo.mark_dirty(db, branch=("p/R", "main" if change == "push" else "unrelated"))
            return pr

        svc = Service.__new__(Service)
        svc.store, svc.tasks_client = db, object()
        svc.pr_client = SimpleNamespace(pr=fetch)
        svc.issue = lambda key: next(i for i in db.latest_issues() if i.key == key)
        svc._fill_builds = lambda p: None
        monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(svc))
        result = todo.take(store, ws, "me", **select(row))
    assert calls == [("P", "r", 2)]
    assert bool(result["taken"]) == (change in ("none", "other", "sync_done", "expired"))
    assert len(store.list_jobs()) == len(result["taken"])
    if change != "expired":
        assert any(e.get("id") == 1 for e in todo.dirty(store))
    if change in ("offline", "wrong_pr"):
        assert "P/r#2" in result["skipped"][0]["reason"]


def test_selected_issue_point_snapshot_wins_over_older_full_run(store, monkeypatch):
    from contextlib import nullcontext
    from jwu.core.service import Service
    _seed(store)
    ws = store.workspace_id
    run = store.start_sync_run(["mine", "prs:mine"])
    store.finish_sync_run(store.start_sync_run(["mentions"]), {"mentions": 1})
    assert store.pending_board_sync()
    issue = next(i for i in store.latest_issues() if i.key == "AB-4")
    item = next(i for i in todo.build(store, ws, "me", session="S").items if i.key == issue.key)
    with Store(store.path, ws) as db:
        svc = Service.__new__(Service)
        svc.store = db
        svc.tasks_client = object()
        def fetch(key):
            assert key == issue.key
            return issue.model_copy(update={"description": "fresh"})
        svc.issue = fetch
        monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(svc))
        assert todo.take(store, ws, "me", session="S", **select(item))["taken"]
    store.save_issue_snapshot(run, issue, ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1})
    assert store.latest_issues("mine")[0].description == "fresh"
    assert not store.pending_board_sync()


def test_github_selection_respects_owner_and_branch():
    row = todo.Item(1, "todo", "r#42", "Issue", issue_key="r#42")
    one = _pr(2, "Fix #42")
    two = _pr(3, "Other")
    two.source_branch = "fix/42-bug"
    foreign = _pr(4, "Fix #42")
    foreign.project = "elsewhere"
    assert todo.attachments(row, [one, two, foreign], "P") == ["P/r#2", "P/r#3"]


def test_point_refresh_rejects_removed_reviewer(store, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core.service import Service
    _seed(store)
    ws = store.workspace_id
    store.start_sync_run(["mine", "mentions"])
    row = next(i for i in todo.build(store, ws, "rev").items if i.key == "P/r#9")
    def refresh(entries):
        pr = next(p for p in store.latest_prs() if p.id == 9)
        pr.reviewers = []
        store.save_pr_snapshot(store.start_sync_run(["point"]), pr, ["review"])
        return {"refreshed": ["P/r#9"], "failed": []}
    monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(SimpleNamespace(refresh_points=refresh)))
    assert not todo.take(store, ws, "rev", **select(row))["taken"]
    assert not store.list_jobs()


def test_resume_and_take_compete_for_one_cycle(store):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _seed(store)
    ws = store.workspace_id
    old = store.create_job("AB-3", "first")
    store.set_job_status(old.id, "cancelled")
    token = store.get_job(old.id).lifecycle_token
    shown = next(i for i in todo.build(store, ws, "me").items if i.key == old.task_key)
    start = Barrier(2)
    def compete(resume):
        with Store(store.path, ws) as peer:
            start.wait(timeout=10)
            if resume:
                try:
                    peer.reopen_job(old.id, lifecycle_token=token)
                except ValueError:
                    return False
                return True
            return bool(todo.take(peer, ws, "me", **select(shown))["taken"])
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(compete, [False, True])) == [False, True]
    assert len(store.list_jobs(status="active", task_key=old.task_key)) == 1


def test_sibling_pr_blocks_take_and_changes_revision(store):
    _seed(store)
    ws = store.workspace_id
    other = _pr(1, "AB-1: сосед")
    other.repository = "other"
    def show():
        run = store.start_sync_run(["prs:mine"])
        for pr in (_pr(1, "AB-1", conflicted=True), other):
            store.save_pr_snapshot(run, pr, ["mine"])
        store.finish_sync_run(run, {"prs:mine": 2})
        return next(i for i in todo.build(store, ws, "me").items if i.key == "P/r#1")
    old = show()
    for field in ("latest_commit", "source_branch", "target_branch"):
        setattr(other, field, "new")
        current = show()
        assert old.revision != current.revision
        old = current
    owner = store.create_job("", "other")
    store.link_job_pr(owner.id, 1, "P", "other")
    assert todo.take(store, ws, "me", **select(show()))["skipped"][0]["job_id"] == owner.id
    with pytest.raises(ValueError, match="продолжить"):
        local_ops.start_job(store, task_key="AB-1")


def test_board_groups_and_order(store):
    _seed(store)
    board = todo.build(store, store.workspace_id, "me", session="S1")
    by_group = {g: [i.key for i in board.items if i.group == g] for g in todo.GROUPS}
    assert by_group["simple"] == ["P/r#1"]                    # конфликт + сборка без замечаний
    assert set(by_group["fixes"]) == {"P/r#2", "AB-3"}         # needs work (с конфликтом) и возврат QA
    # несделанные: в работе выше не начатого, дальше по приоритету; In Review и PR — не здесь
    assert by_group["todo"] == ["AB-5", "AB-6", "AB-4"]
    assert by_group["review"] == ["P/r#9"]
    assert [i.n for i in board.items] == list(range(1, len(board.items) + 1))
    md = todo.render_md(board)
    assert "| № | PR | Задача |" in md and "🟠 Critical" in md and "**Сессия:** S1" in md


def select(item):
    return {"keys": [item.key], "revisions": [item.revision]}


def test_two_connections_compete_after_reading_same_action(store, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    _seed(store)
    ws = store.workspace_id
    item = todo.build(store, ws, "me").items[0]
    barrier = Barrier(2)
    build = todo.build

    def together(*args, **kwargs):
        snapshot = build(*args, **kwargs)
        if not args[0].conn.in_transaction:
            barrier.wait(timeout=10)
        return snapshot

    def take(name):
        with Store(store.path, ws) as peer:
            return todo.take(peer, ws, "me", session=name, shown_by="", **select(item))

    monkeypatch.setattr(todo, "build", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = list(pool.map(take, ("A", "B")))
    assert sorted(len(r["taken"]) for r in replies) == [0, 1]
    assert len(store.list_jobs()) == 1


def test_same_key_in_two_workspaces_needs_own_revision(store):
    _seed(store)
    first = todo.build(store, store.workspace_id, "me").items[0]
    store.use_workspace(store.create_workspace("another", name="Another").id)
    _seed(store)
    second = todo.build(store, store.workspace_id, "me").items[0]
    assert (first.n, first.key) == (second.n, second.key)
    assert not todo.take(store, store.workspace_id, "me", **select(first))["taken"]
    assert not store.list_jobs()
    assert todo.take(store, store.workspace_id, "me", **select(second))["taken"]


def test_take_is_bound_to_shown_action_and_exclusive(store):
    _seed(store)
    board = todo.build(store, store.workspace_id, "me", session="S1")
    conflict = next(i for i in board.items if i.key == "P/r#1")
    res = todo.take(store, store.workspace_id, "me", **select(conflict), session="S1")
    assert [t["key"] for t in res["taken"]] == ["P/r#1"]
    job = store.get_job(res["taken"][0]["job_id"])
    assert job.task_key == "AB-1" and job.title == "Конфликт и красная сборка PR #1"
    assert job.prs[0].pr_id == 1
    # вторая сессия видит взятое и не берёт его даже группой
    board2 = todo.build(store, store.workspace_id, "me", session="S2")
    taken = next(i for i in board2.items if i.key == "P/r#1")
    assert taken.taken["session"] == "S1"
    res2 = todo.take(store, store.workspace_id, "me", group="simple", session="S2", **select(taken))
    assert res2["taken"] == []
    with pytest.raises(ValueError):
        todo.take(store, store.workspace_id, "me", numbers=[99], session="S2")


def test_board_no_session_registry_and_one_read_per_pr_view(store, monkeypatch):
    _seed(store)
    store.set_meta("session:legacy", '{"cwd":"/private/path"}')
    calls = []
    latest = store.latest_prs

    def count(view=None):
        calls.append(view)
        return latest(view)

    monkeypatch.setattr(store, "latest_prs", count)
    board = todo.build(store, store.workspace_id, "me")
    assert calls == [None, "mine", "review"]
    assert "sessions" not in board.to_dict() and "/private/path" not in json.dumps(board.to_dict())
    assert store.meta_items("session:") == {"session:legacy": '{"cwd":"/private/path"}'}
    assert not store.get_workspace_meta("todo:board:-")


@pytest.mark.parametrize("changed", ["action", "head"])
def test_take_rejects_changed_action_or_head(store, changed):
    _seed(store)
    ws = store.workspace_id
    item = next(i for i in todo.build(store, ws, "me", session="S").items if i.key == "P/r#1")
    run = store.start_sync_run(["prs:mine"])
    pr = _pr(1, "AB-1: конфликт", conflicted=changed != "action", failed=True, needs_work=changed == "action")
    if changed == "head":
        pr.latest_commit = "a" * 40
    store.save_pr_snapshot(run, pr, ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    result = todo.take(store, ws, "me", **select(item), session="S")
    assert not result["taken"] and "заново" in result["skipped"][0]["reason"]
    assert not store.list_jobs()


def test_take_rejects_replaced_snapshot_via_cli(store, monkeypatch):
    from typer.testing import CliRunner
    from jwu.cli import main as cli

    _seed(store)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path))
    runner = CliRunner()
    opts = ["--session", "S", "--no-refresh", "--json"]
    response = runner.invoke(cli.app, ["todo", *opts])
    item = next(i for i in json.loads(response.stdout)["items"] if i["key"] == "AB-4")
    args = ["todo", str(item["n"]), *opts, "--key", item["key"], "--revision"]
    assert runner.invoke(cli.app, args[:-1]).exit_code == 2
    assert runner.invoke(cli.app, args[:-3]).exit_code == 2
    assert not store.list_jobs()
    assert not json.loads(runner.invoke(cli.app, [*args, "stale"]).stdout)["taken"]
    assert json.loads(runner.invoke(cli.app, [*args, item["revision"]]).stdout)["taken"]


@pytest.mark.parametrize("unrelated", [True, False])
def test_take_checks_for_concurrent_sync_after_build(store, monkeypatch, unrelated):
    _seed(store)
    ws = store.workspace_id
    shown = todo.build(store, ws, "me", session="S")
    build = todo.build

    def race(*args, **kw):
        board = build(*args, **kw)
        if store.conn.in_transaction:
            return board
        with Store(store.path) as other:
            if unrelated:
                other.set_meta("stats:fixture", "1")
            else:
                run = other.start_sync_run(["prs:mine"])
                other.finish_sync_run(run, {"prs:mine": 0})
        return board

    monkeypatch.setattr(todo, "build", race)
    result = todo.take(store, ws, "me", **select(shown.items[0]), session="S")
    if unrelated:
        assert result["taken"] and not result["skipped"] and len(store.list_jobs()) == 1
    else:
        assert result["skipped"] and not result["taken"] and not store.list_jobs()


def test_old_session_cannot_pause_reopened_job_or_fake_ownership(store):
    _seed(store)
    ws = store.workspace_id
    board = todo.build(store, ws, "me", session="S")
    item = next(i for i in board.items if i.key == "AB-4")
    jid = todo.take(store, ws, "me", **select(item), session="S")["taken"][0]["job_id"]
    original = store.get_job(jid)
    store.set_job_status(jid, "paused", lifecycle_token=original.lifecycle_token)
    store.reopen_job(jid, lifecycle_token=store.get_job(jid).lifecycle_token)
    store.add_job_record(jid, "Взято сессией «S»")
    assert not store.get_job(jid).assigned_session
    assert store.get_job(jid).status == "active"
    with pytest.raises(ValueError, match="устарел"):
        store.set_job_status(jid, "cancelled", lifecycle_token=original.lifecycle_token)
    store.set_job_status(jid, "paused")
    store.create_job("AB-4")
    with pytest.raises(ValueError, match="активная работа"):
        store.reopen_job(jid, lifecycle_token=store.get_job(jid).lifecycle_token)


def test_reservation_and_close_exclude_each_other(store, tmp_path):
    job = store.create_job("AB-1")
    args = (job.id, job.uid, str(tmp_path / "copy"), str(tmp_path / "repo"), "topic")
    store.reserve_job_worktree(*args)
    with Store(store.path) as peer:
        with pytest.raises(ValueError, match="резервацию"):
            peer.close_job(job.id, summary="must roll back", lifecycle_token=job.lifecycle_token)
        assert peer.get_job(job.id) == job
        other = peer.create_job("AB-2")
        peer.close_job(other.id, lifecycle_token=other.lifecycle_token)
    with pytest.raises(ValueError, match="завершённой"):
        store.add_job_resource(other.id, "port", "1234")
    with pytest.raises(ValueError, match="завершённой"):
        store.reserve_job_worktree(other.id, other.uid, *args[2:])




def test_guides_workspace_overrides_global(store):
    ws = store.workspace_id
    guides.save_guide(store, ws, guides.Guide(name="pw", title="общая", text="g", scope="global"))
    guides.save_guide(store, ws, guides.Guide(name="stand", title="стенд", text="шаги", tag="be"))
    names = {g.name: g.scope for g in guides.list_guides(store, ws)}
    assert names == {"pw": "global", "stand": "workspace"}
    guides.save_guide(store, ws, guides.Guide(name="pw", title="своя", text="w"))
    assert guides.get_guide(store, ws, "pw").title == "своя"
    ctx = store.workspace_context()
    assert "guides_md" in ctx and "`stand`" in ctx["guides_md"]
    with pytest.raises(guides.GuideError):
        guides.save_guide(store, ws, guides.Guide(name="Плохое имя", title="x"))


def test_ports_unique_and_idempotent(store, monkeypatch):
    from jwu.core import jobcleanup

    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    j1 = store.create_job("AB-1", "one")
    j2 = store.create_job("AB-2", "two")
    p1 = jobspace.allocate_ports(store, j1.id, ["db", "web"])
    p2 = jobspace.allocate_ports(store, j2.id, ["db"])
    assert len({*p1.values(), *p2.values()}) == 3
    assert jobspace.allocate_ports(store, j1.id, ["db"]) == {"db": p1["db"]}


def test_board_rendered_for_chat(store):
    from jwu.core import bot

    _seed(store)
    text = bot.render_board(todo.build(store, store.workspace_id, "me", session="telegram"), "work", None)
    assert "🗂 <b>Что делать · work</b>" in text and "AB-6" in text


def test_silent_sync_defers_notifications_to_next_normal(store):
    from types import SimpleNamespace

    from jwu.core.models import Delta
    from jwu.core.service import Service

    sent = []

    class Sender:
        chat_id, token = "42", "fixture"

        def send(self, text, **kw):
            sent.append(text)
            return [1]

    from jwu.core.config import Config

    fake = SimpleNamespace(store=store, notifications_enabled=True, defer_notifications=True,
                           NOTIFY_BACKLOG_META=Service.NOTIFY_BACKLOG_META, workspace=None, cfg=Config(),
                           notifier=lambda: Sender(), _notification_roles=lambda note: {})
    silent = SimpleNamespace(deltas=[Delta(key="AB-1", kind="new_conflict", summary="тихо")], new_mentions=[], notified=False)
    Service._notify_after_sync(fake, silent)
    assert sent == [] and json.loads(store.get_workspace_meta(Service.NOTIFY_BACKLOG_META))["deltas"]
    fake.defer_notifications = False
    normal = SimpleNamespace(deltas=[Delta(key="AB-2", kind="build_failed", summary="громко")], new_mentions=[], notified=False)
    Service._notify_after_sync(fake, normal)
    assert len(sent) == 1 and "AB-1" in sent[0] and "AB-2" in sent[0]
    assert not store.get_workspace_meta(Service.NOTIFY_BACKLOG_META)



def test_two_prs_for_one_task_are_flagged_and_linked(store):
    _seed(store)
    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, _pr(1, "AB-1: конфликт", conflicted=True, failed=True), ["mine"])
    store.save_pr_snapshot(run, PR(id=4, title="AB-1: бэкпорт", project="P", repository="other", state="OPEN",
                                   conflicted=True), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 2})
    board = todo.build(store, store.workspace_id, "me", session="S")
    item = next(i for i in board.items if i.key == "P/r#1")
    assert any("ещё PR по задаче: other#4" in p for p in item.problems)
    res = todo.take(store, store.workspace_id, "me", **select(item), session="S")
    job = store.get_job(res["taken"][0]["job_id"])
    assert {(p.repo, p.pr_id) for p in job.prs} == {("r", 1), ("other", 4)}


def test_addon_board_group_first_taken_by_addon_and_hides_its_jobs(store, monkeypatch):
    """Группа доски от аддона: встаёт первой, пункт берёт сам аддон, его работы доска не закрывает."""
    import types

    from jwu.core import addons

    made = []

    def take(st, key, session):
        from jwu.addon_api import assign_locked
        job = assign_locked(st, key, session, f"🔸 {key}")
        made.append((key, session))
        return {"job_id": job.id, "created": True}

    mod = types.ModuleType("fake")
    mod.JWU_API = 4
    mod.board_groups = lambda: [{"group": "asks", "title": "🔸 Вопросы",
                                 "items": lambda st, wid, login: [{"key": "В1", "title": "почему падает", "problems": ["ivan"]}],
                                 "take_locked": take, "hide_job": lambda job: job.title.startswith("🔸")}]
    monkeypatch.setattr(addons, "_entry_points", lambda: [types.SimpleNamespace(
        name="fake", dist=types.SimpleNamespace(version="1"), load=lambda: mod)])
    monkeypatch.setattr(addons, "_cache", None)
    try:
        assert todo.groups()[0] == "asks" and todo.group_titles()["asks"] == "🔸 Вопросы"
        board = todo.build(store, store.workspace_id, "me", session="S1")
        item = board.items[0]
        assert (item.group, item.key, item.problems) == ("asks", "В1", ["ivan"])
        assert "### 🔸 Вопросы · 1" in todo.render_md(board)
        res = todo.take(store, store.workspace_id, "me", **select(item), session="S1")
        assert res["taken"][0]["group"] == "asks" and made == [("В1", "S1")]
        board = todo.build(store, store.workspace_id, "me", session="S1")
        assert not any(i.group == "close" for i in board.items)       # служебная работа аддона — не «закрыть»
    finally:
        addons._cache = None


def test_board_move_reply_close_groups(store):
    from jwu.core.models import Mention

    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_issue_snapshot(run, Issue(key="AB-8", summary="Апрувнуто", status="In Review", priority="Major"), ["mine"])
    store.save_pr_snapshot(run, PR(id=8, title="AB-8: готово", project="P", repository="r", state="OPEN",
                                   conflicted=False,
                                   reviewers=[Reviewer(name="x", approved=True, status="APPROVED")]), ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1, "prs:mine": 1})
    store.add_mentions([Mention(task_key="AB-9", comment_id="1", author="Петя", text="[~me] глянь?",
                                created="2026-10-26T10:00:00+03:00", summary="Чужая задача")])
    gone = store.create_job("AB-77", "старая работа")            # задачи нет среди моих
    board = todo.build(store, store.workspace_id, "me", session="S")
    groups = {i.group: i for i in board.items}
    assert groups["move"].key == "P/r#8" and "перевести задачу в тестирование" in groups["move"].problems[-1]
    assert groups["reply"].issue_key == "AB-9" and "Петя" in groups["reply"].problems[0]
    assert groups["close"].key == f"#{gone.id}"
    res = todo.take(store, store.workspace_id, "me", **select(groups["close"]), session="S")
    assert res["taken"] == [] and "jwu-close-job" in res["skipped"][0]["reason"]


def test_render_has_no_session_registry():
    from jwu.core.todo import Board, render_md

    board = Board(items=[], synced_ago="сейчас", session="A")
    text = render_md(board)
    assert "Сессии:" not in text
    assert "Z" not in text and "молчит" not in text and "освободи" not in text


def _approved_pr(pr_id, repo="r", *, conflicted: bool | None = False, **kw):
    return PR(id=pr_id, title=f"AB-{pr_id}: готово", project="P", repository=repo, state="OPEN",
              conflicted=conflicted, reviewers=[Reviewer(name="x", approved=True, status="APPROVED")], **kw)


def test_approved_pr_unknown_conflict_not_in_move(store):
    """Апрувы есть, но merge неизвестен — не «двигать», а simple с пометкой."""
    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_issue_snapshot(run, Issue(key="AB-9", summary="готово", status="In Review"), ["mine"])
    store.save_pr_snapshot(run, _approved_pr(9, conflicted=None), ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1, "prs:mine": 1})
    board = todo.build(store, store.workspace_id, "me")
    by_pr = {i.pr["id"]: i for i in board.items if i.pr}
    assert by_pr[9].group == "simple"
    assert "конфликт: неизвестно" in ", ".join(by_pr[9].problems)
    assert [i for i in board.items if i.group == "move" and i.pr and i.pr["id"] == 9] == []


@pytest.mark.parametrize("field", ["ci_unavailable", "queue_unavailable"])
def test_unknown_ci_never_suggests_build_or_move(store, field):
    ws = store.workspace_id
    for required in ("*", "-"):
        store.set_workspace_settings(ws, {todo.BUILD_REQUIRED_SETTING: required})
        for head in ("old", "new"):
            run = store.start_sync_run(["prs:mine"])
            pr = _approved_pr(1, latest_commit=head, **{field: True})
            store.save_pr_snapshot(run, pr, ["mine"])
            store.finish_sync_run(run, {"prs:mine": 1})
            assert "недоступ" in todo.build_cell(pr, True)
            assert not any(i.group in ("build", "move") for i in todo.build(store, ws, "me").items)
        run = store.start_sync_run(["prs:mine"])
        store.save_pr_snapshot(run, _approved_pr(1, latest_commit="new"), ["mine"])
        store.finish_sync_run(run, {"prs:mine": 1})
        assert [i.group for i in todo.build(store, ws, "me").items] == ["build" if required == "*" else "move"]


def test_unavailable_pr_list_suppresses_stale_build_and_move(store):
    from jwu.core import syncstate

    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, _approved_pr(1), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    syncstate.record(store, store.workspace_id, failed=["prs:mine"])
    for required in ("*", "-"):
        store.set_workspace_settings(store.workspace_id, {todo.BUILD_REQUIRED_SETTING: required})
        assert not any(i.group in ("build", "move") for i in todo.build(store, store.workspace_id, "me").items)


def test_board_build_gate_like_conflict(store):
    """Где CI присылает сборки, без зелёной на последнем коммите PR не «двигают»:
    нет и не в очереди — «🧪 Запустить сборку»; в очереди или идёт — «двигать», но «дождаться»."""
    green = [BuildStatus(state="SUCCESSFUL", key="ci", url="u1")]
    running = [BuildStatus(state="INPROGRESS", key="ci", url="u2")]
    run = store.start_sync_run(["mine", "prs:mine"])
    for n in (1, 2, 3, 4, 5):
        store.save_issue_snapshot(run, Issue(key=f"AB-{n}", summary="з", status="In Review", priority="Major"), ["mine"])
    store.save_pr_snapshot(run, _approved_pr(1, builds=green), ["mine"])          # зелёная
    store.save_pr_snapshot(run, _approved_pr(2), ["mine"])                        # нет и не в очереди
    store.save_pr_snapshot(run, _approved_pr(3, build_queued=True), ["mine"])     # в очереди
    store.save_pr_snapshot(run, _approved_pr(4, builds=running), ["mine"])        # идёт
    store.save_pr_snapshot(run, _approved_pr(5, repo="nobuilds"), ["mine"])       # CI статусы не шлёт
    store.finish_sync_run(run, {"tasks:mine": 5, "prs:mine": 5})
    syncstate.record(store, store.workspace_id)
    board = todo.build(store, store.workspace_id, "me", session="S")
    by_pr = {i.pr["id"]: i for i in board.items if i.pr}
    assert by_pr[1].group == "move" and "сборка: ✓ зелёная" in by_pr[1].problems
    assert "апрувы и зелёная сборка" in by_pr[1].problems[-1]
    assert by_pr[2].group == "build" and by_pr[2].problems == [todo.NO_BUILD] and by_pr[2].pr["approvals"] == "1/1 ✓"
    assert by_pr[3].group == "move" and "сборка в очереди" in by_pr[3].problems[-1]
    assert by_pr[4].group == "move" and "сборка идёт" in by_pr[4].problems[-1]
    assert by_pr[5].group == "move" and "CI сборку не сообщает" in by_pr[5].problems[-1]
    md = todo.render_md(board)
    assert todo.GROUP_TITLES["build"] in md and "| Сборка |" in md and "⏳ в очереди" in md
    res = todo.take(store, store.workspace_id, "me", **select(by_pr[2]), session="S")
    assert store.get_job(res["taken"][0]["job_id"]).title.startswith("Запустить сборку PR #2")


def test_configured_review_check_gates_build_on_current_head(store):
    from jwu.core.config import Config
    from jwu.core.service import Service

    store.set_workspace_settings(store.workspace_id, {
        todo.BUILD_REQUIRED_SETTING: "*", todo.AI_REVIEW_KEY_SETTING: "example-review",
        Service.NOT_TESTS_SETTING: "lint-*,example-review",
    })
    service = Service(Config(), None, None, store)
    run = store.start_sync_run(["prs:mine"])
    for n, state in enumerate(("FAILED", "INPROGRESS", None, "SUCCESSFUL", "SUCCESSFUL"), 1):
        builds = [BuildStatus(key="EXAMPLE-REVIEW", state=state)] if state else []
        if n == 5:
            builds.extend([BuildStatus(key="lint-docs", state="FAILED"), BuildStatus(key="unit", state="SUCCESSFUL")])
        pr = _approved_pr(n, builds=builds)
        service._mark_build_kinds(pr)
        if n == 4:
            assert not pr.build_state  # зелёное ревью — не сборка
        if n == 5:
            assert [b.kind for b in pr.builds] == ["other", "other", "tests"]
        store.save_pr_snapshot(run, pr, ["mine"])
    store.save_pr_snapshot(run, _approved_pr(6, repo="plain"), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 6})
    board = todo.build(store, store.workspace_id, "me", session="S")
    by_pr = {i.pr["id"]: i for i in board.items if i.pr}
    assert {n: i.group for n, i in by_pr.items()} == {
        1: "fixes", 2: "ai_review_wait", 3: "ai_review_wait", 4: "build", 5: "move", 6: "build"
    }
    assert "нейроревью не пройдено" in by_pr[1].problems
    assert "Ожидает нейроревью" in todo.render_md(board)
    result = todo.take(store, store.workspace_id, "me", **select(by_pr[2]), session="S")
    assert not result["taken"] and result["skipped"]
    store.set_workspace_meta("todo:board:old", json.dumps([
        {"n": 1, "key": by_pr[1].key, "group": "build"},
    ]))
    result = todo.take(store, store.workspace_id, "me", keys=[by_pr[1].key], revisions=["old"], session="old")
    assert not result["taken"] and "нейроревью не пройдено" in result["skipped"][0]["reason"]


@pytest.mark.parametrize("key", [None, "", "different-review"])
def test_board_ignores_unconfigured_review_status(store, key):
    ws = store.workspace_id
    run = store.start_sync_run(["prs:mine"])
    checks = [BuildStatus(key="example-review", state="FAILED", kind="other")]
    store.save_pr_snapshot(run, _approved_pr(1, builds=checks), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    settings = {todo.BUILD_REQUIRED_SETTING: "*"}
    if key is not None:
        settings[todo.AI_REVIEW_KEY_SETTING] = key
    store.set_workspace_settings(ws, settings)
    [item] = [i for i in todo.build(store, ws, "me").items if i.pr]
    assert item.group == "build" and item.problems == [todo.NO_BUILD]


def test_build_required_setting(store):
    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_pr_snapshot(run, _approved_pr(2), ["mine"])
    store.save_pr_snapshot(run, _approved_pr(5, repo="nobuilds"), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 2})
    ws = store.workspace_id
    store.set_workspace_settings(ws, {todo.BUILD_REQUIRED_SETTING: "*"})
    groups = {i.pr["id"]: i.group for i in todo.build(store, ws, "me").items if i.pr}
    assert groups == {2: "build", 5: "build"}
    store.set_workspace_settings(ws, {todo.BUILD_REQUIRED_SETTING: "-"})
    groups = {i.pr["id"]: i.group for i in todo.build(store, ws, "me").items if i.pr}
    assert groups == {2: "move", 5: "move"}
    store.set_workspace_settings(ws, {todo.BUILD_REQUIRED_SETTING: "NoBuilds"})
    groups = {i.pr["id"]: i.group for i in todo.build(store, ws, "me").items if i.pr}
    assert groups == {2: "move", 5: "build"}


def test_no_build_with_conflict_stays_simple(store):
    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_pr_snapshot(run, PR(id=7, project="P", repository="r", state="OPEN", conflicted=True), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    store.set_workspace_settings(store.workspace_id, {todo.BUILD_REQUIRED_SETTING: "*"})
    [item] = [i for i in todo.build(store, store.workspace_id, "me").items if i.pr]
    assert item.group == "simple" and item.problems == ["конфликт", todo.NO_BUILD]


def test_approvals_cell():
    two = [Reviewer(name="a", approved=True), Reviewer(name="b", approved=False)]
    assert todo.approvals_cell(PR(id=1, reviewers=two)) == "1/2"
    assert todo.approvals_cell(PR(id=1, reviewers=two[:1])) == "1/1 ✓"
    assert todo.approvals_cell(PR(id=1)) == "нет ревьюеров"


def test_board_demo_group(store):
    """Dev at stand и Demo — своя группа «🎬 Демо и подготовка»: не «несделанные» и не «двигать»."""
    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_issue_snapshot(run, Issue(key="AB-1", summary="на стенде", status="Dev at stand", priority="Major"), ["mine"])
    store.save_issue_snapshot(run, Issue(key="AB-2", summary="к показу", status="Demo", priority="High"), ["mine"])
    store.save_issue_snapshot(run, Issue(key="AB-3", summary="в работе", status="In Progress"), ["mine"])
    store.save_pr_snapshot(run, _approved_pr(2), ["mine"])      # PR задачи на демо: апрувы есть, сборки нет
    store.finish_sync_run(run, {"tasks:mine": 3, "prs:mine": 1})
    store.set_workspace_settings(store.workspace_id, {todo.BUILD_REQUIRED_SETTING: "*"})
    board = todo.build(store, store.workspace_id, "me")
    groups = {i.issue_key: i for i in board.items}
    assert groups["AB-1"].group == "demo" and groups["AB-1"].pr is None
    assert groups["AB-2"].group == "demo" and groups["AB-2"].problems == ["r#2 · апрувы 1/1 ✓"]
    assert groups["AB-3"].group == "todo"
    assert [i for i in board.items if i.group in ("move", "build")] == []
    assert todo.GROUP_TITLES["demo"] in todo.render_md(board)
    store.set_workspace_settings(store.workspace_id, {todo.DEMO_STATUSES_SETTING: "demo"})
    groups = {i.issue_key: i for i in todo.build(store, store.workspace_id, "me").items}
    # Dev at stand больше не демо — но и не пропадает: в «сделать» с пометкой про статус
    assert groups["AB-2"].group == "demo" and groups["AB-1"].group == "todo"
    assert "не из настроек доски" in groups["AB-1"].problems[0]


def test_board_links_tasks_and_prs(store):
    """Ключ задачи — ссылка в трекер, PR — ссылка на сам PR; адреса нет — простой текст."""
    run = store.start_sync_run(["mine", "prs:mine"])
    store.save_issue_snapshot(run, Issue(key="AB-2", summary="готово", status="In Progress"), ["mine"])
    store.save_pr_snapshot(run, _approved_pr(2, conflicted=True, url="https://git.example/pr/2"), ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1, "prs:mine": 1})
    board = todo.build(store, store.workspace_id, "me")
    [item] = [i for i in board.items if i.pr]
    assert item.pr["url"] == "https://git.example/pr/2"
    assert "[r#2](https://git.example/pr/2)" in todo.render_md(board)
    board.task_base = "https://jira.example/"
    md = todo.render_md(board)
    assert "[**AB-2**](https://jira.example/browse/AB-2)" in md
    board.task_base, item.pr["url"] = "", ""
    md = todo.render_md(board)
    assert "| **AB-2** |" in md and "| r#2 |" in md


def test_task_url_jira_and_github():
    from jwu.core.models import task_url

    assert task_url("https://jira.example/", "AB-1") == "https://jira.example/browse/AB-1"
    assert task_url("https://github.com", "repo#42", "me") == "https://github.com/me/repo/issues/42"
    assert task_url("", "AB-1") == ""


def test_take_starts_new_review_fix_cycle_after_close(store):
    _seed(store)
    key = "P/r#2"

    def take_cycle(session):
        board = todo.build(store, store.workspace_id, "me", session=session)
        item = next(i for i in board.items if i.key == key)
        assert item.group == "fixes" and item.taken is None
        result = todo.take(store, store.workspace_id, "me", **select(item), session=session)
        assert not result["skipped"]
        return result["taken"][0]["job_id"]

    old_id = take_cycle("first")
    store.set_job_status(old_id, "done")
    new_id = take_cycle("follow-up")
    assert new_id != old_id
    assert store.get_job(old_id).status == "done"
    job = store.get_job(new_id)
    assert job.status == "active"
    assert [(pr.project, pr.repo, pr.pr_id) for pr in job.prs] == [("P", "r", 2)]


def test_take_resolves_by_shown_board_not_rebuilt(store):
    """Состав доски сменился между показом и взятием: номер берёт показанное или отказ."""
    _seed(store)
    shown = todo.build(store, store.workspace_id, "me", session="Orc")
    n = {i.key: i.n for i in shown.items}
    assert n["AB-3"] < n["P/r#2"]                       # обе в «правках», AB-3 выше
    # взяли AB-3 для воркера — взятое уезжает вниз группы, свежая доска поменяла бы номера местами
    rows = {i.key: i for i in shown.items}
    res = todo.take(store, store.workspace_id, "me", **select(rows["AB-3"]), session="Worker-A", shown_by="Orc")
    assert [t["key"] for t in res["taken"]] == ["AB-3"]
    # следующее взятие по тому же показу: номер P/r#2 — это P/r#2, а не AB-3
    res = todo.take(store, store.workspace_id, "me", **select(rows["P/r#2"]), session="Orc")
    assert [t["key"] for t in res["taken"]] == ["P/r#2"]
    # работа по пункту закрыта, пункт снова свободен — номер всё равно значит показанное
    store.set_job_status(res["taken"][0]["job_id"], "done")
    res = todo.take(store, store.workspace_id, "me", **select(rows["AB-5"]), session="Worker-B", shown_by="Orc")
    assert [t["key"] for t in res["taken"]] == ["AB-5"]
    # ожидаемый ключ разошёлся с показанным — отказ, ничего не взято
    res = todo.take(store, store.workspace_id, "me", numbers=[n["AB-6"]], session="Worker-C", shown_by="Orc",
                    keys=["AB-999"], revisions=[rows["AB-6"].revision])
    assert res["taken"] == [] and "покажи доску заново" in res["skipped"][0]["reason"]
    # взятие не перезаписало показанную доску
    assert store.get_workspace_meta("todo:board:Orc") is None
    with pytest.raises(ValueError):
        todo.take(store, store.workspace_id, "me", numbers=[1, 2], session="X", keys=["AB-1"])


def test_review_job_not_closed_as_gone_task(store):
    """Работа ревью чужого PR: задача не моя — это не повод «закрыть работу»."""
    _seed(store)
    board = todo.build(store, store.workspace_id, "me", session="S")
    item = next(i for i in board.items if i.key == "P/r#9")
    job_id = todo.take(store, store.workspace_id, "me", **select(item), session="S")["taken"][0]["job_id"]
    board = todo.build(store, store.workspace_id, "me", session="S")
    assert not [i for i in board.items if i.group == "close"]
    # PR смержили — ревью больше не нужно
    run = store.start_sync_run(["prs:review"])
    store.save_pr_snapshot(run, _pr(9, "B-1: чужой", author="alice").model_copy(update={"state": "MERGED"}), ["review"])
    store.finish_sync_run(run, {"prs:review": 0})
    close = [i for i in todo.build(store, store.workspace_id, "me", session="S").items if i.group == "close"]
    assert [i.key for i in close] == [f"#{job_id}"] and "смержен" in close[0].problems[0]


def test_task_in_unknown_status_not_lost(store):
    """Задача на мне в статусе вне настроек (Backlog, свой статус) — на доске, не пропадает."""
    run = store.start_sync_run(["mine"])
    for issue in (Issue(key="AB-20", summary="Блокер в бэклоге", status="Backlog", priority="Blocker"),
                  Issue(key="AB-21", summary="Свой статус", status="Waiting for spec", priority="Major"),
                  Issue(key="AB-22", summary="На тестах", status="Ready for Test"),
                  Issue(key="AB-23", summary="Готово", status="Done"),
                  Issue(key="AB-24", summary="Ревью", status="Code Review")):
        store.save_issue_snapshot(run, issue, ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 5})
    board = todo.build(store, store.workspace_id, "me", session="S")
    todo_items = {i.key: i for i in board.items if i.group == "todo"}
    assert set(todo_items) == {"AB-20", "AB-21"}
    assert todo_items["AB-20"].problems == [] and "не из настроек доски" in todo_items["AB-21"].problems[0]
    assert "backlog" in board.to_dict()["statuses"]["todo"]


def test_point_refresh_after_jwu_action(store, monkeypatch):
    """jwu запушил мерж — PR с конфликтом дотягивается точечно: доска видит снятый конфликт сразу,
    пункт помечен «обновлено jwu», а дельта следующего синка считается от настоящего синка."""
    from types import SimpleNamespace

    from jwu.core.service import Service

    _seed(store)
    store.set_meta("daemon:last_pass", "2026-11-03T05:00:00+00:00")
    assert any(i.key == "P/r#1" for i in todo.build(store, store.workspace_id, "me").items)
    todo.mark_dirty(store, branch=("P/r", "AB-1-fix"))
    todo.mark_dirty(store, pr=("P", "r", 1))
    todo.mark_dirty(store, pr=("P", "r", 1))                                # без дублей
    assert len(todo.dirty(store)) == 2
    fixed = _pr(1, "AB-1: конфликт")                                        # конфликт снят, сборка зелёная
    fixed.builds = [BuildStatus(state="SUCCESSFUL", key="b", name="b", url="")]
    svc = Service.__new__(Service)
    svc.store = store
    svc.tasks_client = None
    client = SimpleNamespace(
        pr=lambda p, r, i, **kw: fixed.model_copy(update={"conflicted": None}),
        merge_status=lambda p, r, i: {"conflicted": False, "canMerge": True},
    )
    monkeypatch.setattr(svc, "pr_client", client, raising=False)
    svc._fill_builds = lambda pr: None
    svc._fill_tasks = lambda pr: None
    res = todo.refresh_dirty(store, svc)
    assert res["refreshed"] == ["P/r#1"] and todo.dirty(store) == []
    board = todo.build(store, store.workspace_id, "me")
    assert not any(i.key == "P/r#1" and i.group == "simple" for i in board.items)
    # PR больше не на доске как проблема — но в составе «моих» остался (состав не трогаем)
    [refreshed] = [p for p in store.latest_prs("mine") if p.id == 1]
    assert refreshed.conflicted is False and refreshed.can_merge is True
    # дельты: следующий синк сравнивает с прошлым НАСТОЯЩИМ снапшотом, а не с точечным
    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, fixed, ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    kinds = {d.kind for d in store.compute_changes(run)}
    assert "build_fixed" in kinds, kinds          # от точечного снапшота дельты бы не было


def test_background_refresh_keeps_concurrent_push_and_checks_target(store):
    from types import SimpleNamespace
    from jwu.core.service import Service
    _seed(store)
    pr = next(p for p in store.latest_prs() if p.id == 2)
    pr.target_branch = "main"
    store.save_pr_snapshot(store.start_sync_run(["point"]), pr, ["mine"])
    todo.mark_dirty(store, branch=("P/r", "main"))
    def fetch(*ref, **kw):
        assert ref == ("P", "r", 2)
        with Store(store.path, store.workspace_id) as other:
            todo.mark_dirty(other, branch=("P/r", "main"))
            todo.mark_dirty(other, issue="OTHER-1")
        return pr
    svc = Service.__new__(Service)
    svc.store = store
    svc.pr_client = SimpleNamespace(pr=fetch)
    svc._fill_builds = lambda p: None
    assert todo.refresh_dirty(store, svc)["refreshed"] == ["P/r#2"]
    assert [e["kind"] for e in todo.dirty(store)] == ["branch", "issue"]


def test_fresh_marker_shown_until_next_sync(store):
    _seed(store)
    store.set_workspace_meta("sync:state", json.dumps({"success": "2026-11-03T05:00:00+00:00"}))
    store.set_workspace_meta(todo.FRESH_META, json.dumps({"AB-5": "2026-11-03T06:00:00+00:00"}))
    item = next(i for i in todo.build(store, store.workspace_id, "me").items if i.key == "AB-5")
    assert item.fresh and "обновлено jwu" in todo.render_md(todo.build(store, store.workspace_id, "me"))
    store.set_meta("daemon:last_pass", "2026-11-03T07:00:00+00:00")
    assert next(i for i in todo.build(store, store.workspace_id, "me").items if i.key == "AB-5").fresh
    store.set_workspace_meta("sync:state", json.dumps({"success": "2026-11-03T07:00:00+00:00"}))
    item = next(i for i in todo.build(store, store.workspace_id, "me").items if i.key == "AB-5")
    assert item.fresh == ""


def test_jobs_on_uses_local_day_not_utc(store):
    """Запись в 01:30 по UTC+7 — это 18:30 UTC прошлого дня: по местному она «сегодня»."""
    from zoneinfo import ZoneInfo

    job = store.create_job("AB-1", "ночная работа")
    store.add_job_record(job.id, "сделал ночью", "phase")
    store.conn.execute("UPDATE job_records SET ts = ? WHERE job_id = ?", ("2026-11-01T18:30:00+00:00", job.id))
    store.conn.commit()
    plus7 = ZoneInfo("Asia/Bangkok")
    rows = store.jobs_on("2026-11-02", plus7)
    assert [r["id"] for r in rows] == [job.id] and rows[0]["today"][0].startswith("01:30 [phase]")
    assert store.jobs_on("2026-11-01", plus7) == []
    assert [r["id"] for r in store.jobs_on("2026-11-01", ZoneInfo("Europe/Moscow"))] == [job.id]   # 21:30 МСК


def test_mention_merged_into_task_item_and_goal(store):
    """Упоминание по задаче, которая уже на доске, — не второй пункт, а коммент к её пункту;
    вернули в работу + ждут ответа — цель «Разбор возврата QA»."""
    from jwu.core.models import Mention

    run = store.start_sync_run(["mine"])
    store.save_issue_snapshot(run, Issue(key="AB-16", summary="Вернули", status="Selected for Development"), ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1})
    store.add_mentions([
        Mention(task_key="AB-16", comment_id="9", author="QA", text="[~me] не работает", created="2026-11-05T05:00:00+00:00"),
        Mention(task_key="AB-99", comment_id="7", author="PM", text="[~me] глянь", created="2026-11-05T05:00:00+00:00",
                summary="Чужая")])
    syncstate.record(store, store.workspace_id)
    board = todo.build(store, store.workspace_id, "me", session="A")
    rows = [(i.group, i.key) for i in board.items]
    assert rows.count(("todo", "AB-16")) == 1 and ("reply", "AB-16 ↩") not in rows
    assert ("reply", "AB-99 ↩") in rows                                  # задачи нет на доске — своя строка
    item = next(i for i in board.items if i.key == "AB-16")
    assert item.reply.startswith("QA:") and "↩ QA" in todo.render_md(board)
    res = todo.take(store, store.workspace_id, "me", **select(item), session="A")
    assert res["taken"][0]["goal"] == "Разбор возврата QA"


def test_taken_via_other_item_and_asked_number(store):
    """Два пункта одной задачи (два PR): взят один — у второго «через №N»; в ответе — запрошенный номер."""
    _seed(store)
    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, _pr(1, "AB-1: конфликт", conflicted=True, failed=True), ["mine"])
    store.save_pr_snapshot(run, _pr(5, "AB-1: вторая ветка", needs_work=True), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 2})
    shown = todo.build(store, store.workspace_id, "me", session="A")
    n = {i.key: i.n for i in shown.items}
    # пока смотрели, доска поменялась: AB-3 взяли и он уехал вниз «правок» — P/r#5 на свежей доске выше
    rows = {i.key: i for i in shown.items}
    todo.take(store, store.workspace_id, "me", **select(rows["AB-3"]), session="Other", shown_by="A")
    res = todo.take(store, store.workspace_id, "me", numbers=[n["P/r#5"]], session="A", **select(rows["P/r#5"]))
    assert res["taken"][0]["n"] == n["P/r#5"]
    fresh = todo.build(store, store.workspace_id, "me", session="B")
    first = next(i for i in fresh.items if i.key == "P/r#1")
    second = next(i for i in fresh.items if i.key == "P/r#5")
    assert first.taken["via"] == second.n and "через №" in todo.render_md(fresh)
    assert "via" not in second.taken
