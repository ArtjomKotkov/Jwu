import asyncio
import json
import os
import sqlite3

import pytest
from typer.testing import CliRunner

from jwu import mcp_server
from jwu.cli import main
from jwu.core import disk_usage, gitpolicy, jobspace, plans, voice, workspace_removal, workspaces
from jwu.core.config import db_path
from jwu.core.store import Store


@pytest.fixture
def target(tmp_path):
    with Store(db_path()) as store:
        store.create_job("KEEP-1")
        store.add_rule("global", global_=True)
        ws = store.create_workspace("target")
        store.use_workspace(ws.id)
        store.add_workspace_path(ws.id, str(tmp_path), tags=["test"])
        store.set_workspace_settings(ws.id, {"item": "value"})
        store.set_workspace_secret(ws.id, "demo", "private-value")
        store.set_workspace_meta("fixture", "yes")
        store.create_feature("local")
        job = store.create_job("T-1")
        store.add_job_record(job.id, "hidden record")
        store.link_job_pr(job.id, 1, "P", "repo")
        p = plans.create_plan(store, "test")
        plans.add_step(store, p.key, "one")
        plans.link_job(store, p.key + "/1", job.id)
        gitpolicy.ensure(store)
        with store.conn:
            cur = store.conn.execute("INSERT INTO review_rounds(workspace_id,pr_id,side,ts,created_at)"
                                     " VALUES(?,1,'external','t','t')", (ws.id,))
            store.conn.execute("INSERT INTO review_findings(round_id,text) VALUES(?,'finding')", (cur.lastrowid,))
        yield store, ws, job


def test_pass_owner_checked_again_at_removal(target, monkeypatch):
    from jwu.core import daemon, syncstate

    store, ws, job = target
    store.set_job_status(job.id, "done", lifecycle_token=job.lifecycle_token)
    syncstate.start_pass(store)
    monkeypatch.setattr(daemon.SingleInstance, "holder_pid", lambda _: os.getpid() + 1)
    plan = workspace_removal.preview(store, ws.id)
    assert plan["preview_token"] and not daemon.pass_in_progress(store)
    monkeypatch.setattr(daemon.SingleInstance, "holder_pid", lambda _: os.getpid())
    assert daemon.pass_in_progress(store)
    with pytest.raises(ValueError, match="синхронизация"):
        workspace_removal.remove(store, ws.id, preview_token=plan["preview_token"], user_approved=True)
    assert store.get_workspace(ws.id)


def test_unknown_worker_blocks_without_cleanup(target):
    store, ws, _ = target
    store.set_meta("worker:legacy", "{broken")
    assert any("вручную" in b for b in workspace_removal.preview(store, ws.id)["blocked"])
    assert store.get_meta("worker:legacy") == "{broken"


def test_delete_exact_preview_cli_mcp(target, tmp_path):
    store, ws, job = target
    runner = CliRunner()
    cmd = ["workspace", "delete", ws.slug]
    blocked = json.loads(runner.invoke(main.app, cmd + ["--json"]).stdout)
    assert blocked["open_jobs"] == [job.id] and not blocked["preview_token"]
    store.set_job_status(job.id, "done", lifecycle_token=job.lifecycle_token)
    workspaces.set_active(store, ws)
    plan = asyncio.run(mcp_server.jwu_workspace_delete_preview(workspace=ws.slug))
    assert plan == json.loads(runner.invoke(main.app, cmd + ["--json"]).stdout)
    assert "private-value" not in str(plan) and "hidden record" not in str(plan)
    assert plan["rows"]["plan_steps"] == plan["rows"]["review_findings"] == 1
    assert runner.invoke(main.app, cmd + ["--yes"]).exit_code != 0
    assert runner.invoke(main.app, cmd + ["--keep-data", "--yes"]).exit_code != 0
    assert runner.invoke(main.app, cmd, input="n\n").exit_code != 0
    assert store.get_workspace(ws.id)
    leftover = tmp_path / "local.txt"
    leftover.write_text("own")
    result = runner.invoke(main.app, cmd + ["--yes", "--preview-token", plan["preview_token"]])
    assert result.exit_code == 0, result.output
    assert not store.get_workspace(ws.id) and not store.get_meta(workspaces.ACTIVE_META_KEY)
    for table in ("job_prs", "job_records", "plans", "plan_steps", "plan_events", "local_features",
                  "review_rounds", "review_findings", "workspace_secrets", "workspace_path_tags", "git_policy"):
        assert store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, table
    assert not store.get_workspace_meta("fixture")
    store.use_workspace(store.get_workspace_by_slug("work").id)
    assert store.get_job(job.id).task_key == "KEEP-1" and store.list_rules(global_only=True)[0].title == "global"
    assert leftover.read_text() == "own"
    assert runner.invoke(main.app, cmd + ["--yes", "--preview-token", plan["preview_token"]]).exit_code != 0


