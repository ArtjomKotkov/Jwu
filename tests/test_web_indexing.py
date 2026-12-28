import os
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from jwu.core.addons import Addon
from jwu.core.store import Store
from jwu.web import indexing


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "addons/graphify"))
    import jwu_graphify as graph

    root = tmp_path.resolve() / "repo"
    root.mkdir()
    (root / "sample.py").write_text("def example(): pass\n")
    home = root.parent / "cache"
    home.mkdir(mode=0o700)
    monkeypatch.setattr(graph.index, "home", lambda: home)
    monkeypatch.setattr(graph.index, "python", lambda: root / "sample.py")
    monkeypatch.setattr(graph.index, "extract", lambda *_: {"nodes": ["example"], "edges": []})
    monkeypatch.setattr(indexing.addons, "get", lambda name: Addon(name, graph))
    ctx = SimpleNamespace(root=root, head="abc", branch="main", files=lambda: "sample.py\0")
    monkeypatch.setattr(indexing, "graph_checkout", lambda *_: ctx)
    finished = Event()
    worker = indexing._worker

    def tracked(*args):
        try:
            worker(*args)
        finally:
            finished.set()

    monkeypatch.setattr(indexing, "_worker", tracked)
    with Store(tmp_path / "db") as store:
        store.add_workspace_path(store.workspace_id, str(root))
        ws = store.get_workspace(store.workspace_id)

        def run(op="check", wait=True):
            finished.clear()
            payload = {"path": str(root), "op": op}
            assert indexing.start(store, ws, payload, session="owner") == {"ok": True}
            if wait:
                assert finished.wait(5)
            return indexing.snapshot(store, ws)[str(root)]

        yield SimpleNamespace(store=store, ws=ws, root=root, home=home, ctx=ctx, run=run, finished=finished)


def test_cache_dates_and_restart(local, monkeypatch):
    assert local.run()["status"] == "missing"
    assert local.run("build")["status"] == "ready"
    file = next((local.home / "indexes").glob("*.json"))
    os.utime(file, (1000000000, 1000000000))
    expected = datetime.fromtimestamp(1000000000, timezone.utc).isoformat()
    hit = local.run("build")
    assert hit["indexed_at"] == expected
    assert hit["checked_at"] > expected
    (local.root / "sample.py").write_text("def changed(): pass\n")
    stale = local.run()
    assert stale["status"] == "stale" and stale["indexed_at"] == expected
    monkeypatch.setattr(indexing.addons, "get", lambda *_: pytest.fail("provider on snapshot"))
    with Store(local.store.path, local.ws.id, read_only=True) as db:
        assert indexing.snapshot(db, db.get_workspace(local.ws.id))[str(local.root)] == stale


def test_owner_and_binding(local):
    db, ws = local.store, local.ws
    path = str(local.root)
    for session, value, op in [("", path, "check"), ("owner", path + "/..", "build"),
                               ("owner", path, "install"), ("owner", [], "check")]:
        with pytest.raises(ValueError):
            indexing.start(db, ws, dict(path=value, op=op), session=session)
    other = db.create_workspace("other-index")
    with pytest.raises(ValueError):
        indexing.start(db, other, dict(path=path, op="build"), session="owner")
    local.root.rename(local.home / "replacement")
    local.root.symlink_to(local.home / "replacement")
    with pytest.raises(ValueError):
        local.run()
    db.remove_workspace_path(path, ws.id)
    db.add_workspace_path(ws.id, path)
    with pytest.raises(ValueError, match="Привязка"):
        local.run()


def test_background_duplicate_and_swap(local, monkeypatch):
    entered, release = Event(), Event()

    def checkout(*args):
        entered.set()
        assert release.wait(5)
        return local.ctx

    monkeypatch.setattr(indexing, "graph_checkout", checkout)
    try:
        assert local.run("build", wait=False)["running"] == "build"
        assert entered.wait(5)
        with pytest.raises(ValueError, match="уже"):
            local.run()
        local.root.rename(local.home / "old")
        local.root.mkdir()
    finally:
        release.set()
        assert local.finished.wait(5)
    state = indexing.snapshot(local.store, local.ws)[str(local.root)]
    assert state["running"] is None and state["status"] == "error"
    assert not (local.home / "indexes").exists()


def test_disabled_and_wrong_checkout(local):
    flag = local.home / "graphify.disabled"
    flag.touch()
    assert local.run("build")["error"] == "Graphify отключён"
    flag.unlink()
    local.ctx.root = local.home
    assert local.run("build")["status"] == "error"
    assert not (local.home / "indexes").exists()
