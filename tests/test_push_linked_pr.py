"""Publish the reviewed commit to the existing Bitbucket PR source only."""
import asyncio
import json
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu import mcp_server as mcp
from jwu.core import bitbucket, gitops, gitpolicy, jobspace, workspaces
from jwu.core.store import Store
from tests.test_job_push import env, git, _commit


@pytest.fixture
def linked(env, monkeypatch):
    store, job, repo, remote = env
    monkeypatch.setenv("JWU_DB_PATH", store.path)
    store.set_meta(workspaces.LEGACY_MIGRATED_META, "1")
    store.update_workspace(store.workspace_id, provider="jira", bitbucket_enabled=True)
    store.set_workspace_secret(store.workspace_id, "bitbucket.token", "test-token")
    branch = "review/source"
    git("push", "origin", f"HEAD:{branch}", cwd=repo)
    monkeypatch.setattr(jobspace, "require_space", lambda *a, **k: None)
    wt = Path(jobspace.add_worktree(store, job, str(repo), branch="job-local", base="develop", user_approved=True)["ref"])
    _commit(wt, "change")
    project, slug = gitpolicy.remote_slug(str(remote)).split("/")
    store.link_job_pr(job.id, 7, project="TARGET", repo="dest")
    raw = {"id": 7, "state": "OPEN", "fromRef": {"id": f"refs/heads/{branch}", "repository": {
        "project": {"key": project}, "slug": slug, "links": {"clone": [{"href": str(remote)}]}}}}
    clone_urls = [str(remote)]
    def live(project, repo, pr_id):
        assert (project, repo, pr_id) == ("TARGET", "dest", 7)
        return raw
    monkeypatch.setattr(mcp, "_builds_svc", lambda ws: SimpleNamespace(bitbucket=SimpleNamespace(pr_raw=live, clone_urls=lambda p, r: clone_urls)))

    class FakeBitbucket:
        def __init__(self, _url, token):
            assert token == "test-token"

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            pass

        pr_raw = staticmethod(live)
        clone_urls = staticmethod(lambda p, r: clone_urls)

    monkeypatch.setattr(bitbucket, "BitbucketClient", FakeBitbucket)

    def call(**kwargs):
        with monkeypatch.context() as push:
            push.setattr(mcp, "_store_only", lambda ws: store)
            push.setattr(mcp, "_resolve", lambda ws: store.get_workspace(store.workspace_id))
            return asyncio.run(mcp.jwu_git_push(job_id=job.id, pr_id=7, **kwargs))
    return call, wt, remote, raw, store


def test_publishes_only_pr_source_and_fresh_preview_is_noop(linked):
    call, wt, remote, _, _ = linked
    plan = call(dry_run=True)
    assert plan["branch"] == "review/source" and plan["work_branch"] == "job-local"
    assert plan["expected_head"] == git("rev-parse", "HEAD", cwd=wt).strip()
    assert plan["expected_remote_sha"] == git("rev-parse", "review/source", cwd=remote).strip()
    result = call(user_approved=True, **approved(plan))
    assert result["pushed"] and git("rev-parse", "review/source", cwd=remote).strip() == plan["expected_head"]
    assert git("for-each-ref", "--format=%(refname:short)", "refs/heads", cwd=remote).splitlines() == ["develop", "review/source"]
    assert not call(**approved(plan))["pushed"]  # identical retry is a no-op
    plan = call(dry_run=True)
    assert not call(**approved(plan))["pushed"]


def approved(plan):
    return {k: plan[k] for k in ("expected_head", "expected_remote_sha", "expected_destination")}


def rebind(wt, store, **kwargs):
    job = store.get_job(1)
    return asyncio.run(mcp.jwu_job_worktree_rebind(job.id, str(wt), "review/source", "work", **kwargs))


def rebind_approved(plan):
    return dict(dry_run=False, user_approved=True, expected_branch=plan["old_branch"],
                expected_head=plan["head"], expected_state=plan["expected_state"],
                **{k: plan[k] for k in ("pr_id", "pr_project", "pr_repo") if k in plan})


def test_rebind_preserves_worktree_and_enables_guarded_pr_preview(linked):
    call, wt, remote, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    with pytest.raises(ValueError, match="ветка не совпадает"):
        call(dry_run=True)
    plan = rebind(wt, store)
    before = store.job_resources(plan["job_id"])
    assert plan["old_branch"] == "job-local" and not plan["changed"]
    assert before[0]["meta"]["branch"] == "job-local"
    assert not plan["dirty"]
    for opts in ({"user_approved": False}, {"expected_branch": "stale"}, {"expected_head": plan["head"][:12]},
                 {"expected_state": ""}):
        with pytest.raises(ValueError, match="превью"):
            rebind(wt, store, **{**rebind_approved(plan), **opts})
    assert store.job_resources(plan["job_id"]) == before
    assert rebind(wt, store, **rebind_approved(plan))["changed"]
    after = store.job_resources(plan["job_id"])
    assert after == [{**before[0], "meta": {**before[0]["meta"], "branch": "review/source"}}]
    assert (wt / "change").read_text() == "change"
    assert git("rev-parse", "HEAD", cwd=wt).strip() == plan["head"]
    push = call(dry_run=True)
    assert push["expected_remote_sha"] != plan["head"] and not push["pushed"]
    assert git("rev-parse", "review/source", cwd=remote).strip() == push["expected_remote_sha"]


