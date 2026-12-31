"""Functional local-merge tests: all Git state and SQLite live in pytest temp dirs."""

import os
import subprocess

import pytest

from jwu.core import gitops as go, gitpolicy as gp, localmerge as lm
from jwu.core.store import Store


def git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout.strip()


def edit(path, file, content):
    (path / file).write_text(content)
    git(path, "add", "--", file)
    git(path, "commit", "-qm", content)
    return git(path, "rev-parse", "HEAD")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    home = root / "home"
    home.mkdir()
    for key in list(os.environ):
        if key.startswith("GIT_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    monkeypatch.setenv("JWU_DB_PATH", str(root / "jwu.sqlite3"))
    repo = root / "work"
    repo.mkdir()
    git(repo, "init", "--template=", "-qb", "target")
    git(repo, "config", "user.email", "test@local.invalid")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")
    base = edit(repo, "common.txt", "base\n")
    git(repo, "switch", "-qc", "feature/source")
    git(repo, "remote", "add", "origin", "https://invalid.test/example/localmerge.git")
    git(repo, "update-ref", "refs/remotes/origin/target", base)
    store = Store(root / "jwu.sqlite3")
    ws = store.create_workspace("merge-test")
    store.use_workspace(ws.id)
    store.add_workspace_path(ws.id, str(repo))
    yield store, repo, base
    store.close()


def plan(setup, **kwargs):
    store, repo, _ = setup
    return lm.local_merge(store, str(repo), kwargs.pop("source", "feature/source"), kwargs.pop("target", "target"),
                          **kwargs)


def apply(setup, preview, **kwargs):
    return plan(setup, dry_run=False, expected_source=preview["source_sha"], expected_target=preview["target_sha"],
                expected_plan=preview["plan_id"], **kwargs)


def checkout_state(repo):
    return ((repo / ".git" / "index").read_bytes(), (repo / ".git" / "HEAD").read_bytes(),
            (repo / ".git" / "config").read_bytes(), git(repo, "for-each-ref", "refs/remotes"),
            {p.name: p.read_bytes() for p in repo.iterdir() if p.is_file()})


def objects(repo):
    return {p.relative_to(repo) for p in (repo / ".git" / "objects").rglob("*")}


def diverge(repo, *, conflict=False):
    source = edit(repo, "common.txt" if conflict else "source.txt", "source\n")
    git(repo, "switch", "-q", "target")
    target = edit(repo, "common.txt" if conflict else "target.txt", "target\n")
    git(repo, "switch", "-q", "feature/source")
    return source, target


def set_policy(store, **ops):
    policy = gp.default_policy(store, store.workspace_id)
    policy.grant_bind = "none"  # Merge approvals are nevertheless exact.
    policy.repos.append(gp.Repo(remote="example/localmerge", rules=[
        gp.Rule(name="target-only", branch=["target"], where="main", ops=ops),
    ]))
    gp.save(store, policy)


def test_fast_forward_changes_only_target_and_allows_dirty_source(setup, tmp_path):
    store, repo, base = setup
    source = edit(repo, "source.txt", "source\n")
    git(repo, "worktree", "add", "-qb", "other", str(tmp_path.resolve() / "other"))
    (repo / "common.txt").write_text("staged\n")
    git(repo, "add", "common.txt")
    (repo / "common.txt").write_text("unstaged\n")
    (repo / "private.txt").write_text("untracked\n")
    state = checkout_state(repo)
    preview = plan(setup, source="refs/heads/feature/source", target="refs/heads/target")
    assert (preview["kind"], preview["expected_source"], preview["expected_target"], preview["result_sha"]) == (
        "fast-forward", source, base, source)
    assert not preview["changed"] and not gp.has_policy(store, store.workspace_id)
    assert git(repo, "rev-parse", "target") == base
    with pytest.raises(go.Blocked) as blocked:
        apply(setup, preview)
    assert (blocked.value.level, blocked.value.op) == ("ask", "local_merge")
    assert "sync" in blocked.value.rule
    result = apply(setup, preview, user_approved=True)
    assert result["changed"] and result["result_sha"] == source == git(repo, "rev-parse", "target")
    assert git(repo, "rev-parse", "feature/source") == source
    assert git(repo, "rev-parse", "other") == source
    assert checkout_state(repo) == state


def test_creates_two_parent_merge_without_touching_worktree(setup):
    _, repo, _ = setup
    source, target = diverge(repo)
    state = checkout_state(repo)
    before_objects = objects(repo)
    preview = plan(setup)
    assert preview["ok"] and preview["kind"] == "merge" and not preview["result_sha"]
    assert objects(repo) == before_objects
    result = apply(setup, preview, user_approved=True)
    assert result["changed"] and result["kind"] == "merge"
    assert git(repo, "show", "-s", "--format=%H %T %P", "target").split() == [
        result["result_sha"], preview["tree"], target, source]
    assert git(repo, "ls-tree", "--name-only", "target").splitlines() == ["common.txt", "source.txt", "target.txt"]
    assert git(repo, "rev-parse", "feature/source") == source and checkout_state(repo) == state


def test_noop_not_gated_or_written(setup):
    store, repo, base = setup
    git(repo, "switch", "-q", "target")
    edit(repo, "target.txt", "target\n")
    set_policy(store, sync="deny", commit="deny")
    preview = plan(setup)
    assert preview["kind"] == "already-up-to-date" and preview["source_sha"] == base
    assert not apply(setup, preview)["changed"] and gp.audit_log(store) == []


def test_conflict_leaves_git_objects_and_refs_untouched(setup):
    store, repo, _ = setup
    diverge(repo, conflict=True)
    before = checkout_state(repo), objects(repo), git(repo, "show-ref")
    preview = plan(setup)
    assert not preview["ok"] and preview["kind"] == "conflict" and preview["conflicts"] == ["common.txt"]
    assert not apply(setup, preview, user_approved=True)["ok"]
    assert (checkout_state(repo), objects(repo), git(repo, "show-ref")) == before
    assert gp.audit_log(store) == []


@pytest.mark.parametrize("registered", [False, True])
def test_clean_personal_linked_target(setup, tmp_path, registered):
    store, repo, base = setup
    source = edit(repo, "source.txt", "source\n")
    linked = tmp_path.resolve() / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "target")
    if registered:
        store.add_workspace_path(store.workspace_id, str(linked))
    before = checkout_state(repo)
    preview = plan(setup)
    assert preview["ok"] and preview["kind"] == "fast-forward"
    assert preview["checkout"] == str(linked) and git(linked, "rev-parse", "HEAD") == base
    with pytest.raises(go.Blocked):
        apply(setup, preview)
    assert apply(setup, preview, user_approved=True)["changed"]
    assert git(linked, "rev-parse", "HEAD") == source and (linked / "source.txt").read_text() == "source\n"
    assert checkout_state(repo) == before and not git(linked, "status", "--porcelain")


