"""Synthetic Jira and separate SQLite connections; no network or real credentials."""
import json

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import timechain
from jwu.core.config import Config
from jwu.core.service import Service
from jwu.core.store import Store


ITEMS = [{"key": key, "time": "1h", "comment": "private note"} for key in ("A-1", "B-2")]


class Tracker:
    base_url = "https://tracker.invalid"
    user = "alice"
    hook = None

    def __init__(self):
        self.rows = []

    def close(self):
        pass

    def myself(self):
        return {"name": self.user}

    def search(self, *args, **kwargs):
        return []

    def _get(self, path):
        return {"worklogs": [row for server, key, row in self.rows
                             if server == self.base_url and path == f"/api/2/issue/{key}/worklog"]}

    def add_worklog(self, key, time, *, comment, started):
        row = {"author": self.myself(), "started": started, "comment": comment,
               "timeSpentSeconds": timechain.parse_duration(time), "timeSpent": time, "id": str(len(self.rows) + 1)}
        self.rows.append((self.base_url, key, row))
        if self.hook:
            self.hook(key)
        return row


@pytest.fixture
def services(tmp_path):
    tracker = Tracker()
    stores = [Store(tmp_path / "state.db") for _ in range(2)]
    try:
        for store in stores:
            store.use_workspace(store.get_workspace_by_slug("work").id)
        peer = Tracker()
        peer.rows = tracker.rows
        yield [Service(Config(), client, None, store) for client, store in zip((tracker, peer), stores)]
    finally:
        for store in stores:
            store.close()


def run(svc, items=ITEMS, *, preview=False, start="10:00", tz="UTC"):
    return svc.worklog_chain(items, day="2026-09-30", start=start, tz=tz, dry_run=preview)


def test_replay_and_scope(services):
    a, b = services
    tracker = a.tasks_client
    assert not run(a, preview=True)["failed"]
    assert not a.store.meta_items(a.store.workspace_meta_key("worklog.chain."))
    assert len(run(a)["written"]) == 2
    result = run(b, ITEMS[1:], start="14:00", tz="МСК")
    assert not result["written"] and not result["failed"]
    assert result["checks"][0]["worklog_id"] == "2"
    assert len(tracker.rows) == 2
    journal = a.store.meta_items(a.store.workspace_meta_key("worklog.chain."))
    assert len(journal) == 2 and "private note" not in str(journal)
    tracker.user = "bob"
    assert len(run(a)["written"]) == 2
    tracker.base_url = "https://second.invalid"
    assert len(run(a)["written"]) == 2
    assert len(run(a, start="12:00")["written"]) == 2


def test_invalid_later_duration_rejected_before_first_request(services, monkeypatch):
    a, _ = services
    monkeypatch.setattr(a.tasks_client, "myself", lambda: pytest.fail("unexpected preflight"))
    for preview in (True, False):
        with pytest.raises(timechain.ChainError, match="минут"):
            run(a, [ITEMS[0], dict(ITEMS[1], time="1.5m")], preview=preview)
    assert not a.tasks_client.rows


def test_midnight_and_remote_timezone(services):
    a, b = services
    items = [dict(ITEMS[0], time="0.5h"), ITEMS[1]]
    plan = run(a, items, start="23:45", tz="МСК")
    assert plan["items"][1]["start_local"] == "00:15 (+1д)"
    first, second = [entry[2] for entry in a.tasks_client.rows]
    assert first["timeSpent"] == "30m"
    assert second["started"] == "2026-10-01T00:15:00.000+0300"
    second["started"] = "2026-09-30T21:15:00.000+0000"
    replay = run(b, items, start="23:45", tz="МСК")
    assert not replay["written"] and not replay["failed"]
    assert replay["existing_ends_at"] == "00:15 (+1д)"
    assert replay["overlaps"][1]["from"] == "00:15 (+1д)"
    assert len(a.tasks_client.rows) == 2


def test_cli_mcp_reconcile_unknown_without_post(services, monkeypatch):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace
    from jwu import mcp_server as srv

    a, b = services
    tracker = a.tasks_client
    def lost(key):
        raise TimeoutError
    tracker.hook = lost
    assert run(a)["failed"]
    monkeypatch.setattr(cli, "_service_with_jira", lambda: nullcontext(b))
    args = ["worklog-chain", "--on", "2026-09-30", "--tz", "UTC", "--start", "10:00",
            "--item", "A-1|1h|private note", "--reconcile-id", "1", "--json"]
    proposal = CliRunner().invoke(cli.app, args)
    assert json.loads(proposal.stdout)["reason"] == "confirm_required"
    monkeypatch.setattr(srv, "_full_svc", lambda ws: b)
    monkeypatch.setattr(srv, "_resolve", lambda ws: SimpleNamespace(slug=ws))
    result = asyncio.run(srv.jwu_worklog_chain(ITEMS[:1], "10:00", on="2026-09-30", tz="UTC",
                                               workspace="work", dry_run=False, reconcile_id="1"))
    assert result["checks"][0]["status"] == "confirmed" and not result["written"]
    assert len(tracker.rows) == 1


