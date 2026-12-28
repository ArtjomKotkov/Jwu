import threading
import pytest

from jwu.core.store import Store
from jwu.web import home
from jwu.web.server import Dashboard


def test_daemon_progress_is_shared_with_header_and_manual_button(tmp_path, monkeypatch):
    from jwu.core import daemon, syncstate
    path = tmp_path / "sync.db"
    stamp = "2026-12-27T07:30:00+00:00"
    monkeypatch.setattr(daemon, "pass_in_progress", lambda s: stamp)
    with Store(path) as db, Dashboard(path, ["work"], admin=True,rpc_only=True) as srv:
        ws=db.get_workspace_by_slug("work")
        db.set_meta("daemon:passing",stamp)
        syncstate.record(db, ws.id)
        active=srv.dispatch("view",dict(page="home"))["data"]["spaces"][0]["syncJob"]
        assert active["state"]=="running"
        assert srv.dispatch("sync",dict(ws="work",payload=dict(confirm="work",version=ws.updated_at)))==active
        view=srv.dispatch("view",dict(page="tasks",ws="work"))["data"]
        assert view["syncJob"]==active and view["synced"] and not view["stale"]
        syncstate.record(db,ws.id,daemon=True)
        assert srv.dispatch("view",dict(page="sync-status",ws="work",item=active["id"]))["data"]["state"]=="done"
        assert srv.dispatch("view",dict(page="sync-status",ws="work"))["data"]["state"]=="idle"
        data=srv.dispatch("view",dict(page="addons"))["data"]
        assert data["addons"] and not data["samples"]


@pytest.mark.parametrize("fails", [False, True])
def test_background_sync_single_flight_and_status(tmp_path, monkeypatch, fails):
    path = tmp_path / "test.db"
    with Store(path) as db:
        ws = db.get_workspace_by_slug("work")
        db.create_workspace("other")
    request = dict(ws="work", payload=dict(confirm="work", version=ws.updated_at))
    started, release = threading.Event(), threading.Event()
    runs = []

    def sync(store, target, payload, *, session):
        runs.append(threading.current_thread())
        assert store.workspace_id == ws.id == target.id
        started.set()
        assert release.wait(5)
        if fails:
            raise RuntimeError("secret provider data")
        return {"failed":[]}

    monkeypatch.setattr(home, "sync", sync)
    with Dashboard(path, ["work"], rpc_only=True) as reader:
        with pytest.raises(PermissionError):
            reader.dispatch("sync", request)
    with Dashboard(path, ["work"], admin=True, rpc_only=True) as srv:
        with pytest.raises(PermissionError):
            srv.dispatch("sync", {**request, "payload":dict(confirm="work", version="old")})
        with pytest.raises(PermissionError):
            srv.dispatch("view", dict(ws="other",page="sync-status"))
        try:
            first = srv.dispatch("sync", request)
            assert first["state"] == "running" and started.wait(3)
            assert srv.dispatch("sync", request) == first
            assert srv.dispatch("view",dict(page="home"))["data"]["spaces"][0]["syncJob"] == first
        finally:
            release.set()
        assert len(runs)==1
        runs[0].join(5)
        result = srv.dispatch("view",dict(ws="work",page="sync-status"))["data"]
        assert result["id"] == first["id"]
        assert result["state"] == ("error" if fails else "done")
        assert "secret" not in str(result)
