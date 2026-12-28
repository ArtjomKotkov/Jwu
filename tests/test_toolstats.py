"""Метрики инструментов: запись без аргументов, отчёт, экономия jwu_query, упущенные цепочки."""

from datetime import datetime, timedelta, timezone

import pytest

from jwu.core import toolstats
from jwu.core.store import Store


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setenv("JWU_TOOLSTATS", "1")
    monkeypatch.setattr(toolstats, "start_flusher", lambda open_store: None)   # без фонового сброса
    yield
    toolstats._buffer.clear()


@pytest.fixture
def store(tmp_path):
    toolstats._buffer.clear()
    st = Store(tmp_path / "s.db")
    yield st
    st.close()


def _rec(tool, session="S", chars=100, ok=True, **kw):
    toolstats.record(tool, session=session, workspace="work", ms=10, chars=chars, ok=ok, **kw)


def test_report_top_query_savings_and_sessions(store):
    _rec("jwu_task", chars=3000)
    _rec("jwu_pr", chars=1000, ok=False)
    _rec("jwu_query", chars=500, inner_calls=4, raw_chars=20000)
    assert toolstats.flush(store) == 3 and toolstats.flush(store) == 0
    rep = toolstats.report(store, days=1)
    assert rep["calls"] == 3 and rep["tools"][0]["tool"] == "jwu_task"
    assert rep["query"] == {"calls": 1, "errors": 0, "inner_calls": 4, "raw_chars": 20000, "chars": 500,
                            "saved_chars": 19500}
    assert next(t for t in rep["tools"] if t["tool"] == "jwu_pr")["errors"] == 1
    assert rep["sessions"][0]["query"] == 1
    text = toolstats.render(rep)
    assert "jwu_query:" in text and "+19500 симв." in text and "ток." not in text
    assert rep["chars"] == rep["sessions"][0]["chars"] == 4500


def test_query_expansion_and_unknown_sizes(store):
    _rec("jwu_query", chars=123, inner_calls=0, raw_chars=0)
    toolstats.flush(store)
    rep = toolstats.report(store)
    assert rep["query"]["saved_chars"] == -123
    assert "-123 симв." in toolstats.render(rep)
    _rec("jwu_query", chars=45, inner_calls=2, raw_chars=None)
    toolstats.flush(store)
    rep = toolstats.report(store)
    assert rep["chars"] == 168 and rep["query"]["inner_calls"] == 2
    assert rep["query"]["saved_chars"] is rep["query"]["raw_chars"] is None
    _rec("jwu_query", chars=None, ok=False)
    _rec("jwu_task", session="T")
    toolstats.flush(store)
    rep = toolstats.report(store)
    assert rep["chars"] is rep["sessions"][-1]["chars"] is None
    assert rep["query"]["inner_calls"] is rep["query"]["chars"] is None
    assert "неизвестно" in toolstats.render(rep)


def test_missed_chains(store):
    for tool in ("jwu_prs", "jwu_builds", "jwu_builds", "jwu_builds"):
        _rec(tool)
    _rec("jwu_job_add")                      # запись рвёт цепочку
    _rec("jwu_task")
    _rec("jwu_query")
    for tool in ("jwu_task", "jwu_pr"):      # две — ещё не цепочка
        _rec(tool, session="T")
    toolstats.flush(store)
    rep = toolstats.report(store, days=1)
    assert rep["missed_chains"] == [{"tools": "jwu_prs → jwu_builds", "times": 1}]
    assert rep["missed_examples"][0]["calls"] == 4


def test_prune_and_workspace_filter(store):
    _rec("jwu_task")
    toolstats.flush(store)
    old = (datetime.now(timezone.utc) - timedelta(days=40)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE tool_usage SET ts = ?", (old,))
    assert toolstats.prune(store) == 1
    _rec("jwu_task")
    toolstats.flush(store)
    assert toolstats.report(store, workspace="home")["calls"] == 0
    assert toolstats.report(store, workspace="work")["calls"] == 1


def test_wrapper_records_without_arguments(tmp_path):
    import asyncio

    from jwu import mcp_server as srv

    toolstats._buffer.clear()
    asyncio.run(srv.jwu_jobs(task="SECRET-42", workspace="work"))
    row = toolstats._buffer[-1]
    assert row[3] == "jwu_jobs" and row[2] == "work"
    assert "SECRET-42" not in repr(row)


def test_measure_only_outer_query(monkeypatch):
    import time
    from jwu import mcp_server as srv

    rows = []
    monkeypatch.setattr(toolstats, "enabled", lambda: True)
    monkeypatch.setattr(toolstats, "record", lambda name, **kw: rows.append((name, kw)))
    token = srv._query_workspace.set(object())
    try:
        srv._measure("jwu_jobs", {}, [], True, time.monotonic())
    finally:
        srv._query_workspace.reset(token)
    for result in ({}, {"calls": []}, {"calls": [{"chars": 7}, {}]}, {"calls": [{"chars": 8}]}):
        srv._measure("jwu_query", {}, result, True, time.monotonic())
    assert [(r["inner_calls"], r["raw_chars"]) for _, r in rows] == [
        (None, None), (0, 0), (2, None), (1, 8)]


def test_render_empty(store):
    assert "Записей нет" in toolstats.render(toolstats.report(store))


def test_disabled_by_env(monkeypatch):
    monkeypatch.setenv("JWU_TOOLSTATS", "0")
    toolstats._buffer.clear()
    _rec("jwu_task")
    assert toolstats._buffer == []


def test_clear(store):
    _rec("jwu_task")
    toolstats.flush(store)
    assert toolstats.clear(store) == 1 and toolstats.report(store)["calls"] == 0


def test_metrics_never_create_or_migrate_database(store, tmp_path):
    from pathlib import Path
    import sqlite3

    path = tmp_path / "missing.db"
    _rec("jwu_jobs")
    toolstats.flush_now(lambda: path)
    assert not path.exists()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE legacy(item TEXT)")
        _rec("jwu_jobs")
        toolstats.flush_now(lambda: path)
        assert conn.execute("SELECT name FROM sqlite_master").fetchall() == [("legacy",)]
    conn.close()
    _rec("jwu_jobs")
    toolstats.flush_now(lambda: Path(store.path))
    assert toolstats.report(store)["calls"] == 1


def test_flush_now_does_not_open_db_when_empty():
    opened = []
    toolstats._buffer.clear()
    toolstats.flush_now(lambda: opened.append(1))
    assert opened == []


def test_metrics_do_not_move_to_another_database(store, tmp_path):
    with Store(tmp_path / "other.db") as other:
        _rec("jwu_task", database=toolstats.database_identity(store.path))
        _rec("jwu_jobs", database=toolstats.database_identity(other.path))
        toolstats.flush_now(lambda: tmp_path / "other.db")
        assert [r[0] for r in other.conn.execute("SELECT tool FROM tool_usage")] == ["jwu_jobs"]


def test_metrics_do_not_follow_recreated_workspace(store):
    from jwu.core import workspace_removal

    old = store.create_workspace("removed")
    toolstats.record("jwu_jobs", session="a", workspace=old.slug, ms=1, chars=0, ok=True, workspace_id=old.id)
    preview = workspace_removal.preview(store, old.id)
    workspace_removal.remove(store, old.id, preview_token=preview["preview_token"], user_approved=True)
    store.create_workspace(old.slug)
    assert toolstats.flush(store) == 0
