import asyncio

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as srv
from jwu.cli.main import app
from jwu.core.store import Store


def test_new_executor_once_with_exact_epoch(tmp_path, monkeypatch):
    path = tmp_path / "db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    with Store(path) as s, Store(path) as peer:
        monkeypatch.setattr(srv, "_job_write_store", lambda ws: peer)
        monkeypatch.setattr(srv, "_resolve", lambda ws: s.get_workspace(s.workspace_id))
        with s.job_write():
            job = s.create_assigned_job("obj", "first", "demo")
        assert job.assignment == "assigned"
        token = job.lifecycle_token
        monkeypatch.setattr(srv, "_request_session_name", lambda: "second")
        with pytest.raises(ValueError, match="исполнител"):
            asyncio.run(srv.jwu_job_status(job.id, "paused", "work", token))
        s.transition_job(job.id, "paused", lifecycle_token=token, session="first")
        paused = s.get_job(job.id)
        assert paused.assignment == "unassigned"
        args = dict(job_id=job.id, workspace="work", lifecycle_token=paused.lifecycle_token)
        with pytest.raises(ValueError, match="назначение"):
            asyncio.run(srv.jwu_job_reopen(**args))
        with pytest.raises(ValueError, match="исполнител"):
            asyncio.run(srv.jwu_job_status(status="active", **args))
        for _ in range(2):
            asyncio.run(srv.jwu_job_reopen(**args, assign_current=True))
        current = s.get_job(job.id)
        assert current.assigned_session == "second"
        assert current.lifecycle_token not in (token, paused.lifecycle_token)
        assert len(current.records) == 1
        assert "second" not in current.model_dump_json()
        monkeypatch.setattr(srv, "_request_session_name", lambda: "first")
        with pytest.raises(ValueError, match="исполнител"):
            asyncio.run(srv.jwu_job_reopen(**args, assign_current=True))
        with pytest.raises(ValueError, match="исполнител"):
            asyncio.run(srv.jwu_job_close(job.id, "old", workspace="work", lifecycle_token=current.lifecycle_token))
        monkeypatch.setenv("JWU_SESSION_NAME", "first")
        cmd = ["-W", "work", "job", "done", str(job.id), "--lifecycle-token", current.lifecycle_token]
        assert CliRunner().invoke(app, cmd).exit_code == 1
        monkeypatch.setenv("JWU_SESSION_NAME", "second")
        assert CliRunner().invoke(app, cmd).exit_code == 0
        assert s.get_job(job.id).assignment == "closed"


def test_explicit_assignment_recovers_legacy_active_job(tmp_path):
    with Store(tmp_path / "db") as s:
        with s.job_write():
            job = s.create_assigned_job("obj", "previous", "test")
        s.set_job_status(job.id, "paused")
        s.reopen_job(job.id, lifecycle_token=s.get_job(job.id).lifecycle_token)
        snapshot = s.get_job(job.id)
        assert snapshot.assignment == "unassigned"
        with pytest.raises(ValueError):
            s.reopen_job(job.id, lifecycle_token=snapshot.lifecycle_token, assign_current=True, session="")
        s.reopen_job(job.id, lifecycle_token=snapshot.lifecycle_token, assign_current=True, session="current")
        assert s.get_job(job.id).assigned_session == "current"
        assert s.get_job(job.id).lifecycle_token != snapshot.lifecycle_token
