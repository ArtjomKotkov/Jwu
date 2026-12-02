"""The job owns a single checkout slot, including while Git is outside SQLite."""

import asyncio
import json
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier, Event

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import gitpolicy as gp, jobspace
from jwu.core.store import JobWorktreeConflict, Store


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def env(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    repos = [tmp_path / "repo one", tmp_path / "repo two"]
    for repo in repos:
        repo.mkdir()
        git(repo, "init", "-b", "main")
        git(repo, "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "init")
    with Store(db) as store:
        ws = store.get_workspace_by_slug("work")
        store.add_workspace_path(ws.id, str(repos[0].resolve()))
        root = jobspace.set_jobs_dir(store, ws.id, str(tmp_path / "copies"))
        job = store.create_job("APP-1", "worktree test")
        policy = gp.load(store)
        policy.ops["worktree_create"] = "allow"
        policy.grant_via = ["cli"]
        gp.save(store, policy)
        monkeypatch.setattr(jobspace, "require_space", lambda *args, **kwargs: None)
        monkeypatch.setattr(cli, "_store", lambda: Store(db, ws.id))
        monkeypatch.setattr(mcp, "_store_only", lambda workspace: store)
        monkeypatch.setattr(mcp, "_resolve", lambda workspace: ws)
        yield db, store, job, root, repos


def cli_tree(job, repo, branch="topic", *, approved=False, low_disk_ok=False):
    args = ["job", "worktree", str(job.id), str(repo), "-b", branch, "--json"]
    if approved:
        args.append("--yes")
    if low_disk_ok:
        args.append("--low-disk-ok")
    return CliRunner().invoke(cli.app, args)


def mcp_tree(job, repo, branch="topic", *, approved=False, low_disk_ok=False, workspace="work"):
    return asyncio.run(mcp.jwu_job_worktree(job.id, str(repo), branch=branch, workspace=workspace,
                                           user_approved=approved, low_disk_ok=low_disk_ok))


@pytest.mark.parametrize("first", ["cli", "mcp"])
def test_cli_mcp_share_the_slot_and_return_only_the_exact_copy(env, first):
    _, store, job, root, (repo, other) = env
    store.add_workspace_path(store.workspace_id, str(other.resolve()))
    assert store.job_resources(job.id) == []
    assert store.job_worktree(job.id) is None
    assert not list(root.iterdir())

    def run_cli():
        res = cli_tree(job, repo)
        assert res.exit_code == 0, (res.output, res.exception)
        return json.loads(res.stdout)

    create, repeat = (run_cli, lambda: mcp_tree(job, repo)) if first == "cli" else (lambda: mcp_tree(job, repo), run_cli)
    created, reused = create(), repeat()
    assert created["created"] and not reused["created"]
    assert created["id"] == reused["id"]
    assert created["ref"] == reused["ref"]
    assert len(store.get_job(job.id).records) == 1
    assert len(store.job_resources(job.id)) == 1
    assert len(list(root.iterdir())) == 1
    for different_repo, branch in ((other, "topic"), (repo, "another")):
        failed = cli_tree(job, different_repo, branch)
        assert failed.exit_code == 1 and "другая рабочая копия" in failed.output
        with pytest.raises(ValueError, match="другая рабочая копия"):
            mcp_tree(job, different_repo, branch)
    assert not git(other, "branch", "--list", "topic")
    assert not git(repo, "branch", "--list", "another")


@pytest.mark.parametrize("adapter", ["cli", "mcp"])
@pytest.mark.parametrize("level", ["deny", "ask", "grant", "allow"])
def test_creation_policy_uses_target_branch_and_never_leaves_a_blocked_reservation(env, adapter, level):
    _, store, job, root, (repo, _) = env
    git(repo, "remote", "add", "origin", "https://example.invalid/team/app.git")
    policy = gp.load(store)
    policy.ops["worktree"] = "deny"  # Historical removal policy never authorizes or vetoes creation.
    policy.ops["worktree_create"] = "deny" if level == "allow" else "allow"
    policy.repos.append(gp.Repo(remote="team/app", rules=[
        gp.Rule(name="target branch", branch=["topic"], where="main", ops={"worktree_create": level})]))
    gp.save(store, policy)
    head = git(repo, "rev-parse", "HEAD").strip()
    if level == "grant":
        removal_grant = gp.request_grant(store, remote="team/app", branch="topic", op="worktree", head=head)
        gp.answer_grant(store, removal_grant["id"], allow=True, via="cli")

    def invoke(job, *, approved=False):
        if adapter == "mcp":
            return mcp_tree(job, repo, approved=approved, low_disk_ok=True)
        result = cli_tree(job, repo, approved=approved, low_disk_ok=True)
        data = json.loads(result.stdout)
        assert result.exit_code == (1 if "blocked" in data else 0)
        return data

    first = invoke(job, approved=level in {"deny", "grant"})
    if level != "allow":
        assert first["blocked"] == level and first["op"] == "worktree_create"
        assert first["rule"] == "репозиторий team/app · target branch"
        assert store.job_worktree(job.id) is None
        assert not list(root.iterdir()) and not git(repo, "branch", "--list", "topic")
        assert not store.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()
        if level == "deny":
            return
        if level == "grant":
            # Even an approved grant for removal or for another job is not accepted.
            grant = gp.answer_grant(store, first["grant_id"], allow=True, via="cli")
            other = store.create_job("APP-2")
            wrong = invoke(other, approved=True)
            assert wrong["blocked"] == "grant" and wrong["grant_id"] != first["grant_id"]
            assert store.job_worktree(other.id) is None
            assert not store.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()
            assert grant["head_sha"] == head
            assert store.conn.execute("SELECT status FROM git_grants WHERE id = ?", (removal_grant["id"],)
                                      ).fetchone()[0] == "granted"
        first = invoke(job, approved=level == "ask")

    assert first["created"] and first["meta"]["branch"] == "topic"
    assert store.job_worktree(job.id)["id"] == first["id"]
    assert not store.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()
    assert invoke(job)["created"] is False


def test_creation_mcp_does_not_use_process_workspace_or_foreign_repo(env):
    _, store, job, root, (repo, foreign) = env
    with pytest.raises(ValueError, match="явный workspace"):
        mcp_tree(job, repo, workspace=None)
    with pytest.raises(ValueError, match="не зарегистрирован"):
        mcp_tree(job, foreign)
    assert not list(root.iterdir()) and store.job_worktree(job.id) is None


def test_creation_grant_is_bound_to_the_chosen_start_commit_even_without_general_head_binding(env):
    _, store, job, root, (repo, _) = env
    policy = gp.load(store)
    policy.ops["worktree_create"] = "grant"
    policy.grant_bind = "none"
    gp.save(store, policy)
    old = mcp_tree(job, repo)
    gp.answer_grant(store, old["grant_id"], allow=True, via="cli")
    git(repo, "-c", "user.name=Test", "-c", "user.email=t@t", "commit", "--allow-empty", "-m", "next")
    new = mcp_tree(job, repo)
    assert new["blocked"] == "grant" and new["grant_id"] != old["grant_id"]
    assert store.job_worktree(job.id) is None and not list(root.iterdir())
    assert not store.conn.execute("SELECT 1 FROM job_worktree_reservations").fetchone()


@pytest.mark.parametrize("remote_only", [False, True])
def test_create_preserves_existing_branch_or_origin_tracking(env, remote_only):
    _, store, job, _, (repo, _) = env
    if remote_only:
        git(repo, "remote", "add", "origin", "https://example.invalid/team/app.git")
        git(repo, "update-ref", "refs/remotes/origin/topic", "HEAD")
    else:
        git(repo, "branch", "topic", "HEAD")
    result = mcp_tree(job, repo)
    copy = Path(result["ref"])
    assert git(copy, "branch", "--show-current").strip() == "topic"
    if remote_only:
        assert git(copy, "rev-parse", "--abbrev-ref", "@{upstream}").strip() == "origin/topic"


def test_generic_resource_entries_do_not_bypass_the_slot(env):
    _, store, job, root, (repo, other) = env
    existing, another = root / "existing", root / "another"
    git(repo, "worktree", "add", "-b", "existing", str(existing))
    git(other, "worktree", "add", "-b", "another", str(another))

    def register_cli(path):
        return CliRunner().invoke(cli.app, ["job", "resource", str(job.id), "-k", "worktree", "-r", str(path)])

    def register_mcp(path):
        return asyncio.run(mcp.jwu_job_resource(job.id, "worktree", str(path), workspace="work"))

    assert register_cli(repo).exit_code == 1  # a main checkout is not a linked worktree
    assert register_cli(existing).exit_code == 0
    row = store.job_worktree(job.id)
    assert row["meta"] == {"repo": str(repo.resolve()), "branch": "existing"}
    assert register_mcp(existing)["id"] == row["id"]
    assert register_cli(another).exit_code == 1
    with pytest.raises(ValueError, match="уже есть рабочая копия"):
        register_mcp(another)
    with pytest.raises(JobWorktreeConflict, match="уже есть рабочая копия"):
        store.add_job_resource(job.id, "worktree", str(another), {"repo": str(other), "branch": "another"})
    assert store.add_job_resource(job.id, "worktree", row["ref"], row["meta"]) == row["id"]
    for kind, ref in (("port", "20011"), ("port", "20012"), ("volume", "vol-a"), ("volume", "vol-b")):
        store.add_job_resource(job.id, kind, ref)
    assert [r["kind"] for r in store.job_resources(job.id)] == ["worktree", "port", "port", "volume", "volume"]


def test_generic_mcp_requires_canonical_absolute_refs_and_a_workspace_source(env, monkeypatch):
    _, store, job, root, (repo, foreign) = env
    local_copy, foreign_copy = root / "local", root / "foreign"
    git(repo, "worktree", "add", "-b", "local", str(local_copy))
    git(foreign, "worktree", "add", "-b", "foreign", str(foreign_copy))
    other_ws = store.create_workspace("other", name="Other")
    store.add_workspace_path(other_ws.id, str(foreign.resolve()))
    # The containing directory or registering the linked copy itself is not a source registration.
    store.add_workspace_path(store.workspace_id, str(foreign.parent.resolve()))
    store.add_workspace_path(store.workspace_id, str(foreign_copy))
    monkeypatch.chdir(root)

    def register(kind, ref):
        return asyncio.run(mcp.jwu_job_resource(job.id, kind, ref, workspace="work"))

    alias = root / "alias"
    alias.symlink_to(local_copy, target_is_directory=True)
    for kind in ("path", "worktree"):
        for invalid in ("", "local", "~/local", f"{root}/./local", f"{root}/child/../local", f"{root}/bad\0name", str(alias)):
            with pytest.raises(ValueError, match="канонический абсолютный путь"):
                register(kind, invalid)
    with pytest.raises(ValueError, match="Исходный репозиторий"):
        register("worktree", str(foreign_copy))
    assert not store.job_resources(job.id)
    # A local legacy registration is not authority for another workspace on repeat.
    jobspace.register_resource(store, job.id, "worktree", str(foreign_copy))
    with pytest.raises(ValueError, match="Исходный репозиторий"):
        register("worktree", str(foreign_copy))
    store.mark_job_resource_removed(store.job_worktree(job.id)["id"])
    result = register("worktree", str(local_copy))
    assert result["id"] == store.job_worktree(job.id)["id"]
    assert register("path", str(root / "not-yet-created"))["ok"]


@pytest.mark.parametrize("mutation", ["branch", "missing", "foreign", "symlink", "swapped-gitfile"])
def test_repeat_verifies_git_root_repository_and_branch(env, mutation):
    _, store, job, root, (repo, other) = env
    res = jobspace.add_worktree(store, job, str(repo), branch="topic")
    path = Path(res["ref"])
    if mutation == "branch":
        git(path, "switch", "-c", "different")
    elif mutation == "swapped-gitfile":
        replacement = root / "replacement"
        git(repo, "worktree", "add", "--force", str(replacement), "topic")
        (path / ".git").write_bytes((replacement / ".git").read_bytes())
    else:
        git(repo, "worktree", "remove", str(path))
        if mutation == "foreign":
            git(other, "worktree", "add", "-b", "topic", str(path))
        elif mutation == "symlink":
            replacement = root / "replacement"
            git(repo, "worktree", "add", str(replacement), "topic")
            path.symlink_to(replacement)

    def no_add(cmd):
        assert cmd[3:5] != ["worktree", "add"]
        return jobspace._run(cmd)

    with pytest.raises(jobspace.JobSpaceError, match="копи"):
        jobspace.add_worktree(store, job, str(repo), branch="topic", runner=no_add)
    assert store.job_worktree(job.id)["id"] == res["id"]
    assert len(store.get_job(job.id).records) == 1


def test_bad_base_does_not_reserve_the_slot(env):
    _, store, job, root, (repo, other) = env
    with pytest.raises(jobspace.JobSpaceError, match="Не найдена база"):
        jobspace.add_worktree(store, job, str(repo), branch="topic", base="nonexistent")
    assert not list(root.iterdir())
    assert store.job_worktree(job.id) is None
    assert jobspace.add_worktree(store, job, str(other), branch="topic")["created"]


@pytest.mark.parametrize("same_repo", [False, True])
def test_with_separate_connections_only_one_contender_reaches_git(env, same_repo):
    db, observer, job, root, (repo, other) = env
    both_preflighted = Barrier(2)
    lost = Event()
    attempts = []

    def request(source):
        with Store(db, observer.workspace_id) as store:
            reserve = store.reserve_job_worktree

            def synced_reserve(*args):
                both_preflighted.wait(timeout=10)
                return reserve(*args)

            store.reserve_job_worktree = synced_reserve

            def run(cmd):
                if cmd[3:5] == ["worktree", "add"]:
                    attempts.append(source)
                    assert lost.wait(timeout=10)
                return jobspace._run(cmd)

            try:
                return jobspace.add_worktree(store, job, str(source), runner=run)
            except jobspace.JobSpaceError as exc:
                assert "зарезервирована" in str(exc)
                with pytest.raises(JobWorktreeConflict, match="зарезервирована"):
                    store.add_job_resource(job.id, "worktree", str(root / "bypass"))
                lost.set()
                return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(request, [repo, repo if same_repo else other]))
    assert len(attempts) == len([r for r in outcomes if r is not None]) == 1
    assert len(observer.job_resources(job.id)) == len(list(root.iterdir())) == 1
    assert len(observer.get_job(job.id).records) == 1
    assert len(git(repo, "worktree", "list").splitlines()) + len(git(other, "worktree", "list").splitlines()) == 3


@pytest.mark.parametrize("failure", ["git", "resource", "journal"])
def test_failure_after_git_keeps_the_slot_after_reopening_db(env, failure):
    db, store, job, root, (repo, other) = env
    if failure != "git":
        table = "job_resources" if failure == "resource" else "job_records"
        store.conn.execute(f"CREATE TEMP TRIGGER fail_finish AFTER INSERT ON {table} "
                           "BEGIN SELECT RAISE(FAIL, 'forced failure'); END")

    def run(cmd):
        ret = jobspace._run(cmd)
        if failure == "git" and cmd[3:5] == ["worktree", "add"]:
            assert ret[0] == 0
            return 1, "failed after checkout"
        return ret

    with pytest.raises(jobspace.JobSpaceError, match="[Рр]езервация.*сохранена"):
        jobspace.add_worktree(store, job, str(repo), branch="topic", runner=run)
    assert len(list(root.iterdir())) == 1
    assert len(git(repo, "worktree", "list").splitlines()) == 2
    with Store(db, store.workspace_id) as observer:
        assert observer.job_resources(job.id) == []
        assert observer.get_job(job.id).records == []
        for candidate in (repo, other):
            with pytest.raises(jobspace.JobSpaceError, match="зарезервирована"):
                jobspace.add_worktree(observer, job, str(candidate), branch="topic")
        with pytest.raises(JobWorktreeConflict, match="зарезервирована"):
            observer.add_job_resource(job.id, "worktree", str(root / "bypass"))
        assert observer.add_job_resource(job.id, "port", "20001")
    assert len(git(other, "worktree", "list").splitlines()) == 1


@pytest.mark.parametrize("legacy_refs", ["different", "same", "missing-meta"])
def test_migration_preserves_legacy_rows_and_refuses_to_select_one(env, legacy_refs):
    db, store, job, root, (repo, other) = env
    store.conn.executescript("DROP TRIGGER job_worktree_slot_insert; DROP TRIGGER job_worktree_slot_update; "
                             "DROP TABLE job_worktree_reservations;")
    store.set_meta("schema_version", "16")
    ref = str(root / jobspace.worktree_name(repo, job))
    refs = [ref] if legacy_refs == "missing-meta" else [ref, ref if legacy_refs == "same" else str(root / "other")]
    meta = {} if legacy_refs == "missing-meta" else {"repo": str(repo.resolve()), "branch": "topic"}
    for path in refs:
        store.conn.execute("INSERT INTO job_resources (workspace_id, job_id, kind, ref, meta, created_at) "
                           "VALUES (?, ?, 'worktree', ?, ?, 'old')", (store.workspace_id, job.uid, path, json.dumps(meta)))
    store.conn.commit()
    before = store.job_resources(job.id)
    with Store(db, store.workspace_id) as migrated:
        assert migrated.job_resources(job.id) == before
        with pytest.raises(jobspace.JobSpaceError, match="ручная сверка"):
            jobspace.add_worktree(migrated, job, str(repo), branch="topic")
        with pytest.raises(jobspace.JobSpaceError, match="ручная сверка"):
            jobspace._job_worktree(migrated, job, repo=ref)
        with pytest.raises(JobWorktreeConflict, match="ручная сверка"):
            migrated.add_job_resource(job.id, "worktree", ref, meta)
        with pytest.raises(sqlite3.IntegrityError, match="slot occupied"):
            with migrated.conn:
                migrated.conn.execute("INSERT INTO job_resources (workspace_id, job_id, kind, ref, created_at) "
                                      "VALUES (?, ?, 'worktree', ?, 'new')", (store.workspace_id, job.uid, str(other)))
        assert not list(root.iterdir())
        assert migrated.job_resources(job.id) == before


def test_removed_rows_do_not_consume_the_slot_and_same_job_number_is_scoped(env):
    db, store, job, root, (repo, other) = env
    first = jobspace.add_worktree(store, job, str(repo), branch="topic")
    git(repo, "worktree", "remove", first["ref"])
    store.mark_job_resource_removed(first["id"])
    assert store.job_worktree(job.id) is None
    second = jobspace.add_worktree(store, job, str(other), branch="different")
    assert second["id"] != first["id"]
    assert len(store.job_resources(job.id, include_removed=True)) == 2
    with pytest.raises(sqlite3.IntegrityError, match="slot occupied"):
        with store.conn:
            store.conn.execute("UPDATE job_resources SET removed_at = '' WHERE id = ?", (first["id"],))

    ws = store.create_workspace("separate", name="separate")
    with Store(db, ws.id) as separate:
        jobspace.set_jobs_dir(separate, ws.id, str(root))
        distinct = separate.create_job("APP-1", "same number")
        assert distinct.id == job.id and distinct.uid != job.uid
        assert jobspace.add_worktree(separate, distinct, str(repo), branch="separate", user_approved=True)["created"]