def test_refuses_dirty_target_in_linked_checkout(setup, tmp_path):
    _, repo, base = setup
    edit(repo, "source.txt", "source\n")
    linked = tmp_path.resolve() / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "target")
    (linked / "local.txt").write_text("draft")
    preview = plan(setup)
    assert not preview["ok"] and preview["blocked"] == "target-dirty-or-busy" and preview["checkout"] == str(linked)
    assert not apply(setup, preview, user_approved=True)["changed"]
    assert git(linked, "rev-parse", "HEAD") == base and not (linked / "source.txt").exists()
    assert (linked / "local.txt").read_text() == "draft"


@pytest.mark.parametrize("change", ["lock", "other-workspace", "job", "replaced", "dirty", "index", "origin"])
def test_recheck_personal_target_after_preview(setup, change):
    store, repo, base = setup
    edit(repo, "source.txt", "source\n")
    linked = repo.parent / "linked"
    git(repo, "worktree", "add", "-q", str(linked), "target")
    preview = plan(setup)
    assert preview["ok"]
    if change == "lock":
        git(repo, "worktree", "lock", str(linked))
    if change == "other-workspace":
        other = store.create_workspace("elsewhere")
        store.add_workspace_path(other.id, str(linked))
    if change == "job":
        job = store.create_job("TEST-1")
        store.add_job_resource(job.id, "worktree", str(linked), {"repo":str(repo), "branch":"target"})
    if change == "replaced":
        git(repo, "worktree", "remove", str(linked))
        git(repo, "worktree", "add", "-q", str(linked), "target")
    if change == "dirty":
        (linked / "common.txt").write_text("draft")
    if change == "index":
        git(linked, "update-index", "--skip-worktree", "common.txt")
    if change == "origin":
        git(repo, "config", "extensions.worktreeConfig", "true")
        git(linked, "config", "--worktree", "remote.origin.url", "https://different.invalid/other.git")
    with pytest.raises(go.GitOpError):
        apply(setup, preview, user_approved=True)
    assert git(linked, "rev-parse", "HEAD") == base
    assert not (linked / "source.txt").exists()


