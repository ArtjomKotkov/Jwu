"""The explicit job mode is separate from general worktree removal and job cleanup."""

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from jwu.core import gitops as go, gitpolicy as gp, job_access, jobremoval, jobspace
from jwu.core.store import Store


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path, monkeypatch, request):
    monkeypatch.setattr(jobremoval, "check_mounts", lambda *args: None)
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
        jobs = jobspace.set_jobs_dir(store, store.workspace_id, str(root / getattr(request, "param", "copies")))
        with store.job_write():
            job = store.create_assigned_job("app1", "owner", "APP-1", task_key="APP-1")
        other_job = store.create_job("APP-2")
        copy = jobspace.add_worktree(store, job, str(repo), branch="topic", session="owner")
        other = jobspace.add_worktree(store, other_job, str(repo), branch="other")
        with job_access.actor("owner", job.lifecycle_token):
            yield store, repo, jobs, job, copy, other_job, other


def call(store, copy, job, **kwargs):
    return go.worktree_remove(store, copy["ref"], job_id=job.id, resource_id=copy["id"], **kwargs)


def preview(store, copy, job, **kwargs):
    with pytest.raises(go.Blocked) as blocked:
        call(store, copy, job, **kwargs)
    assert blocked.value.level == "ask"
    return blocked.value.to_dict()


@pytest.mark.parametrize("target", ["copy", "admin"])
def test_recreated_directory_cannot_pass_as_registered_checkout(checkout, target):
    from jwu.core import closed_cleanup
    store, repo, _, job, copy, _, _ = checkout
    store.add_workspace_path(store.workspace_id, str(repo))
    path = Path(copy["ref"] if target == "copy" else store.job_worktree(job.id)["meta"]["git_admin"])
    original = path.with_name(path.name + "-saved")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with store.conn:
        store.conn.execute("DELETE FROM job_resources WHERE id=?", (copy["id"],))
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert plan["can_apply"], plan
        path.rename(original)
        path.mkdir()
        for item in original.iterdir():
            item.rename(path / item.name)
        result = closed_cleanup.cleanup(store, job.id, "owner", action="recover", resource_id=copy["id"],
                                        dry_run=False, preview_token=plan["preview_token"])
        assert not result.get("recovered") and not result["complete"]
        assert not store.job_resources(job.id) and path.is_dir()


def test_lost_checkout_registration_never_authorizes_removal(checkout):
    from jwu.core import closed_cleanup
    store, repo, _, job, copy, _, _ = checkout
    store.add_workspace_path(store.workspace_id, str(repo))
    path = Path(copy["ref"])
    saved = path / "pending.py"
    saved.write_text("unsaved")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with store.conn:
        store.conn.execute("DELETE FROM job_resources WHERE id=?", (copy["id"],))
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        preview = closed_cleanup.cleanup(store, job.id, "owner")
        assert preview["action"] == "recover" and preview["can_apply"], preview
        result = closed_cleanup.cleanup(store, job.id, "owner", action="recover", resource_id=copy["id"],
                                        dry_run=False, preview_token=preview["preview_token"])
        assert result["recovered"] and not result["complete"]
        assert not closed_cleanup.cleanup(store, job.id, "owner")["can_apply"]
        assert saved.read_text() == "unsaved"


def test_close_cleanup_with_installed_dependencies(checkout, monkeypatch):
    from jwu.core import closed_cleanup
    store, repo, _, job, copy, _, peer = checkout
    path = Path(copy["ref"])
    generated = path / "ignored-node_modules"
    generated.mkdir()
    (generated / "bin").mkdir()
    canary = repo / "tracked"
    (generated / "bin" / "external").symlink_to(canary)
    (generated / "binary").write_text("generated")
    os.link(generated / "binary", generated / "bin" / "hard")
    (path / "ignored.env").write_text("do not return file contents")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    closed = store.get_job(job.id)
    def step(**kw):
        return closed_cleanup.cleanup(store, job.id, "owner", **kw)
    def apply(plan, **kw):
        return step(action=plan["action"], resource_id=plan["resource_id"], dry_run=False,
                    preview_token=plan["preview_token"], **kw)
    with pytest.raises(ValueError):
        step()
    with job_access.actor("other", closed.lifecycle_token), pytest.raises(ValueError):
        step()
    with job_access.actor("owner", closed.lifecycle_token):
        plan = step()
        assert plan["can_apply"] and plan["action"] == "purge"
        assert "do not return" not in str(plan)
        assert any(x.get("entries") == 4 for x in plan["preview"]["local_losses"])
        (generated / "binary").write_text("changed")
        with pytest.raises(ValueError):
            apply(plan)
        assert path.is_dir()
        (path / "uncommitted").write_text("draft")
        assert not step()["can_apply"]
        (path / "uncommitted").unlink()
        assert apply(step())["complete"]
        assert not path.exists() and Path(peer["ref"]).exists()
        assert canary.read_text() == "base"
        assert step()["complete"]
        assert any("Убрана рабочая копия" in r.text for r in store.get_job(job.id).records)