def test_rebind_refuses_wrong_branch_and_dirty_checkout_without_verified_pr(linked):
    _, wt, _, _, store = linked
    with pytest.raises(ValueError, match="ветка или HEAD"):
        rebind(wt, store)
    git("switch", "-c", "review/source", cwd=wt)
    (wt / "untracked").touch()
    with pytest.raises(ValueError, match="связанный открытый Bitbucket PR"):
        rebind(wt, store)


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_rebind_refuses_hidden_tracked_change_without_pr(linked, flag):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    plan = rebind(wt, store)
    resources, records = store.job_resources(1), store.get_job(1).records

    git("update-index", flag, "a.txt", cwd=wt)
    (wt / "a.txt").write_text("hidden local change")
    assert git("--no-optional-locks", "status", "--porcelain", cwd=wt) == ""
    for options in ({}, rebind_approved(plan)):
        with pytest.raises(ValueError, match="скрывающие флаги индекса"):
            rebind(wt, store, **options)

    assert store.job_resources(1) == resources and store.get_job(1).records == records
    assert (wt / "a.txt").read_text() == "hidden local change"


def test_rebind_detects_differently_cased_untracked_name_with_ignorecase(linked):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    git("config", "core.ignoreCase", "true", cwd=wt)
    plan = rebind(wt, store)
    resources, records = store.job_resources(1), store.get_job(1).records

    tracked, variant = wt / "a.txt", wt / "A.TXT"
    if variant.exists():
        # A case-insensitive volume cannot hold both spellings, but Git's
        # ignoreCase still conceals the differently spelled directory entry.
        tracked.rename(wt / "intermediate")
        (wt / "intermediate").rename(variant)
    else:
        variant.write_text("separate untracked data")
    assert git("--no-optional-locks", "status", "--porcelain", cwd=wt) == ""
    with pytest.raises(ValueError, match="связанный открытый Bitbucket PR"):
        rebind(wt, store)
    with pytest.raises(ValueError, match="превью|связанный открытый Bitbucket PR"):
        rebind(wt, store, **rebind_approved(plan))
    dirty = rebind(wt, store, pr_id=7)
    assert dirty["dirty"] and dirty["untracked"] == 1
    assert store.job_resources(1) == resources and store.get_job(1).records == records
    assert variant.name in {entry.name for entry in wt.iterdir()}


def test_rebind_refuses_nested_unregistered_path_even_with_valid_pr(linked):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    with pytest.raises(ValueError, match="зарегистрированная рабочая копия"):
        rebind(wt / "scratch", store, pr_id=7)


@pytest.mark.parametrize("dirty", [False, True])
def test_rebind_respects_policy_deny(linked, dirty):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    if dirty:
        (wt / "untracked").touch()
    plan = rebind(wt, store, pr_id=7 if dirty else None)
    policy = gitpolicy.ensure(store)
    policy.rules.insert(0, gitpolicy.Rule(name="protect", branch=["review/source"], ops={"worktree": "deny"}))
    gitpolicy.save(store, policy)
    res = rebind(wt, store, **rebind_approved(plan))
    assert res["blocked"] == "deny"
    assert store.job_resources(plan["job_id"])[0]["meta"]["branch"] == "job-local"


def test_dirty_rebind_needs_worktree_grant_when_configured(linked, monkeypatch):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    event_loop_thread = threading.get_ident()
    notified = []

    def notify(own, request):
        assert threading.get_ident() != event_loop_thread and own is not store
        assert own.get_workspace(own.workspace_id).slug == "work"
        notified.append(request["id"])
        return True

    monkeypatch.setattr(mcp, "_grant_notify", notify)
    policy = gitpolicy.ensure(store)
    policy.grant_via.append("telegram")
    policy.rules.insert(0, gitpolicy.Rule(name="protected", branch=["review/source"], ops={"worktree": "grant"}))
    gitpolicy.save(store, policy)
    plan = rebind(wt, store, pr_id=7)
    res = rebind(wt, store, **rebind_approved(plan))
    assert res["blocked"] == "grant"
    assert notified == [res["grant_id"]]
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"
    gitpolicy.answer_grant(store, res["grant_id"], allow=True, via="cli")
    assert rebind(wt, store, **rebind_approved(plan))["changed"]