def test_fast_forward_updates_clean_main_checkout(setup):
    _, repo, _ = setup
    source = edit(repo, "source.txt", "source\n")
    git(repo, "switch", "-q", "target")
    preview = plan(setup)
    assert preview["checkout"] == str(repo) and apply(setup, preview, user_approved=True)["changed"]
    assert git(repo, "rev-parse", "HEAD") == source
    assert (repo / "source.txt").read_bytes() == b"source\n" and not git(repo, "status", "--porcelain")


def test_default_main_protection_is_checked_even_for_fast_forward(setup):
    _, repo, base = setup
    git(repo, "branch", "-m", "target", "main")
    edit(repo, "source.txt", "source\n")
    preview = plan(setup, target="main")
    assert preview["kind"] == "fast-forward"
    with pytest.raises(go.Blocked) as caught:
        apply(setup, preview, target="main", user_approved=True)
    assert (caught.value.op, caught.value.level) == ("local_merge", "deny")
    assert "sync" in caught.value.rule
    assert git(repo, "rev-parse", "main") == base


@pytest.mark.parametrize("moved", ["source", "target"])
def test_stale_preview_rejected(setup, moved):
    _, repo, _ = setup
    edit(repo, "source.txt", "source\n")
    preview = plan(setup)
    if moved == "source":
        edit(repo, "source.txt", "second\n")
    else:
        git(repo, "branch", "-f", "target", "feature/source")
    refs = git(repo, "show-ref")
    with pytest.raises(go.GitOpError, match="SHA"):
        apply(setup, preview, user_approved=True)
    assert git(repo, "show-ref") == refs


@pytest.mark.parametrize("changed", ["source", "target", "root", "workspace", "tree", "missing"])
def test_plan_identity_precedes_grants_and_writes(setup, changed, monkeypatch):
    store, repo, base = setup
    source, target = diverge(repo)
    preview = plan(setup)
    kwargs = {}
    if changed in ("source", "target"):
        git(repo, "branch", "other-name", source if changed == "source" else target)
        kwargs[changed] = "other-name"
    elif changed == "root":
        new = repo.rename(repo.with_name("other-root"))
        store.add_workspace_path(store.workspace_id, str(new))
        repo = new
    elif changed == "workspace":
        store.remove_workspace_path(str(repo), store.workspace_id)
        store.use_workspace(store.create_workspace("other").id)
        store.add_workspace_path(store.workspace_id, str(repo))
    elif changed == "tree":
        # Simulate a different result from the local merge strategy at unchanged tips.
        different_tree = git(repo, "rev-parse", "target^{tree}")
        assert different_tree != preview["tree"]
        monkeypatch.setattr(lm, "_preview_tree", lambda *_: (different_tree, []))
    set_policy(store, sync="grant", commit="grant")
    before = git(repo, "show-ref"), objects(repo)
    snapshot = dict(expected_source=source, expected_target=target)
    if changed != "missing":
        snapshot["expected_plan"] = preview["plan_id"]
    with pytest.raises(go.GitOpError, match="expected_plan"):
        plan((store, repo, base), dry_run=False, user_approved=True, **kwargs, **snapshot)
    assert (git(repo, "show-ref"), objects(repo)) == before
    assert not gp.pending_grants(store) and not gp.audit_log(store)


