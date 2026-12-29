"""Only local fixtures, including the read-only HTTP connection contract."""

import json

import pytest

from jwu.core import syncstate, todo
from jwu.core.models import BuildStatus, Issue, PR, Reviewer
from jwu.core.store import Store
from jwu.web import board


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "dashboard.db")
    db.use_workspace(db.get_workspace_by_slug("work").id)
    db.set_workspace_settings(db.workspace_id, {todo.AI_REVIEW_KEY_SETTING: "robot"})
    try:
        yield db
    finally:
        db.close()


def seed(db, *prs, title="Search"):
    run = db.start_sync_run(["mine", "prs:mine"])
    issue = Issue(key="AB-1", summary=title, status="To Do", description="token=hidden")
    db.save_issue_snapshot(run, issue, ["mine"])
    for pr in prs:
        db.save_pr_snapshot(run, pr, ["mine"])
    db.finish_sync_run(run, {"tasks:mine": 1, "prs:mine": len(prs)})
    syncstate.record(db, db.workspace_id)


def test_local_board_without_provider_does_not_expect_sync(store):
    ws = store.get_workspace(store.workspace_id)
    store.update_workspace(ws.id, provider="local", bitbucket_enabled=False)
    todo.mark_dirty(store, branch=("example/app","topic"))
    result = view(store)
    assert not result["stale"] and not result["pendingRefresh"] and not result["cards"]


def test_pending_refresh_blocks_take_without_mislabeling_a_fresh_sync(store):
    seed(store)
    preview = view(store)["cards"][0]["preview"]
    todo.mark_dirty(store, issue="AB-1")
    data = view(store)
    assert not data["stale"] and data["pendingRefresh"]
    assert data["cards"][0]["preview"] is None
    with pytest.raises(ValueError):
        take(store, preview)


