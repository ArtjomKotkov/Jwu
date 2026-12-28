import sqlite3
from contextlib import closing

import pytest

from jwu.core import syncstate, workspace_removal
from jwu.core.models import Issue
from jwu.core.store import Store


@pytest.fixture
def removed(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with Store(tmp_path / "state.db") as admin:
        old = admin.create_workspace("again")
        with Store(admin.path, old.id) as stale:
            stale.add_note("A-1", "before")
            run = stale.start_sync_run(["mine"])
            token = workspace_removal.preview(admin, old.id)["preview_token"]
            admin.delete_workspace(old.id, preview_token=token, user_approved=True)
            fresh = admin.create_workspace(old.slug)
            assert fresh.id != old.id
            admin.use_workspace(fresh.id)
            yield admin, stale, run


def test_late_writes_cannot_follow_reused_slug(removed):
    fresh, stale, run = removed
    wid = stale.workspace_id
    writes = [
        lambda: stale.add_note("A-1", "late", kind="status"),
        lambda: stale.set_workspace_meta("cursor", "late"),
        lambda: fresh.set_meta(f"w{wid}:worker:one", "late"),
        lambda: fresh.set_workspace_secret(wid, "slot", "late"),
        lambda: fresh.set_workspace_settings(wid, {"a": "late"}),
        lambda: stale.create_job("A-1"),
        lambda: stale.add_rule("late"),
        lambda: stale.start_sync_run(["mine"]),
        lambda: stale.save_issue_snapshot(run, Issue(key="A-1", summary="late")),
        lambda: stale.set_mention_scan("A-1", "late"),
        lambda: syncstate.record(fresh, wid, daemon=True, sections=["mine"]),
    ]
    for write in writes:
        with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
            write()
        assert not fresh.conn.in_transaction and not stale.conn.in_transaction
    assert not fresh.get_notes("A-1") and not fresh.list_jobs()
    assert not fresh.meta_items(f"w{wid}:")
    for table in ("notes", "jobs", "workspace_secrets", "workspace_settings", "workspace_rules",
                  "sync_runs", "issue_snapshots", "issue_versions", "mention_scans"):
        assert not fresh.conn.execute(
            f"SELECT 1 FROM {table} WHERE workspace_id IN (?,?)", (wid, fresh.workspace_id)
        ).fetchone()
    fresh.add_note("A-1", "new")
    assert not stale.get_notes("A-1")
    stale.use_workspace(fresh.workspace_id)
    assert stale.get_notes("A-1")[0].text == "new"


def test_global_state_and_import_atomicity(removed):
    fresh, stale, _ = removed
    rule = stale.add_rule("installation", global_=True)
    assert fresh.get_rule(rule.id, global_=True).title == "installation"
    stale.set_meta("worker:global", "ok")
    assert fresh.get_meta("worker:global") == "ok"
    with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
        with stale.memory_import():
            stale.create_workspace("partial")
            stale.set_meta("batch", "partial")
            stale.write_workspace_meta_locked("cursor", "late")
    assert not stale.conn.in_transaction
    assert fresh.get_workspace_by_slug("partial") is None
    assert fresh.get_meta("batch") is None


def test_legacy_orphans_preserved_without_permanent_schema_changes(removed):
    fresh, stale, _ = removed
    wid = stale.workspace_id
    with closing(sqlite3.connect(fresh.path)) as legacy:
        legacy.execute("INSERT INTO notes(key,text,ts,workspace_id) VALUES('K','old','t',?)", (wid,))
        legacy.execute("INSERT INTO meta VALUES(?, 'old')", (f"w{wid}:cursor",))
        legacy.commit()
        before = legacy.execute("PRAGMA schema_version").fetchone()
        with Store(fresh.path, wid) as reopened:
            with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
                reopened.conn.execute("UPDATE notes SET text='late' WHERE workspace_id=?", (wid,))
            with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
                reopened.set_workspace_meta("cursor", "late")
            with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
                reopened.delete_meta(f"w{wid}:cursor")
            with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
                reopened.conn.execute("UPDATE notes SET workspace_id=? WHERE workspace_id=?",
                                      (fresh.workspace_id, wid))
            assert reopened.get_workspace_meta("cursor") == "old"
            assert reopened.get_notes("K")[0].text == "old"
        assert legacy.execute("PRAGMA schema_version").fetchone() == before


def test_deletion_between_begin_and_first_write(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with Store(tmp_path / "state.db") as admin:
        ws = admin.create_workspace("race")
        with Store(admin.path, ws.id) as writer:
            token = workspace_removal.preview(admin, ws.id)["preview_token"]
            writer.conn.execute("BEGIN")
            admin.delete_workspace(ws.id, preview_token=token, user_approved=True)
            with pytest.raises(sqlite3.IntegrityError, match="Воркспейс"):
                writer.write_workspace_meta_locked("background", "late")
            assert not writer.conn.in_transaction
            assert admin.get_meta(f"w{ws.id}:background") is None
