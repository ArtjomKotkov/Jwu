"""An existing linked checkout of a registered repository needs no Jwu job."""
import asyncio
from pathlib import Path

import pytest

from jwu import addon_api, mcp_server as mcp
from jwu.core import gitops, gitpolicy as gp, workspaces
from jwu.core.config import db_path
from jwu.core.store import Store
from tests.test_git_proxy import git, proxy, repo


@pytest.fixture
def personal(repo, monkeypatch):
    root = repo.resolve()
    linked = root.parent / "personal copy"
    git(root, "worktree", "add", "-qb", "main", linked)
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setattr(mcp, "_stores", {})
    monkeypatch.setattr(mcp, "_base_store", None)
    with Store(db_path()) as store:
        ws = store.get_workspace_by_slug("team")
        store.use_workspace(ws.id)
        yield store, root, linked


def call(fn, **kwargs):
    return asyncio.run(fn(workspace="team", **kwargs))


@pytest.mark.parametrize("also_registered", [False, True])
def test_personal_checkout_is_not_a_job(personal, also_registered):
    store, root, linked = personal
    if also_registered:
        workspaces.add_path(store, store.get_workspace(store.workspace_id), linked)
    child = linked / "src"
    child.mkdir()
    (child / "draft").write_text("keep")
    for path in (linked, child):
        resolved = asyncio.run(mcp.jwu_resolve_workspace(directory=str(path)))
        assert resolved["workspace"] == "team" and resolved["component_path"] == str(root)
        assert workspaces.resolve(store, cwd=path).matched_path == str(root)
        status = call(mcp.jwu_git_status, path=str(path))
        assert status["where"] == "main" and not status.get("job_id") and status["branch"] == "main"
        assert call(mcp.jwu_git_diff, path=str(path), stat=True)["ok"]
        assert call(mcp.jwu_git_log, path=str(path), n=1)["ok"]
        assert call(mcp.jwu_git_policy, path=str(path))["ops"]["push"]["level"] == "deny"
        assert addon_api.graph_checkout(addon_api.WorkspaceState(store), path).root == str(linked)
        assert proxy(path, "status", "--porcelain").returncode == 0
    assert not store.list_jobs()
    assert not store.conn.execute("SELECT 1 FROM job_resources").fetchone()
    assert (child / "draft").read_text() == "keep"


def test_shared_mcp_fast_forward_and_push_to_local_bare_remote(personal):
    store, root, linked = personal
    remote = root.parent / "origin.git"
    git(root, "push", "origin", "main")
    base = git(linked, "rev-parse", "HEAD").strip()
    (root / "feature").write_text("ready")
    git(root, "add", "feature")
    git(root, "commit", "-qm", "fixture")
    git(root, "push", "origin", "develop")
    (root / "draft").write_text("local only")
    head = git(root, "rev-parse", "HEAD").strip()
    policy = gp.default_policy(store, store.workspace_id)
    remote_name = gp.repo_of(str(root))["remote"]
    policy.repos.append(gp.Repo(remote=remote_name, rules=[
        gp.Rule(name="personal", branch=["main"], where="main",
                ops={"local_merge":"allow", "commit":"grant", "push":"ask"}),
        gp.Rule(name="job", branch=["main"], where="job", ops={"commit":"deny", "push":"deny"}),
    ]))
    gp.save(store, policy)
    args = dict(path=str(root), source="develop", target="main")
    plan = call(mcp.jwu_git_local_merge, **args)
    assert plan["ok"] and plan["kind"] == "fast-forward" and plan["checkout"] == str(linked)
    merged = call(mcp.jwu_git_local_merge, **args, dry_run=False, expected_source=head.decode(),
                  expected_target=base.decode(), expected_plan=plan["plan_id"])
    assert merged["changed"] and git(linked, "rev-parse", "HEAD").strip() == head
    table = call(mcp.jwu_git_policy, path=str(linked))
    assert table["where"] == "main" and table["ops"]["commit"]["level"] == "grant"
    assert table["ops"]["push"]["level"] == "ask"
    assert git(remote, "rev-parse", "main").strip() == base
    push = call(mcp.jwu_git_push, path=str(linked), dry_run=True)
    assert git(remote, "rev-parse", "main").strip() == base
    sent = call(mcp.jwu_git_push, path=str(linked), dry_run=False, user_approved=True,
                **{key:push[key] for key in ("expected_head", "expected_remote_sha", "expected_destination")})
    assert sent["pushed"] and git(remote, "rev-parse", "main").strip() == head
    assert (root / "draft").read_text() == "local only" and not store.list_jobs()


def test_personal_commit_respects_main_policy_without_job(personal):
    store, root, linked = personal
    (linked / "change").write_text("fixture")
    base = git(root, "rev-parse", "HEAD")
    policy = gp.default_policy(store, store.workspace_id)
    policy.rules.insert(0, gp.Rule(name="personal", branch=["main"], where="main", ops={"commit":"ask","add":"ask"}))
    gp.save(store, policy)
    args = dict(path=str(linked), files=["change"], message="local example")
    plan = call(mcp.jwu_git_commit, **args, dry_run=True)
    assert plan["dry_run"] and not plan["committed"] and plan["job_id"] is None
    assert call(mcp.jwu_git_commit, **args, dry_run=False, user_approved=True,
                expected_plan=plan["plan_id"])["committed"]
    assert git(root, "rev-parse", "HEAD") == base and not (root / "change").exists()
    assert git(linked, "show", "main:change") == b"fixture"


def test_worktree_origin_override_cannot_relax_write_policy(personal):
    store, root, linked = personal
    git(root, "config", "extensions.worktreeConfig", "true")
    git(linked, "config", "--worktree", "remote.origin.pushurl", "https://other.invalid/repo.git")
    with pytest.raises(gitops.GitOpError, match="origin"):
        gitops.context(store, str(linked), require_workspace=True).require_write()


def test_no_implicit_adoption_from_linked_folder_alone(personal):
    store, root, linked = personal
    with store.job_write():
        store.conn.execute("UPDATE workspace_paths SET path=? WHERE path=?", (str(linked), str(root)))
    with pytest.raises(gitops.GitOpError, match="основного репозитория"):
        gitops.context(store, str(linked), require_workspace=True)
    assert proxy(linked, "status").returncode != 0


@pytest.mark.parametrize("case", ["foreign", "wrong-pointer", "reservation", "archived"])
def test_unrelated_or_broken_copy_is_not_adopted(personal, case):
    store, root, linked = personal
    if case == "foreign":
        other = workspaces.create(store, "another")
        workspaces.add_path(store, other, linked)
    if case == "wrong-pointer":
        admin = Path(git(linked, "rev-parse", "--absolute-git-dir").decode().strip())
        (admin / "gitdir").write_text(str(root / ".git"))
    if case == "reservation":
        job = store.create_job("TEST-2")
        store.reserve_job_worktree(job.id, job.uid, str(linked), str(root), "main")
    if case == "archived":
        store.conn.execute("UPDATE workspaces SET archived=1 WHERE id=?", (store.workspace_id,))
        store.conn.commit()
    with pytest.raises(gitops.GitOpError):
        gitops.context(store, str(linked), require_workspace=True)
    assert proxy(linked, "status").returncode != 0