def test_auto_rechecks_busy_preview_and_returns_exact_losses_to_build(checkout, monkeypatch):
    from jwu.core import cleanup_recovery as recovery
    store, _, _, job, copy, _, _ = checkout
    path = Path(copy["ref"])
    (path / "ignored.config").write_text("test")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    calls = []
    def idle(*args):
        calls.append(True)
        if len(calls) == 1:
            raise go.GitOpError("найдены открытые файлы или процессы в рабочей копии/Git")
    monkeypatch.setattr(go, "_check_idle", idle)
    with job_access.actor("owner", job.lifecycle_token):
        args = store, job.id, "owner"
        result = recovery.auto(*args, recovery.scope(store, job), dry_run=False)
        assert len(calls) == 2 and not result["complete"] and path.exists()
        plan = result["review"]
        assert plan["planned"][0]["preview"]["local_losses"] == [{"path":"ignored.config", "types":["ignored"]}]
        assert recovery.follow(*args, plan["order"], plan["expected_scope"], dry_run=False,
                               preview_token=plan["preview_token"])["complete"]
        assert not path.exists()


def test_helper_reports_interrupted_git_without_releasing_reservation(checkout, monkeypatch):
    from jwu.core import cleanup_recovery as recovery
    store, _, _, job, copy, _, _ = checkout
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    args = store, job.id, "owner", [copy["id"]], recovery.scope(store, job)
    with job_access.actor("owner", job.lifecycle_token):
        plan = recovery.follow(*args)
        assert plan["can_apply"], plan
        monkeypatch.setattr(go.linked_worktree, "remove_registered", lambda *args, **kwargs: 124)
        result = recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"])
        assert result["uncertain"] and not result["complete"] and result["blocked"][copy["id"]]
        assert result["remaining"] == [copy["id"]] and "worktree_removal" in result["pending"]
        with pytest.raises(ValueError, match="Незавершённые операции"):
            recovery.follow(*args)
        assert Path(copy["ref"]).exists()


def test_closed_cleanup_detects_bare_repository_in_ignored_directory(checkout):
    store, _, _, job, copy, _, _ = checkout
    directory = Path(copy["ref"]) / "ignored-cache"
    (directory / "objects").mkdir(parents=True)
    (directory / "HEAD").write_text("ref: refs/heads/main\n")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        with pytest.raises(go.GitOpError, match="данные Git"):
            call(store, copy, job)
    assert directory.exists()


def test_closed_cleanup_never_follows_foreign_hardlink(checkout):
    store, repo, _, job, copy, _, _ = checkout
    directory = Path(copy["ref"]) / "ignored-dir"
    directory.mkdir()
    os.link(repo / "tracked", directory / "alias")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        with pytest.raises(go.GitOpError, match="жёсткая ссылка"):
            call(store, copy, job)
    assert directory.exists()


