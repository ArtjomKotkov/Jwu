import asyncio
import json
import sqlite3
from contextlib import closing

import pytest
from typer.testing import CliRunner

from jwu import mcp_server
from jwu.cli.main import app
from jwu.core import handoff, memory
from jwu.core.store import Store


def test_upgrade_23_preserves_history_and_backup(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    with Store(path) as store:
        job = store.create_job("APP-1")
        record = store.add_job_record(job.id, "old", "test-pass", commit="a" * 40)
        with store.conn:
            store.conn.execute("ALTER TABLE job_records DROP COLUMN suite_id")
            store.conn.execute("UPDATE meta SET value='23' WHERE key='schema_version'")
    with Store(path) as store:
        assert store.get_meta("schema_version") == "25"
        assert store.get_job(job.id).records == [record]
        assert store.get_job(job.id).lifecycle_token == job.lifecycle_token
    backup, = (tmp_path / "jwu/backups").glob("*.pre-v25-*")
    with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as old:
        assert old.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "23"
        assert old.execute("SELECT text FROM job_records").fetchall() == [("old",)]
        assert "suite_id" not in {row[1] for row in old.execute("PRAGMA table_info(job_records)")}


def test_suite_record_cli_mcp_memory(tmp_path, monkeypatch):
    path = tmp_path / "test.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    with Store(path) as store, Store(tmp_path / "target.db") as target:
        store.use_workspace(store.get_workspace_by_slug("work").id)
        job = store.create_job("APP-1")
        monkeypatch.setattr(mcp_server, "_job_write_store", lambda workspace: store)
        monkeypatch.setattr(mcp_server, "_resolve", lambda workspace: store.get_workspace(store.workspace_id))
        cli = CliRunner().invoke(app, ["-W", "work", "job", "add", str(job.id), "ok",
                                      "-k", "test-pass", "--suite-id", "api", "--no-git", "--json"])
        assert cli.exit_code == 0, cli.output
        assert json.loads(cli.stdout)["suite_id"] == "api"
        folder = tmp_path / "memory"
        memory.export_memory(store, folder)
        memory.import_memory(target, folder)
        result = asyncio.run(mcp_server.jwu_job_add(job.id, "ok", kind="test-pass", suite_id="ui", workspace="work"))
        assert result["suite_id"] == "ui"
        with pytest.raises(ValueError):
            store.add_job_record(job.id, "note", suite_id="api")
        with pytest.raises(ValueError):
            store.add_job_record(job.id, "bad", "test-fail", suite_id="api:ui")
        memory.export_memory(store, folder)
        memory.import_memory(target, folder)
        memory.import_memory(target, folder)
        target.use_workspace(target.get_workspace_by_slug("work").id)
        assert [r.suite_id for r in target.get_job(job.id).records] == ["api", "ui"]
        target.add_job_record(job.id, "broken", "test-fail", suite_id="api")
        text = handoff.render(handoff.collect(target, target.get_job(job.id), offline=True))
        assert "тесты api (последний прогон): КРАСНЫЕ" in text
        assert "тесты ui (последний прогон): зелёные" in text