def test_provider_report_pinned_to_local_head(store, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core.service import Service

    ws = store.get_workspace(store.workspace_id)
    ws.provider = "github"
    head = "a" * 40
    check = BuildStatus(key="suite", state="FAILED", url="https://example.org/run")
    seed(store, PR(id=7, project="P", repository="repo", latest_commit=head, builds=[check]))
    failure = SimpleNamespace(class_name="stage", name="test_1", status="FAILED")
    report = SimpleNamespace(sha=head, details_available=True, name="suite", ci="github-actions", failures=[failure])
    client = SimpleNamespace(latest_commit=lambda *a: head, pr_commits=lambda *a, **k: [{"id":"abc"}])
    svc = SimpleNamespace(pr_client=client, build_report=lambda *a, **kw: report)
    monkeypatch.setattr(Service, "builds_for_workspace", lambda *a, **kw: nullcontext(svc))
    payload = {"id":"P/repo#7", "head":head, "section":"ci"}
    assert board.details(store, ws, payload, session="")["failures"] == [["stage", "test_1", "FAILED"]]
    report.sha = "b" * 40
    with pytest.raises(ValueError):
        board.details(store, ws, payload, session="")
    payload["section"] = "commits"
    assert board.details(store, ws, payload, session="")["commits"][0]["id"] == "abc"
    client.latest_commit = lambda *a: "other"
    with pytest.raises(ValueError):
        board.details(store, ws, payload, session="")


def test_avatars_only_for_snapshot_reviewers(store, monkeypatch):
    import httpx
    from jwu.core import bitbucket

    ws = store.get_workspace(store.workspace_id)
    ws.bitbucket_enabled = True
    endpoint = "https://example.invalid"
    store.set_workspace_settings(ws.id, {"bitbucket.base_url": endpoint})
    reviewers = [Reviewer(name=n, display_name=label) for n, label in (
        ("test", "Person"), ("first", "Duplicate"), ("second", "Duplicate"),
        ("../bad", "Bad"), ("redirect", "Redirect"), ("huge", "Huge"))]
    seed(store, PR(id=7, project="P", repository="repo", reviewers=reviewers))
    requests = []

    def respond(request):
        assert request.url.host == "example.invalid"
        requests.append(request.url.path)
        if request.url.path == "/users/redirect/avatar.png":
            return httpx.Response(302, headers={"location":"https://other.invalid/"})
        body = b"\x89PNG\r\n\x1a\n" + (b"x"*262144 if "huge" in request.url.path else b"test")
        return httpx.Response(200, content=body, headers={"content-type":"image/png"})

    with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as http:
        monkeypatch.setattr(bitbucket, "client_from_config",
                            lambda *a, **kw: bitbucket.BitbucketClient(endpoint, client=http))
        with pytest.raises(PermissionError):
            board.avatars(store, ws, {"prs":["P/other#7"]}, session="")
        assert requests == []
        result = board.avatars(store, ws, {"prs":["P/repo#7"]}, session="")
        assert list(result["photos"]) == ["Person"]
        assert result["photos"]["Person"].startswith("data:image/png;base64,")
        assert requests == [f"/users/{name}/avatar.png" for name in ("test","redirect","huge")]


def test_jira_avatar_checks_role_host_and_actual_image_type(store,monkeypatch):
    import httpx
    from jwu.core import jira, config
    from contextlib import nullcontext
    from types import SimpleNamespace

    ws = store.get_workspace(store.workspace_id)
    store.set_workspace_settings(ws.id, {"jira.base_url":"https://example.invalid"})
    seed(store)
    seen = []
    def handler(request):
        seen.append(request.url.path)
        assert request.url.host == "example.invalid"
        return httpx.Response(200, headers={"content-type":"image/jpeg;charset=UTF-8"},
                              content=b"\x89PNG\r\n\x1a\npayload")
    fields = {role:dict(displayName=role,avatarUrls={"48x48":f"https://{host}/secure/useravatar?avatarId=7"})
              for role,host in (("reporter","example.invalid"), ("assignee","other.invalid"))}
    def get(route, params):
        assert route == "/api/2/issue/AB-1" and params == {"fields":"reporter,assignee"}
        return {"fields":fields}
    monkeypatch.setattr(config,"jira_login",lambda cfg:None)
    monkeypatch.setattr(config,"jira_token",lambda cfg:"test")
    with httpx.Client(transport=httpx.MockTransport(handler)) as http:
        monkeypatch.setattr(jira,"JiraClient",lambda *a,**kw:nullcontext(SimpleNamespace(_client=http,_get=get)))
        expected={"reporter":"reporter","assignee":"assignee"}
        cfg=config.Config()
        cfg.jira.base_url="https://example.invalid"
        result=board.jira_photos(cfg,"AB-1",expected)
        assert set(result)=={"reporter"} and result["reporter"]["image"].startswith("data:image/png;")
        assert board.jira_photos(cfg,"AB-1",{"reporter":"someone else"})=={}
        assert seen==["/secure/useravatar"]
        with pytest.raises(PermissionError):
            board.avatars(store,ws,{"task":"AB-99"},session="")


def view(db, page="tasks", item="", writable=True):
    ws = db.get_workspace(db.workspace_id)
    db.conn.execute("PRAGMA query_only=ON")
    try:
        return board.view(db, ws, page, item, session="browser", writable=writable)
    finally:
        db.conn.execute("PRAGMA query_only=OFF")


def take(db, preview, confirmed=True, session="browser"):
    return board.take(db, db.get_workspace(db.workspace_id),
                      dict(preview=preview, confirmed=confirmed), session=session)


@pytest.mark.parametrize("change", ["none", "assignee", "status", "missing", "offline", "busy"])
def test_sync_refreshes_only_selected_card_before_take(store, monkeypatch, change):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core.service import Service
    seed(store)
    store.start_sync_run(["mine", "mentions"])
    preview = view(store)["cards"][0]["preview"]
    assert preview and not store.list_jobs()
    calls = []
    def refresh(entries):
        assert not store.conn.in_transaction
        calls.extend(entries)
        if change == "offline":
            raise OSError
        if change == "missing":
            return {"refreshed": [], "failed": []}
        with Store(store.path, store.workspace_id) as other:
            issue = other.latest_issues()[0]
            if change == "assignee":
                issue.assignee = "someone else"
            if change == "status":
                issue.status = "Closed"
            if change == "busy":
                from jwu.core import local_ops
                local_ops.start_job(other, task_key=issue.key)
            run = other.start_sync_run(["point"])
            other.save_issue_snapshot(run, issue, ["mine"])
            other.finish_sync_run(run, {"point": 1})
        return {"refreshed": ["AB-1"], "failed": []}
    monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(SimpleNamespace(refresh_points=refresh)))
    if change == "none":
        assert take(store, preview)["job_id"]
    else:
        with pytest.raises(ValueError):
            take(store, preview)
    assert calls == [{"kind": "issue", "key": "AB-1"}]
    assert len(store.list_jobs()) == int(change in ("none", "busy"))


