import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main
from jwu.core import gitops, job_access, jobspace
from jwu.core.job_transfer import transfer
from jwu.core.store import Store


@pytest.fixture
def site(tmp_path, monkeypatch):
    path = tmp_path / "jobs.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.setattr(mcp, "_stores", {})
    monkeypatch.setattr(mcp, "_base_store", None)
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setenv("JWU_SESSION_NAME", "prior")
    monkeypatch.setattr(mcp, "_request_session_name", lambda: "prior")
    with Store(path) as store:
        with store.job_write():
            job = store.create_assigned_job("DEMO-1", "prior", "secret-title")
        store.add_job_record(job.id, "private-note", "summary")
        yield store, store.get_job(job.id)
        for cached in mcp._stores.values():
            cached.close()
        if mcp._base_store is not None:
            mcp._base_store.close()


def cli(*args, **kw):
    return CliRunner().invoke(main.app, ["-W", "work", "job", *args], **kw)


def test_explicit_workspace_is_required_even_with_environment(site, monkeypatch):
    _, job = site
    monkeypatch.setenv("JWU_WORKSPACE", "work")
    runner = CliRunner()
    args = ["job", "inspect", str(job.id), "--json"]
    assert runner.invoke(main.app, args).exit_code == 2
    for flag in ("-W", "--workspace"):
        result = runner.invoke(main.app, [flag, "work", *args])
        assert result.exit_code == 0, result.exception
        assert json.loads(result.stdout)["workspace"] == "work"
    assert runner.invoke(main.app, ["-W", "missing", *args]).exit_code == 1


def test_inspect_no_write_or_secrets(site, monkeypatch):
    store, job = site
    before = store.conn.execute("PRAGMA data_version").fetchone()[0]
    result = cli("inspect", str(job.id), "--json")
    assert result.exit_code == 0, result.exception
    card = asyncio.run(mcp.jwu_job_inspect("work", job.id))
    assert json.loads(result.stdout) == card
    assert card["checkout"]["state"] == "absent" and card["executor_state"] == "mine"
    assert card["interruption_cause"] == "unknown"
    assert not any(secret in result.stdout for secret in ("private-note", "secret-title", "prior"))
    monkeypatch.setattr(mcp, "_request_session_name", lambda: "peer")
    assert asyncio.run(mcp.jwu_job_inspect("work", job.id))["next_check"] == "inspect_only"
    assert store.conn.execute("PRAGMA data_version").fetchone()[0] == before
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_job_inspect("missing", job.id))
    assert CliRunner().invoke(main.app, ["job", "inspect", str(job.id)]).exit_code != 0


def test_transfer_owner_terminal_only(site, monkeypatch):
    store, job = site
    opts = ["transfer", str(job.id), "--target-session", "new", "--lifecycle-token", job.lifecycle_token]
    assert cli(*opts).exit_code != 0
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    assert cli(*opts, "--apply").exit_code != 0
    assert cli(*opts, "--apply", "--writers-stopped", input="n\n").exit_code != 0
    assert cli(*opts).exit_code == 0
    assert store.get_job(job.id) == job
    result = cli(*opts, "--apply", "--writers-stopped", input="y\n")
    assert result.exit_code == 0, result.exception
    assert store.get_job(job.id).assigned_session == job_access.session_key("opencode", "new")
    assert cli(*opts, "--apply", "--writers-stopped", input="y\n").exit_code != 0


def test_old_actor_cannot_record_or_change_resources(site, monkeypatch):
    store, job = site
    original = job.lifecycle_token
    def change(to):
        args = dict(session=to, lifecycle_token=store.get_job(job.id).lifecycle_token)
        preview = transfer(store, job.id, **args)
        transfer(store, job.id, **args, apply=True, user_approved=True, writers_stopped=True,
                 preview_token=preview["preview_token"])

    def record(token):
        return asyncio.run(mcp.jwu_job_add(job.id, "test", kind="test-pass", workspace="work", lifecycle_token=token))
    with pytest.raises(ValueError):
        record("")
    record(original)
    change("peer")
    peer = store.get_job(job.id)
    for token in (original, peer.lifecycle_token):
        with pytest.raises(ValueError):
            record(token)
        with pytest.raises(ValueError):
            asyncio.run(mcp.jwu_job_link(job.id, 5, workspace="work", lifecycle_token=token))
        with pytest.raises(ValueError):
            asyncio.run(mcp.jwu_job_ports(job.id, ["web"], workspace="work", lifecycle_token=token))
        assert cli("add", str(job.id), "late", "--no-git", "--lifecycle-token", token).exit_code != 0
    assert store.get_job(job.id) == peer and not store.job_resources(job.id)
    change("prior")
    with pytest.raises(ValueError, match="устарела"):
        record(original)
    record(store.get_job(job.id).lifecycle_token)


