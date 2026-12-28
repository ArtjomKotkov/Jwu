"""Synthetic Git runners only; exercise real assignment and registration lookups."""

from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu.cli import git_proxy
from jwu.core import commitpush, git_command, gitops as go, job_access
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    with Store(tmp_path / "jobs.db") as db:
        db.use_workspace(db.get_workspace_by_slug("work").id)
        yield db


def checkout(store, tmp_path, mode="assigned"):
    root = (tmp_path / mode).resolve()
    root.mkdir()
    job = None
    if mode == "assigned":
        with store.job_write():
            job = store.create_assigned_job("item", "owner", "work")
    elif mode == "manual":
        job = store.create_job("PROJ-1", "manual")
    if job:
        store.add_job_resource(job.id, "worktree", str(root), {"repo": str(tmp_path), "branch": "topic"},
                               session="owner", expected=(job.uid, job.lifecycle_token))
    calls = []

    def runner(cmd):
        args = cmd[3:]
        calls.append(args)
        return 0, {"--show-toplevel": str(root), "--abbrev-ref": "topic", "HEAD": "a" * 40,
                   "get-url": "https://example.org/team/app.git"}.get(args[1], "")

    ctx = go.context(store, str(root), runner=runner)
    assert ctx.job_id == (job.id if job else None)
    calls.clear()
    return ctx, job, calls


@pytest.mark.parametrize("session,token", [("", "current"), ("other", "current"), ("owner", ""), ("owner", "old")])
def test_implicit_job_checked_before_policy(store, tmp_path, session, token, monkeypatch):
    ctx, job, calls = checkout(store, tmp_path)
    monkeypatch.setattr(go.gp, "decide", lambda *a, **kw: pytest.fail("policy reached"))
    with job_access.actor(session, job.lifecycle_token if token == "current" else token):
        with pytest.raises(go.GitOpError):
            go.switch(ctx, "new", user_approved=True)
    assert not calls


@pytest.mark.parametrize("mode", ["ordinary", "manual", "assigned"])
def test_existing_policy_still_applies(store, tmp_path, mode, monkeypatch):
    ctx, job, calls = checkout(store, tmp_path, mode)
    with job_access.actor("owner", job.lifecycle_token if mode == "assigned" else ""):
        ctx.write("add", "-A")
        monkeypatch.setattr(go.gp, "decide", lambda *a, **kw: SimpleNamespace(level="deny", rule="deny"))
        with pytest.raises(go.Blocked):
            go.switch(ctx, "new", user_approved=True)
    assert calls == [["add", "-A"]]


def test_transfer_after_gate_stops_switch(store, tmp_path, monkeypatch):
    ctx, job, calls = checkout(store, tmp_path)

    def transfer(*a, **kw):
        store.conn.execute("UPDATE job_assignments SET session='next' WHERE job_id=?", (job.uid,))
        store.conn.commit()

    monkeypatch.setattr(go, "gate", transfer)
    with job_access.actor("owner", job.lifecycle_token), pytest.raises(go.GitOpError):
        go.switch(ctx, "new", user_approved=True)
    assert not calls


def test_create_from_main_checks_destination_job(store, tmp_path):
    main, _, calls = checkout(store, tmp_path, "ordinary")
    with store.job_write():
        job = store.create_assigned_job("item", "owner", "work")
    main.job_id = job.id
    with job_access.actor("owner", job.lifecycle_token):
        go.gate(main, "worktree_create", branch="topic", user_approved=True)
    with job_access.actor("other", job.lifecycle_token), pytest.raises(go.GitOpError):
        go.gate(main, "worktree_create", branch="topic", user_approved=True)
    assert not calls


def test_preview_cannot_fetch_for_previous_generation(store, tmp_path):
    ctx, job, calls = checkout(store, tmp_path)
    with job_access.actor("owner", "stale"), pytest.raises(go.GitOpError, match="устарела"):
        go.push(ctx, dry_run=True)
    assert not any(args[0] in ("fetch", "push") for args in calls)


def test_generation_changes_after_staging(store, tmp_path, monkeypatch):
    ctx, job, calls = checkout(store, tmp_path)
    monkeypatch.setattr(go, "_check_commit_index", lambda *a, **kw: {})
    monkeypatch.setattr(go, "_commit_snapshot", lambda *a: ([], "", ""))
    monkeypatch.setattr(go, "gate", lambda *a, **kw: None)

    def runner(cmd):
        calls.append(cmd[3:])
        if cmd[3] == "rev-parse" and cmd[-1] == "HEAD":
            return 0, ctx.head
        if cmd[3:] == ["remote", "get-url", "--all", "origin"]:
            return 0, "https://example.org/team/app.git"
        if cmd[3] == "symbolic-ref":
            return 0, ctx.branch
        if cmd[3] == "add":
            store.conn.execute("UPDATE jobs SET lifecycle_token='next' WHERE id=?", (job.uid,))
            store.conn.commit()
        return 0, " M a" if "status" in cmd else ""

    ctx.runner = runner
    with job_access.actor("owner", job.lifecycle_token), pytest.raises(go.GitOpError, match="устарела"):
        go.commit(ctx, "change", user_approved=True)
    assert ["add", "-A"] in calls
    assert not any(args[0] == "commit" for args in calls)


