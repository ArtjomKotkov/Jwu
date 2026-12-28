import json
import threading
from http.client import HTTPConnection

import pytest

from jwu.core import chat_targets, gitpolicy, plans, syncstate
from jwu.core.models import Issue, Mention, PR
from jwu.core.store import Store
from jwu.web.safe import text, url
from jwu.web.server import Dashboard


@pytest.fixture
def seeded(tmp_path):
    with Store(tmp_path / "local.db") as db:
        ws = db.get_workspace_by_slug("work")
        db.use_workspace(ws.id)
        db.add_workspace_path(ws.id, str(tmp_path))
        db.create_workspace("other", name="private workspace")
        db.set_workspace_secret(ws.id, "matrix.token", "do-not-emit")
        db.set_workspace_settings(ws.id, {"telegram.chat_id": "private-chat"})
        db.create_job("AB-2", "Форма")
        plans.create_plan(db, "Релиз")
        plans.add_step(db, "PLAN-1", "Проверка")
        run = db.start_sync_run(["mine", "prs:mine"])
        db.save_issue_snapshot(run, Issue(key="AB-1", summary="<img src=x>", status="To Do"), ["mine"])
        db.save_pr_snapshot(run, PR(id=3, title="AB-1", project="P", repository="repo"), ["mine"])
        db.finish_sync_run(run, {"tasks:mine":1, "prs:mine":1})
        syncstate.record(db, ws.id)
        yield db


def test_isolation_and_read_only(seeded, tmp_path):
    with Dashboard(seeded.path, ["work"]) as server:
        before = seeded.conn.execute("PRAGMA data_version").fetchone()[0]
        pages = dict(home="", overview="", rules="", system="", tasks="", jobs="", plans="",
                     task="AB-1", pr="P/repo#3", job="1", plan="PLAN-1", inbox="", access="", policies="")
        for page, item in pages.items():
            result = server.dispatch("view", dict(ws="work", page=page, item=item, directory=str(tmp_path)))
            assert not result["writable"]
            if page == "home":
                assert result["data"]["context"] == "work"
            assert all(s not in json.dumps(result) for s in ("do-not-emit", "private-chat", "private workspace"))
        assert seeded.conn.execute("PRAGMA data_version").fetchone()[0] == before
        for action in ("take", "policy", "sync", "decide", "reopen"):
            with pytest.raises(PermissionError):
                server.dispatch(action, dict(ws="work", payload={}))
        with pytest.raises(PermissionError):
            server.dispatch("view", dict(ws="other", page="jobs"))
        seeded.update_workspace(seeded.workspace_id, archived=True)
        with pytest.raises(PermissionError):
            server.dispatch("view", dict(ws="work", page="jobs"))


def test_http(seeded):
    with Dashboard(seeded.path, ["work"]) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            def call(path, body=None, **headers):
                conn = HTTPConnection(srv.host, timeout=3)
                conn.request("GET" if body is None else "POST", path, body, headers)
                response = conn.getresponse()
                data = response.read()
                conn.close()
                return response.status, data

            assert call("/dashboard/")[0] == call("/dashboard/live/main.js")[0] == 200
            for path in ("demo.js", "../server.py", "live/../../server.py", "offline.html"):
                assert call("/dashboard/" + path)[0] == 404
            path = "/dashboard/api/view"
            headers = {"Content-Type":"application/json", "Origin":"http://" + srv.host}
            body = '{"page":"home"}'
            assert call(path, body, **headers)[0] == 401
            headers["Authorization"] = "Bearer " + srv.key
            assert call(path, body, **headers)[0] == 200
            assert call(path, body, **dict(headers, Host="example.invalid"))[0] == 403
            assert call(path, body, **dict(headers, Origin="null"))[0] == 403
            srv.expires = 0
            assert call(path, body, **headers)[0] == 401
        finally:
            srv.shutdown()
            thread.join(3)


def test_no_implicit_executor(seeded, tmp_path, monkeypatch):
    monkeypatch.setattr(chat_targets.config, "data_root", lambda: tmp_path)
    with Dashboard(seeded.path, ["work"], True) as srv:
        assert not srv.executor(seeded, seeded.get_workspace(seeded.workspace_id))
    opts = dict(client="opencode", server="test")
    target = chat_targets.inspect_target(seeded, tmp_path, **opts)
    chat_targets.save_target(seeded.path, target, "ses_demo")
    with Dashboard(seeded.path, ["work"], True, component=tmp_path, server="test") as srv:
        preview = srv.dispatch("view", {"page":"tasks", "ws":"work"})["data"]["cards"]
        card = next(c for c in preview if c["preview"])
        target = chat_targets.inspect_target(seeded, tmp_path, **opts)
        chat_targets.save_target(seeded.path, target, "ses_changed")
        with pytest.raises(PermissionError):
            srv.dispatch("view", {"page":"tasks", "ws":"work"})
        with pytest.raises(PermissionError):
            srv.dispatch("take", {"ws":"work", "payload":{"confirmed":True, "preview":card["preview"]}})
        assert len(seeded.list_jobs()) == 1


