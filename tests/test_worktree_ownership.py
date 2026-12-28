"""Ownership is verified in Git and in the shared SQLite registry before mutation."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest

from jwu.core import gitops, gitpolicy as gp, jobspace
from jwu.core.store import JobWorktreeConflict, Store


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr("jwu.core.jobremoval.check_mounts", lambda *args: None)
    root = tmp_path.resolve()
    repo = root / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "init")
    git(repo, "remote", "add", "origin", "https://example.invalid/team/app.git")
    monkeypatch.setattr(jobspace, "require_space", lambda *args, **kwargs: None)
    monkeypatch.setattr(gitops, "patch_dir", lambda: root / "backups")
    with Store(root / "state.db") as store:
        policy = gp.load(store)
        policy.ops["worktree_create"] = "allow"
        gp.save(store, policy)
        copies = jobspace.set_jobs_dir(store, store.workspace_id, str(root / "copies"))
        job = store.create_job("APP-1")
        other = store.create_workspace("other", name="Other")
        with Store(store.path, other.id) as peer:
            gp.save(peer, policy)
            jobspace.set_jobs_dir(peer, other.id, str(copies))
            peer.create_job("APP-1")
        yield store, job, other, repo, copies


def test_foreign_admin_backlink_refuses_rebind_repeat_and_force_remove(setup, monkeypatch):
    store, job, _, repo, copies = setup
    res = jobspace.add_worktree(store, job, str(repo), branch="topic")
    victim, peer = Path(res["ref"]), copies / "peer"
    git(repo, "worktree", "add", "-b", "review", str(peer))
    original = (victim / ".git").read_bytes()
    (victim / ".git").write_bytes((peer / ".git").read_bytes())
    (victim / "new.txt").write_text("must stay untracked")
    peer_index = Path(git(peer, "rev-parse", "--path-format=absolute", "--git-path", "index"))
    before = peer_index.read_bytes()

    def no_scan(*args):
        pytest.fail("refused checkout must not reach the rebind status scan")

    monkeypatch.setattr(gitops, "_rebind_snapshot", no_scan)
    ctx = gitops.context(store, str(victim), register_policy=False)
    with pytest.raises(gitops.GitOpError, match="связь с рабочей копией"):
        gitops.rebind_worktree(ctx, job.id, "review")
    with pytest.raises(jobspace.JobSpaceError, match="связь с рабочей копией"):
        jobspace.add_worktree(store, job, str(repo), branch="topic")

    # Force removal still needs proof even for a path not registered in Jwu.
    store.mark_job_resource_removed(res["id"])
    with pytest.raises(gitops.GitOpError, match="не рабочая копия"):
        gitops.worktree_remove(store, str(victim), user_approved=True)
    assert victim.is_dir() and peer.is_dir() and peer_index.read_bytes() == before
    assert not (copies.parent / "backups").exists()
    (victim / ".git").write_bytes(original)
    assert git(victim, "status", "--porcelain") == "?? new.txt"


def test_prune_and_force_respect_a_persisted_reservation(setup):
    store, job, other, repo, copies = setup
    path = copies / "pending"
    assert store.reserve_job_worktree(job.id, job.uid, str(path), str(repo), "topic") is None
    with Store(store.path, other.id) as peer:
        # The repository-wide request cannot prune anything, even with approval.
        report = gitops.worktree_remove(peer, str(repo), user_approved=True)
        assert report["report_only"] and report["pruned"] == []
        git(repo, "worktree", "add", "-b", "topic", str(path))

        def no_git(cmd):
            pytest.fail(f"reservation must be checked before any Git command: {cmd}")

        with pytest.raises(gitops.GitOpError, match="незавершённой резервацией"):
            gitops.worktree_remove(peer, str(path), user_approved=True, runner=no_git)
        with pytest.raises(jobspace.JobSpaceError, match="незавершённой резервацией"):
            jobspace.register_resource(peer, 1, "worktree", str(path), runner=no_git)
        assert path.is_dir() and len(git(repo, "worktree", "list").splitlines()) == 2
        assert peer.job_worktree(1) is None
    assert not store.job_resources(job.id)


def test_remove_identifies_a_detached_worktree_with_unicode_path(setup):
    store, _, _, repo, copies = setup
    path = copies / "копия с пробелом"
    git(repo, "worktree", "add", "--detach", str(path))
    result = gitops.worktree_remove(store, str(path), user_approved=True)
    assert result["removed"] == str(path) and not result["branch_deleted"]
    assert not path.exists()


def test_exact_removal_does_not_prune_unrelated_reservations(setup):
    store, job, _, repo, copies = setup
    path = copies / "removable"
    git(repo, "worktree", "add", "-b", "topic", str(path))
    assert store.reserve_job_worktree(job.id, job.uid, str(copies / "pending"), str(repo), "pending") is None

    def runner(cmd):
        assert cmd[3:5] != ["worktree", "prune"]
        return gitops._run(cmd)

    assert gitops.worktree_remove(store, str(path), user_approved=True, runner=runner)["ok"]
    with pytest.raises(JobWorktreeConflict, match="зарезервирована"):
        store.job_worktree(job.id)


def test_rebind_rechecks_the_backlink_inside_the_final_git_guard(setup, monkeypatch):
    store, job, _, repo, copies = setup
    res = jobspace.add_worktree(store, job, str(repo), branch="topic")
    path = Path(res["ref"])
    git(path, "switch", "-c", "review")
    ctx = gitops.context(store, str(path))
    plan = gitops.rebind_worktree(ctx, job.id, "review")
    admin = Path(git(path, "rev-parse", "--absolute-git-dir"))
    backlink = admin / "gitdir"
    backup = backlink.read_bytes()
    git(repo, "worktree", "add", "-b", "other", str(copies / "other"))
    snapshot, scans = gitops._rebind_snapshot, 0

    def corrupt_after_final_scan(*args):
        nonlocal scans
        result = snapshot(*args)
        scans += 1
        if scans == 2:
            backlink.write_text(str(copies / "other" / ".git") + "\n")
        return result

    monkeypatch.setattr(gitops, "_rebind_snapshot", corrupt_after_final_scan)
    try:
        with pytest.raises(gitops.GitOpError, match="связь с рабочей копией"):
            gitops.rebind_worktree(ctx, job.id, "review", dry_run=False, user_approved=True, expected_branch="topic",
                                  expected_head=plan["head"], expected_state=plan["expected_state"])
    finally:
        backlink.write_bytes(backup)
    assert store.job_worktree(job.id)["meta"]["branch"] == "topic"
    assert not (admin / "locked").exists() and not list(admin.glob("*.lock"))


def test_global_ownership_refuses_legacy_duplicates_without_repair(setup):
    store, job, other, repo, copies = setup
    res = jobspace.add_worktree(store, job, str(repo), branch="topic")
    alias = copies.parent / "alias"
    alias.symlink_to(copies, target_is_directory=True)
    alias_path = alias / Path(res["ref"]).name
    with Store(store.path, other.id) as peer:
        with pytest.raises(jobspace.JobSpaceError, match="зарегистрирована за работой"):
            jobspace.register_resource(peer, 1, "worktree", str(alias_path))
        # Old DBs may already have conflicting rows, with different path spellings.
        with peer.conn:
            peer.conn.execute("INSERT INTO job_resources (workspace_id, job_id, kind, ref, meta, created_at) "
                              "VALUES (?, ?, 'worktree', ?, ?, 'old')",
                              (other.id, peer.job_uid(1), str(alias_path), json.dumps(res["meta"])))
        rows = store.job_resources(job.id), peer.job_resources(1)
        for accessor in (store, peer):
            with pytest.raises(JobWorktreeConflict, match="ручная сверка"):
                accessor.job_worktree(1)
            with pytest.raises(gitops.GitOpError, match="ручная сверка"):
                gitops.worktree_remove(accessor, str(alias_path), user_approved=True)
        git(res["ref"], "switch", "-c", "review")
        ctx = gitops.context(store, res["ref"], register_policy=False)
        assert ctx.job_id is None
        with pytest.raises(gitops.GitOpError, match="ручная сверка"):
            gitops.rebind_worktree(ctx, job.id, "review")
        assert Path(res["ref"]).is_dir() and rows == (store.job_resources(job.id), peer.job_resources(1))


def test_creation_reserves_the_path_before_git_across_workspaces(setup, monkeypatch):
    observer, _, other, repo, copies = setup
    monkeypatch.setattr(jobspace, "worktree_name", lambda *args: "same")
    both_preflighted = Barrier(2)
    lost = Event()

    def contender(ws):
        with Store(observer.path, ws) as store:
            reserve = store.reserve_job_worktree

            def reserve_together(*args, **kwargs):
                both_preflighted.wait(10)
                return reserve(*args, **kwargs)

            store.reserve_job_worktree = reserve_together

            def runner(cmd):
                if cmd[3:5] == ["worktree", "add"]:
                    assert lost.wait(10)
                return jobspace._run(cmd)

            try:
                return jobspace.add_worktree(store, store.get_job(1), str(repo), branch=f"topic-{ws}", runner=runner)
            except jobspace.JobSpaceError as exc:
                assert "незавершённой резервацией" in str(exc)
                assert not (copies / "same").exists()
                lost.set()
                return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(contender, (observer.workspace_id, other.id)))
    assert sum(res is not None and res["created"] for res in results) == 1
    assert len(git(repo, "worktree", "list").splitlines()) == 2


@pytest.mark.parametrize("winner", ["remove", "register"])
def test_force_remove_and_manual_registration_serialize(setup, winner):
    observer, _, other, repo, copies = setup
    path = copies / "manual"
    git(repo, "worktree", "add", "-b", "topic", str(path))
    gitops.context(observer, str(repo))  # no policy bootstrap writes while the manual registration is paused
    opened = Barrier(2)
    first_checked, contender_arrived = Event(), Event()
    def remove():
        with Store(observer.path, observer.workspace_id) as store:
            opened.wait(10)
            if winner == "register":
                assert first_checked.wait(10)

            def runner(cmd):
                if cmd[3:5] == ["worktree", "remove"]:
                    assert winner == "remove" and not store.conn.in_transaction
                    first_checked.set()
                    assert contender_arrived.wait(10)
                return gitops._run(cmd)

            try:
                return gitops.worktree_remove(store, str(path), user_approved=True, runner=runner, delete_branch=False)
            finally:
                if winner == "register":
                    contender_arrived.set()

    def register():
        with Store(observer.path, other.id) as store:
            opened.wait(10)
            if winner == "remove":
                assert first_checked.wait(10)
                store.conn.execute("PRAGMA busy_timeout = 0")

            def runner(cmd):
                if winner == "register" and not first_checked.is_set():
                    assert not store.conn.in_transaction
                    first_checked.set()
                    assert contender_arrived.wait(10)
                return jobspace._run(cmd)

            try:
                return jobspace.register_resource(store, 1, "worktree", str(path), runner=runner)
            finally:
                if winner == "remove":
                    contender_arrived.set()

    first, second = (remove, register) if winner == "remove" else (register, remove)
    with ThreadPoolExecutor(2) as pool:
        successful = pool.submit(first)
        refused = pool.submit(second)
        assert successful.result(15)
        expected = jobspace.JobSpaceError if winner == "remove" else gitops.GitOpError
        message = "бронью удаления" if winner == "remove" else "незавершённой резервацией"
        with pytest.raises(expected, match=message):
            refused.result(15)
    with Store(observer.path, other.id) as peer:
        assert path.exists() == (winner == "register") == bool(peer.job_worktree(1))


@pytest.mark.parametrize("operation", ["register", "repeat-registration", "reuse"])
def test_registration_and_reuse_allow_peer_writes_without_double_ownership(setup, operation):
    store, job, other, repo, copies = setup
    if operation == "register":
        path = copies / "manual"
        git(repo, "worktree", "add", "-b", "topic", str(path))
        expected = None
    else:
        expected = jobspace.add_worktree(store, job, str(repo), branch="topic")
        path = Path(expected["ref"])

    checks = []
    with Store(store.path, other.id) as peer:
        peer.conn.execute("PRAGMA busy_timeout = 0")

        def runner(cmd):
            if cmd[2] == str(path) and not checks:
                checks.append(peer.create_job("APP-2").id)
                assert not store.conn.in_transaction
                with pytest.raises(jobspace.JobSpaceError, match="зарегистрирована за работой|незавершённой резервацией"):
                    jobspace.register_resource(peer, checks[0], "worktree", str(path))
            return jobspace._run(cmd)

        if operation == "reuse":
            assert not jobspace.add_worktree(store, job, str(repo), branch="topic", runner=runner)["created"]
        else:
            rid = jobspace.register_resource(store, job.id, "worktree", str(path), runner=runner)
            assert expected is None or rid == expected["id"]
        assert checks and peer.get_job(checks[0]).task_key == "APP-2"
        assert peer.job_worktree(checks[0]) is None
    assert store.job_worktree(job.id)["ref"] == str(path)
    assert not store.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()


@pytest.mark.parametrize("operation", ["repeat-registration", "reuse"])
def test_reuse_never_returns_registration_removed_during_validation(setup, monkeypatch, operation):
    store, job, _, repo, _ = setup
    expected = jobspace.add_worktree(store, job, str(repo), branch="topic")
    check = jobspace._checked_worktree

    def validate(*args):
        identity = check(*args)
        with Store(store.path, store.workspace_id) as peer:
            peer.conn.execute("PRAGMA busy_timeout = 0")
            peer.mark_job_resource_removed(expected["id"])
        return identity

    monkeypatch.setattr(jobspace, "_checked_worktree", validate)
    with pytest.raises(jobspace.JobSpaceError, match="Регистрация рабочей копии изменилась"):
        if operation == "reuse":
            jobspace.add_worktree(store, job, str(repo), branch="topic")
        else:
            jobspace.register_resource(store, job.id, "worktree", expected["ref"])
    assert store.job_worktree(job.id) is None and Path(expected["ref"]).is_dir()


def test_failed_manual_validation_releases_the_exact_claim(setup):
    store, job, other, repo, copies = setup
    path = copies / "manual"
    git(repo, "worktree", "add", "-b", "topic", str(path))

    with Store(store.path, other.id) as peer:
        peer.conn.execute("PRAGMA busy_timeout = 0")

        def fail_validation(cmd):
            with pytest.raises(gitops.GitOpError, match="незавершённой резервацией"):
                gitops.worktree_remove(peer, str(path), user_approved=True)
            return 1, "injected validation failure"

        with pytest.raises(jobspace.JobSpaceError, match="Git не подтвердил"):
            jobspace.register_resource(store, job.id, "worktree", str(path), runner=fail_validation)
        assert not peer.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()
        assert store.job_worktree(job.id) is None
        assert jobspace.register_resource(peer, 1, "worktree", str(path)) == peer.job_worktree(1)["id"]