def test_rebind_refuses_job_closed_after_preview(linked, monkeypatch):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    plan = rebind(wt, store)
    original = gitops.gate

    def close_after_gate(ctx, *args, **kwargs):
        decision = original(ctx, *args, **kwargs)
        ctx.store.set_job_status(plan["job_id"], "done")
        return decision

    monkeypatch.setattr(gitops, "gate", close_after_gate)
    with pytest.raises(ValueError, match="Запись рабочей копии изменилась"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(plan["job_id"])[0]["meta"]["branch"] == "job-local"


def dirty_checkout(wt):
    git("switch", "-c", "review/source", cwd=wt)
    (wt / "a.txt").write_bytes(b"staged\0\r\n")
    git("add", "a.txt", cwd=wt)
    (wt / "a.txt").write_bytes(b"unstaged\0\n")
    (wt / "scratch").mkdir()
    for n in range(45):
        (wt / "scratch" / f"file {n:02}.raw").write_bytes(bytes([n, 0, 255]))


def test_rebind_dirty_preserves_files_index_refs_and_config(linked):
    _, wt, remote, _, store = linked
    dirty_checkout(wt)
    gd = Path(git("rev-parse", "--absolute-git-dir", cwd=wt).strip())
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=wt).strip())
    (common / "info" / "exclude").write_text("ignored.local\n")
    (wt / "ignored.local").write_bytes(b"ignored\0")

    def git_state():
        return {
            "index": (gd / "index").read_bytes(),
            "config": (common / "config").read_bytes(),
            "files": {str(p.relative_to(wt)): p.read_bytes() for p in wt.rglob("*") if p.is_file()},
            "refs": git("show-ref", cwd=wt),
            "remote": git("show-ref", cwd=remote),
            "status": git("--no-optional-locks", "status", "--porcelain", "--untracked-files=all", cwd=wt),
        }

    before = git_state()
    resources_before = store.job_resources(1)
    assert not gitpolicy.has_policy(store, store.workspace_id)
    plan = rebind(wt, store, pr_id=7)
    assert plan["dirty"] and (plan["staged"], plan["unstaged"], plan["untracked"]) == (1, 1, 45)
    assert plan["source_repo"] == gitpolicy.remote_slug(str(remote))
    assert plan["head"] == git("rev-parse", "HEAD", cwd=wt).strip()
    assert not gitpolicy.has_policy(store, store.workspace_id)
    assert store.job_resources(1) == resources_before and git_state() == before
    assert rebind(wt, store, **rebind_approved(plan))["changed"]
    assert store.job_resources(1) == [{**resources_before[0], "meta": {
        **resources_before[0]["meta"], "branch": "review/source"}}]
    assert not gitpolicy.has_policy(store, store.workspace_id)
    assert git_state() == before