def test_lost_response_and_restart(seeded):
    policy = gitpolicy.load(seeded)
    policy.grant_via.append("dashboard")
    gitpolicy.save(seeded, policy)
    gitpolicy.request_grant(seeded, remote="example/app", branch="topic", op="tag", detail="v1", head="abc")
    view = {"page":"inbox", "ws":"work"}
    with Dashboard(seeded.path, ["work"], True) as server:
        row = server.dispatch("view", view)["data"]["requests"][0]
        decision = {"ws":"work", "payload":{"kind":"git", "id":row["id"], "allow":False, "snapshot":row["snapshot"]}}
    with Dashboard(seeded.path, ["work"], True) as server:
        with pytest.raises(ValueError):
            server.dispatch("decide", decision)
        decision["payload"]["snapshot"] = server.dispatch("view", view)["data"]["requests"][0]["snapshot"]
        server.dispatch("decide", decision)
    with Dashboard(seeded.path, ["work"], True) as server:
        assert server.dispatch("view", view)["data"]["requests"][0]["status"] == "denied"
        with pytest.raises(ValueError):
            server.dispatch("decide", decision)


def test_context_in_jobs_dir_and_ambiguity(seeded, tmp_path):
    folder = tmp_path.parent / "copies"
    seeded.set_workspace_settings(seeded.workspace_id, {"jobs.dir": str(folder)})
    payload = {"page":"home", "directory":str(folder / "copy")}
    with Dashboard(seeded.path, ["work"]) as server:
        assert server.dispatch("view", payload)["data"]["context"] == "work"
        seeded.set_workspace_settings(seeded.get_workspace_by_slug("other").id, {"jobs.dir": str(folder)})
        assert "context" not in server.dispatch("view", payload)["data"]


def test_index_only_for_bound_directory(seeded, monkeypatch):
    from types import SimpleNamespace
    from jwu.web import home

    def status(state, path, mode):
        assert mode == "status" and path == ws.paths[0].path
        return dict(current=True, bytes=512, files=10)

    ws = seeded.get_workspace(seeded.workspace_id)
    provider = SimpleNamespace(has=lambda key: key == "query_graph", module=SimpleNamespace(query_graph=status))
    monkeypatch.setattr(home.addons, "get", lambda key: provider)
    with Dashboard(seeded.path, ["work"]) as server:
        payload = {"page":"index", "ws":"work", "item":str(ws.paths[0].id)}
        assert server.dispatch("view", payload)["data"] == {"state":"Актуально", "files":10}
        with pytest.raises(PermissionError):
            server.dispatch("view", dict(payload, item="../other"))


def test_safe():
    assert "continuation" not in text("xoxb-abcdefghijk\ncontinuation")
    assert "continuation" not in text("Cookie: session\ncontinuation")
    assert url("https://example.org/p") == "https://example.org/p"
    for value in ("javascript:alert(1)", "https://x:y@host", "https://x/p?token=s", "https://[", "//host"):
        assert not url(value)
    assert "hidden" not in text('{"password":"hidden"}\nAuthorization: Bearer hidden')


def test_navigation_badges_and_notifications_do_not_consume(seeded):
    seeded.add_mentions([Mention(task_key="AB-1", comment_id="1", text="private-content", summary="News")])
    gitpolicy.request_grant(seeded, remote="example/app", branch="topic", op="tag", detail="v1", head="abc")
    with Dashboard(seeded.path, ["work"]) as server:
        before = seeded.conn.execute("PRAGMA data_version").fetchone()[0]
        space, = server.dispatch("view", {"page":"home"})["data"]["spaces"]
        assert space["pending"] == space["unread"] == 1
        events = server.dispatch("view", {"page":"events", "ws":"work"})["data"]["events"]
        assert events[0]["title"] == "News" and "private-content" not in json.dumps(events)
        assert len(seeded.unseen_mentions()) == 1
        assert seeded.conn.execute("PRAGMA data_version").fetchone()[0] == before