@pytest.mark.parametrize("token,expected", [("current", 0), ("old", 1)])
def test_hook_restores_actor(store, tmp_path, monkeypatch, token, expected):
    ctx, job, calls = checkout(store, tmp_path)
    monkeypatch.setenv("JWU_SESSION_NAME", "owner")
    monkeypatch.setenv("JWU_LIFECYCLE_TOKEN", job.lifecycle_token if token == "current" else token)
    monkeypatch.setenv("JWU_GIT_DB", str(store.path))
    monkeypatch.setenv("JWU_GIT_WS", str(store.workspace_id))
    monkeypatch.setattr(git_command.sys, "argv", ["hook", "origin", "url"])
    monkeypatch.setattr(git_command, "Store", lambda *a: nullcontext(store))
    monkeypatch.setattr(git_command, "_pre_push", lambda *a: ctx.require_write())
    assert git_command._hook() == expected
    assert not calls


def test_registry_failure_does_not_downgrade_to_ordinary(store, tmp_path, monkeypatch):
    ctx, job, calls = checkout(store, tmp_path)
    monkeypatch.setattr(store, "check_worktree_path", lambda *a, **kw: (_ for _ in ()).throw(ValueError()))
    ctx.job_id = go._job_of(store, ctx.root)
    assert ctx.job_id is None
    with job_access.actor("", ""), pytest.raises(go.GitOpError):
        ctx.write("commit", "-q")
    assert not calls


def test_unpublished_checkout_reservation_blocks_ordinary_writes(store, tmp_path):
    ctx, _, calls = checkout(store, tmp_path, mode="ordinary")
    owner = store.create_job("APP-123", "creating")
    with store.conn:
        store.conn.execute("INSERT INTO job_worktree_reservations(job_id, ref, repo, branch) VALUES(?,?,?,?)",
                           (owner.uid, ctx.root, str(tmp_path.resolve()), "topic"))
    with pytest.raises(go.GitOpError):
        ctx.write("add", "-A")
    assert not calls


def test_commitpush_rechecks_before_object_write(store, tmp_path):
    ctx, job, calls = checkout(store, tmp_path)
    git = SimpleNamespace(read=lambda *args, **kw: calls.append(args[0]))
    with job_access.actor("other", job.lifecycle_token), pytest.raises(go.GitOpError):
        commitpush._candidate(git, ctx.head, ["a"], tmp_path, preview=False, ctx=ctx)
    assert calls == ["read-tree"]


@pytest.mark.parametrize("cmd", ["apply", "fetch", "push", "commit", "status"])
def test_proxy_uses_environment(store, tmp_path, monkeypatch, cmd):
    ctx, job, calls = checkout(store, tmp_path)
    monkeypatch.setenv("JWU_SESSION_NAME", "owner")
    monkeypatch.setenv("JWU_LIFECYCLE_TOKEN", "old")
    monkeypatch.setattr(git_proxy.sys, "argv", ["jwu_git", cmd])
    monkeypatch.setattr(git_command, "db_path", lambda: tmp_path / "jobs.db")
    monkeypatch.setattr(git_command.local_ops, "read_database", lambda path: nullcontext(store))
    monkeypatch.setattr(git_command, "workspace_id_for_path", lambda *a: store.workspace_id)
    monkeypatch.setattr(git_command, "Store", lambda *a: nullcontext(store))
    monkeypatch.setattr(git_command.gitinfo, "find_repo_root", lambda cwd: Path(ctx.root))
    monkeypatch.setattr(go, "context", lambda *a, **kw: ctx)
    monkeypatch.setattr(git_command, "_authorize", lambda *a, **kw: None)

    def run(argv, **kwargs):
        calls.append(argv[-1])
        return SimpleNamespace(stdout=b"hook.<friendly-name>.event", returncode=0)

    monkeypatch.setattr(git_command.subprocess, "run", run)
    assert git_proxy.main() == (0 if cmd == "status" else 1)
    assert calls == (["status"] if cmd == "status" else ["--config"] if cmd == "push" else [])