def test_changed_snapshot_and_rollback(target):
    store, ws, job = target
    store.set_job_status(job.id, "cancelled", lifecycle_token=job.lifecycle_token)
    token = workspace_removal.preview(store, ws.id)["preview_token"]
    with Store(db_path(), ws.id) as peer:
        peer.set_workspace_secret(ws.id, "demo", "different")
    with pytest.raises(ValueError, match="изменились"):
        store.delete_workspace(ws.id, preview_token=token, user_approved=True)
    token = workspace_removal.preview(store, ws.id)["preview_token"]
    store.conn.execute("CREATE TEMP TRIGGER refuse BEFORE DELETE ON workspaces "
                       "BEGIN SELECT RAISE(ABORT, 'stop'); END")
    with pytest.raises(sqlite3.IntegrityError):
        store.delete_workspace(ws.id, preview_token=token, user_approved=True)
    assert store.get_job(job.id).records[0].text == "hidden record"
    assert store.get_workspace_secret(ws.id, "demo") == "different"
    assert plans.steps_for_job(store, job.id)


def test_profile_and_resources_block_even_after_close(target):
    store, ws, job = target
    store.add_job_resource(job.id, "port", "18321")
    store.set_job_status(job.id, "done", lifecycle_token=job.lifecycle_token)
    for slug in (ws.slug, "orphan"):
        path = voice.profile_path(slug)
        path.parent.mkdir(parents=True)
        path.write_text("local voice")
    preview = workspace_removal.preview(store, ws.id)
    assert len(preview["blocked"]) >= 2 and not preview["preview_token"]
    assert preview["resources"][0]["kind"] == "port"
    with pytest.raises(ValueError, match="профилем"):
        store.create_workspace("orphan")
    assert path.read_text() == "local voice"


def test_disk_details_cli_mcp_and_safe_default(target, monkeypatch):
    store, ws, job = target
    monkeypatch.setattr(jobspace, "docker_usage", lambda runner: {})
    store.add_job_resource(job.id, "path", "/")
    cmd = ["--workspace", ws.slug, "disk", "--json"]
    runner = CliRunner()
    assert "usage" not in json.loads(runner.invoke(main.app, cmd).stdout)
    usage = json.loads(runner.invoke(main.app, cmd + ["--details"]).stdout)["usage"]
    other = asyncio.run(mcp_server.jwu_disk(workspace=ws.slug, details=True))["usage"]
    assert usage == other and usage["jobs"][0]["unmeasured"] and usage["job_bytes"] == 0


def test_last_workspace_and_reservations(tmp_path):
    with Store(tmp_path / "only.db") as store:
        assert not workspace_removal.preview(store, store.workspace_id)["preview_token"]
        store.create_workspace("spare")
        with store.conn:
            store.conn.execute("INSERT INTO worktree_removals VALUES('r','a','p','m','b','h','t')")
        assert not workspace_removal.preview(store, store.workspace_id)["preview_token"]


def test_worktree_size_and_retention(target, tmp_path):
    store, ws, job = target
    root = jobspace.set_jobs_dir(store, ws.id, str(tmp_path / "copies"))
    path = root / f"fixture-job{job.uid}"
    path.mkdir()
    f = path / "file"
    f.write_bytes(b"x" * 8192)
    os.link(f, path / "hardlink")
    (path / "outside").symlink_to(tmp_path, target_is_directory=True)
    store.add_job_resource(job.id, "worktree", str(path), {"repo": str(tmp_path), "branch": "fixture"})
    store.set_job_status(job.id, "done", lifecycle_token=job.lifecycle_token)
    for _ in range(3):
        run = store.start_sync_run([])
        from jwu.core.models import Issue
        store.save_issue_snapshot(run, Issue(key="K"))
        with store.conn:
            store.conn.execute("UPDATE issue_snapshots SET fetched_at='2000-01-01' WHERE sync_run_id=?", (run,))
    changes = store.conn.total_changes
    usage = disk_usage.breakdown(store)
    assert store.conn.total_changes == changes
    assert usage["closed_job_bytes"] == usage["job_bytes"] == f.stat().st_blocks * 512
    assert usage["retention"] == {"snapshot_days": 3, "daily_backups": 3}
    assert usage["snapshots"]["issue_snapshots"]["eligible_rows"] == store.prune_snapshots(days=3).issue_snapshots == 2
    assert f.exists()
