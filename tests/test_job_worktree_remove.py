"""The explicit job mode is separate from general worktree removal and job cleanup."""

import asyncio
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from jwu.core import gitops as go, gitpolicy as gp, jobspace
from jwu.core.store import Store


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "tracked").write_text("base")
    (repo / ".gitignore").write_text("ignored*" + chr(10))
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-m", "base")
    monkeypatch.setattr(jobspace, "require_space", lambda *args, **kwargs: None)
    with Store(root / "state.sqlite") as store:
        policy = gp.load(store)
        policy.ops["worktree_create"] = "allow"
        gp.save(store, policy)
        jobs = jobspace.set_jobs_dir(store, store.workspace_id, str(root / "copies"))
        job = store.create_job("APP-1")
        other_job = store.create_job("APP-2")
        copy = jobspace.add_worktree(store, job, str(repo), branch="topic")
        other = jobspace.add_worktree(store, other_job, str(repo), branch="other")
        yield store, repo, jobs, job, copy, other_job, other


def call(store, copy, job, **kwargs):
    return go.worktree_remove(store, copy["ref"], job_id=job.id, resource_id=copy["id"], **kwargs)


def preview(store, copy, job, **kwargs):
    with pytest.raises(go.Blocked) as blocked:
        call(store, copy, job, **kwargs)
    assert blocked.value.level == "ask"
    return blocked.value.to_dict()


def test_dirty_ask_stale_exact_removal_and_separate_creation(checkout):
    store, repo, _, job, copy, other_job, other = checkout
    path, peer = Path(copy["ref"]), Path(other["ref"])
    head = git(path, "rev-parse", "HEAD")
    assert git(peer, "rev-parse", "HEAD") == head
    (path / "tracked").write_text("staged")
    git(path, "add", "tracked")
    (path / "tracked").write_text("uncommitted")
    (path / "loose").write_text("local")
    (path / "ignored-dir").mkdir()
    secret = path / "ignored-dir" / "data"
    secret.write_text("fake-secret-A")
    before = store.get_job(job.id)
    p = preview(store, copy, job)
    assert (p["path"], p["branch"], p["head"]) == (str(path), "topic", head)
    assert p["local_losses"] == [
        {"path": "ignored-dir/data", "types": ["ignored"]},
        {"path": "loose", "types": ["untracked"]},
        {"path": "tracked", "types": ["staged", "unstaged"]},
    ]
    assert "fake-secret-A" not in str(p)
    assert preview(store, copy, job, preview_token=p["preview_token"], user_approved=False)["preview_token"] == p["preview_token"]
    with pytest.raises(go.GitOpError, match="зарегистрирована"):
        go.worktree_remove(store, str(path), user_approved=True)
    with pytest.raises(go.GitOpError, match="регистрацией"):
        call(store, other, job, preview_token=p["preview_token"], user_approved=True)
    secret.write_text("fake-secret-B")
    with pytest.raises(go.GitOpError, match="новое превью"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
    fresh = preview(store, copy, job)
    assert fresh["local_losses"] == p["local_losses"] and fresh["preview_token"] != p["preview_token"]
    assert path.is_dir() and store.job_worktree(job.id)["id"] == copy["id"]
    commands = []

    def runner(cmd):
        commands.append(cmd)
        return go._run(cmd)

    res = call(store, copy, job, preview_token=fresh["preview_token"], user_approved=True, runner=runner)
    assert res["resource_retired"] and not res["branch_deleted"] and not path.exists()
    assert [cmd[-3:] for cmd in commands if "remove" in cmd] == [["--force", "--", str(path)]]
    assert not any("prune" in cmd for cmd in commands)
    assert git(repo, "rev-parse", "refs/heads/topic") == head
    assert peer.is_dir() and store.job_worktree(other_job.id)["id"] == other["id"]
    assert store.get_job(job.id).status == before.status
    assert store.get_job(job.id).records == before.records
    assert store.job_worktree(job.id) is None
    assert store.job_resources(job.id, include_removed=True)[0]["removed_at"]
    new = jobspace.add_worktree(store, job, str(repo), branch="topic")
    assert new["created"] and new["id"] != copy["id"] and git(Path(new["ref"]), "rev-parse", "HEAD") == head


def test_macos_provenance_clean_without_force_and_git_error_retry(checkout):
    store, repo, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/xattr", "-wx", "com.apple.provenance", "010000000000000000000000",
                        str(path / "tracked")], check=True, capture_output=True)
        attrs = subprocess.run(["/usr/bin/xattr", str(path / "tracked")], check=True, capture_output=True, text=True)
        assert "com.apple.provenance" in attrs.stdout
    p = preview(store, copy, job)
    assert not p["local_losses"]

    def fails(cmd):
        if "remove" in cmd:
            assert "--force" not in cmd and store.job_resources(job.id)[0]["id"] == copy["id"]
            return 5, "fake failure"
        return go._run(cmd)

    with pytest.raises(go.GitOpError, match="кодом 5"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True, runner=fails)
    assert path.is_dir() and store.job_worktree(job.id)["id"] == copy["id"]
    assert call(store, copy, job, preview_token=p["preview_token"], user_approved=True)["ok"]
    assert git(repo, "rev-parse", "topic") == p["head"]