@pytest.mark.parametrize("ci,ai", [(False, False), (True, False), (False, True), (True, True)])
def test_checks_on_all_surfaces(store, ci, ai):
    builds = [BuildStatus(key="suite", state="SUCCESSFUL")] if ci else []
    if ai:
        builds.extend([BuildStatus(key="ROBOT", state="SUCCESSFUL", date_added=1),
                       BuildStatus(key="robot", state="FAILED", date_added=2, url="javascript:hidden")])
    seed(store, PR(id=7, project="P", repository="repo", title="AB-1 Search", conflicted=True,
                   builds=builds, reviewers=[Reviewer(name="human"), Reviewer(name="robot")],
                   url="https://example.org/?token=hidden"))
    before = store.conn.total_changes
    pages = [view(store), view(store, "task", "AB-1"), view(store, "pr", "P/repo#7")]
    assert "hidden" not in json.dumps(pages)
    for pr in (pages[0]["cards"][0]["prs"][0], pages[1]["prs"][0], pages[2]["pr"]):
        assert pr["id"] == "P/repo#7" and pr["conflicted"]
        assert [r["name"] for r in pr["reviewers"]] == ["human"]
        assert [b["state"] for b in pr["ci"]] == (["SUCCESSFUL"] if ci else [])
        assert (pr["ai"] and pr["ai"]["state"]) == ("FAILED" if ai else None)
    assert store.conn.total_changes == before


def test_launch_is_readonly_and_only_worker_takes_item(store,tmp_path):
    from jwu.core.job_access import session_key
    from jwu.web.server import Dashboard

    folder=tmp_path.resolve()/"project"
    folder.mkdir()
    store.add_workspace_path(store.workspace_id,str(folder))
    seed(store)
    with Dashboard(store.path,["work"],rpc_only=True,admin=True,manual_jobs=True) as srv:
        data=srv.dispatch("view",dict(page="tasks",ws="work"))["data"]
        assert data["launchPaths"]==[str(folder)]
        req=dict(ws="work",directory=str(folder),payload=dict(confirmed=True,preview=data["cards"][0]["preview"]))
        with pytest.raises(PermissionError):
            srv.dispatch("launch-check",dict(req,directory=str(tmp_path)))
        assert srv.dispatch("launch-check",req)["title"]
        assert not store.list_jobs()
        with pytest.raises((PermissionError,ValueError)):
            srv.dispatch("launch-bind",req)
        req["sessionID"]="ses_build"
        result=srv.dispatch("launch-check",req)
        assert result["task"] == "AB-1" and result["group"] == "todo"
        assert not result["primary"] and not result["related"]
        with pytest.raises((PermissionError,ValueError)):
            srv.dispatch("launch-bind",req)
        assert not store.list_jobs()
        who=session_key("opencode","ses_build")
        item=next(i for i in todo.build(store,store.workspace_id,"",session=who).items if i.key=="AB-1")
        assert item.revision==result["revision"]!=data["cards"][0]["preview"]["revision"]
        taken=todo.take(store,store.workspace_id,"",session=who,keys=[item.key],revisions=[item.revision])
        assert store.get_job(taken["taken"][0]["job_id"]).assigned_session==who
        with pytest.raises(ValueError):
            srv.dispatch("launch-check",req)
        assert len(store.list_jobs())==1


@pytest.mark.parametrize("free,ok,hard_ok", [(13.99, False, False), (14, False, True),
                                              (14.99, False, True), (15, True, True), (16, True, True)])