def test_transfer_keeps_real_index_and_rejects_file_drift(site, monkeypatch):
    store, job = site
    root = Path(store.path).parent.resolve()
    repo, copy = root / "repo", root / "copy"
    repo.mkdir()
    def git(path, *args):
        return subprocess.check_output(["git", "-C", str(path), *args])
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    git(repo, "init", "-b", "main")
    (repo / "file").write_text("base")
    git(repo, "add", "file")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
    git(repo, "worktree", "add", "-b", "topic", str(copy))
    store.add_workspace_path(store.workspace_id, str(repo))
    store.register_job_worktree(job.id, str(copy), {"repo": str(repo), "branch": "topic"}, session="prior")
    store.add_job_record(job.id, "ok", "test-pass", suite_id="api", commit=git(copy,"rev-parse","HEAD").decode().strip())
    (copy / "file").write_text("staged")
    git(copy, "add", "file")
    (copy / "file").write_text("unstaged")
    index = Path(git(copy, "rev-parse", "--path-format=absolute", "--git-path", "index").decode().strip())
    before = index.read_bytes()
    data = asyncio.run(mcp.jwu_job_inspect("work", job.id))
    assert data["checkout"]["dirty"] and data["evidence"]["checks"]["state"] == "unknown"
    args = dict(session="second", lifecycle_token=job.lifecycle_token)
    preview = transfer(store, job.id, **args)
    (copy / "file").write_text("late")
    with pytest.raises(ValueError, match="устарело"):
        transfer(store, job.id, **args, apply=True, preview_token=preview["preview_token"],
                 writers_stopped=True, user_approved=True)
    assert store.get_job(job.id).assigned_session == "prior"
    preview = transfer(store, job.id, **args)
    transfer(store, job.id, **args, apply=True, preview_token=preview["preview_token"],
             writers_stopped=True, user_approved=True)
    assert store.get_job(job.id).assigned_session == "second"
    assert index.read_bytes() == before and (copy / "file").read_text() == "late"


def test_failed_git_status_is_unknown(tmp_path):
    def fail(_):
        return 128, ""
    state = jobspace.worktree_state(str(tmp_path), fail)
    assert state["dirty"] is None and state["unpushed"] is None
    ctx = gitops.Ctx(None, str(tmp_path), str(tmp_path), "", "", "", "", None, runner=fail)
    with pytest.raises(gitops.GitOpError):
        gitops.status(ctx)


def test_agent_guard_keeps_mutating_recovery_in_owner_terminal():
    from jwu.core.gitguard import _jwu_verdict

    for action in ("transfer", "copy-changes"):
        assert not _jwu_verdict(["jwu", "-W", "work", "job", action, "42"]).allow


def test_recovery_outputs_hide_credential_fields_but_keep_local_evidence(site):
    from jwu.core import handoff, local_ops
    store, job = site
    marker = "private-example-value"
    store.add_job_record(job.id, "Authorization: Bearer " + marker, "summary")
    store.add_job_record(job.id, 'password="' + marker + '"', "blocker")
    job = store.get_job(job.id)
    data = handoff.collect(store, job, offline=True)
    card = local_ops.resume_card(store, job)
    assert card["resume"]["blocker"]["state"] == "open"
    assert marker not in json.dumps(card) + handoff.render(data) + handoff.summary_note(data)
    assert marker in store.get_job(job.id).records[-1].text


def test_two_live_callers_same_stdio_no_restart(site, monkeypatch, tmp_path):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    store, job = site
    with store.job_write():
        store.conn.execute("UPDATE job_assignments SET session=? WHERE job_id=?",
                           (job_access.session_key("opencode", "alpha"), job.uid))
    env = dict(PATH=os.environ["PATH"], HOME=str(tmp_path), JWU_DB_PATH=str(store.path),
               XDG_DATA_HOME=str(tmp_path / "data"), XDG_CONFIG_HOME=str(tmp_path / "cfg"),
               JWU_MCP_SHARED="1", JWU_TOOLSTATS="0", PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    server = StdioServerParameters(command=sys.executable, args=["-B", "-m", "jwu.mcp_server"], env=env)
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)

    async def exercise():
        async with stdio_client(server) as streams, ClientSession(*streams) as client:
            await client.initialize()
            names = {t.name for t in (await client.list_tools()).tools}
            assert "jwu_job_inspect" in names and not names.intersection({"jwu_job_transfer", "jwu_job_copy_changes"})

            async def call(who, tool="jwu_job_inspect", error=False, **kwargs):
                reply = await client.call_tool(tool, dict(workspace="work", job_id=job.id, **kwargs),
                                               meta={"ai.opencode/sessionID": who})
                assert reply.isError == error, reply.content
                if not error:
                    return reply.structuredContent or json.loads(reply.content[0].text)

            initial = await call("alpha")
            assert initial["executor_state"] == "mine"
            assert (await call("beta"))["executor_state"] == "other"
            result = cli("transfer", str(job.id), "--target-session", "beta",
                         "--lifecycle-token", initial["lifecycle_token"], "--apply", "--writers-stopped", input="y\n")
            assert result.exit_code == 0, result.exception
            after = await call("beta")
            assert after["executor_state"] == "mine" and (await call("alpha"))["executor_state"] == "other"
            for token in (initial["lifecycle_token"], after["lifecycle_token"]):
                await call("alpha", "jwu_job_add", error=True, text="late", lifecycle_token=token)
            await call("beta", "jwu_job_add", text="continued", lifecycle_token=after["lifecycle_token"])
            await call("beta", "jwu_job_close", summary="complete", lifecycle_token=after["lifecycle_token"])
            assert (await call("alpha"))["executor_state"] == "closed"

    asyncio.run(exercise())
    texts = [r.text for r in store.get_job(job.id).records]
    assert "late" not in texts and texts.count("continued") == 1