@pytest.mark.parametrize("change", ["contents", "index", "untracked", "head", "branch", "operation", "clean"])
def test_rebind_refuses_changed_checkout_after_preview(linked, change):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    if change == "contents":
        (wt / "a.txt").write_bytes(b"different unstaged content\n")
    elif change == "index":
        path = wt / "a.txt"
        unstaged = path.read_bytes()
        path.write_bytes(b"different staged content\n")
        git("add", "a.txt", cwd=wt)
        path.write_bytes(unstaged)
    elif change == "untracked":
        (wt / "scratch" / "file 44.raw").write_bytes(b"new")
    elif change == "head":
        git("commit", "--allow-empty", "-m", "changed", cwd=wt)
    elif change == "branch":
        git("switch", "-c", "different", cwd=wt)
    elif change == "operation":
        (Path(git("rev-parse", "--absolute-git-dir", cwd=wt).strip()) / "sequencer").mkdir()
    else:
        git("add", "-A", cwd=wt)
        git("commit", "-m", "clean", cwd=wt)
        git("reset", "--hard", plan["head"], cwd=wt)
    with pytest.raises(ValueError, match="превью|операция Git"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"


def test_rebind_refuses_content_race_after_policy(linked, monkeypatch):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    original = gitops.gate

    def race(*args, **kwargs):
        decision = original(*args, **kwargs)
        (wt / "scratch" / "file 00.raw").write_bytes(b"changed after gate")
        return decision

    monkeypatch.setattr(gitops, "gate", race)
    with pytest.raises(ValueError, match="Состояние копии изменилось"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"


def test_rebind_refuses_unstable_snapshot_during_final_file_read(linked, monkeypatch):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    resources, records = store.job_resources(1), store.get_job(1).records
    original_gate, original_file = gitops.gate, gitops._rebind_file
    after_gate = False

    def gate(*args, **kwargs):
        nonlocal after_gate
        decision = original_gate(*args, **kwargs)
        after_gate = True
        return decision

    def read(root, name, scan, **kwargs):
        stamp = original_file(root, name, scan, **kwargs)
        if after_gate and name == "scratch/file 00.raw" and kwargs.get("content", True):
            (Path(root) / name).write_bytes(b"changed during final snapshot")
        return stamp

    monkeypatch.setattr(gitops, "gate", gate)
    monkeypatch.setattr(gitops, "_rebind_file", read)
    with pytest.raises(ValueError, match="Состояние копии изменилось во время проверки"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1) == resources and store.get_job(1).records == records


@pytest.mark.parametrize(("limit", "value", "message"), [
    ("_REBIND_FILE_BYTES", 20, "лимит размера изменённых файлов"),
    ("_REBIND_CHANGED_PATHS", 10, "лимит числа изменённых путей"),
    ("_REBIND_GIT_BYTES", 1200, "лимит вывода Git"),
    ("_REBIND_SCAN_SECONDS", 0, "лимит времени"),
])
def test_rebind_refuses_snapshot_over_budget(linked, monkeypatch, limit, value, message):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    resources, records = store.job_resources(1), store.get_job(1).records
    monkeypatch.setattr(gitops, limit, value)
    with pytest.raises(ValueError, match=message):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1) == resources and store.get_job(1).records == records


def test_rebind_scan_times_out_a_silent_subprocess(monkeypatch):
    monkeypatch.setattr(gitops, "_REBIND_SCAN_SECONDS", 0.1)
    with pytest.raises(gitops.GitOpError, match="лимит времени"):
        gitops._RebindScan().git([sys.executable, "-c", "import time; time.sleep(5)"])


@pytest.mark.parametrize("driver,scope", [
    ("clean", "local"), ("process", "include"), ("clean", "environment"), ("clean", "config_override"),
])
def test_rebind_refuses_external_filters_before_status(linked, monkeypatch, driver, scope):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    (wt / ".gitattributes").write_text("a.txt filter=probe\n")
    git("add", ".gitattributes", cwd=wt)
    (wt / "a.txt").write_text("material for the clean filter")
    resources, records = store.job_resources(1), store.get_job(1).records
    marker = wt / "filter-ran"
    command = "touch filter-ran; cat"
    if scope in ("local", "config_override"):
        git("config", f"filter.probe.{driver}", command, cwd=wt)
        if scope == "config_override":
            monkeypatch.setenv("GIT_CONFIG", "/dev/null")
    elif scope == "include":
        included = wt.parent / "filter.config"
        git("config", "--file", str(included), f"filter.probe.{driver}", command, cwd=wt)
        git("config", "include.path", str(included), cwd=wt)
    else:
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", f"filter.probe.{driver}")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", command)

    scan_git = gitops._RebindScan.git

    def no_status(scan, cmd):
        assert "status" not in cmd
        return scan_git(scan, cmd)

    monkeypatch.setattr(gitops._RebindScan, "git", no_status)
    with pytest.raises(ValueError, match="внешний clean/process-фильтр"):
        rebind(wt, store, pr_id=7)
    assert not marker.exists()
    assert store.job_resources(1) == resources and store.get_job(1).records == records


@pytest.mark.parametrize("change", ["head", "branch"])
def test_rebind_rechecks_refs_after_final_snapshot(linked, monkeypatch, change):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    git("branch", "competing", cwd=wt)  # Same commit: the symbolic HEAD itself matters.
    plan = rebind(wt, store)
    resources, records = store.job_resources(1), store.get_job(1).records
    original = gitops._rebind_snapshot
    snapshots = 0

    def race(*args, **kwargs):
        nonlocal snapshots
        snapshot = original(*args, **kwargs)
        snapshots += 1
        if snapshots == 2:
            if change == "branch":
                git("symbolic-ref", "HEAD", "refs/heads/competing", cwd=wt)
            else:
                git("update-ref", "refs/heads/review/source", "HEAD^", cwd=wt)
        return snapshot

    monkeypatch.setattr(gitops, "_rebind_snapshot", race)
    with pytest.raises(ValueError, match="ветка или HEAD"):
        rebind(wt, store, **rebind_approved(plan))
    assert snapshots == 2
    assert store.job_resources(1) == resources and store.get_job(1).records == records


