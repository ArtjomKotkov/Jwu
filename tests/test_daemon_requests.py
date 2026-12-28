import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace

import pytest

from jwu.core import bot, daemon, notify, syncstate, workspaces
from jwu.core.store import Store


def test_restart_retires_pass_before_announcement(tmp_path, monkeypatch):
    path = tmp_path / "db"
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "lock")
    monkeypatch.setattr(daemon.signal, "signal", lambda *_: None)
    with Store(path) as store:
        syncstate.start_pass(store)
        store.set_meta(syncstate.LAST_PASS_META, daemon._now())

    def announce(store, interval):
        assert not syncstate.passing(store)
        assert daemon.next_pass_delay(store, interval) > 0
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon, "announce_start", announce)
    with pytest.raises(KeyboardInterrupt):
        daemon.run_loop(lambda: Store(path))


def test_corrupt_queue_preserved_on_enqueue(tmp_path):
    with Store(tmp_path / "db") as store:
        store.set_meta(syncstate.SYNC_REQUEST_META, "{broken")
        assert syncstate.queue_status(store)["held"] == 1
        bot.request_sync(store, "work")
        assert list(syncstate.requests(store)) == ["work"]
        assert list(store.meta_items("daemon:held_request:").values()) == ["{broken"]


def test_bad_row_does_not_block_valid_retry(tmp_path, monkeypatch):
    sent = []
    sender = SimpleNamespace(chat_id="42", token="fixture", send=sent.append, close=lambda: None)
    monkeypatch.setattr(daemon, "_report_senders", lambda store: {})
    with Store(tmp_path / "db") as store:
        bot.request_sync(store, "work", chat_id="42", sender=sender)
        pending = syncstate.requests(store)
        wid = pending["work"]["wid"]
        pending["bad"] = {"wid": []}
        store.set_meta(syncstate.SYNC_REQUEST_META, json.dumps(pending))
        _, batch = syncstate.start_pass(store)
        assert list(batch) == ["work"]
        daemon.report_pass(store, daemon.PassReport(daemon._now()), batch)
        assert json.loads(next(iter(store.meta_items("daemon:held_request:").values()))) == {"bad": {"wid": []}}
        valid = next(iter(syncstate.reports(store).values()))
        prefix = f"w{wid}:sync:report:"
        broken = ["{", "[]", json.dumps(dict(valid, retry_at=[])), json.dumps(dict(valid, wid=[]))]
        for i, raw in enumerate(broken):
            store.set_meta(prefix + str(i), raw)
        monkeypatch.setattr(daemon, "_report_senders", lambda store: {wid: ("work", sender)})
        assert daemon.retry_reports(store) == 1
        assert daemon.retry_reports(store) == 0
        assert len(sent) == 1
        assert syncstate.queue_status(store)["held"] == 5
        assert [store.get_meta(prefix + str(i)) for i in range(4)] == broken


def test_competing_and_repeated_sync(tmp_path):
    path = tmp_path / "db"
    with Store(path) as s:
        workspaces.create(s, "other", provider="github")
        gate = Barrier(2)

        def enqueue(slug):
            with Store(path) as peer:
                gate.wait(timeout=5)
                bot.request_sync(peer, slug)

        with ThreadPoolExecutor(2) as pool:
            list(pool.map(enqueue, ["work", "other"]))
        bot.request_sync(s, "work")
        silent, batch = syncstate.start_pass(s)
        assert not silent and set(batch) == {"work", "other"}
        with Store(path) as peer:
            bot.request_sync(peer, "work")
        daemon.report_pass(s, daemon.PassReport(daemon._now()), batch)
        assert list(syncstate.requests(s)) == ["work"]
        s.set_meta(daemon.LAST_PASS_META, daemon._now())
    with Store(path) as reopened:
        assert daemon.next_pass_delay(reopened, 600) == 0
        assert set(syncstate.start_pass(reopened)[1]) == {"work"}


def test_legacy_queue_and_restart_in_pass(tmp_path):
    path = tmp_path / "db"
    with Store(path) as s:
        s.set_meta(bot.SYNC_REQUEST_META, json.dumps({"work": daemon._now()}))
        assert "work" in syncstate.start_pass(s)[1]
    with Store(path) as s:
        assert "work" in syncstate.start_pass(s)[1]
        batch = syncstate.requests(s)
        assert daemon.report_pass(s, daemon.PassReport(daemon._now()), batch) == 0
        assert next(iter(syncstate.reports(s).values()))["request"] == batch["work"]
        assert daemon.retry_reports(s) == 0


