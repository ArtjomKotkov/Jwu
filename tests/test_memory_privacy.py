import json
import os

import pytest
from typer.testing import CliRunner

from jwu.cli.main import app
from jwu.core import gitpolicy, memory
from jwu.core.store import Store


def test_private_export_and_scope(tmp_path, monkeypatch):
    path = tmp_path / "db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    folder = tmp_path / "out"
    with Store(path) as s:
        wid = s.workspace_id
        s.create_job("A-1", "hidden-title")
        s.create_workspace("other")
        gitpolicy.ensure(s)
        previous = os.umask(0o022)
        try:
            memory.export_memory(s, folder)
        finally:
            os.umask(previous)
        assert s.workspace_id == wid
        assert all(p.stat().st_mode & 0o077 == 0 for p in [folder, *folder.rglob("*")])
        assert "hidden-title" in (folder / "work/jobs.json").read_text()
        data = CliRunner().invoke(app, ["-W", "work", "memory", "export", "--summary-only"])
        assert data.exit_code == 0, data.output
        counts = json.loads(data.stdout)
        assert counts["jobs"] == 1 and set(counts) == {"workspaces", "workspace_rules", "local_features", "jobs", "notes"}
        assert all(type(v) is int for v in counts.values())


def test_import_rollback_and_scope(tmp_path):
    folder = tmp_path / "out"
    with Store(tmp_path / "source") as s, Store(tmp_path / "target") as t:
        s.create_job("A-1", "first")
        s.add_rule("rule")
        gitpolicy.ensure(s)
        other = s.create_workspace("second")
        s.use_workspace(other.id)
        s.create_job("B-2", "second")
        memory.export_memory(s, folder)
        index = folder / "workspaces.json"
        doc = json.loads(index.read_text())
        doc["workspaces"].sort(key=lambda x: x["slug"] == "second")
        index.write_text(json.dumps(doc))
        invalid = folder / "second/jobs.json"
        rows = json.loads(invalid.read_text())
        rows[0]["records"] = [{"kind": "note", "suite_id": "not-a-test"}]
        invalid.write_text(json.dumps(rows))
        wid = t.workspace_id
        before = list(t.conn.iterdump())
        with pytest.raises(memory.MemoryError):
            memory.import_memory(t, folder)
        assert t.workspace_id == wid and not t.conn.in_transaction
        assert list(t.conn.iterdump()) == before


@pytest.mark.parametrize("operation", [memory.export_memory, memory.import_memory])
def test_symlink_rejected(tmp_path, operation):
    folder = tmp_path / "out"
    with Store(tmp_path / "db") as s:
        memory.export_memory(s, folder)
        path = folder / "work/jobs.json"
        marker = tmp_path / "unrelated"
        marker.write_text("[]")
        path.unlink()
        path.symlink_to(marker)
        with pytest.raises(memory.MemoryError):
            operation(s, folder)
        assert marker.read_text() == "[]"


def test_archive_and_legacy_git_policy_are_not_activated(tmp_path):
    folder = tmp_path / "out"
    with Store(tmp_path / "a") as src, Store(tmp_path / "b") as dst:
        archive = src.create_workspace("old")
        src.update_workspace(archive.id, archived=True)
        gitpolicy.ensure(src)
        memory.export_memory(src, folder)
        index = folder / "workspaces.json"
        content = json.loads(index.read_text())
        for ws in content["workspaces"]:
            ws["settings"]["push.protected"] = ""
        index.write_text(json.dumps(content))
        result = memory.import_memory(dst, folder)
        assert result.skipped["git_policy"] == 1
        assert dst.get_workspace_by_slug("old").archived
        assert "push.protected" not in dst.workspace_settings(dst.workspace_id)
        assert not gitpolicy.has_policy(dst, dst.workspace_id)


@pytest.mark.parametrize("key", ["jira.base_url", "telegram.chat_id", "support.username",
                                 "github.api_url", "example.origin", "matrix.user_id", "provider"])
def test_connection_conflict_precedes_any_write(tmp_path, key):
    folder = tmp_path / "out"
    with Store(tmp_path / "db") as store:
        store.create_workspace("second")
        memory.export_memory(store, folder)
        index = folder / "workspaces.json"
        data = json.loads(index.read_text())
        data["workspaces"][0]["name"] = "changed"
        target = data["workspaces"][-1]
        if key == "provider":
            target[key] = "github" if target[key] != "github" else "local"
        else:
            target["settings"][key] = "new-destination"
        index.write_text(json.dumps(data))
        before = store.conn.total_changes
        for preview in (True, False):
            with pytest.raises(memory.MemoryError, match="Сверьте"):
                memory.import_memory(store, folder, dry_run=preview)
            assert store.conn.total_changes == before
