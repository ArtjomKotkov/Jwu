"""Publish the reviewed commit to the existing Bitbucket PR source only."""
import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu import mcp_server as mcp
from jwu.core import gitops, gitpolicy, jobspace
from tests.test_job_push import env, git, _commit


@pytest.fixture
def linked(env, monkeypatch):
    store, job, repo, remote = env
    branch = "review/source"
    git("push", "origin", f"HEAD:{branch}", cwd=repo)
    monkeypatch.setattr(jobspace, "require_space", lambda *a, **k: None)
    wt = Path(jobspace.add_worktree(store, job, str(repo), branch="job-local", base="develop")["ref"])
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
    monkeypatch.setattr(mcp, "_store_only", lambda ws: store)
    monkeypatch.setattr(mcp, "_resolve", lambda ws: SimpleNamespace(provider="jira", prs_enabled=True))
    monkeypatch.setattr(mcp, "_stamp", lambda result, ws: result)
    def call(**kwargs):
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


def test_rebind_preserves_worktree_and_enables_guarded_pr_preview(linked):
    call, wt, remote, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    with pytest.raises(ValueError, match="ветка не совпадает"):
        call(dry_run=True)
    plan = rebind(wt, store)
    before = store.job_resources(plan["job_id"])
    assert plan["old_branch"] == "job-local" and not plan["changed"]
    assert before[0]["meta"]["branch"] == "job-local"
    for opts in ({"user_approved": False}, {"expected_branch": "stale"}, {"expected_head": plan["head"][:12]}):
        with pytest.raises(ValueError, match="превью"):
            rebind(wt, store, **{**dict(dry_run=False, user_approved=True, expected_head=plan["head"],
                                      expected_branch=plan["old_branch"]), **opts})
    assert store.job_resources(plan["job_id"]) == before
    assert rebind(wt, store, dry_run=False, user_approved=True, expected_head=plan["head"],
                  expected_branch=plan["old_branch"])["changed"]
    after = store.job_resources(plan["job_id"])
    assert after == [{**before[0], "meta": {**before[0]["meta"], "branch": "review/source"}}]
    assert (wt / "change").read_text() == "change"
    assert git("rev-parse", "HEAD", cwd=wt).strip() == plan["head"]
    push = call(dry_run=True)
    assert push["expected_remote_sha"] != plan["head"] and not push["pushed"]
    assert git("rev-parse", "review/source", cwd=remote).strip() == push["expected_remote_sha"]


def test_rebind_refuses_wrong_branch_dirty_checkout_and_policy_deny(linked):
    _, wt, _, _, store = linked
    with pytest.raises(ValueError, match="ветка или HEAD"):
        rebind(wt, store)
    git("switch", "-c", "review/source", cwd=wt)
    dirty = wt / "untracked"
    dirty.touch()
    with pytest.raises(ValueError, match="чистая копия"):
        rebind(wt, store)
    dirty.unlink()
    plan = rebind(wt, store)
    policy = gitpolicy.ensure(store)
    policy.rules.insert(0, gitpolicy.Rule(name="protect", branch=["review/source"], ops={"worktree": "deny"}))
    gitpolicy.save(store, policy)
    res = rebind(wt, store, dry_run=False, expected_branch=plan["old_branch"], expected_head=plan["head"],
                 user_approved=True)
    assert res["blocked"] == "deny"
    assert store.job_resources(plan["job_id"])[0]["meta"]["branch"] == "job-local"


def test_rebind_refuses_job_closed_after_preview(linked, monkeypatch):
    _, wt, _, _, store = linked
    git("switch", "-c", "review/source", cwd=wt)
    plan = rebind(wt, store)
    original = gitops.gate

    def close_after_gate(*args, **kwargs):
        decision = original(*args, **kwargs)
        store.set_job_status(plan["job_id"], "done")
        return decision

    monkeypatch.setattr(gitops, "gate", close_after_gate)
    with pytest.raises(ValueError, match="Запись рабочей копии изменилась"):
        rebind(wt, store, dry_run=False, expected_branch=plan["old_branch"], expected_head=plan["head"],
               user_approved=True)
    assert store.job_resources(plan["job_id"])[0]["meta"]["branch"] == "job-local"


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