def test_rebind_holds_git_locks_through_commit(linked, monkeypatch):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    git("branch", "competing", cwd=wt)
    plan = rebind(wt, store)
    gd = Path(git("rev-parse", "--absolute-git-dir", cwd=wt).strip())
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=wt).strip())
    lock_paths = (gd / "locked", gd / "index.lock", gd / "HEAD.lock", common / "refs/heads/review/source.lock")
    original = Store.rebind_job_worktree
    commits = []

    def transaction(own, *args, **kwargs):
        def at_sql(sql):
            if sql == "COMMIT":
                commits.append(all(p.exists() for p in lock_paths))

        own.conn.set_trace_callback(at_sql)
        try:
            for command, marker in (
                (["symbolic-ref", "HEAD", "refs/heads/competing"], "HEAD.lock"),
                (["update-ref", "refs/heads/review/source", "HEAD^"], "source.lock"),
                (["update-index", "--assume-unchanged", "a.txt"], "index.lock"),
                (["worktree", "move", str(wt), str(wt.parent / "elsewhere")], "locked"),
            ):
                proc = subprocess.run(["git", "-C", str(wt), *command], capture_output=True, text=True, timeout=5)
                assert proc.returncode and marker in proc.stderr
            return original(own, *args, **kwargs)
        finally:
            own.conn.set_trace_callback(None)

    monkeypatch.setattr(Store, "rebind_job_worktree", transaction)
    assert rebind(wt, store, **rebind_approved(plan))["changed"]
    assert commits == [True]
    assert not any(p.exists() for p in lock_paths)
    assert git("rev-parse", "HEAD", cwd=wt).strip() == plan["head"]