def test_unused_filter_allows_ask_and_removal_without_force(checkout):
    store, repo, _, job, copy, _, _ = checkout
    git(repo, "config", "filter.passive.clean", "true")
    git(repo, "config", "filter.passive.process", "true")
    p = preview(store, copy, job)
    assert not p["local_losses"]
    removals = []

    def runner(cmd):
        if "remove" in cmd:
            removals.append(cmd[cmd.index("remove"):])
        return go._run(cmd)

    assert call(store, copy, job, preview_token=p["preview_token"], user_approved=True, runner=runner)["ok"]
    assert removals == [["remove", "--", copy["ref"]]]


@pytest.mark.parametrize("driver", ["clean", "process"])
def test_applicable_filter_is_refused_without_running_it(checkout, tmp_path, monkeypatch, driver):
    store, repo, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    (path / ".gitattributes").write_text("tracked filter=passive\n")
    (path / "tracked").write_text("changed")
    git(repo, "config", f"filter.passive.{driver}", "true")
    trace = tmp_path / "git.trace"
    monkeypatch.setenv("GIT_TRACE", str(trace))
    with pytest.raises(go.GitOpError, match="clean/process-фильтр"):
        call(store, copy, job)
    assert "run_command: true" not in trace.read_text()
    assert path.is_dir() and store.job_worktree(job.id)["id"] == copy["id"]


def test_filter_on_deleted_tracked_file_does_not_block_preview(checkout):
    store, repo, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    (path / ".gitattributes").write_text("tracked filter=passive\n")
    (path / "tracked").unlink()
    git(repo, "config", "filter.passive.clean", "true")
    assert preview(store, copy, job)["local_losses"] == [
        {"path": ".gitattributes", "types": ["untracked"]},
        {"path": "tracked", "types": ["unstaged"]},
    ]


@pytest.fixture
def crlf_checkout(checkout):
    store, _, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    (path / ".gitattributes").write_text("crlf text eol=crlf\n")
    tracked = path / "crlf"
    tracked.write_bytes(b"first\r\nsecond\r\n")
    git(path, "add", ".gitattributes", "crlf")
    git(path, "-c", "user.name=Test", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
        "commit", "-m", "CRLF fixture")
    return store, job, copy, tracked


