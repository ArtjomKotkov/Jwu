"""Close/reopen retries must refer to the state the caller originally observed."""
import json
import sqlite3

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import store as store_module
from jwu.core.store import Store


def test_store_reused_job_number_rejects_old_tokens(tmp_path):
    with Store(tmp_path / "state.db") as store:
        old = store.create_job("TEST-1")
        token = old.lifecycle_token
        assert store.delete_job(old.id)
        new = store.create_job("TEST-2")
        assert new.id == old.id and new.uid != old.uid
        with pytest.raises(ValueError, match="устарел"):
            store.close_job(new.id, summary="old request", lifecycle_token=token)
        assert store.get_job(new.id) == new and not store.get_notes(new.task_key)


def test_cli_close_retry_and_terminal_status(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    monkeypatch.setattr(cli, "_store", lambda: Store(db))
    # A timestamp alone must not be able to identify a lifecycle transition.
    monkeypatch.setattr(store_module, "_now", lambda: "2026-12-02T10:22:00+00:00")
    runner = CliRunner()

    with Store(db) as observer:
        job = observer.create_job("TEST-1")

        def run(command, *args):
            return runner.invoke(cli.app, ["job", command, str(job.id), *args])

        def token():
            return json.loads(run("show", "--json").stdout)["lifecycle_token"]

        assert run("done", "--summary", "unguarded").exit_code == 1
        assert run("status", "done").exit_code == 1
        assert observer.get_job(job.id) == job
        close_args = ("--summary", "same summary", "--lifecycle-token", token())
        with monkeypatch.context() as lost:
            def lose_reply(*args, **kwargs):
                raise RuntimeError("stdout lost")

            lost.setattr(cli.console, "print", lose_reply)
            assert isinstance(run("done", *close_args).exception, RuntimeError)
        assert observer.get_job(job.id).status == "done"
        retry = run("done", *close_args)
        assert retry.exit_code == 0 and "уже завершена" in retry.stdout

        after = observer.get_job(job.id)
        notes = observer.get_notes(job.task_key)
        assert [r.text for r in after.records] == ["same summary"] and len(notes) == 1
        for args in [("reopen",), ("cancel",), ("status", "paused"), ("status", "cancelled"),
                     ("reopen", "--lifecycle-token", token()),
                     ("status", "active", "--lifecycle-token", token())]:
            rejected = run(*args)
            assert rejected.exit_code == 1 and "Статус изменить нельзя" in rejected.output
        retry = run("status", "done", "--lifecycle-token", job.lifecycle_token)
        assert retry.exit_code == 0 and "уже завершена" in retry.stdout
        assert observer.get_job(job.id) == after and observer.get_notes(job.task_key) == notes


@pytest.mark.parametrize("status", ["active", "paused", "cancelled", "closed", None])
def test_store_and_direct_sql_cannot_leave_done(tmp_path, status):
    with Store(tmp_path / "state.db") as store:
        original = store.create_job("TEST-1")
        store.close_job(original.id, summary="finished", lifecycle_token=original.lifecycle_token)
        closed = store.get_job(original.id)
        notes = store.get_notes(original.task_key)
        writes = store.conn.total_changes
        with pytest.raises(ValueError, match="Статус изменить нельзя"):
            store.set_job_status(closed.id, status)  # direct Store call, no lifecycle token
        with pytest.raises(sqlite3.IntegrityError, match="изменить нельзя"), store.conn:
            store.conn.execute("UPDATE jobs SET status = ? WHERE id = ?", (status, closed.uid))
        assert not store.set_job_status(closed.id, "done")
        assert store.close_job(closed.id, summary="finished", lifecycle_token=original.lifecycle_token) == (True, [])
        assert store.conn.total_changes == writes
        assert store.get_job(closed.id) == closed and store.get_notes(original.task_key) == notes


def test_installing_done_guard_does_not_rewrite_existing_jobs(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(store_module, "SCHEMA_VERSION", 21)
        legacy.setattr(store_module, "_MIGRATIONS", [step for step in store_module._MIGRATIONS if step[0] <= 21])
        with Store(db) as old:
            job = old.create_job("TEST-1")
            old.close_job(job.id, summary="historical", lifecycle_token=job.lifecycle_token)
            closed = old.get_job(job.id)
            notes = old.get_notes(job.task_key)
    with Store(db) as store:
        assert store.get_job(job.id) == closed and store.get_notes(job.task_key) == notes
        assert store.close_job(job.id, summary="historical", lifecycle_token=job.lifecycle_token) == (True, [])
        with pytest.raises(sqlite3.IntegrityError, match="изменить нельзя"), store.conn:
            store.conn.execute("UPDATE jobs SET status = 'active' WHERE id = ?", (closed.uid,))
        assert store.get_job(job.id) == closed and store.get_notes(job.task_key) == notes


def test_existing_job_gets_token_without_changing_journal_or_timestamp(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    with monkeypatch.context() as legacy:
        legacy.setattr(store_module, "SCHEMA_VERSION", 20)
        legacy.setattr(store_module, "_MIGRATIONS", [step for step in store_module._MIGRATIONS if step[0] <= 20])
        with Store(db) as old:
            with old.conn:
                old.conn.execute(
                    "INSERT INTO jobs (task_key, status, created_at, updated_at, workspace_id)"
                    " VALUES ('TEST-1', 'done', 'created', 'closed', ?)", (old.workspace_id,),
                )
            record = old.add_job_record(1, "historical record", kind="summary")
            updated_at = old.conn.execute("SELECT updated_at FROM jobs").fetchone()[0]
    with Store(db) as store:
        job = store.get_job(1)
        assert job.status == "done" and job.updated_at == updated_at and job.records == [record]
        assert job.lifecycle_token
        with pytest.raises(ValueError, match="Статус изменить нельзя"):
            store.set_job_status(1, "active")
        assert store.get_job(1) == job