def test_rebind_fails_closed_when_final_sqlite_writer_is_busy(linked, monkeypatch):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    plan = rebind(wt, store)
    resources, records = store.job_resources(1), store.get_job(1).records
    original = Store.rebind_job_worktree

    def busy(own, *args, **kwargs):
        own.conn.execute("PRAGMA busy_timeout = 200")
        with closing(sqlite3.connect(own.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            try:
                return original(own, *args, **kwargs)
            finally:
                assert own.conn.execute("PRAGMA busy_timeout").fetchone()[0] == 200
                assert not own.conn.in_transaction

    with monkeypatch.context() as patch:
        patch.setattr(Store, "rebind_job_worktree", busy)
        with pytest.raises(ValueError, match="База Jwu занята"):
            rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1) == resources and store.get_job(1).records == records
    assert rebind(wt, store, **rebind_approved(plan))["changed"]  # Git locks were released on refusal.


def test_mcp_rebind_keeps_another_workspace_responsive(linked, monkeypatch):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    (wt / "untracked").touch()
    other_ws = store.create_workspace("other")
    owner_thread = threading.get_ident()
    opened, closed, closed_stores = [], [], []
    original_close = Store.close

    def close(own):
        original_close(own)
        if own in opened:
            closed_stores.append(own)

    monkeypatch.setattr(Store, "close", close)
    original_context = gitops.context
    client = bitbucket.BitbucketClient

    def context(own, *args, **kwargs):
        assert own is not store and threading.get_ident() != owner_thread
        opened.append(own)
        return original_context(own, *args, **kwargs)

    monkeypatch.setattr(gitops, "context", context)

    async def concurrent_tools():
        loop = asyncio.get_running_loop()
        network_started = asyncio.Event()
        resume = threading.Event()

        class SlowBitbucket(client):
            def __enter__(self):
                self.thread = threading.get_ident()
                return self

            def pr_raw(self, *args):
                assert threading.get_ident() == self.thread != owner_thread
                loop.call_soon_threadsafe(network_started.set)
                assert resume.wait(5), "MCP could not serve a second workspace during Bitbucket I/O"
                return super().pr_raw(*args)

            def __exit__(self, *_exc):
                closed.append(threading.get_ident() == self.thread)

        monkeypatch.setattr(bitbucket, "BitbucketClient", SlowBitbucket)
        pending = asyncio.create_task(mcp.mcp.call_tool("jwu_job_worktree_rebind", {
            "job_id": 1, "path": str(wt), "branch": "review/source", "workspace": "work", "pr_id": 7,
        }))
        try:
            await asyncio.wait_for(network_started.wait(), timeout=4)
            assert not pending.done()
            jobs = await asyncio.wait_for(mcp.jwu_jobs(workspace="other"), timeout=1)
            assert [job["title"] for job in jobs] == ["Independent workspace"]
            assert not pending.done()
        finally:
            resume.set()
            response = await pending
        content = response[0] if isinstance(response, tuple) else response
        result = json.loads(content[0].text)
        assert result["workspace"] == "work" and result["dirty"] and not result["changed"]

    with Store(store.path, other_ws.id) as other:
        other.create_job("APP-2", "Independent workspace")
        monkeypatch.setattr(mcp, "_base_store", store)
        monkeypatch.setattr(mcp, "_stores", {other_ws.id: other})
        asyncio.run(concurrent_tools())

    assert closed == [True] and len(opened) == 1
    assert closed_stores == opened
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"


def test_rebind_final_git_and_file_scans_do_not_hold_db_write_lock(linked, monkeypatch):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    original_gate, original_git, original_file = gitops.gate, gitops._RebindScan.git, gitops._rebind_file
    original_pr = bitbucket.BitbucketClient.pr_raw
    after_gate = False
    checked = set()

    def gate(*args, **kwargs):
        nonlocal after_gate
        decision = original_gate(*args, **kwargs)
        after_gate = True
        return decision

    def probe_lock(kind):
        if after_gate and kind not in checked:
            other = sqlite3.connect(store.path, timeout=0)
            try:
                other.execute("BEGIN IMMEDIATE")
                other.rollback()
            finally:
                other.close()
            checked.add(kind)

    def scan_git(scan, cmd):
        if "status" in cmd:
            probe_lock("git status")
        return original_git(scan, cmd)

    def read(*args, **kwargs):
        probe_lock("file hashing")
        return original_file(*args, **kwargs)

    def pr(*args):
        probe_lock("Bitbucket")
        return original_pr(*args)

    monkeypatch.setattr(gitops, "gate", gate)
    monkeypatch.setattr(gitops._RebindScan, "git", scan_git)
    monkeypatch.setattr(gitops, "_rebind_file", read)
    monkeypatch.setattr(bitbucket.BitbucketClient, "pr_raw", staticmethod(pr))
    assert rebind(wt, store, **rebind_approved(plan))["changed"]
    assert checked == {"git status", "file hashing", "Bitbucket"}


@pytest.mark.parametrize("change", ["resource", "pr_link"])
def test_rebind_refuses_db_changes_after_final_snapshot(linked, monkeypatch, change):
    _, wt, _, _, store = linked
    dirty_checkout(wt)
    plan = rebind(wt, store, pr_id=7)
    original = Store.rebind_job_worktree
    records = store.get_job(1).records
    resource = store.job_resources(1)[0]
    job_uid = store.job_uid(1)
    expected_branch = "competing-branch" if change == "resource" else "job-local"

    def rebind_with_concurrent_change(own, *args, **kwargs):
        with closing(sqlite3.connect(own.path)) as other, other:
            if change == "resource":
                meta = json.dumps({**resource["meta"], "branch": expected_branch})
                other.execute("UPDATE job_resources SET meta = ? WHERE id = ?", (meta, resource["id"]))
            else:
                other.execute("DELETE FROM job_prs WHERE job_id = ? AND pr_id = 7", (job_uid,))
        return original(own, *args, **kwargs)

    monkeypatch.setattr(Store, "rebind_job_worktree", rebind_with_concurrent_change)
    with pytest.raises(ValueError, match="Запись рабочей копии изменилась"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1)[0]["meta"]["branch"] == expected_branch
    assert store.get_job(1).records == records


@pytest.mark.parametrize("when", ["insert", "ignore", "after_insert"])
def test_rebind_rolls_back_failed_journal_write_and_retry_does_not_duplicate(linked, when):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    plan = rebind(wt, store)
    resources, job = store.job_resources(1), store.get_job(1)
    if when == "after_insert":
        store.conn.execute("""
            CREATE TRIGGER rebind_journal_failure BEFORE UPDATE OF updated_at ON jobs
            WHEN EXISTS (SELECT 1 FROM job_records WHERE job_id = NEW.id AND text LIKE 'git: перепривязал%')
            BEGIN SELECT RAISE(FAIL, 'forced failure after insert'); END
        """)
    else:
        failure = "IGNORE" if when == "ignore" else "FAIL, 'forced insert failure'"
        store.conn.execute(f"""
            CREATE TRIGGER rebind_journal_failure BEFORE INSERT ON job_records
            WHEN NEW.text LIKE 'git: перепривязал%'
            BEGIN SELECT RAISE({failure}); END
        """)

    with pytest.raises(ValueError, match="Не удалось сохранить перепривязку и запись в журнале"):
        rebind(wt, store, **rebind_approved(plan))
    assert not store.conn.in_transaction
    assert store.job_resources(1) == resources
    assert store.get_job(1).records == job.records and store.get_job(1).updated_at == job.updated_at

    store.conn.execute("DROP TRIGGER rebind_journal_failure")
    assert rebind(wt, store, **rebind_approved(plan))["changed"]
    recorded = store.get_job(1).records
    added = [r for r in recorded if r not in job.records]
    assert len(added) == 1 and "job-local → review/source" in added[0].text
    assert store.job_resources(1)[0]["meta"]["branch"] == "review/source"
    assert not rebind(wt, store, **rebind_approved(plan))["changed"]
    assert store.get_job(1).records == recorded


def test_rebind_refuses_live_pr_race_after_policy(linked, monkeypatch):
    _, wt, _, raw, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    # First porcelain record starts with a space (unstaged-only).
    (wt / "a.txt").write_text("unstaged only")
    raw["fromRef"]["latestCommit"] = "a" * 40
    plan = rebind(wt, store, pr_id=7)
    assert plan["unstaged"] == 1 and plan["staged"] == 0
    original = gitops.gate

    def race(*args, **kwargs):
        decision = original(*args, **kwargs)
        raw["fromRef"]["latestCommit"] = "b" * 40
        return decision

    monkeypatch.setattr(gitops, "gate", race)
    with pytest.raises(ValueError, match="Состояние PR изменилось|состояние PR изменилось"):
        rebind(wt, store, **rebind_approved(plan))
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"


@pytest.mark.parametrize("change", ["missing", "ambiguous", "branch", "project", "address", "state", "id", "unavailable"])
def test_rebind_dirty_fails_closed_for_wrong_or_unavailable_pr(linked, monkeypatch, change):
    _, wt, _, raw, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    (wt / "untracked").touch()
    opts = {"pr_id": 7}
    if change == "missing":
        opts["pr_id"] = 8
    elif change == "ambiguous":
        store.link_job_pr(1, 7, project="OTHER", repo="dest")
    elif change == "branch":
        raw["fromRef"]["id"] = "refs/heads/develop"
    elif change == "project":
        raw["fromRef"]["repository"]["project"]["key"] = "OTHER"
    elif change == "address":
        repository = raw["fromRef"]["repository"]
        repository["links"]["clone"][0]["href"] = (
            f"https://example.invalid/scm/{repository['project']['key']}/{repository['slug']}.git")
    elif change == "state":
        raw["state"] = "MERGED"
    elif change == "id":
        raw["id"] = 8
    else:
        def unavailable(_):
            raise RuntimeError("offline")
        monkeypatch.setattr(bitbucket.BitbucketClient, "pr_raw", staticmethod(unavailable))
    with pytest.raises(ValueError, match="PR|Bitbucket"):
        rebind(wt, store, **opts)
    assert store.job_resources(1)[0]["meta"]["branch"] == "job-local"


def test_rebind_dirty_refuses_unmerged_index_without_operation_marker(linked):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    blob = git("rev-parse", "HEAD:a.txt", cwd=wt).strip()
    subprocess.run(["git", "update-index", "--index-info"], cwd=wt, check=True, text=True,
                   input=f"0 {'0' * len(blob)}\ta.txt\n100644 {blob} 1\ta.txt\n100644 {blob} 2\ta.txt\n")
    with pytest.raises(ValueError, match="конфликты Git"):
        rebind(wt, store, pr_id=7)


def test_rebind_dirty_cli_passes_proof_and_preview_to_apply(linked, monkeypatch):
    from typer.testing import CliRunner

    from jwu.cli import main as cli

    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    (wt / "untracked").touch()
    monkeypatch.setattr(cli, "_store", lambda: nullcontext(store))
    original_workspace = store.get_workspace
    monkeypatch.setattr(store, "get_workspace", lambda ws: original_workspace(ws) if ws != store.workspace_id else
                        SimpleNamespace(provider="jira", prs_enabled=True))
    monkeypatch.setattr(cli.Service, "builds_for_workspace", lambda ws: nullcontext(mcp._builds_svc("work")))
    args = ["--workspace", "work", "job", "worktree-rebind", "1", "--path", str(wt),
            "--branch", "review/source", "--pr-id", "7", "--pr-project", "TARGET", "--pr-repo", "dest"]
    runner = CliRunner()
    preview = runner.invoke(cli.app, args)
    assert preview.exit_code == 0, (preview.output, preview.exception)
    plan = json.loads(preview.output)
    applied = runner.invoke(cli.app, [*args, "--apply", "--expected-branch", plan["old_branch"],
                                     "--expected-state", plan["expected_state"], "--expected-head", plan["head"]])
    assert applied.exit_code == 0, (applied.output, applied.exception)
    assert json.loads(applied.output)["changed"]


def test_refuses_changed_live_destination_even_at_same_sha(linked):
    call, _, remote, raw, _ = linked
    plan = call(dry_run=True)
    raw["fromRef"]["id"] = "refs/heads/develop"
    with pytest.raises(ValueError, match="превью"):
        call(user_approved=True, **approved(plan))
    assert git("rev-parse", "develop", cwd=remote).strip() == plan["expected_remote_sha"]


@pytest.mark.parametrize("changed", ["rewind", "delete"])
def test_server_races_after_policy_cannot_rewrite_or_recreate(linked, monkeypatch, changed):
    call, wt, remote, _, _ = linked
    _commit(wt, "more")
    git("push", "origin", "HEAD^:refs/heads/review/source", cwd=wt)
    plan = call(dry_run=True)
    original = gitops.Ctx.git
    def race(ctx, *args, **kwargs):
        if args[0] == "push":
            if changed == "rewind":
                git("update-ref", "refs/heads/review/source", "develop", cwd=remote)
            else:
                git("update-ref", "-d", "refs/heads/review/source", cwd=remote)
        return original(ctx, *args, **kwargs)
    monkeypatch.setattr(gitops.Ctx, "git", race)
    with pytest.raises(ValueError, match="stale|rejected"):
        call(user_approved=True, **approved(plan))
    assert not git("branch", "--list", "job-local", cwd=remote)
    if changed == "rewind":
        assert git("rev-parse", "review/source", cwd=remote) == git("rev-parse", "develop", cwd=remote)
    else:
        assert not git("branch", "--list", "review/source", cwd=remote)


@pytest.mark.parametrize("branch", ["review/source", "job-local"])
def test_each_branch_policy_can_deny(linked, branch):
    call, _, remote, _, store = linked
    plan = call(dry_run=True)
    policy = gitpolicy.ensure(store)
    policy.rules.insert(0, gitpolicy.Rule(name="never", branch=[branch], ops={"push": "deny"}))
    gitpolicy.save(store, policy)
    assert call(user_approved=True, **approved(plan))["blocked"] == "deny"
    assert git("rev-parse", "review/source", cwd=remote).strip() == plan["expected_remote_sha"]


def test_fails_closed_on_missing_short_or_stale_expected_sha(linked):
    call, wt, remote, _, _ = linked
    plan = call(dry_run=True)
    for field in ("expected_head", "expected_remote_sha"):
        for wrong in ("", plan[field][:12], "0" * len(plan[field])):
            with pytest.raises(ValueError, match="превью"):
                call(user_approved=True, **{**approved(plan), field: wrong})
    _commit(wt, "later")
    with pytest.raises(ValueError, match="превью"):
        call(user_approved=True, **approved(plan))
    assert git("rev-parse", "review/source", cwd=remote).strip() == plan["expected_remote_sha"]


def test_missing_embedded_clone_link_uses_live_source_repository(linked):
    call, _, _, raw, _ = linked
    del raw["fromRef"]["repository"]["links"]
    assert call(dry_run=True)["branch"] == "review/source"


def test_refuses_unrelated_history_even_with_exact_lease(linked):
    call, wt, remote, _, _ = linked
    plan = call(dry_run=True)
    git("switch", "-c", "other", "develop", cwd=wt)
    _commit(wt, "diverged")
    git("push", "origin", "HEAD:refs/heads/review/source", cwd=wt)
    git("switch", "job-local", cwd=wt)
    sha = git("rev-parse", "review/source", cwd=remote).strip()
    with pytest.raises(ValueError, match="fast-forward"):
        call(user_approved=True, **{**approved(plan), "expected_remote_sha": sha})
    assert git("rev-parse", "review/source", cwd=remote).strip() == sha


def test_server_deny_stops_linked_push_before_spending_grant(linked, monkeypatch):
    call, _, remote, _, store = linked
    monkeypatch.setattr(gitpolicy, "remote_server", lambda url: "git.example.test")
    gitpolicy.save(store, gitpolicy.from_toml("""
        [git]
        default = "allow"
        [[git.rule]]
        server = "git.example.test"
        branch = "review/source"
        push = "deny"
        [[git.rule]]
        branch = "job-local"
        push = "grant"
    """))
    plan = call(dry_run=True)
    reply = call(user_approved=True, **approved(plan))
    assert reply["blocked"] == "deny" and not gitpolicy.pending_grants(store)
    assert git("rev-parse", "review/source", cwd=remote).strip() == plan["expected_remote_sha"]


def test_dual_grants_can_be_obtained_without_consuming_first_one_early(linked, monkeypatch):
    call, _, _, _, store = linked
    monkeypatch.setattr(mcp, "_grant_notify", lambda *args: False)
    policy = gitpolicy.ensure(store)
    policy.rules.insert(0, gitpolicy.Rule(name="two", branch=["review/source", "job-local"], ops={"push": "grant"}))
    gitpolicy.save(store, policy)
    plan = call(dry_run=True)
    for _ in range(2):
        denied = call(user_approved=True, **approved(plan))
        assert denied["blocked"] == "grant"
        gitpolicy.answer_grant(store, denied["grant_id"], allow=True, via="cli")
    assert call(user_approved=True, **approved(plan))["pushed"]


def test_pr_state_and_source_repo_are_checked_live(linked):
    call, _, remote, raw, _ = linked
    plan = call(dry_run=True)
    raw["state"] = "MERGED"
    with pytest.raises(ValueError, match="открытый"):
        call(user_approved=True, **approved(plan))
    raw["state"] = "OPEN"
    raw["fromRef"]["repository"]["project"]["key"] = "other"
    with pytest.raises(ValueError, match="репозитори"):
        call(user_approved=True, **approved(plan))
    assert git("rev-parse", "review/source", cwd=remote).strip() == plan["expected_remote_sha"]