@pytest.mark.parametrize("location", ["default", "relative", "absolute", "config"])
def test_ref_hook_refused_before_gate_or_write(setup, monkeypatch, location):
    store, repo, _ = setup
    diverge(repo)
    preview = plan(setup)
    if location == "config":
        git(repo, "config", "hook.local-test.event", "reference-transaction")
        git(repo, "config", "hook.local-test.command", "unused-test-placeholder")
    else:
        hooks = repo / ".git" / "hooks"
        if location != "default":
            hooks = repo / "other hooks"
            git(repo, "config", "core.hooksPath", hooks.name if location == "relative" else str(hooks))
        hooks.mkdir(exist_ok=True)
        hook = hooks / "reference-transaction"
        hook.touch()  # No script body. Do not run a hook to test its discovery.
        hook.chmod(0o755)
    monkeypatch.setattr(go, "gate_all", lambda *a, **kw: pytest.fail("reached gate with configured hook"))
    before = git(repo, "show-ref"), objects(repo), checkout_state(repo)
    with pytest.raises(go.GitOpError, match="reference-transaction"):
        plan(setup)
    with pytest.raises(go.GitOpError, match="reference-transaction"):
        apply(setup, preview, user_approved=True)
    assert (git(repo, "show-ref"), objects(repo), checkout_state(repo)) == before
    assert not gp.pending_grants(store) and not gp.audit_log(store)


@pytest.mark.parametrize("moved_ref", ["refs/heads/feature/source", "refs/heads/target"])
def test_atomic_ref_race_even_after_gate(setup, monkeypatch, moved_ref):
    _, repo, base = setup
    source = edit(repo, "source.txt", "source\n")
    preview = plan(setup)
    gate = go.gate_all

    def move(*args, **kwargs):
        gate(*args, **kwargs)
        git(repo, "update-ref", moved_ref, base if moved_ref.endswith("source") else source)

    monkeypatch.setattr(go, "gate_all", move)
    with pytest.raises(go.GitOpError, match="Ветки не обновлены"):
        apply(setup, preview, user_approved=True)
    assert git(repo, "rev-parse", "target") == (base if moved_ref.endswith("source") else source)


def test_detects_new_checkout_after_gate(setup, monkeypatch):
    _, repo, base = setup
    edit(repo, "source.txt", "source\n")
    preview = plan(setup)
    gate = go.gate_all
    linked = repo.parent / "race"

    def occupy(*args, **kwargs):
        gate(*args, **kwargs)
        git(repo, "worktree", "add", "-q", str(linked), "target")

    monkeypatch.setattr(go, "gate_all", occupy)
    with pytest.raises(go.GitOpError, match="рабочих копий изменилось"):
        apply(setup, preview, user_approved=True)
    assert git(linked, "rev-parse", "HEAD") == base and not (linked / "source.txt").exists()


def test_does_not_convert_a_ref_that_becomes_symbolic_at_the_same_sha(setup, monkeypatch):
    _, repo, base = setup
    edit(repo, "source.txt", "source\n")
    git(repo, "branch", "alias-base", base)
    preview = plan(setup)
    gate = go.gate_all

    def replace(*args, **kwargs):
        gate(*args, **kwargs)
        git(repo, "symbolic-ref", "refs/heads/target", "refs/heads/alias-base")

    monkeypatch.setattr(go, "gate_all", replace)
    with pytest.raises(go.GitOpError, match="прямая локальная ветка"):
        apply(setup, preview, user_approved=True)
    assert git(repo, "symbolic-ref", "refs/heads/target") == "refs/heads/alias-base"
    assert git(repo, "rev-parse", "target") == base


def test_no_origin_is_needed(setup):
    _, repo, _ = setup
    git(repo, "remote", "remove", "origin")
    source = edit(repo, "source.txt", "source\n")
    preview = plan(setup)
    assert apply(setup, preview, user_approved=True)["result_sha"] == source
    assert git(repo, "remote") == ""


@pytest.mark.parametrize("merge_level", ["ask", "grant"])
def test_target_commit_deny_blocks_true_merge_even_if_merge_approved(setup, merge_level):
    store, repo, _ = setup
    diverge(repo)
    set_policy(store, sync="deny", local_merge=merge_level, commit="deny")
    preview = plan(setup)
    with pytest.raises(go.Blocked) as caught:
        apply(setup, preview, user_approved=True)
    assert (caught.value.op, caught.value.level) == ("commit", "deny")
    assert not gp.pending_grants(store)
    assert git(repo, "rev-parse", "target") == preview["target_sha"]