def test_launch_space_reports_copy_volume_without_blocking(store, tmp_path, monkeypatch, free, ok, hard_ok):
    from types import SimpleNamespace
    from jwu.core import jobspace

    seed(store)
    ws = store.get_workspace(store.workspace_id)
    root = jobspace.set_jobs_dir(store, ws.id, str(tmp_path / "copies"))
    jobspace.set_min_free_gb(store, ws.id, 15)
    jobspace.set_hard_min_free_gb(store, ws.id, 14)
    def usage(path):
        assert path == root
        return SimpleNamespace(free=free * 1024**3, total=100 * 1024**3)
    monkeypatch.setattr(jobspace.shutil, "disk_usage", usage)
    data = board.view(store, ws, "tasks", "", session=board.MANUAL, writable=True)
    assert data["cards"][0]["preview"]
    assert data["launchDisk"] == dict(path=str(root), free=free, soft=15, hard=14, ok=ok, hardOk=hard_ok)


def test_launch_uses_verified_repo_and_returns_exact_primary(store, tmp_path, monkeypatch):
    from jwu.core import gitpolicy

    root = str(tmp_path.resolve())
    store.add_workspace_path(store.workspace_id, root)
    ws = store.get_workspace(store.workspace_id)
    one = PR(id=7, project="P", repository="a", title="AB-1", conflicted=False, url="https://other.test/pr/7")
    two = PR(id=7, project="P", repository="b", title="AB-1", conflicted=True, url="https://example.test/pr/7")
    seed(store, one, two)
    def run(cmd):
        return 0, root if "rev-parse" in cmd else "git@example.test:P/b.git"
    monkeypatch.setattr(gitpolicy, "_run", run)
    data = board.view(store, ws, "tasks", "", session=board.MANUAL, writable=True)
    assert data["launchRepos"] == {"P/b#7": [root]}
    preview = next(c["preview"] for c in data["cards"] if c["key"] == "P/b#7")
    result = board.take(store, ws, dict(confirmed=True, preview=preview), session="Build", launch_directory=root)
    assert result["primary"] == "P/b#7" and result["related"] == ["P/a#7"]
    assert not store.list_jobs()


def test_manual_rpc_take_preserves_links_and_ignores_only_unrelated_changes(store, monkeypatch):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu.core.service import Service
    from jwu.web.server import Dashboard

    calls = []
    def refresh(entries):
        calls.append(entries)
        return {"refreshed": ["AB-1", "P/repo#7"] if len(calls) > 1 else [], "failed": []}
    monkeypatch.setattr(Service, "for_workspace", lambda *a, **kw: nullcontext(SimpleNamespace(refresh_points=refresh)))
    seed(store, PR(id=7, project="P", repository="repo", title="AB-1: Search",
                   state="OPEN", source_branch="feature", conflicted=True))
    todo.mark_dirty(store, issue="OTHER-2")
    with Dashboard(store.path, ["work"], rpc_only=True, admin=True, manual_jobs=True) as srv:
        def preview():
            data = srv.dispatch("view", dict(page="tasks", ws="work"))["data"]
            assert data["manualJobs"]
            return data["cards"][0]["preview"]

        request = dict(ws="work", payload=dict(confirmed=True, preview=preview()))
        assert request["payload"]["preview"]
        todo.mark_dirty(store, branch=("P/repo", "feature"))
        assert preview() == request["payload"]["preview"] and not calls
        with pytest.raises(ValueError):
            srv.dispatch("take", request)
        assert not store.list_jobs()
        request["payload"]["preview"] = preview()
        result = srv.dispatch("take", request)
        with pytest.raises(ValueError):
            srv.dispatch("take", request)
    job, = store.list_jobs()
    assert calls == [[dict(kind="issue", key="AB-1"), dict(kind="pr", project="P", repo="repo", id=7)]] * 2
    assert not job.assigned_session and not job.assigned_key
    assert str(job.id) == result["job_id"] and job.task_key == "AB-1"
    assert [p.pr_id for p in job.prs] == [7]


