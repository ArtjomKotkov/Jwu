from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from jwu.core import jobspace
from jwu.core.store import Store
from jwu.web import resources


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(resources, "_cache", {})
    with Store(tmp_path / "db") as store:
        ws = store.get_workspace(store.workspace_id)
        job = store.create_job("example")
        root = jobspace.set_jobs_dir(store, ws.id, str(tmp_path / "jobs"))
        path = root / f"copy-job{job.uid}"
        path.mkdir()
        (path / "file").write_bytes(b"example" * 4096)
        store.conn.execute(
            "INSERT INTO job_resources(workspace_id,job_id,kind,ref,created_at) VALUES(?,?,'worktree',?,'')",
            (ws.id, job.uid, str(path)))
        store.conn.commit()
        yield store, ws, path


@pytest.fixture
def done(monkeypatch):
    event = Event()
    original = resources._worker

    def worker(*args):
        try:
            original(*args)
        finally:
            event.set()

    monkeypatch.setattr(resources, "_worker", worker)
    return event


def test_manual_disk_route_is_scoped(db, done):
    from jwu.web.server import Dashboard
    store, ws, _ = db
    with Dashboard(store.path, [ws.slug], admin=True, rpc_only=True) as srv:
        result = srv.dispatch("view", {"page":"disk-refresh"})["data"]
        assert [item["slug"] for item in result["spaces"]] == [ws.slug]
        assert result["total"] >= result["free"]
        with pytest.raises(PermissionError):
            srv.dispatch("view", {"page":"disk-refresh","ws":"missing"})
    assert done.wait(5)
    with Dashboard(store.path, [ws.slug], rpc_only=True) as srv, pytest.raises(PermissionError):
        srv.dispatch("view", {"page":"disk-refresh"})


def test_manual_measurement_refreshes_warm_cache_without_duplicates(db, monkeypatch, done):
    store, ws, path = db
    resources.summary(store, ws)
    assert done.wait(5)
    done.clear()
    old = resources.summary(store, ws)
    release = Event()
    calls = []
    def measure(inventory, stop):
        calls.append(1)
        release.wait(5)
        return {inventory[0][0]["id"]: 1234}, 0
    monkeypatch.setattr(resources, "_measure", measure)
    try:
        for _ in range(2):
            assert resources.summary(store, ws, manual=True) == {**old,"measuring":True}
    finally:
        release.set()
    assert done.wait(5)
    assert calls == [1] and resources.summary(store, ws)["bytes"] == 1234


def test_warm_without_view_and_deduplicate(db, monkeypatch, done):
    store, ws, path = db
    stop, started, release = Event(), Event(), Event()
    calls = []
    original = resources.disk_usage._allocated

    def blocked(folder, seen):
        calls.append(folder)
        started.set()
        assert release.wait(5)
        return original(folder, seen)

    monkeypatch.setattr(resources.disk_usage, "_allocated", blocked)
    dashboard = SimpleNamespace(path=Path(store.path), identity=Path(store.path).stat(),
                                allowed={ws.slug: None}, workspace=lambda s, slug: s.get_workspace_by_slug(slug))
    thread = Thread(target=resources.warm, args=(dashboard, stop), daemon=True)
    thread.start()
    try:
        assert started.wait(5)
        assert resources.summary(store, ws) == dict(bytes=None, measuring=True, measuredAt="", partial=True)
        cold = resources.snapshot(store, ws)
        assert cold["jobs"][0]["bytes"] is None and cold["jobs"][0]["resources"]
        assert cold["installation"]["backup_bytes"] is None
        assert store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        release.set()
        assert done.wait(5)
        result = resources.snapshot(store, ws)
        size = (path / "file").stat().st_blocks * 512
        assert result["jobs"][0]["bytes"] == size
        assert result["paths"] == [dict(path=str(path), bytes=size, kind="worktree", job=1)]
        assert resources.summary(store, ws, paths=True)["paths"] == result["paths"]
        assert result["installation"]["backup_bytes"] == 0
        assert result["measuredAt"] and not result["measuring"]
        assert resources.summary(store, ws) == dict(bytes=size, measuring=False,
                                                    measuredAt=result["measuredAt"], partial=False)
        assert calls == [path]
    finally:
        release.set()
        stop.set()
        thread.join(5)
    assert not thread.is_alive()


def test_refresh_preserves_last_success_and_backs_off(db, monkeypatch, done):
    store, ws, _ = db
    resources.summary(store, ws)
    assert done.wait(5)
    old = resources.summary(store, ws)
    done.clear()
    calls = []

    def fail(*args):
        calls.append(1)
        raise RuntimeError("secret")

    monkeypatch.setattr(resources, "_measure", fail)
    monkeypatch.setattr(resources, "time", SimpleNamespace(monotonic=lambda: float(10**12)))
    assert resources.summary(store, ws) == {**old, "measuring": True}
    assert done.wait(5)
    assert resources.summary(store, ws) == {**old, "partial": True}
    assert "secret" not in str(resources.snapshot(store, ws))
    assert calls == [1]


def test_inventory_change_symlink_and_workspace_isolation(db, done):
    store, ws, path = db
    other = store.create_workspace("other")
    store.workspace_id = other.id
    resources.snapshot(store, ws)
    assert done.wait(5)
    assert resources.summary(store, ws)["bytes"] is not None
    done.clear()
    assert resources.snapshot(store, other)["jobs"] == []
    assert done.wait(5)
    assert resources.summary(store, other)["bytes"] == 0
    done.clear()
    alias = path.with_name(path.name + "-alias")
    alias.symlink_to(path)
    store.conn.execute("UPDATE job_resources SET ref=?", (str(alias),))
    store.conn.commit()
    assert resources.snapshot(store, ws)["measuredAt"] == ""
    assert done.wait(5)
    job = resources.snapshot(store, ws)["jobs"][0]
    assert job["bytes"] is None and job["unmeasured"] == job["resources"]
    assert resources.snapshot(store, ws)["paths"] == []
    assert resources.summary(store, ws)["partial"]


def test_stop_during_workspace_check_does_not_schedule(db):
    store, ws, _ = db
    stop = Event()

    def workspace(s, slug):
        stop.set()
        return s.get_workspace_by_slug(slug)

    dashboard = SimpleNamespace(path=Path(store.path), identity=Path(store.path).stat(),
                                allowed={ws.slug: None}, workspace=workspace)
    resources.warm(dashboard, stop)
    assert not resources._cache