def test_grant_requires_both_shas_even_with_no_generic_binding(setup):
    store, repo, base = setup
    set_policy(store, sync="allow", local_merge="grant")
    ordinary = gp.grant_direct(store, remote="example/localmerge", branch="target", op="sync", head=base)
    first = edit(repo, "source.txt", "first\n")
    preview = plan(setup)
    with pytest.raises(go.Blocked) as caught:
        apply(setup, preview, user_approved=True, notify=lambda *_: pytest.fail("external notifier called"))
    grant = gp.answer_grant(store, caught.value.grant_id, allow=True, via="cli")
    assert caught.value.level == "grant" and grant["op"] == "local_merge"
    assert grant["head_sha"] == base and first in grant["detail"]
    assert gp.available_grant(store, remote="example/localmerge", branch="target", op="sync")["id"] == ordinary["id"]
    second = edit(repo, "source.txt", "second\n")
    preview = plan(setup)
    with pytest.raises(go.Blocked) as again:
        apply(setup, preview, user_approved=True)
    assert again.value.grant_id != grant["id"]
    gp.answer_grant(store, again.value.grant_id, allow=True, via="cli")
    assert apply(setup, preview, user_approved=True)["result_sha"] == second


@pytest.mark.parametrize("ops", [{"sync": "deny"}, {"sync": "allow", "local_merge": "deny"}])
def test_target_scoped_deny_is_not_overridden_by_approval(setup, ops):
    store, repo, base = setup
    set_policy(store, **ops)
    edit(repo, "source.txt", "source")
    preview = plan(setup)
    with pytest.raises(go.Blocked) as blocked:
        apply(setup, preview, user_approved=True)
    assert (blocked.value.op, blocked.value.level) == ("local_merge", "deny")
    assert "target-only" in blocked.value.rule
    assert git(repo, "rev-parse", "target") == base
    assert not gp.pending_grants(store)


def test_explicit_allow_fast_forward_needs_no_approval_or_commit_permission(setup):
    store, repo, _ = setup
    set_policy(store, sync="deny", local_merge="allow", commit="deny")
    source = edit(repo, "source.txt", "source")
    result = apply(setup, plan(setup))
    assert result["changed"] and git(repo, "rev-parse", "target") == source
    assert [(a["op"], a["decision"]) for a in gp.audit_log(store)] == [("local_merge", "allow")]


@pytest.mark.parametrize("branch", ["HEAD", "feature/source~0", "refs/remotes/origin/target", "origin/target",
                                    "release-tag", "alias", "./common.txt", "feature", "--help"])
def test_rejects_non_local_or_indirect_branch_names(setup, branch):
    _, repo, _ = setup
    git(repo, "tag", "release-tag")
    git(repo, "symbolic-ref", "refs/heads/alias", "refs/heads/feature/source")
    with pytest.raises(go.GitOpError):
        plan(setup, source=branch)


def test_rejects_noncanonical_and_wrong_workspace_paths(setup):
    store, repo, _ = setup
    alias = repo.parent / "alias"
    alias.symlink_to(repo, target_is_directory=True)
    for path in (".", str(alias), str(repo / "unregistered")):
        with pytest.raises(go.GitOpError):
            lm.local_merge(store, path, "feature/source", "target")
    store.use_workspace(store.create_workspace("other-merge-workspace").id)
    with pytest.raises(go.GitOpError, match="зарегистрированный"):
        plan(setup)


