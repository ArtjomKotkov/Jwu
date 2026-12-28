from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jwu.core import bot, daemon
from jwu.core.store import Store


@pytest.mark.parametrize("fail", [False, True])
def test_task_scope_and_unfinished_transaction_do_not_escape(tmp_path, fail):
    with Store(tmp_path / "db") as store:
        original = store.workspace_id
        other = store.create_workspace("other")
        seen = []

        def dirty(db):
            db.use_workspace(other.id)
            db.conn.execute("BEGIN IMMEDIATE")
            db.conn.execute("INSERT INTO meta VALUES ('unfinished', 'yes')")
            if fail:
                raise RuntimeError("secret")

        def next_task(db):
            seen.append((db.workspace_id, db.conn.in_transaction, db.get_meta("unfinished")))
            db.set_meta("done", "yes")

        tasks = [("dirty", 0, dirty), ("next", 0, next_task)]
        assert daemon.run_due_tasks(store, tasks, {}) == (["next"] if fail else ["dirty", "next"])
        assert seen == [(original, False, None)]
        assert store.workspace_id == original and not store.conn.in_transaction
        assert store.get_meta("unfinished") is None and store.get_meta("done") == "yes"


def test_task_status_survives_reopen_and_resets_on_recovery(tmp_path, capsys):
    path = tmp_path / "db"
    task = Mock()
    tasks = [("example", 10, task)]
    last = {}

    def status(db):
        return daemon.status(db, runner=lambda _: (1, ""))["tasks"]

    with Store(path) as store:
        daemon.run_due_tasks(store, tasks, last, now=0)
        success = status(store)["example"]["success"]
        task.side_effect = ValueError("secret")
        for now in (10, 11, 20):
            assert daemon.run_due_tasks(store, tasks, last, now=now) == []
    with Store(path) as store:
        snapshot = status(store)
        assert list(snapshot) == ["example"]
        state = snapshot["example"]
        assert state["attempt"] and state["success"] == success and success
        assert state["duration_ms"] >= 0
        assert state["consecutive_errors"] == 2 and state["error"] == "ValueError"
        assert "secret" not in str(snapshot) + capsys.readouterr().err
        task.side_effect = None
        daemon.run_due_tasks(store, tasks, last, now=30)
        recovered = status(store)["example"]
        assert recovered["consecutive_errors"] == 0 and recovered["error"] is None


def test_poll_failure_wait_is_role_local(tmp_path, monkeypatch, capsys):
    sender = Mock(token="secret-token")
    sender.swapped.return_value = Mock(token="secret-backup")
    ws = SimpleNamespace(slug="test", id=1)
    monkeypatch.setattr(daemon, "_bot_senders", lambda db: [(ws, None, sender, "")])
    limited = RuntimeError("secret-token message")
    limited.retry_after = 73
    process = Mock(side_effect=[limited, [{"kind": "ok"}], TimeoutError("secret"), []])
    monkeypatch.setattr(bot, "process_updates", process)
    with Store(tmp_path / "db") as store:
        main, backup = daemon._PollState(), daemon._PollState()
        assert daemon.poll_bots(store, state=main) == []
        assert main.delay >= 73
        assert daemon.poll_bots(store, role="backup", state=backup) == [
            {"workspace": "test", "kind": "ok"}]
        assert backup.delay == 0
        daemon.poll_bots(store, state=main)
        assert main.delay > 0
        daemon.poll_bots(store, state=main)
        assert main.delay == 0
        monkeypatch.setattr(daemon, "_bot_senders", lambda db: [])
        daemon.poll_bots(store, state=main)
        assert main.delay > 0
    log = capsys.readouterr().err
    assert "main" in log and "RuntimeError" in log and "TimeoutError" in log
    assert "secret" not in log


def test_initial_failure_does_not_reset_other_bots(tmp_path, monkeypatch):
    senders = [(SimpleNamespace(slug=str(i), id=i), None, Mock(token=str(i)), "")
               for i in (1, 2)]
    monkeypatch.setattr(daemon, "_bot_senders", lambda db: senders)
    monkeypatch.setattr(bot, "process_updates", Mock(side_effect=[TimeoutError(), []]))
    state = daemon._PollState()
    with Store(tmp_path / "db") as store:
        daemon.poll_bots(store, state=state)
    assert state.ready == {2}


def test_loop_waits_after_closing_store(tmp_path, monkeypatch):
    import sqlite3
    import threading

    opened = []
    waits = []

    def open_store():
        opened.append(Store(tmp_path / "db"))
        return opened[-1]

    def wait(event, delay):
        with pytest.raises(sqlite3.ProgrammingError):
            opened[-1].conn.execute("SELECT 1")
        waits.append(delay)
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon.signal, "signal", lambda *args: None)
    monkeypatch.setattr(threading.Thread, "start", lambda thread: thread.run())
    monkeypatch.setattr(threading.Event, "wait", wait)
    monkeypatch.setattr(daemon, "_bot_senders", lambda db: [
        (SimpleNamespace(slug="test", id=1), None, Mock(token="token"), "")])
    limited = RuntimeError()
    limited.retry_after = 34
    monkeypatch.setattr(bot, "process_updates", Mock(side_effect=limited))
    with pytest.raises(KeyboardInterrupt):
        daemon.run_loop(open_store, announce=False)
    assert waits == [34]