def test_terminal_recovery_scoped_to_one_closed_checkout(checkout, monkeypatch):
    from typer.testing import CliRunner
    from jwu.cli import main, recovery
    from jwu.core import checkout_recovery

    store, _, _, job, copy, other_job, other = checkout
    with pytest.raises(ValueError):
        checkout_recovery.remove_closed(store, job.id, copy["id"], job.lifecycle_token)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    closed = store.get_job(job.id)
    with pytest.raises(ValueError):
        checkout_recovery.remove_closed(store, job.id, other["id"], closed.lifecycle_token)
    monkeypatch.setattr(recovery, "db_path", lambda: Path(store.path))
    args = ["-W","work","job","remove-closed-copy",str(job.id),"--resource-id",str(copy["id"]),
            "--lifecycle-token",closed.lifecycle_token,"--apply"]
    runner = CliRunner()
    monkeypatch.setattr(main, "_owner_terminal", lambda: False)
    assert runner.invoke(main.app, args, input="y\n").exit_code != 0
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    assert runner.invoke(main.app, args, input="n\n").exit_code != 0
    assert Path(copy["ref"]).exists()
    result = runner.invoke(main.app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert not Path(copy["ref"]).exists() and Path(other["ref"]).exists()
    assert store.get_job(job.id).closing_session == closed.closing_session


@pytest.mark.parametrize("checkout", [".client/Worktrees"], indirect=True)
def test_client_managed_worktree_is_never_a_job_cleanup_target(checkout):
    store, repo, _, _, _, _, _ = checkout
    with store.job_write():
        job = store.create_assigned_job("app3", "owner", "APP-3")
    with job_access.actor("owner", job.lifecycle_token):
        copy = jobspace.add_worktree(store, job, str(repo), branch="client-owned", session="owner")
        with pytest.raises(go.GitOpError, match="не принадлежит"):
            call(store, copy, job)
    assert Path(copy["ref"]).is_dir()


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
    new = jobspace.add_worktree(store, job, str(repo), branch="topic", session="owner")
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


@pytest.mark.parametrize("target", ["tracked", "root", "admin"])
def test_job_removal_keeps_extra_metadata(checkout, target):
    store, _, _, job, copy, _, _ = checkout
    root = Path(copy["ref"])
    path = {"tracked": root / "tracked", "root": root,
            "admin": Path(git(root, "rev-parse", "--absolute-git-dir"))}[target]
    plan = preview(store, copy, job)
    if sys.platform == "darwin":
        subprocess.run(["/usr/bin/xattr", "-w", "test.jwu.retained", "keep", str(path)], check=True)
    else:
        os.setxattr(path, "user.jwu.retained", b"keep")
    with pytest.raises(go.GitOpError, match="xattrs"):
        call(store, copy, job, preview_token=plan["preview_token"], user_approved=True)
    assert path.exists() and store.job_worktree(job.id)["id"] == copy["id"]


def test_metadata_alone_invalidates_explicit_preview(checkout, monkeypatch):
    store, _, _, job, copy, _, _ = checkout
    plan = preview(store, copy, job)
    original = jobremoval._Native.plain_metadata

    def changed(self, fd, node, name):
        value = original(self, fd, node, name)
        return "different" if name == "tracked" else value

    monkeypatch.setattr(jobremoval._Native, "plain_metadata", changed)
    assert preview(store, copy, job)["preview_token"] != plan["preview_token"]
    with pytest.raises(go.GitOpError, match="изменил"):
        call(store, copy, job, preview_token=plan["preview_token"], user_approved=True)
    assert Path(copy["ref"]).exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin descriptor xattrs")
def test_unreadable_provenance_is_not_treated_as_absent(checkout, monkeypatch):
    store, _, _, job, copy, _, _ = checkout
    root = Path(copy["ref"])
    subprocess.run(["/usr/bin/xattr", "-wx", "com.apple.provenance", "010000000000000000000000",
                    str(root / "tracked")], check=True)
    native = jobremoval._Native()
    monkeypatch.setattr(native, "getxattr", lambda *args: -1)
    monkeypatch.setattr(jobremoval, "_Native", lambda: native)
    with pytest.raises(go.GitOpError, match="com.apple.provenance"):
        call(store, copy, job)
    assert root.exists()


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
    if store.get_job(job.id).status == "active":
        with pytest.raises(ValueError, match="удаления"):
            store.set_job_status(job.id, "paused", lifecycle_token=job.lifecycle_token)
    with pytest.raises(go.GitOpError, match="бронью удаления"):
        call(store, copy, job, preview_token=p["preview_token"], user_approved=True)


def test_stop_during_successful_git_removal_still_retires_copy(checkout):
    from jwu.core import job_decision
    store, _, _, job, copy, _, _ = checkout
    p = preview(store, copy, job)

    def stop_after_git(cmd):
        code, out = go._run(cmd)
        if "remove" in cmd and not code:
            with Store(store.path) as peer:
                job_decision.update(peer, job.id, job.lifecycle_token, "owner",
                                    job_decision.completion(peer, job)["revision"], False, None, dry_run=False)
        return code, out

    assert call(store, copy, job, preview_token=p["preview_token"], user_approved=True,
                runner=stop_after_git)["resource_retired"]
    assert job_decision.paused(store, job) and not store.job_worktree(job.id)
    assert not store.conn.execute("SELECT ref FROM worktree_removals").fetchall()


@pytest.mark.parametrize("active", [True, False])
def test_attached_and_legacy_copy_refused_even_after_close(checkout, active):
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
    if not active:
        store.close_job(job.id, lifecycle_token=job.lifecycle_token, session="owner")
    with pytest.raises(go.GitOpError, match="неизвестная"):
        call(store, copy, job, user_approved=True)
    assert Path(copy["ref"]).is_dir() and store.job_worktree(job.id)["meta"] == legacy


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
    monkeypatch.setattr(mcp, "_executor_session", lambda: "owner")
    args = dict(path=copy["ref"], job_id=job.id, resource_id=copy["id"], lifecycle_token=job.lifecycle_token)
    with pytest.raises(ValueError, match="явный workspace"):
        asyncio.run(mcp.jwu_git_worktree_remove(**args))
    result = asyncio.run(mcp.jwu_git_worktree_remove(**args, workspace=ws.slug))
    assert result["blocked"] == "ask" and result["preview_token"]


@pytest.mark.parametrize("case", ["manual", "admin", "previous", "container", "idle"])
def test_refuse_unsafe_job_removal_before_git(checkout, monkeypatch, case):
    store, _, _, job, copy, other_job, other = checkout
    if case == "manual":
        with pytest.raises(go.GitOpError, match="ручной"):
            call(store, other, other_job, user_approved=True)
        return
    meta = store.job_worktree(job.id)["meta"]
    if case == "previous":
        with store.conn:
            store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?",
                               (json.dumps({**meta, "previous_jobs": [other_job.uid]}), copy["id"]))
        with pytest.raises(go.GitOpError, match="прежнего владельца"):
            call(store, copy, job)
        return
    token = preview(store, copy, job)["preview_token"]
    admin = Path(meta["git_admin"])
    if case == "admin":
        store.add_job_resource(other_job.id, "path", str(admin / "private"))
    elif case == "container":
        store.add_job_resource(job.id, "container", "dependent", session="owner")
    else:
        def busy(root, git_admin):
            assert git_admin == admin and root == Path(copy["ref"])
            raise jobremoval.Keep("занято")
        monkeypatch.setattr(jobremoval, "_assert_idle", busy)
    monkeypatch.setattr(go.linked_worktree, "remove_registered", lambda *a, **kw: pytest.fail("unsafe Git"))
    with pytest.raises(go.GitOpError, match="пересекается|ресурсы|занято"):
        call(store, copy, job, user_approved=True, preview_token=token)
    assert admin.is_dir() and store.job_worktree(job.id)["id"] == copy["id"]