@pytest.mark.parametrize("divergent", [False, True])
def test_cli_preview_and_mcp_apply_same_local_plan(setup, divergent):
    import asyncio
    import json

    from typer.testing import CliRunner
    from jwu import mcp_server
    from jwu.cli import main as cli

    store, repo, base = setup
    set_policy(store, sync="deny", local_merge="ask", commit="allow")
    if divergent:
        source, target = diverge(repo)
    else:
        source, target = edit(repo, "source.txt", "source"), base
    git(repo, "branch", "same-tip", target)
    state = checkout_state(repo)
    result = CliRunner().invoke(cli.app, ["--workspace", "merge-test", "git", "local-merge", "--path", str(repo),
                                          "--source", "feature/source", "--target", "target"])
    assert result.exit_code == 0, result.output
    preview = json.loads(result.stdout)
    assert (preview["expected_source"], preview["expected_target"]) == (source, target)
    assert preview["dry_run"] and not preview["changed"]
    assert git(repo, "rev-parse", "target") == target
    args = dict(workspace="merge-test", path=str(repo), source="feature/source", dry_run=False,
                expected_source=preview["expected_source"], expected_target=preview["expected_target"],
                expected_plan=preview["plan_id"], user_approved=True)
    with pytest.raises(ValueError, match="expected_plan"):
        asyncio.run(mcp_server.jwu_git_local_merge(target="same-tip", **args))
    assert git(repo, "rev-parse", "same-tip") == target and not gp.audit_log(store)
    blocked = asyncio.run(mcp_server.jwu_git_local_merge(target="target", **{**args, "user_approved": False}))
    assert (blocked["op"], blocked["blocked"]) == ("local_merge", "ask")
    assert source in blocked["ask_user"] and target in blocked["ask_user"] and "grant_id" not in blocked
    assert git(repo, "rev-parse", "target") == target
    applied = asyncio.run(mcp_server.jwu_git_local_merge(target="target", **args))
    assert applied["ok"] and applied["changed"] and not applied["dry_run"]
    assert applied["plan_id"] == preview["plan_id"]
    assert git(repo, "rev-parse", "target") == applied["result_sha"]
    if divergent:
        assert git(repo, "show", "-s", "--format=%P", "target").split() == [target, source]
    else:
        assert applied["result_sha"] == source
    assert checkout_state(repo) == state
    assert store.conn.execute("SELECT COUNT(*) FROM git_grants").fetchone()[0] == 0


def test_cli_and_mcp_policy_check_the_named_target_not_checkout(setup):
    import asyncio

    from typer.testing import CliRunner
    from jwu import mcp_server
    from jwu.cli import main as cli

    store, repo, _ = setup
    set_policy(store, sync="deny", local_merge="ask")
    for branch, level in [("target", "ask"), ("main", "deny")]:
        result = CliRunner().invoke(cli.app, ["--workspace", "merge-test", "git", "policy", "check", "local_merge",
                                              "--path", str(repo), "--branch", branch, "--where", "main"])
        assert result.exit_code == 0, result.output
        table = asyncio.run(mcp_server.jwu_git_policy(str(repo), workspace="merge-test", branch=branch))
        decision = table["ops"]["local_merge"]
        assert table["branch"] == branch and table["ops"]["sync"]["level"] == "deny"
        assert decision["level"] == level and level in result.stdout
        assert decision["rule"] in " ".join(result.stdout.split())
    assert git(repo, "branch", "--show-current") == "feature/source"


def task_copy(setup):
    store, repo, _ = setup
    git(repo, "switch", "-q", "target")
    copy = repo.parent / "task"
    git(repo, "worktree", "add", "-q", str(copy), "feature/source")
    job = store.create_job("TEST-71", "temporary merge fixture")
    store.add_job_resource(job.id, "worktree", str(copy), {"repo": str(repo), "branch": "feature/source"})
    return store, copy, setup[2]


@pytest.mark.parametrize("divergent", [False, True])
def test_registered_task_into_main(setup, divergent):
    store, repo, base = setup
    source, target = diverge(repo) if divergent else (edit(repo, "source.txt", "source\n"), base)
    caller = task_copy(setup)
    git(repo, "branch", "-m", "target", "main")
    policy = gp.default_policy(store, store.workspace_id)
    policy.repos.append(gp.Repo(remote="example/localmerge", rules=[
        gp.Rule(name="local-main", branch=["main"], where="main", ops={"local_merge": "ask", "commit": "ask"}),
    ]))
    gp.save(store, policy)
    dirty_source = caller[1] / "private.txt"
    dirty_source.write_text("keep me")
    preview = plan(caller, target="main")
    assert preview["ok"] and preview["checkout"] == str(repo) and preview["repository"] == str(repo)
    with pytest.raises(go.Blocked) as blocked:
        apply(caller, preview, target="main")
    assert blocked.value.level == "ask" and git(repo, "rev-parse", "HEAD") == target
    result = apply(caller, preview, target="main", user_approved=True)
    assert result["changed"] and result["result_sha"] == git(repo, "rev-parse", "HEAD")
    if divergent:
        assert git(repo, "show", "-s", "--format=%T %P").split() == [preview["tree"], target, source]
    else:
        assert result["result_sha"] == source
    assert (repo / "source.txt").read_text() == "source\n" and not git(repo, "status", "--porcelain")
    assert dirty_source.read_text() == "keep me" and git(caller[1], "rev-parse", "HEAD") == source


