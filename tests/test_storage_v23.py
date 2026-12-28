import sqlite3
import asyncio
import json
import os
import time
from contextlib import closing
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu.core import maintenance, store
from jwu.core.models import Issue


def legacy(path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(path.parent))
    with monkeypatch.context() as old:
        old.setattr(store, "SCHEMA_VERSION", 22)
        old.setattr(store, "_MIGRATIONS", [step for step in store._MIGRATIONS if step[0] <= 22])
        with store.Store(path) as db:
            other = db.create_workspace("second")
            for wid in [db.workspace_id, other.id]:
                db.use_workspace(wid)
                db.set_workspace_secret(wid, "test", str(wid))
                for n in range(6):
                    run = db.start_sync_run(["mine"])
                    body = Issue(key="A-1", summary=str(n // 3)).model_dump_json()
                    db.conn.execute("INSERT INTO issue_snapshots(sync_run_id,key,signature,fields,views,"
                                    "fetched_at,workspace_id) VALUES(?,'A-1','{}',?,'[\"mine\"]','2000-01-01',?)",
                                    (run, body, wid))
                    db.finish_sync_run(run, {"tasks:mine": 1})
            return list(map(tuple, db.conn.execute("SELECT * FROM issue_snapshots ORDER BY id")))


def test_migration_backup_observations_and_late_writes(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    original = legacy(path, monkeypatch)
    with store.Store(path) as db:
        assert db.get_meta("schema_version") == str(store.SCHEMA_VERSION)
        assert db.conn.execute("SELECT count(*) FROM issue_versions").fetchone()[0] == 4
        assert list(map(tuple, db.conn.execute(
            "SELECT o.id,o.sync_run_id,o.key,o.signature,v.fields,o.views,o.fetched_at,o.workspace_id"
            " FROM issue_snapshots o JOIN issue_versions v ON o.version_id=v.id ORDER BY o.id"))) == original
        assert db.get_workspace_secret(db.workspace_id, "test") == str(db.workspace_id)
        db.save_issue_snapshot(db.start_sync_run(["point"]), Issue(key="A-1", summary="1"))
        assert db.conn.execute("SELECT count(*) FROM issue_versions").fetchone()[0] == 4
        assert db.latest_issues("mine")[0].summary == "1"
        preview = db.prune_snapshots(days=3)
        assert db.prune_snapshots(days=3, dry_run=False).issue_snapshots == preview.issue_snapshots > 0
        assert db.conn.execute("SELECT count(*) FROM issue_versions").fetchone()[0] == 3
        assert db.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    backup, = (tmp_path / "jwu/backups").glob(f"*.pre-v{store.SCHEMA_VERSION}-*")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as previous:
        assert previous.execute("SELECT * FROM issue_snapshots ORDER BY id").fetchall() == original
        assert previous.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "22"


def test_interrupted_migration_rolls_back_version_and_data(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    original = legacy(path, monkeypatch)
    version = store._issue_version

    def interrupt(conn, wid, key, body):
        version(conn, wid, key, body)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(store, "_issue_version", interrupt)
    with pytest.raises(RuntimeError, match="interrupted"):
        store.Store(path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "22"
        assert db.execute("SELECT * FROM issue_snapshots ORDER BY id").fetchall() == original
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='issue_versions'").fetchone() is None


def test_prune_failure_rolls_back_observations(tmp_path):
    with store.Store(tmp_path / "state.db") as db:
        for i in range(3):
            db.save_issue_snapshot(db.start_sync_run(["mine"]), Issue(key="X-1", summary=str(i)))
        db.conn.execute("UPDATE issue_snapshots SET fetched_at='2000-01-01'")
        db.conn.execute("CREATE TRIGGER stop BEFORE DELETE ON issue_versions BEGIN SELECT raise(ABORT,'stop'); END")
        db.conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="stop"):
            db.prune_snapshots(days=3, dry_run=False)
        assert not db.conn.in_transaction
        assert db.snapshot_counts()["issue_snapshots"] == 3


def test_corrupt_marker_cannot_authorize_prune(tmp_path):
    path = tmp_path / "state.db"
    backups = tmp_path / "copies"
    backups.mkdir()
    marker = backups / f"state.db.bak-{date.today().isoformat()}"
    marker.write_bytes(b"bad")
    with store.Store(path) as db:
        for n in range(3):
            db.save_issue_snapshot(db.start_sync_run(["mine"]), Issue(key="A-1"))
        db.conn.execute("UPDATE issue_snapshots SET fetched_at='2000-01-01'")
        db.conn.commit()
        assert maintenance.run_daily_prune(db, path, backups_dir=backups, min_bytes=0)
        assert db.snapshot_counts()["issue_snapshots"] == 3
        assert not db.get_meta("last_prune")


def test_patch_preview_is_exact_and_scoped(tmp_path, monkeypatch):
    from jwu.core import gitops
    from jwu.cli import main
    from jwu import mcp_server as mcp
    from typer.testing import CliRunner

    path = tmp_path / "db"
    root = tmp_path / "git-backups"
    monkeypatch.setattr(gitops, "patch_dir", lambda: root)
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.setattr(mcp, "_measure", lambda *args: None)
    legacy_path = root / "repo" / "old.patch"
    legacy_path.parent.mkdir(parents=True)
    legacy_path.write_text("keep")
    os.utime(legacy_path, (1, 1))
    with store.Store(path) as db:
        ctx = SimpleNamespace(store=db, remote="test/repo", head="abc")
        paths = [Path(gitops._save_patch(ctx, "test", "sample")) for _ in range(2)]
        db.use_workspace(db.create_workspace("second").id)
        other = Path(gitops._save_patch(ctx, "test", "other"))
        assert not gitops.patch_cleanup(db)["patches"]
    now = time.time()
    monkeypatch.setattr(gitops, "time", SimpleNamespace(time=lambda: now + 365 * 86400))
    cmd = ["--workspace", "work", "git", "patches"]
    runner = CliRunner()
    before = json.loads(runner.invoke(main.app, cmd).stdout)
    assert before == asyncio.run(mcp.jwu_git_patches_preview("work"))
    assert {row["path"] for row in before["patches"]} == set(map(str, paths))
    paths[0].write_text("changed")
    assert runner.invoke(main.app, cmd + ["--yes", "--preview-token", before["preview_token"]]).exit_code
    assert all(p.exists() for p in paths)
    fresh = json.loads(runner.invoke(main.app, cmd).stdout)
    args = cmd + ["--yes", "--preview-token", fresh["preview_token"]]
    assert runner.invoke(main.app, args).exit_code == 0
    assert runner.invoke(main.app, args).exit_code != 0
    assert legacy_path.exists() and other.exists() and paths[0].exists() and not paths[1].exists()


def test_disk_categories_and_shared_files(tmp_path, monkeypatch):
    from jwu.core import disk_usage
    monkeypatch.setattr(disk_usage, "data_root", lambda: tmp_path)
    monkeypatch.setattr(disk_usage.tempfile, "tempdir", str(tmp_path))
    for name in ("backups/state.db.bak-2026-01-01", "backups/state.db.pre-v23-test",
                 "backups/demo.tar.gz", "workers/one.log", "graphify/indexes/a.json",
                 "git-backups/legacy/one.patch", "jwu/attachments/work/a"):
        p = tmp_path / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 8192)
    os.link(tmp_path / "workers/one.log", tmp_path / "workers/another.log")
    (tmp_path / "example-worker").symlink_to(tmp_path / "workers")
    with store.Store(tmp_path / "state.db") as db:
        result = disk_usage.breakdown(db)["installation"]
        assert result["legacy_patches"]["count"] == 1
        assert result["unmeasured"] == ["worker_service"]
        for key in ["daily", "pre_migration", "archives", "workers", "graph_indexes", "legacy_patches", "attachments"]:
            assert result["allocated_bytes"][key] == p.stat().st_blocks * 512
        seen = set()
        assert disk_usage._allocated(tmp_path / "workers", seen) > 0
        assert disk_usage._allocated(tmp_path / "workers", seen) == 0


def test_interrupted_daily_copy_does_not_publish(tmp_path, monkeypatch):
    db = tmp_path / "db"
    with store.Store(db):
        pass
    backups = tmp_path / "copies"

    def fail(source, dest):
        dest.write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(maintenance, "_sqlite_copy", fail)
    with pytest.raises(OSError):
        maintenance.run_daily_maintenance(db, backups_dir=backups)
    assert not list(backups.glob("db.bak-*"))


def test_foreign_copy_cannot_authorize_cleanup(tmp_path):
    backups = tmp_path / "backups"
    with store.Store(tmp_path / "state.db") as one, store.Store(tmp_path / "other.db") as two:
        maintenance.run_daily_maintenance(Path(two.path), backups_dir=backups)
        today = date.today().isoformat()
        (backups / f"other.db.bak-{today}").rename(backups / f"state.db.bak-{today}")
        assert not maintenance.can_prune(one, backups)
        assert maintenance.run_daily_prune(one, Path(one.path), backups_dir=backups, min_bytes=0)
        assert not one.get_meta("last_prune")


def test_low_space_stops_cleaning_before_any_deletion(tmp_path, monkeypatch):
    p = tmp_path / "db"
    backups = tmp_path / "backups"
    with store.Store(p) as s:
        maintenance.run_daily_maintenance(p, backups_dir=backups)
        assert maintenance.can_prune(s, backups)
        monkeypatch.setattr(maintenance.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
        monkeypatch.setattr(s, "prune_all_workspaces", lambda **k: pytest.fail("unsafe prune"))
        assert "места" in maintenance.run_daily_prune(s, p, backups_dir=backups, min_bytes=0)[0]
        assert not s.get_meta("last_prune")


def test_concurrent_daily_maintenance(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    path, directory = tmp_path / "db", tmp_path / "backups"
    with store.Store(path) as db:
        for i in range(4):
            db.save_issue_snapshot(db.start_sync_run(["mine"]), Issue(key="X-1"))
        db.conn.execute("UPDATE issue_snapshots SET fetched_at='2000-01-01'")
        db.conn.commit()
    start = Barrier(2)
    copies = []
    copy = maintenance._sqlite_copy

    def counted(src, dst):
        copies.append(src)
        copy(src, dst)

    def run(_):
        with store.Store(path) as db:
            start.wait(timeout=5)
            maintenance.run_daily_maintenance(path, backups_dir=directory)
            return maintenance.run_daily_prune(db, path, backups_dir=directory, min_bytes=0)

    monkeypatch.setattr(maintenance, "_sqlite_copy", counted)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(run, range(2)))
    assert copies == [path]
    assert sum("удалено" in str(msg) for msg in results) == 1
    with store.Store(path) as db:
        assert db.snapshot_counts()["issue_snapshots"] == 1
        assert maintenance.can_prune(db, directory)