def test_review_display_uses_workspace_key():
    pr = PR(id=1, builds=[BuildStatus(key="demo-review", kind="other", state="SUCCESSFUL"),
                          BuildStatus(key="tests", state="FAILED")])
    assert board._checks(pr, "demo-review")["ai"]["state"] == "SUCCESSFUL"
    assert len(board._checks(pr, "")["ci"]) == 1
    assert board._checks(pr, "")["ai"] is None
    assert board._checks(pr, "another-key")["ai"] is None


def test_confirm_exact_preview_and_no_replay(store):
    seed(store)
    assert view(store, writable=False)["cards"][0]["preview"] is None
    preview = view(store)["cards"][0]["preview"]
    assert preview["task"] == "AB-1"
    for invalid in (False, 1, "true"):
        with pytest.raises(ValueError):
            take(store, preview, invalid)
    with pytest.raises(ValueError):
        take(store, dict(preview, goal="other"))
    with pytest.raises(ValueError):
        take(store, preview, session="other")
    with pytest.raises(ValueError):
        take(store, preview, session="")
    assert not store.list_jobs()
    result = take(store, preview)
    job, = store.list_jobs()
    assert result == {"job_id": str(job.id)}
    assert job.assigned_session == "browser"
    with pytest.raises(ValueError):
        take(store, preview)
    assert len(store.list_jobs()) == 1


def test_changed_or_expired(store):
    seed(store)
    preview = view(store)["cards"][0]["preview"]
    seed(store, title="Changed")
    with pytest.raises(ValueError):
        take(store, preview)
    current = view(store)["cards"][0]["preview"]
    syncstate.record(store, store.workspace_id, failed=["prs:mine"])
    assert view(store)["cards"][0]["preview"] is None
    with pytest.raises(ValueError):
        take(store, current)
    assert not store.list_jobs()


def test_existing_jobs_only_offer_links(store):
    seed(store)
    preview = view(store)["cards"][0]["preview"]
    first = store.create_job("AB-1", "Earlier")
    store.set_job_status(first.id, "paused")
    assert view(store)["cards"][0]["preview"] is None
    second = store.create_job("AB-1", "Current")
    jobs = view(store, "task", "AB-1")["jobs"]
    assert {j["id"] for j in jobs} == {str(first.id), str(second.id)}
    with pytest.raises(ValueError):
        take(store, preview)
    assert {j.status for j in store.list_jobs()} == {"paused", "active"}


def test_unrelated_write_between_preview_check_and_core_lock(store, monkeypatch):
    seed(store)
    preview = view(store)["cards"][0]["preview"]
    core_take = todo.take

    def race(*args, **kwargs):
        with Store(store.path, store.workspace_id) as peer:
            peer.set_meta("stats:fixture", "1")
        return core_take(*args, **kwargs)

    monkeypatch.setattr(todo, "take", race)
    assert take(store, preview)["job_id"]
    assert len(store.list_jobs()) == 1


def test_paused_job_created_between_preview_check_and_core_lock(store, monkeypatch):
    seed(store)
    preview = view(store)["cards"][0]["preview"]
    core_take = todo.take

    def race(*args, **kwargs):
        with Store(store.path, store.workspace_id) as peer:
            job = peer.create_job("AB-1", "Elsewhere")
            peer.set_job_status(job.id, "paused")
        return core_take(*args, **kwargs)

    monkeypatch.setattr(todo, "take", race)
    with pytest.raises(ValueError, match="Снимок изменился"):
        take(store, preview)
    assert [j.status for j in store.list_jobs()] == ["paused"]


def test_same_number_different_repository_and_linked_head(store):
    one = PR(id=3, project="P", repository="one", title="AB-1 Search", conflicted=True)
    two = PR(id=3, project="P", repository="two", title="AB-1 Index", conflicted=False)
    seed(store, one, two)
    preview = view(store)["cards"][0]["preview"]
    assert preview["prs"] == ["P/one#3", "P/two#3"]
    assert view(store, "pr", "P/two#3")["pr"]["title"] == two.title
    run = store.start_sync_run(["prs:mine"])
    two.latest_commit = "new"
    for pr in (one, two):
        store.save_pr_snapshot(run, pr, ["mine"])
    store.finish_sync_run(run, {"prs:mine": 2})
    with pytest.raises(ValueError):
        take(store, preview)
    assert not store.list_jobs()