@pytest.mark.parametrize("dirty", ["staged", "unstaged", "untracked", "busy", "ref-lock"])
def test_main_state_preserved_before_gate(setup, dirty):
    store, repo, _ = setup
    edit(repo, "new.txt", "new\n")
    caller = task_copy(setup)
    clean = plan(caller)
    if dirty == "busy":
        (repo / ".git" / "index.lock").touch()
    elif dirty == "ref-lock":
        (repo / ".git" / "refs" / "heads" / "target.lock").touch()
    elif dirty == "untracked":
        (repo / "new.txt").write_text("mine\n")
    else:
        (repo / "common.txt").write_text("mine\n")
        if dirty == "staged":
            git(repo, "add", "common.txt")
    before = checkout_state(repo), objects(repo), git(repo, "show-ref")
    preview = plan(caller)
    assert not preview["ok"] and preview["blocked"] == "target-dirty-or-busy"
    with pytest.raises(go.GitOpError, match="expected_plan"):
        apply(caller, clean, user_approved=True)
    assert not apply(caller, preview, user_approved=True)["changed"]
    assert (checkout_state(repo), objects(repo), git(repo, "show-ref")) == before and not gp.audit_log(store)


def test_free_to_open_requires_new_preview(setup):
    store, repo, _ = setup
    edit(repo, "new.txt", "new\n")
    preview = plan(setup)
    git(repo, "switch", "-q", "target")
    current = plan(setup)
    assert current["ok"] and current["plan_id"] != preview["plan_id"]
    with pytest.raises(go.GitOpError, match="expected_plan"):
        apply(setup, preview)
    assert not gp.audit_log(store)


@pytest.mark.parametrize("opened", [False, True])
def test_resolve_exact_result_including_uncontested_changes(setup, opened):
    store, repo, _ = setup
    edit(repo, "clean-source.txt", "keep source\n")
    source, target = diverge(repo, conflict=True)
    caller = task_copy(setup) if opened else setup
    choice = {"common.txt": "chosen text, not either side\nбез последней новой строки"}
    initial = plan(caller)
    assert initial["kind"] == "conflict" and initial["conflicts"] == list(choice)
    before = checkout_state(repo), objects(repo), git(repo, "show-ref"), git(repo, "worktree", "list")
    preview = plan(caller, resolutions=choice)
    assert preview["ok"] and preview["kind"] == "merge" and preview["plan_id"] != initial["plan_id"]
    with pytest.raises(go.GitOpError, match="expected_plan"):
        apply(caller, preview, resolutions={"common.txt": "other"}, user_approved=True)
    for wrong in ({**choice, "clean-source.txt": "extra"}, {"bogus": "extra"}):
        with pytest.raises(go.GitOpError, match="конфликтных путей"):
            apply(caller, preview, resolutions=wrong, user_approved=True)
    assert not gp.audit_log(store)
    set_policy(store, local_merge="ask", commit="deny")
    with pytest.raises(go.Blocked) as blocked:
        apply(caller, preview, resolutions=choice)
    assert (blocked.value.op, blocked.value.level) == ("commit", "deny")
    set_policy(store, local_merge="ask", commit="allow")
    with pytest.raises(go.Blocked) as blocked:
        apply(caller, preview, resolutions=choice)
    assert blocked.value.level == "ask"
    assert (checkout_state(repo), objects(repo), git(repo, "show-ref"), git(repo, "worktree", "list")) == before
    result = apply(caller, preview, resolutions=choice, user_approved=True)
    assert result["changed"] and git(repo, "show", "-s", "--format=%H %T %P", "target").split() == [
        result["result_sha"], preview["tree"], target, source]
    assert git(repo, "show", "target:common.txt") == choice["common.txt"]
    assert git(repo, "show", "target:clean-source.txt") == "keep source"
    if opened:
        assert (repo / "common.txt").read_bytes() == choice["common.txt"].encode()
        assert (repo / "clean-source.txt").read_text() == "keep source\n" and not git(repo, "status", "--porcelain")
    else:
        assert checkout_state(repo) == before[0]
    assert len(git(repo, "worktree", "list").splitlines()) == len(before[3].splitlines())