def test_manual_reconciliation_only_for_unknown_and_unique_exact_id(services):
    a, b = services
    tracker = a.tasks_client

    def lost(key):
        raise TimeoutError

    tracker.hook = lost
    assert run(a)["failed"]
    assert len(tracker.rows) == 1

    def reconcile(worklog_id, preview=False):
        return b.worklog_chain(ITEMS[:1], day="2026-09-30", start="13:00", tz="МСК",
                               reconcile_id=worklog_id, dry_run=preview)

    assert reconcile("1", preview=True)["checks"][0]["status"] == "unknown"
    for invalid in ["", "2", "01", "1 "]:
        with pytest.raises(timechain.ChainError):
            reconcile(invalid)
    server, key, row = tracker.rows[0]
    for field, value in [("comment", "changed"), ("author", {"name": "other"}),
                         ("timeSpentSeconds", 3601), ("started", "2026-09-30T10:01:00.000+0000")]:
        tracker.rows[0] = server, key, dict(row, **{field: value})
        with pytest.raises(timechain.ChainError):
            reconcile("1")
    tracker.rows[0] = server, key, row
    tracker.rows.append((server, key, dict(row, id="2")))
    with pytest.raises(timechain.ChainError):
        reconcile("1")
    tracker.rows.pop()
    result = reconcile("1")
    assert not result["written"] and not result["failed"]
    assert result["checks"][0]["worklog_id"] == "1"
    assert not run(a, ITEMS[:1])["failed"]
    row["id"] = "3"
    assert run(a, ITEMS[:1])["failed"]
    with pytest.raises(timechain.ChainError):
        reconcile("3")
    assert len(tracker.rows) == 1


def test_reconcile_never_creates_or_sends_new_items(services):
    a, _ = services
    for items in [ITEMS[:1], ITEMS]:
        with pytest.raises(timechain.ChainError):
            a.worklog_chain(items, day="2026-09-30", start="10:00", tz="UTC",
                            reconcile_id="1", dry_run=False)
    assert not a.tasks_client.rows
    assert not a.store.meta_items(a.store.workspace_meta_key("worklog.chain."))


def test_late_response_cannot_overwrite_manual_confirmation(services, monkeypatch):
    a, b = services
    send = a.tasks_client.add_worklog

    def delayed(*args, **kwargs):
        send(*args, **kwargs)
        result = b.worklog_chain(ITEMS[:1], day="2026-09-30", start="10:00", tz="UTC",
                                 reconcile_id="1", dry_run=False)
        assert result["checks"][0]["worklog_id"] == "1"
        return {"id": "2"}

    monkeypatch.setattr(a.tasks_client, "add_worklog", delayed)
    assert run(a)["failed"]
    assert run(b, ITEMS[:1], preview=True)["checks"][0]["worklog_id"] == "1"
    assert len(a.tasks_client.rows) == 1


def test_response_lost_blocks_even_if_row_disappears(services):
    a, b = services
    tracker = a.tasks_client

    def lost(key):
        if key == "B-2":
            raise TimeoutError("lost")

    tracker.hook = lost
    result = run(a)
    assert len(result["written"]) == 1 and result["failed"]["key"] == "B-2"
    preview = run(b, preview=True)
    assert [c["status"] for c in preview["checks"]] == ["confirmed", "unknown"]
    assert preview["checks"][1]["matches"] == ["2"]
    tracker.rows.pop()
    assert run(b, ITEMS[1:], start="11:00")["failed"]
    assert len(tracker.rows) == 1


def test_concurrent_owner_and_crash(services):
    a, b = services
    tracker = a.tasks_client

    def crash(key):
        assert not a.store.conn.in_transaction
        tracker.rows.clear()  # no read-after-write visibility
        tracker.hook = None
        assert run(b)["failed"]
        raise KeyboardInterrupt

    tracker.hook = crash
    with pytest.raises(KeyboardInterrupt):
        run(a)
    assert run(b)["failed"]
    assert not tracker.rows


def test_local_confirmation_failure(services, monkeypatch):
    a, b = services
    save = a.store.write_workspace_meta_locked

    def broken(key, value):
        if value.startswith("done:"):
            raise OSError("disk full")
        save(key, value)

    monkeypatch.setattr(a.store, "write_workspace_meta_locked", broken)
    assert run(a)["failed"]
    assert run(b)["checks"][0]["status"] == "unknown"
    assert len(a.tasks_client.rows) == 1


def test_missing_confirmation_or_partial_page(services, monkeypatch):
    a, b = services
    tracker = a.tasks_client
    monkeypatch.setattr(tracker, "add_worklog", lambda *args, **kwargs: {})
    assert run(a)["failed"]
    assert run(b, preview=True)["checks"][0]["status"] == "unknown"
    monkeypatch.setattr(b.tasks_client, "_get", lambda path: {"total": 1, "worklogs": []})
    assert run(b, start="12:00")["failed"]
    assert not tracker.rows


@pytest.mark.parametrize("method", ["myself", "search", "_get"])
def test_failed_check_blocks_write(services, monkeypatch, method):
    a, _ = services

    def unavailable(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(a.tasks_client, method, unavailable)
    assert run(a, preview=True)["failed"]
    assert run(a)["failed"] and not a.tasks_client.rows


def test_cli_stops_on_existing_even_with_yes(services, monkeypatch):
    a, _ = services
    tracker = a.tasks_client
    tracker.add_worklog("A-1", "1h", comment="private note", started="2026-09-30T10:00:00.000+0000")
    monkeypatch.setattr(cli, "_service_with_jira", lambda: a)
    result = CliRunner().invoke(cli.app, ["worklog-chain", "--start", "10:00", "--tz", "UTC",
                                          "--on", "2026-09-30", "--item", "A-1|1h|private note",
                                          "--json", "--yes"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["checks"][0]["status"] == "existing"
    assert len(tracker.rows) == 1
