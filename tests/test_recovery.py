import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from jwu.core import config, maintenance, plans, recovery, store, update


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "test ?#.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setattr(update, "daemon_interval", lambda: None)
    return path


def rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        return list(conn.iterdump())


def old_db(db, monkeypatch):
    with monkeypatch.context() as legacy:
        legacy.setattr(store, "SCHEMA_VERSION", 20)
        legacy.setattr(store, "_MIGRATIONS", [x for x in store._MIGRATIONS if x[0] <= 20])
        with store.Store(db) as old:
            old.set_workspace_settings(old.workspace_id, {"key": "before"})
            old.set_workspace_secret(old.workspace_id, "token", "fake")
            plan = plans.create_plan(old, "Example")
            plans.add_step(old, plan.key, "Verify")


@pytest.mark.parametrize("failure", ["disk", "missing", "corrupt"])
def test_preflight_failure_preserves_everything(db, monkeypatch, failure):
    old_db(db, monkeypatch)
    before = rows(db)

    def fail(*args, **kwargs):
        if failure == "disk":
            raise OSError("disk full")
        return None

    if failure == "corrupt":
        check = recovery._check_restore

        def corrupt(snapshot, stage):
            snapshot.write_bytes(b"broken")
            return check(snapshot, stage)

        monkeypatch.setattr(recovery, "_check_restore", corrupt)
    else:
        monkeypatch.setattr(maintenance, "backup_before_migration", fail)
    with pytest.raises((OSError, RuntimeError, sqlite3.DatabaseError)):
        store.Store(db)
    assert rows(db) == before
    assert not list((config.data_dir() / "backups").glob("*.pre-*"))
    with closing(sqlite3.connect(db, timeout=0)) as writer:
        writer.execute("BEGIN IMMEDIATE")


def test_unversioned_schema_is_saved_before_create_or_alter(db):
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE legacy(id INTEGER)")
    before = rows(db)
    with store.Store(db) as migrated:
        assert migrated.migration_notes
    with store.Store(db) as current:
        assert not current.migration_notes
    snapshot, = (config.data_dir() / "backups").glob("*.pre-v*")
    assert rows(snapshot) == before


def test_migration_atomic_through_last_step(db, monkeypatch):
    old_db(db, monkeypatch)
    before = rows(db)

    def last_step(conn):
        assert conn.in_transaction
        with closing(sqlite3.connect(db, timeout=0)) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN IMMEDIATE")
        raise ValueError("last step")

    monkeypatch.setattr(store, "_MIGRATIONS", [*store._MIGRATIONS[:-1], (22, last_step)])
    with pytest.raises(ValueError, match="last step"):
        store.Store(db)
    assert rows(db) == before
    snapshot, = (config.data_dir() / "backups").glob("*.pre-v*")
    assert rows(snapshot) == before


@pytest.mark.parametrize("migration", [True, False])
def test_same_day_wal_always_fresh(db, migration):
    def backup():
        if migration:
            return maintenance.backup_before_migration(db, to_version=23)
        return update._backup_db("1.0")

    with store.Store(db) as current:
        job = current.create_job("TEST-1")
        current.link_job_pr(job.id, 5, "TEST", "example")
        current.add_job_resource(job.id, "port", "9999")
        first = backup()
        before = rows(db)
        current.add_job_record(job.id, "new record")
        second = backup()
        assert first != second and rows(first) == before != rows(second) == rows(db)
        assert second.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("failure", ["database", "settings"])
def test_update_stops_before_install(db, monkeypatch, failure):
    with store.Store(db):
        pass
    calls = []

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(recovery, "verified_copy" if failure == "database" else "private_settings", fail)
    with pytest.raises(update.UpdateError, match="disk full"):
        update.run(None, inst=update.Install(str(db.parent)), runner=calls.append)
    assert calls == []


def test_settings_are_private_and_separate(db):
    with store.Store(db):
        pass
    cfg = config.config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text("# private")
    cfg.with_name("addons.json").write_text("{}")
    profile = config.data_dir() / "voice" / "example"
    profile.mkdir(parents=True)
    (profile / "profile.md").write_text("private")
    (profile / "corpus.jsonl").write_text("{}")
    backup, root = update._prepare_update(update.Install("jwu", [{"name": "example", "version": "1"}]))
    manifest = json.loads((root / "manifest.json").read_text())
    assert manifest["database_sha256"] == hashlib.sha256(backup.read_bytes()).hexdigest()
    assert manifest["addons"] == {"example": "1"}
    assert root.stat().st_mode & 0o777 == 0o700
    assert set(manifest["sha256"]) == {"config.toml", "addons.json", "voice/example/profile.md",
                                       "voice/example/corpus.jsonl"}
    for name, digest in manifest["sha256"].items():
        assert hashlib.sha256((root / name).read_bytes()).hexdigest() == digest
        assert (root / name).stat().st_mode & 0o777 == 0o600
    assert b"private" not in backup.read_bytes()


def test_racing_migrations_share_one_snapshot(db, monkeypatch):
    old_db(db, monkeypatch)
    before = rows(db)
    barrier = Barrier(2, timeout=5)
    needs_schema = store.Store._needs_schema

    def synchronized(self):
        needed = needs_schema(self)
        if not self.conn.in_transaction:
            barrier.wait()
        return needed

    def migrate(_):
        with store.Store(db) as current:
            return current.get_meta("schema_version")

    monkeypatch.setattr(store.Store, "_needs_schema", synchronized)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(migrate, range(2))) == [str(store.SCHEMA_VERSION)] * 2
    snapshot, = (config.data_dir() / "backups").glob("*.pre-v*")
    assert rows(snapshot) == before


def test_settings_change_stops_update_without_database(db, monkeypatch):
    cfg = config.config_path()
    cfg.parent.mkdir(parents=True)
    cfg.write_text("# before")
    copy = recovery.shutil.copyfile

    def change(source, target):
        copy(source, target)
        cfg.write_text("# after")

    monkeypatch.setattr(recovery.shutil, "copyfile", change)
    calls = []
    with pytest.raises(update.UpdateError, match="изменились"):
        update.run(None, inst=update.Install(str(db.parent)), runner=calls.append)
    assert not calls and not db.exists()
    assert not list((config.data_dir() / "backups").glob("private-*"))


def test_auxiliary_schema_prepared_once_without_committing_reads(db):
    from jwu.core import gitpolicy, reviewhist, toolstats

    with store.Store(db) as current:
        current.conn.execute("DROP TABLE plan_steps")
        current.conn.execute("DROP TABLE tool_usage")
        current.conn.execute("DROP TABLE review_findings")
    before = rows(db)
    with store.Store(db) as current, closing(sqlite3.connect(db)) as observer:
        assert current.migration_notes
        snapshot, = (config.data_dir() / "backups").glob("*.pre-v*")
        assert rows(snapshot) == before
        statements = []
        current.conn.set_trace_callback(statements.append)
        current.conn.execute("INSERT INTO meta VALUES('pending-test', 'temporary')")
        plans.list_plans(current)
        gitpolicy.load(current)
        reviewhist.history(current, reviewhist.PRRef(1))
        toolstats.report(current)
        assert current.conn.in_transaction
        assert not any(s.strip().upper().startswith(("CREATE", "ALTER", "COMMIT")) for s in statements)
        assert not observer.execute("SELECT 1 FROM meta WHERE key='pending-test'").fetchone()
        current.conn.rollback()
        assert current.get_meta("pending-test") is None
    with store.Store(db) as reopened:
        assert not reopened.migration_notes
