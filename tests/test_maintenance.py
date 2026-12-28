import sqlite3
from datetime import date

import pytest

from jwu.core.config import ConfigError
from jwu.core.maintenance import ensure_db_available, run_daily_maintenance


def _make_db(path):
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE t (x INTEGER)")
    con.execute("CREATE TABLE meta (key TEXT, value TEXT)")
    con.execute("INSERT INTO meta VALUES ('storage:database_id','test-db')")
    con.commit()
    con.close()


def test_backup_created_and_daily_noop(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    bdir = tmp_path / "backups"

    msgs = run_daily_maintenance(db, backups_dir=bdir)
    baks = list(bdir.glob("state.db.bak-*"))
    assert len(baks) == 1
    assert any("бэкап" in m for m in msgs)

    # повторный вызов в тот же день — ничего не делает
    msgs2 = run_daily_maintenance(db, backups_dir=bdir)
    assert msgs2 == []
    assert len(list(bdir.glob("state.db.bak-*"))) == 1


def test_prune_keeps_only_n(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    bdir = tmp_path / "backups"
    bdir.mkdir()
    for d in ("2026-05-01", "2026-05-02", "2026-05-03", "2026-05-04"):
        _make_db(bdir / f"state.db.bak-{d}")

    run_daily_maintenance(db, backups_dir=bdir, keep=2)
    baks = sorted(p.name for p in bdir.glob("state.db.bak-*"))
    assert len(baks) == 2          # старые подрезаны
    assert baks[-1].endswith(__import__("datetime").date.today().isoformat())  # сегодняшний есть


def test_corrupt_db_not_backed_up(tmp_path):
    db = tmp_path / "state.db"
    db.write_bytes(b"this is not a sqlite database at all")
    bdir = tmp_path / "backups"

    msgs = run_daily_maintenance(db, backups_dir=bdir)
    assert any("поврежден" in m.lower() or "integrity" in m.lower() for m in msgs)
    assert list(bdir.glob("state.db.bak-*")) == []  # битую БД не бэкапим


def test_missing_db_is_noop(tmp_path):
    msgs = run_daily_maintenance(tmp_path / "nope.db", backups_dir=tmp_path / "b")
    assert msgs == []


def test_ensure_available_ok_when_exists(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    ensure_db_available(db)  # не бросает


def test_ensure_available_ok_when_absent_no_placeholder(tmp_path):
    ensure_db_available(tmp_path / "state.db")  # первый запуск — не бросает


def test_ensure_available_raises_on_icloud_placeholder(tmp_path):
    db = tmp_path / "state.db"
    (tmp_path / ".state.db.icloud").write_text("")  # iCloud выгрузил файл
    with pytest.raises(ConfigError):
        ensure_db_available(db)


# --- ежедневная чистка снапшотов ------------------------------------------ #


def _store_with_old_snapshots(db, runs=6):
    """Store с историей снапшотов, состаренной на 60 дней."""
    from datetime import datetime, timedelta, timezone

    from jwu.core.models import Issue
    from jwu.core.store import Store

    store = Store(db)
    old = (datetime.now(timezone.utc) - timedelta(days=60)).isoformat()
    for n in range(runs):
        run = store.start_sync_run(["mine"])
        store.save_issue_snapshot(run, Issue(key="PROJ-1", summary="s" * 500), ["mine"])
        store.finish_sync_run(run, {"tasks:mine": 1})
        store.conn.execute("UPDATE sync_runs SET started_at = ? WHERE id = ?", (old, run))
        store.conn.execute(
            "UPDATE issue_snapshots SET fetched_at = ? WHERE sync_run_id = ?", (old, run))
    store.conn.commit()
    return store


def test_daily_prune_skips_small_db(tmp_path):
    """Маленькую базу не трогаем вовсе — необратимая операция без нужды не нужна."""
    from jwu.core.maintenance import run_daily_prune

    db = tmp_path / "state.db"
    store = _store_with_old_snapshots(db)
    bdir = tmp_path / "backups"
    bdir.mkdir()
    (bdir / f"state.db.bak-{date.today().isoformat()}").write_text("x")
    before = store.conn.execute("SELECT COUNT(*) FROM issue_snapshots").fetchone()[0]

    assert run_daily_prune(store, db, backups_dir=bdir) == []
    assert store.conn.execute(
        "SELECT COUNT(*) FROM issue_snapshots").fetchone()[0] == before
    store.close()


def test_daily_prune_refuses_without_todays_backup(tmp_path):
    """Нет сегодняшнего бэкапа — не чистим: откатываться было бы некуда."""
    from jwu.core.maintenance import run_daily_prune

    db = tmp_path / "state.db"
    store = _store_with_old_snapshots(db)
    bdir = tmp_path / "backups"
    bdir.mkdir()
    before = store.conn.execute("SELECT COUNT(*) FROM issue_snapshots").fetchone()[0]

    msgs = run_daily_prune(store, db, backups_dir=bdir, min_bytes=0)
    assert msgs and "бэкапа" in msgs[0]
    assert store.conn.execute(
        "SELECT COUNT(*) FROM issue_snapshots").fetchone()[0] == before
    store.close()


def test_daily_prune_runs_once_a_day(tmp_path):
    from jwu.core.maintenance import run_daily_prune

    db = tmp_path / "state.db"
    store = _store_with_old_snapshots(db)
    bdir = tmp_path / "backups"
    bdir.mkdir()
    run_daily_maintenance(db, backups_dir=bdir)

    msgs = run_daily_prune(store, db, backups_dir=bdir, min_bytes=0)
    assert msgs and "чистка снапшотов" in msgs[0]
    assert store.conn.execute("SELECT COUNT(*) FROM issue_snapshots").fetchone()[0] == 1

    # второй вызов в тот же день — молча ничего не делает
    assert run_daily_prune(store, db, backups_dir=bdir, min_bytes=0) == []
    store.close()


def test_backups_keep_three_and_prune_even_without_new_backup(tmp_path):
    from jwu.core import maintenance

    db = tmp_path / "state.db"
    _make_db(db)
    bdir = tmp_path / "b"
    bdir.mkdir()
    for day in range(1, 8):
        _make_db(bdir / f"state.db.bak-2026-09-0{day}")
    today = bdir / f"state.db.bak-{maintenance.date.today().isoformat()}"
    _make_db(today)
    assert maintenance.run_daily_maintenance(db, backups_dir=bdir) == []
    left = sorted(p.name for p in bdir.iterdir())
    assert len(left) == maintenance.DAILY_BACKUPS_KEEP == 3 and today.name in left


def test_leaked_pages_do_not_block_backup(tmp_path):
    """«Page N: never used» — потерянные пустые страницы, не данные: копию делаем, предупреждаем."""
    db = tmp_path / "state.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE t (x BLOB)")
    con.executemany("INSERT INTO t VALUES (?)", [(b"x" * 3000,) for _ in range(20)])
    con.commit()
    con.execute("DELETE FROM t")
    con.commit()
    con.close()
    raw = bytearray(db.read_bytes())
    assert int.from_bytes(raw[36:40], "big") > 0          # есть свободные страницы
    raw[32:40] = bytes(8)                                  # «забыть» список свободных → never used
    db.write_bytes(bytes(raw))
    bdir = tmp_path / "backups"
    msgs = run_daily_maintenance(db, backups_dir=bdir)
    assert any("потерянных пустых страниц" in m for m in msgs) and any("бэкап БД" in m for m in msgs)
    assert len(list(bdir.glob("state.db.bak-*"))) == 1


def test_locked_db_is_busy_not_corrupt(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        msgs = run_daily_maintenance(db, backups_dir=tmp_path / "backups")
    finally:
        holder.rollback()
        holder.close()
    assert any("занята другим процессом" in m for m in msgs)
    assert not any("поврежден" in m for m in msgs)


def test_backup_includes_wal_content(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    live = sqlite3.connect(db)
    live.execute("PRAGMA journal_mode=WAL")
    live.execute("PRAGMA wal_autocheckpoint=0")
    live.execute("INSERT INTO t VALUES (42)")
    live.commit()                                          # строка пока только в -wal
    try:
        run_daily_maintenance(db, backups_dir=tmp_path / "backups")
    finally:
        live.close()
    baks = list((tmp_path / "backups").glob("state.db.bak-*"))
    assert len(baks) == 1                                  # без хвостов -wal/-shm рядом
    assert sqlite3.connect(baks[0]).execute("SELECT x FROM t").fetchall() == [(42,)]


def test_daily_prune_keeps_three_days_and_reruns_on_new_term(tmp_path):
    """По умолчанию — 3 дня; отметка «сегодня чистили» со старым сроком не мешает новому."""
    from jwu.core import maintenance
    from jwu.core.maintenance import run_daily_prune

    assert maintenance.AUTO_PRUNE_DAYS == 3
    db = tmp_path / "state.db"
    store = _store_with_old_snapshots(db)
    store.conn.execute("UPDATE issue_snapshots SET fetched_at = datetime('now', '-4 days')")
    store.conn.commit()
    bdir = tmp_path / "backups"
    bdir.mkdir()
    run_daily_maintenance(db, backups_dir=bdir)
    store.set_meta("last_prune", date.today().isoformat())     # сегодня уже чистили со сроком 30
    msgs = run_daily_prune(store, db, backups_dir=bdir, min_bytes=0)
    assert msgs and "старше 3 дн." in msgs[0]
    assert store.conn.execute("SELECT COUNT(*) FROM issue_snapshots").fetchone()[0] == 1   # свежайший остался
    assert run_daily_prune(store, db, backups_dir=bdir, min_bytes=0) == []
    store.close()


def test_prune_leaves_unidentified_files_and_sidecars(tmp_path):
    from jwu.core import maintenance

    bdir = tmp_path / "b"
    bdir.mkdir()
    for day in ("2026-09-01", "2026-09-02", "2026-09-03"):
        (bdir / f"state.db.bak-{day}").write_text("x")
        (bdir / f"state.db.bak-{day}-shm").write_text("x")
    assert maintenance._prune_backups(bdir, "state.db", 1, "test-db") == 0
    assert len(list(bdir.iterdir())) == 6


def test_rotation_ignores_other_database_and_preserves_directory_mode(tmp_path):
    db = tmp_path / "state.db"
    _make_db(db)
    bdir = tmp_path / "shared"
    bdir.mkdir()
    mode = bdir.stat().st_mode
    foreign = bdir / "state.db.bak-2001-01-01"
    _make_db(foreign)
    with sqlite3.connect(foreign) as con:
        con.execute("UPDATE meta SET value='other'")
    con.close()
    run_daily_maintenance(db, backups_dir=bdir, keep=1)
    assert foreign.exists() and bdir.stat().st_mode == mode
    today = bdir / f"state.db.bak-{date.today().isoformat()}"
    today.rename(bdir / "state.db.bak-2001-01-02")
    foreign.rename(today)
    assert run_daily_maintenance(db, backups_dir=bdir, keep=1)
    assert (bdir / "state.db.bak-2001-01-02").exists()