@pytest.mark.parametrize("change_endings", [False, True])
def test_crlf_is_clean_but_exact_consent_preserves_raw_bytes(crlf_checkout, change_endings):
    store, job, copy, tracked = crlf_checkout
    assert tracked.read_bytes() == b"first\r\nsecond\r\n"
    assert not git(tracked.parent, "status", "--porcelain")
    p = preview(store, copy, job)
    assert not p["local_losses"]
    if not change_endings:
        def runner(cmd):
            if "remove" in cmd:
                assert "--force" not in cmd
            return go._run(cmd)

        assert call(store, copy, job, preview_token=p["preview_token"], user_approved=True, runner=runner)["ok"]
        return
    tracked.write_bytes(b"first\nsecond\n")
    with pytest.raises(go.GitOpError, match="новое превью"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
    q = preview(store, copy, job)
    assert q["local_losses"] == p["local_losses"] and q["preview_token"] != p["preview_token"]
    assert tracked.read_bytes() == b"first\nsecond\n"


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
@pytest.mark.parametrize("deleted", [False, True])
def test_crlf_edit_and_deletion_are_detected_even_with_index_flags(crlf_checkout, flag, deleted):
    store, job, copy, tracked = crlf_checkout
    git(tracked.parent, "update-index", flag, tracked.name)
    p = preview(store, copy, job)
    if deleted:
        tracked.unlink()
    else:
        tracked.write_bytes(b"first\r\nedited\r\n")
    assert not git(tracked.parent, "status", "--porcelain")
    q = preview(store, copy, job)
    assert not p["local_losses"]
    assert q["local_losses"] == [{"path": "crlf", "types": ["unstaged"]}]
    with pytest.raises(go.GitOpError, match="новое превью"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
    assert tracked.parent.is_dir() and store.job_worktree(job.id)["id"] == copy["id"]


@pytest.mark.parametrize("failure", ["git", "sqlite"])
def test_ambiguous_finish_keeps_registration_and_reservation(checkout, monkeypatch, failure):
    store, _, _, job, copy, _, _ = checkout
    p = preview(store, copy, job)

    def partial(cmd):
        code, out = go._run(cmd)
        if "remove" in cmd and failure == "git":
            assert code == 0
            return 1, "completion unknown"
        return code, out

    if failure == "sqlite":
        def fail_retirement(*args, **kwargs):
            assert kwargs["removed_job"].resource["id"] == copy["id"]
            raise sqlite3.OperationalError("simulated SQLite failure")

        monkeypatch.setattr(store, "finish_worktree_removal", fail_retirement)
    with pytest.raises(go.GitOpError, match="Не повторяйте удаление.*ручная сверка"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True, runner=partial)
    assert not Path(copy["ref"]).exists() and store.job_resources(job.id)[0]["id"] == copy["id"]
    assert store.conn.execute("SELECT ref FROM worktree_removals").fetchone()[0] == copy["ref"]
    with pytest.raises(go.GitOpError, match="бронью удаления"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)


@pytest.mark.parametrize("active", [True, False])
def test_attached_is_refused_and_legacy_copy_can_be_removed_after_close(checkout, active):
    store, repo, _, job, copy, _, _ = checkout
    original = store.job_worktree(job.id)["meta"]
    def set_meta(meta):
        with store.conn:
            store.conn.execute("UPDATE job_resources SET meta = ? WHERE id = ?", (json.dumps(meta), copy["id"]))

    set_meta({**original, "relation": "attached"})
    with pytest.raises(go.GitOpError, match="Подключённая"):
        call(store, copy, job, user_approved=True)
    legacy = {key: original[key] for key in ("repo", "branch")}
    set_meta(legacy)
    p = preview(store, copy, job)
    assert store.job_worktree(job.id)["meta"] == legacy
    if not active:
        store.close_job(job.id, lifecycle_token=store.get_job(job.id).lifecycle_token)
        set_meta({**original, "relation": "attached"})
        with pytest.raises(go.GitOpError, match="Подключённая"):
            call(store, copy, job, user_approved=True)
        set_meta(legacy)
        with pytest.raises(go.GitOpError, match="новое превью"):
            call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
        assert Path(copy["ref"]).is_dir()
        p = preview(store, copy, job)
    assert call(store, copy, job, preview_token=p["preview_token"], user_approved=True)["ok"]
    assert not Path(copy["ref"]).exists()
    assert store.job_worktree(job.id) is None
    assert store.get_job(job.id).status == ("active" if active else "done")
    assert store.job_resources(job.id, include_removed=True)[0]["meta"] == legacy
    assert git(repo, "rev-parse", "refs/heads/topic") == p["head"]


def test_final_snapshot_rejects_change_after_reservation(checkout, monkeypatch):
    store, _, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    ignored = path / "ignored-file"
    ignored.write_text("before")
    p = preview(store, copy, job)
    reserve = store.reserve_worktree_removal

    def change_after_reserving(*args, **kwargs):
        attempt = reserve(*args, **kwargs)
        ignored.write_text("during")
        return attempt

    def runner(cmd):
        assert "remove" not in cmd
        return go._run(cmd)

    monkeypatch.setattr(store, "reserve_worktree_removal", change_after_reserving)
    with pytest.raises(go.GitOpError, match="Удаление не начиналось"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True, runner=runner)
    assert ignored.read_text() == "during" and store.job_worktree(job.id)["id"] == copy["id"]
    assert not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


def test_explicit_policy_deny_and_snapshot_specific_grant(checkout):
    store, _, _, job, copy, _, _ = checkout
    p = preview(store, copy, job)
    policy = gp.load(store)
    policy.ops["worktree"] = "deny"
    gp.save(store, policy)
    with pytest.raises(go.Blocked) as denied:
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
    assert denied.value.level == "deny"
    policy.ops["worktree"] = "grant"
    gp.save(store, policy)
    p = call(store, copy, job)
    assert p["preview_only"] and p["confirmation_required"]

    def request(p):
        with pytest.raises(go.Blocked) as blocked:
            call(store, copy, job, preview_token=p["preview_token"], user_approved=True)
        assert blocked.value.level == "grant"
        return blocked.value.grant_id

    regular = gp.request_grant(store, remote="", branch="topic", op="worktree", head=p["head"], detail="general")
    gp.answer_grant(store, regular["id"], allow=True, via="cli")
    first = request(p)
    gp.answer_grant(store, first, allow=True, via="cli")
    (Path(copy["ref"]) / "loose").write_text("new")
    q = call(store, copy, job)
    second = request(q)
    assert second not in (regular["id"], first)
    gp.answer_grant(store, second, allow=True, via="cli")
    assert call(store, copy, job, preview_token=q["preview_token"], user_approved=True)["ok"]


def test_mcp_requires_explicit_workspace_and_returns_preview(checkout, monkeypatch):
    from jwu import mcp_server as mcp

    store, _, _, job, copy, _, _ = checkout
    ws = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, "_resolve", lambda workspace: ws)
    monkeypatch.setattr(mcp, "_store_only", lambda workspace: store)
    args = dict(path=copy["ref"], job_id=job.id, resource_id=copy["id"])
    with pytest.raises(ValueError, match="явный workspace"):
        asyncio.run(mcp.jwu_git_worktree_remove(**args))
    result = asyncio.run(mcp.jwu_git_worktree_remove(**args, workspace=ws.slug))
    assert result["blocked"] == "ask" and result["preview_token"]