@pytest.mark.parametrize("outcome", ["missing", "refused", "unknown", "interrupted"])
def test_report_independent_of_sync(tmp_path, monkeypatch, outcome):
    path = tmp_path / "db"
    sent = []

    def send(text):
        with Store(path) as peer:
            peer.conn.execute("PRAGMA busy_timeout=0")
            peer.set_meta("peer", "ok")
        if outcome == "interrupted":
            raise KeyboardInterrupt
        if outcome in ("refused", "unknown"):
            error = notify.NotifyError("test")
            error.delivery_unknown = outcome == "unknown"
            raise error
        sent.append(text)

    sender = SimpleNamespace(chat_id="42", token="fixture", send=send, close=lambda: None)
    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: None if outcome == "missing" else sender)
    with Store(path) as s:
        bot.request_sync(s, "work", chat_id="42", sender=sender)
        _, batch = syncstate.start_pass(s)
        report = daemon.PassReport(daemon._now(), failed={"work": "test"})
        if outcome == "interrupted":
            with pytest.raises(KeyboardInterrupt):
                daemon.report_pass(s, report, batch)
        else:
            assert daemon.report_pass(s, report, batch) == 0
        assert not syncstate.requests(s)
    retry = outcome in ("missing", "refused")
    outcome = "ok"
    with Store(path) as s:
        sender.chat_id = "77"
        assert daemon.retry_reports(s) == 0
        sender.chat_id = "42"
        sender.token = "replacement"
        assert daemon.retry_reports(s) == 0
        sender.token = "fixture"
        assert daemon.retry_reports(s) == int(retry)
        assert not daemon.retry_reports(s)
        assert len(sent) == int(retry)


def test_bot_freshness_per_workspace(tmp_path, monkeypatch):
    with Store(tmp_path / "db") as s:
        ws = s.get_workspace_by_slug("work")
        s.set_meta(daemon.LAST_PASS_META, daemon._now())
        syncstate.record(s, ws.id, failed=["tasks:mine"], sections=["tasks:mine"])
        monkeypatch.setattr(daemon.SingleInstance, "holder_pid", lambda _: None)
        for text in (bot._cmd_status(s, ws), bot._cmd_tasks(s, ws, None)):
            assert "tasks:mine" in text
            assert "Моих задач нет" not in text
        syncstate.record(s, ws.id, sections=["tasks:mine"])
        assert "Моих задач нет" in bot._cmd_tasks(s, ws, None)


def test_backup_request_keeps_its_route(tmp_path, monkeypatch):
    sent = []
    backup = SimpleNamespace(send=lambda text: sent.append("backup"))
    main = SimpleNamespace(chat_id="42", token="fixture", send=lambda text: sent.append("main"),
                           swapped=lambda: backup, close=lambda: None)
    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: main)
    with Store(tmp_path / "db") as s:
        bot.request_sync(s, "work", chat_id="42", role="backup", sender=main)
        _, batch = syncstate.start_pass(s)
        assert daemon.report_pass(s, daemon.PassReport(daemon._now()), batch) == 1
        assert sent == ["backup"] and not syncstate.reports(s)


def test_request_during_delivery_survives_and_no_duplicate(tmp_path, monkeypatch):
    path = tmp_path / "db"
    sent = []

    def deliver(text):
        with Store(path) as peer:
            bot.request_sync(peer, "work", chat_id="42", sender=sender)
            assert daemon.retry_reports(peer) == 0
        sent.append(text)

    sender = SimpleNamespace(chat_id="42", token="fixture", send=deliver, close=lambda: None)
    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: sender)
    with Store(path) as s:
        bot.request_sync(s, "work", chat_id="42", sender=sender)
        _, batch = syncstate.start_pass(s)
        assert daemon.report_pass(s, daemon.PassReport(daemon._now()), batch) == 1
        assert len(sent) == 1 and list(syncstate.requests(s)) == ["work"]
        assert not syncstate.reports(s)