def test_personal_linked_source_resolves_to_primary_without_job(setup):
    store, repo, _ = setup
    git(repo, "switch", "-q", "target")
    path = repo.parent / "unregistered-copy"
    git(repo, "worktree", "add", "-q", str(path), "feature/source")
    result = plan((store, path, setup[2]))
    assert result["repository"] == str(repo) and result["ok"]
    assert not store.list_jobs()


def test_rejects_binary_conflict_resolution_before_gate(setup):
    store, repo, _ = setup
    for branch in ("target", "feature/source"):
        git(repo, "switch", "-q", branch)
        (repo / "common.txt").write_bytes(b"\0" + branch.encode())
        git(repo, "commit", "-qam", "binary change")
    before = objects(repo), checkout_state(repo), git(repo, "show-ref")
    assert not plan(setup)["ok"]
    with pytest.raises(go.GitOpError, match="текст"):
        plan(setup, resolutions={"common.txt": "text"})
    assert (objects(repo), checkout_state(repo), git(repo, "show-ref")) == before and not gp.audit_log(store)


def test_multiple_resolutions_do_not_import_unrelated_files(setup, monkeypatch):
    _, repo, _ = setup
    edit(repo, "two words.txt", "second base\n")
    git(repo, "branch", "-f", "target", "HEAD")
    for branch in ["target", "feature/source"]:
        git(repo, "switch", "-q", branch)
        edit(repo, "common.txt", branch + " common\n")
        edit(repo, "two words.txt", branch + " second\n")
    choices = {"two words.txt": "", "common.txt": "one\n"}
    with pytest.raises(go.GitOpError, match="конфликтных путей"):
        plan(setup, resolutions={"two words.txt": ""})
    preview = plan(setup, resolutions=choices)
    assert preview["resolutions"] == choices and sorted(preview["conflicts"]) == sorted(choices)
    (repo / "scratch-only").write_text("not selected")
    original = lm._Git.run
    def no_detached_checkout(self, *args, **kwargs):
        assert "--detach" not in args and "--no-commit" not in args
        return original(self, *args, **kwargs)
    monkeypatch.setattr(lm._Git, "run", no_detached_checkout)
    assert apply(setup, preview, resolutions=choices, user_approved=True)["changed"]
    assert git(repo, "ls-tree", "--name-only", "target").splitlines() == ["common.txt", "two words.txt"]
    assert git(repo, "show", "target:two words.txt") == ""
    assert (repo / "scratch-only").read_text() == "not selected"


@pytest.mark.parametrize("setting", ["pre-merge-commit", "commit-msg", "sign"])
def test_merge_tree_never_skips_required_commit_checks(setup, setting):
    _, repo, _ = setup
    diverge(repo)
    before = git(repo, "show-ref")
    if setting == "sign":
        git(repo, "config", "commit.gpgsign", "true")
    else:
        git(repo, "config", "hook.test.event", setting)
        git(repo, "config", "hook.test.command", "false")
    with pytest.raises(go.GitOpError, match="хук|подписанного"):
        plan(setup)
    assert git(repo, "show-ref") == before


def test_ignored_file_in_target_is_not_overwritten(setup):
    _, repo, base = setup
    edit(repo, "local.tmp", "incoming\n")
    git(repo, "switch", "-q", "target")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("local.tmp\n")
    (repo / "local.tmp").write_text("keep this file")
    preview = plan(setup)
    with pytest.raises(go.GitOpError):
        apply(setup, preview, user_approved=True)
    assert (repo / "local.tmp").read_text() == "keep this file" and git(repo, "rev-parse", "target") == base


def test_prepared_tree_mismatch_does_not_start_merge_in_primary(setup, monkeypatch):
    _, repo, _ = setup
    _, target = diverge(repo)
    caller = task_copy(setup)
    before = checkout_state(repo), git(repo, "worktree", "list", "--porcelain"), git(repo, "show-ref")
    # Simulate the native merge producing a different tree than the previewed strategy.
    monkeypatch.setattr(lm, "_preview_tree", lambda *_: (git(repo, "rev-parse", "HEAD^{tree}"), []))
    preview = plan(caller)
    with pytest.raises(go.GitOpError, match="Дерево или родители"):
        apply(caller, preview, user_approved=True)
    assert not (repo / ".git" / "MERGE_HEAD").exists() and git(repo, "rev-parse", "HEAD") == target
    assert (checkout_state(repo), git(repo, "worktree", "list", "--porcelain"), git(repo, "show-ref")) == before
