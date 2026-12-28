import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from jwu.core import jobgit, memory
from jwu.core.store import Store


@pytest.mark.parametrize("kind,link", [
    ("todo", "resolves_id"), ("blocker", "resolves_id"),
    ("decision", "supersedes_id"), ("next", "supersedes_id"),
])
def test_explicit_link_and_retry(kind, link):
    with Store(":memory:") as store:
        job = store.create_job("APP-1")
        other = store.create_job("APP-2")
        a, b = [store.add_job_record(job.id, "same", kind) for _ in range(2)]
        assert a.event_id and a.event_id != b.event_id
        args = {link: b.id}
        with pytest.raises(ValueError):
            store.add_job_record(other.id, "result", kind, **args)
        with pytest.raises(ValueError):
            store.add_job_record(job.id, "result", "note", **args)
        with pytest.raises(ValueError):
            store.add_job_record(job.id, "result", kind, resolves_id=b.id, supersedes_id=a.id)
        result = jobgit.add_record(store, job.id, "result", kind=kind, status=None, **args)
        assert getattr(result, link) == b.id
        assert result.status == ("done" if link == "resolves_id" else None)
        assert store.add_job_record(job.id, "result", kind, **args) == result
        with pytest.raises(ValueError, match="Конфликт"):
            store.add_job_record(job.id, "different", kind, **args)
        assert store.get_job(job.id).records == [a, b, result]
        assert not store.get_job(other.id).records


def test_event_memory_renumber_and_conflict(tmp_path):
    with Store(":memory:") as source, Store(":memory:") as dest:
        job = source.create_job("APP-1")
        dest.add_job_record(dest.create_job("APP-2").id, "offset")
        todo = source.add_job_record(job.id, "same", "todo")
        source.add_job_record(job.id, "same", "todo")
        memory.export_memory(source, tmp_path)
        memory.import_memory(dest, tmp_path)
        source.add_job_record(job.id, "closed", "todo", resolves_id=todo.id)
        decision = source.add_job_record(job.id, "before", "decision")
        source.add_job_record(job.id, "after", "decision", supersedes_id=decision.id)
        memory.export_memory(source, tmp_path)
        memory.import_memory(dest, tmp_path)
        assert memory.import_memory(dest, tmp_path).skipped["jobs"] == 1
        local, = dest.jobs_for_task("APP-1")
        a, b, closed, before, after = local.records
        assert a.id != todo.id and a.event_id == todo.event_id
        assert closed.resolves_id == a.id and after.supersedes_id == before.id
        path = tmp_path / "work/jobs.json"
        jobs = json.loads(path.read_text())
        records = jobs[0]["records"]
        assert records[2]["resolves_event_id"] == a.event_id and "resolves_id" not in records[2]
        records[2]["resolves_event_id"] = b.event_id
        path.write_text(json.dumps(jobs))
        with pytest.raises(memory.MemoryError):
            memory.import_memory(dest, tmp_path)
        assert dest.get_job(local.id).records == local.records
        records[2]["resolves_event_id"] = "missing"
        path.write_text(json.dumps(jobs))
        with Store(":memory:") as fresh:
            with pytest.raises(memory.MemoryError):
                memory.import_memory(fresh, tmp_path)
            assert fresh.list_jobs() == []


def test_concurrent_closures(tmp_path):
    path = tmp_path / "concurrent.db"
    ready = Barrier(2, timeout=10)
    with Store(path) as db:
        job = db.create_job("APP-1")
        target = db.add_job_record(job.id, "open", "blocker")

        def close(text):
            with Store(path) as writer:
                ready.wait()
                try:
                    return writer.add_job_record(job.id, text, "blocker", resolves_id=target.id)
                except ValueError as exc:
                    assert "Конфликт" in str(exc)
                    return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            winner, = [r for r in pool.map(close, ("first", "second")) if r]
        assert db.get_job(job.id).records == [target, winner]


def test_legacy_json_no_implicit_links(tmp_path):
    with Store(":memory:") as source, Store(":memory:") as dest:
        source.create_job("APP-1")
        memory.export_memory(source, tmp_path)
        index = tmp_path / "workspaces.json"
        index.write_text(json.dumps(dict(json.loads(index.read_text()), format=1)))
        path = tmp_path / "work/jobs.json"
        jobs = json.loads(path.read_text())
        old = dict(kind="todo", text="same", ts="2026-01-01T00:00:00")
        jobs[0]["records"] = [old, old, dict(old, status="done")]
        path.write_text(json.dumps(jobs))
        memory.import_memory(dest, tmp_path)
        memory.import_memory(dest, tmp_path)
        records = dest.list_jobs()[0].records
        assert len(records) == len({r.event_id for r in records}) == 3
        assert all(r.resolves_id is None and r.supersedes_id is None for r in records)


def test_migrate_24_and_backup(tmp_path, monkeypatch):
    import shutil

    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    path = tmp_path / "old.db"
    with Store(path) as store:
        job = store.create_job("APP-1")
        for status in (None, "done"):
            store.add_job_record(job.id, "same", "todo", status)
        with store.conn:
            for column in ("event_id", "resolves_id", "supersedes_id"):
                store.conn.execute(f"DROP INDEX idx_job_records_{column}")
                store.conn.execute(f"ALTER TABLE job_records DROP COLUMN {column}")
            store.conn.execute("UPDATE meta SET value='24' WHERE key='schema_version'")
    clone = tmp_path / "clone.db"
    shutil.copyfile(path, clone)
    with Store(path) as store:
        assert store.get_meta("schema_version") == "25"
        a, b = store.get_job(job.id).records
        assert a.event_id and b.event_id and a.event_id != b.event_id
        assert a.resolves_id is b.resolves_id is None
    with Store(path) as store:
        assert store.get_job(job.id).records == [a, b]
    backup, = (tmp_path / "jwu/backups").glob("*.pre-v25-*")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as old:
        assert old.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "24"
        assert "event_id" not in {row[1] for row in old.execute("PRAGMA table_info(job_records)")}
    with Store(clone) as source, Store(path) as target:
        source.add_job_record(job.id, "finished", "todo", resolves_id=a.id)
        memory.export_memory(source, tmp_path / "export")
        memory.import_memory(target, tmp_path / "export")
        first, second, closed = target.get_job(job.id).records
        assert [first, second] == [a, b] and closed.resolves_id == a.id


def test_late_import_does_not_erase_failure(tmp_path):
    from jwu.core import plans
    from jwu.core.job_summary import summary

    with Store(":memory:") as source, Store(":memory:") as target:
        job = source.create_job("SYN-1")
        memory.export_memory(source, tmp_path)
        memory.import_memory(target, tmp_path)
        source.add_job_record(job.id, "ok", "test-pass", commit="a" * 12, suite_id="api")
        target.add_job_record(job.id, "broken", "test-fail", commit="a" * 12, suite_id="api")
        memory.export_memory(source, tmp_path)
        memory.import_memory(target, tmp_path)
        merged = target.get_job(job.id)
        assert merged.records[-1].kind == "test-pass"
        assert summary(merged, head="a" * 12)["checks"]["state"] == "failed"
        with pytest.raises(plans.PlanError, match="test-pass"):
            plans.check_evidence(target, {"kind": "tests", "text": "api", "ref": f"job:{job.id}:api"})