def test_admin_claim_blocked_under_reservation(checkout, monkeypatch):
    store, _, _, job, copy, other_job, _ = checkout
    token = preview(store, copy, job)["preview_token"]
    reserve = store.reserve_worktree_removal

    def race(root, repo, admin, *args, **kwargs):
        attempt = reserve(root, repo, admin, *args, **kwargs)
        with Store(store.path, store.workspace_id) as peer, pytest.raises(ValueError, match="бронью"):
            peer.add_job_resource(other_job.id, "path", str(admin / "private"))
        return attempt

    monkeypatch.setattr(store, "reserve_worktree_removal", race)
    assert call(store, copy, job, user_approved=True, preview_token=token)["resource_retired"]


@pytest.mark.parametrize("case", ["checkout", "admin", "unknown", "free"])
def test_docker_consumers_without_registration(tmp_path, monkeypatch, case):
    from jwu.core import jobcleanup
    root, admin = tmp_path / "root", tmp_path / "admin"
    mounts = [{"Type": "bind", "Source": str({"checkout": root, "admin": admin}.get(case, tmp_path / "free"))}]
    class Docker:
        def __init__(self, runner):
            pass
        def cmd(self, *args):
            return ["docker", *args]
        def inspect(self, *args):
            return [{"Mounts": None if case == "unknown" else mounts}]
        def check_daemon(self):
            pass
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: False)
    monkeypatch.setattr(jobcleanup, "_Docker", Docker)
    monkeypatch.setattr(jobcleanup, "_run", lambda cmd: (0, "a" * 64))
    if case == "free":
        jobremoval.check_mounts(root, admin)
    else:
        with pytest.raises(jobremoval.Keep):
            jobremoval.check_mounts(root, admin)
