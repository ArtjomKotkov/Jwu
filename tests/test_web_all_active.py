import runpy
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from jwu.core.store import Store
from jwu.web import indexing, resources
from jwu.web.server import Dashboard


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    with Store(tmp_path / "local.db") as store:
        yield store


def test_explicit_rpc_only(db):
    for options in ({}, {"rpc_only": True}, {"all_active": True},
                    {"all_active": True, "rpc_only": True, "component": "/tmp"}):
        with pytest.raises(ValueError):
            Dashboard(db.path, [], **options)
    with pytest.raises(ValueError):
        Dashboard(db.path, ["work"], rpc_only=True, all_active=True)
    with Dashboard(db.path, [], rpc_only=True, all_active=True) as reader:
        assert not reader.dispatch("view", {"page": "home"})["writable"]
        with pytest.raises(PermissionError):
            reader.dispatch("chat-role", dict(ws="work", payload={}))


def test_agent_arguments():
    parse = runpy.run_path(str(Path(__file__).parents[1] / "dashboard/opencode/agent.py"))["_parse_args"]
    assert vars(parse(["--all-active"])) == dict(all_active=True, slugs=[])
    assert vars(parse(["work", "other"])) == dict(all_active=False, slugs=["work", "other"])
    for args in ([], ["work", "--all-active"], ["--all"]):
        with pytest.raises(SystemExit) as exc:
            parse(args)
        assert exc.value.code == 2


def test_dynamic_visibility_roles_and_paths(db, tmp_path):
    ws = db.get_workspace_by_slug("work")
    db.update_workspace(ws.id, archived=True)
    with Dashboard(db.path, [], admin=True, rpc_only=True, all_active=True) as srv:
        def home():
            return srv.dispatch("view", dict(page="home", directory=str(tmp_path)))["data"]

        assert home()["spaces"] == []
        other = db.create_workspace("added")
        db.add_workspace_path(other.id, str(tmp_path))
        chat = dict(id="ses_added", directory=str(tmp_path))
        role = dict(ws="added", payload=dict(**chat, version="", confirmed=True))
        saved = srv.dispatch("chat-role", role)
        assert srv.dispatch("view", dict(page="overview", ws="added"))["data"]["role"] == saved
        assert home()["role"]["id"] is None
        assert home()["context"] == "added"
        db.update_workspace(ws.id, archived=False)
        db.update_workspace(other.id, archived=True)
        assert "context" not in home()
        assert [row["slug"] for row in home()["spaces"]] == ["work"]
        assert [row["slug"] for row in srv.dispatch("view", dict(page="disk-refresh"))["data"]["spaces"]] == ["work"]
        with pytest.raises(PermissionError):
            srv.dispatch("chat-role", role)
        for page in ("overview", "disk-refresh", "chat-options", "sync-status", "addons"):
            with pytest.raises(PermissionError):
                srv.dispatch("view", dict(page=page, ws="added", candidates=[chat]))


def test_reused_slug_never_retargets_actions(db, tmp_path):
    ws = db.get_workspace_by_slug("work")
    with Dashboard(db.path, [], admin=True, rpc_only=True, all_active=True,
                   plan_management=True, manual_jobs=True) as srv:
        preview = srv.dispatch("view", dict(page="overview", ws="work"))["data"]
        db.update_workspace(ws.id, slug="renamed")
        db.create_workspace("work")
        assert [s["slug"] for s in srv.dispatch("view", dict(page="home"))["data"]["spaces"]] == ["renamed"]
        payload = dict(id="ses_a", directory=str(tmp_path), version=preview["role"]["version"], confirmed=True)
        for action in ("chat-role", "launch-bind", "launch-check", "decide", "policy", "index", "sync",
                       "plan", "take", "details", "avatars", "reopen"):
            with pytest.raises(PermissionError):
                srv.dispatch(action, dict(ws="work", payload=payload, directory=str(tmp_path), sessionID="ses_a"))
        assert list(srv.allowed) == ["renamed"]
        db.conn.execute("UPDATE workspaces SET created_at='replacement' WHERE id=?", (ws.id,))
        db.conn.commit()
        with pytest.raises(PermissionError):
            srv.dispatch("view", dict(page="overview", ws="renamed"))


def test_threads_and_warm_snapshots(db, tmp_path, monkeypatch):
    with Dashboard(db.path, [], admin=True, rpc_only=True, all_active=True) as srv:
        first = srv.allowed
        added = db.create_workspace("added")
        db.add_workspace_path(added.id, str(tmp_path.resolve()))
        db.update_workspace(db.get_workspace_by_slug("work").id, archived=True)
        assert list(first) == ["work"]
        stop = Event()
        seen = []

        def measure(key, *args, **kwargs):
            seen.append(key[1])
            stop.set()

        monkeypatch.setattr(resources, "_lookup", measure)
        monkeypatch.setattr(indexing, "_run", lambda *args: {"status": "missing"})

        def view(_):
            return srv.dispatch("view", dict(page="overview", ws="added"))["data"]["slug"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            index = pool.submit(indexing._warm_once, srv, Event())
            disk = pool.submit(resources.warm, srv, stop)
            try:
                assert list(pool.map(view, range(8))) == ["added"] * 8
                index.result(5)
                disk.result(5)
            finally:
                stop.set()
        assert seen == [added.id]
        db.workspace_id = added.id
        state = indexing.snapshot(db, db.get_workspace(added.id))
        assert state[str(tmp_path.resolve())]["status"] == "missing"
