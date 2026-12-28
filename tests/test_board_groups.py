import pytest

from jwu.core import board_groups, bot, syncstate, todo
from jwu.core.models import BuildStatus, Issue, PR
from jwu.core.store import Store
from jwu.web.server import Dashboard


@pytest.fixture
def state(tmp_path):
    with Store(tmp_path / "groups.db") as store:
        ws = store.get_workspace_by_slug("work")
        store.use_workspace(ws.id)
        run = store.start_sync_run(["mine", "prs:mine", "prs:review"])
        for key, status in [("APP-1","Defect"), ("APP-2","In Review"), ("DEMO-3","Defect"),
                            ("APP-4","To Do"), ("APP-5","In Review")]:
            store.save_issue_snapshot(run, Issue(key=key, summary="Example", status=status), ["mine"])
        for n, key in enumerate(["APP-2", "DEMO-3", "REV-1", "REV-1", "REV-2"], 1):
            pr = PR(id=n, project="P", repository="api", title=key, state="OPEN",
                    conflicted=False, latest_commit=str(n)*40,
                    builds=[BuildStatus(key="build", state="SUCCESSFUL", name="build")])
            store.save_pr_snapshot(run, pr, ["mine" if n <= 2 else "review"])
        store.finish_sync_run(run, {"tasks:mine":5, "prs:mine":2, "prs:review":3})
        syncstate.record(store, ws.id)
        yield store, ws


def groups():
    return [
        {"name":"Мои PR", "rules":[{"source":"prs"}]},
        {"name":"QA", "rules":[{"source":"tasks", "statuses":["defect"]}]},
        {"name":"Важные", "rules":[{"source":"tasks", "statuses":["Defect","In Review"], "prefixes":["app-"]},
                                  {"source":"review", "prefixes":["REV"]}]},
        {"name":"Мои ревью", "rules":[{"source":"review"}]},
    ]


def save(state, layout):
    store, ws = state
    return board_groups.save(store, ws, dict(groups=layout, version=board_groups.version(ws, board_groups.read(store, ws.id))))


def test_same_item_in_multiple_sections_stays_one_action(state):
    store, ws = state
    save(state, groups())
    board = todo.build(store, ws.id, "", session="worker")
    items = {i.key: i for i in board.items}
    assert len(items) == len(board.items)
    assert "APP-4" not in items and items["APP-5"].sections == ["Важные"]
    assert items["APP-1"].sections == ["QA", "Важные"]
    assert items["DEMO-3"].sections == ["QA"]
    assert items["P/api#2"].sections == ["Мои PR"]
    assert items["P/api#1"].sections == ["Мои PR"]
    assert items["P/api#3"].sections == ["Важные","Мои ревью"]
    md = todo.render_md(board)
    assert [line.split(" · ")[0] for line in md.splitlines() if line.startswith("### ")] == [
        "### Мои PR", "### QA", "### Важные", "### Мои ревью"]
    assert md.count("**APP-1**") == 2
    assert "Мои ревью" in bot.render_board(board, ws.slug, None)
    assert board.to_dict()["sections"] == [g["name"] for g in groups()]
    with Dashboard(store.path, ["work"], admin=True, manual_jobs=True, rpc_only=True) as srv:
        page = srv.dispatch("view", dict(page="tasks", ws="work"))["data"]
        assert page["groupSettings"]["custom"]
        card, = [c for c in page["cards"] if c["key"] == "APP-1"]
        assert card["sections"] == ["QA", "Важные"]
    row = items["APP-1"]
    result = todo.take(store, ws.id, "", session="worker", keys=[row.key]*2, revisions=[row.revision]*2)
    assert len(result["taken"]) == len(store.list_jobs()) == 1


def test_one_review_batch_links_every_pr_of_the_same_task(state):
    store, ws = state
    save(state, groups())
    reviews = [i for i in todo.build(store, ws.id, "", session="worker").items if i.group == "review"]
    assert len(reviews) == 3
    result = todo.take(store, ws.id, "", session="worker", keys=[i.key for i in reviews],
                       revisions=[i.revision for i in reviews])
    assert not result["skipped"] and len(result["taken"]) == 3
    jobs = store.list_jobs()
    assert len(jobs) == 2 and all(j.assigned_session == "worker" for j in jobs)
    assert {pr.pr_id for j in jobs for pr in j.prs} == {3,4,5}
    first, second = [("P", "api", n) for n in (3, 4)]
    prs = {(p.project, p.repository, p.id): p for p in store.latest_prs("review")}
    prs[first].state = "MERGED"
    assert not todo._review_gone([first, second], prs, {second})
    assert todo._review_gone([first, second], prs, set())


def test_review_status_filter_uses_linked_issue_without_claiming_ownership(state):
    store, ws = state
    store.save_issue_snapshot(store.start_sync_run(["point"]), Issue(key="REV-1", status="In Review"), [])
    save(state, [{"name":"Очередь", "rules":[{"source":"review", "statuses":["in review"]}]},
                 {"name":"Задачи", "rules":[{"source":"tasks", "prefixes":["REV"]}]}])
    assert [i.key for i in todo.build(store, ws.id, "").items] == ["P/api#3", "P/api#4"]


def test_admin_editor_stale_routing_and_reset(state):
    store, ws = state
    other = store.create_workspace("other")
    with Dashboard(store.path, ["work","other"], admin=True, rpc_only=True) as srv:
        def settings():
            return srv.dispatch("view", dict(page="tasks", ws="work"))["data"]["groupSettings"]
        initial = settings()
        assert not initial["custom"] and initial["groups"]
        request = dict(ws="work",payload=dict(groups=groups(),version=initial["version"]))
        assert not srv.dispatch("board-groups", dict(request,ws="other"))["ok"]
        assert srv.dispatch("board-groups",request)["ok"]
        assert not srv.dispatch("board-groups",request)["ok"]
        assert not board_groups.read(store, other.id)
        row = todo.build(store,ws.id,"").items[0]
        assert srv.dispatch("board-groups",dict(ws="work",payload=dict(groups=None,version=settings()["version"])))["ok"]
        assert not settings()["custom"]
        assert not todo.take(store,ws.id,"",keys=[row.key],revisions=[row.revision])["taken"]
    with Dashboard(store.path,["work"],rpc_only=True) as reader, pytest.raises(PermissionError):
        reader.dispatch("board-groups",request)


@pytest.mark.parametrize("bad", [[], [{}], [{"name":"Bad", "rules":[{"source":"unknown"}]}],
    [{"name":"Bad", "rules":[{"source":"tasks","statuses":"To Do"}]}],
    [{"name":"a\nb","rules":[{"source":"review"}]}], groups()*2])
def test_bad_layout_cannot_replace_saved_groups(state,bad):
    store, ws = state
    save(state,groups())
    before = store.workspace_settings(ws.id)
    with pytest.raises(ValueError):
        save(state,bad)
    assert store.workspace_settings(ws.id) == before
