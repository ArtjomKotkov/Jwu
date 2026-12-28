import json
from datetime import datetime, timedelta, timezone

from jwu.core import daemon_control, syncstate
from jwu.core.store import Store
from jwu.web import health


def test_allowed_activity_read_only(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    path = tmp_path / "state.db"
    with Store(path) as db:
        ws = db.get_workspace_by_slug("work")
        hidden = db.create_workspace("hidden")
        for space in (ws, hidden):
            db.use_workspace(space.id)
            db.set_workspace_settings(space.id, {"telegram.chat_id": "private-chat"})
            db.start_sync_run(["point"])
            db.start_sync_run(["issues"])
            db.add_note("TEST", "private-note", author="telegram")
            db.add_note("TEST", "private-note")
        now = datetime.now(timezone.utc).isoformat()
        for decision, via in [("notified", ""), ("granted", "telegram"), ("denied", "cli"),
                              ("notify_failed", "telegram")]:
            db.conn.execute("INSERT INTO git_audit(ts, workspace_id, op, decision, detail) VALUES(?,?,?,?,?)",
                            (now, ws.id, "push", "grant:" + decision, "запрос #1 через " + via))
        db.set_meta(syncstate.LAST_PASS_META, now)
    with Store(path, read_only=True) as db:
        result = health.summary(db, [ws, ws])
        assert "private" not in json.dumps(result)
        daemon, telegram = result["daemon"], result["telegram"]
        assert daemon["last"] == now and daemon["lastSync"]
        assert daemon["buckets"] == [0] * 29 + [1]
        assert telegram["configured"] == 1 and telegram["running"] is None
        assert telegram["buckets"] == [0] * 29 + [3]
        assert telegram["last"] == now
        empty = health.summary(db, [])
        assert not empty["daemon"]["lastSync"]
        assert not empty["telegram"]["configured"] and not empty["telegram"]["last"]


def test_configured_without_dated_activity(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with Store(tmp_path / "state.db") as db:
        ws = db.get_workspace_by_slug("work")
        db.set_workspace_settings(ws.id, {"telegram.chat_id": "private"})
        db.set_workspace_meta("telegram:offset", "12345")
        db.set_meta(syncstate.LAST_PASS_META, "private")
        result = health.summary(db, [ws])
        assert result["daemon"]["last"] == ""
        assert result["telegram"] == dict(configured=1, last="", buckets=[0] * 30, running=None, partial=True)


def test_window_and_previous_event():
    now = datetime.now(timezone.utc)
    rows = [((now - timedelta(seconds=s)).isoformat(),) for s in (0, 119, 120, 3599, 3600, -1)]
    rows.append(("bad",))
    history = health._history(rows, now)
    assert history["buckets"] == [1] + [0] * 27 + [1, 2]
    assert history["last"] == now.isoformat()
    assert health._history(rows[4:], now) == dict(last=rows[4][0], buckets=[0] * 30)


def test_lock_probe_does_not_create_or_rewrite_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    assert health._running() is False
    assert not (tmp_path / "jwu").exists()
    lock = daemon_control.SingleInstance()
    assert lock.acquire()
    try:
        before = lock.path.stat().st_mtime_ns
        assert health._running() is True
        assert lock.path.stat().st_mtime_ns == before
    finally:
        lock.release()
    assert health._running() is False
