"""Use a real Git client with a private local bare remote."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jwu.core import gitpolicy as gp, workspaces
from jwu.core.config import db_path
from jwu.core.store import Store


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True).stdout


def proxy(cwd, *args, data=b"", approval=""):
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
               JWU_GIT_APPROVAL=approval)
    return subprocess.run([sys.executable, "-m", "jwu.cli.git_proxy", *args],
                          cwd=cwd, env=env, capture_output=True, input=data, timeout=20)


POLICY = """
[git]
default = "allow"

[[git.rule]]
branch = ["main", "release/*"]
push = "deny"

[[git.rule]]
branch = ["develop"]
push = "grant"

[[git.rule]]
force_push = "grant"
remote_delete = "grant"

[[git.rule]]
branch = ["review/*"]
push = "ask"
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    root = tmp_path / "local repo"
    git(tmp_path, "init", "-q", "-b", "develop", root)
    git(tmp_path, "init", "--bare", "-q", "origin.git")
    git(root, "remote", "add", "origin", tmp_path / "origin.git")
    git(root, "config", "user.name", "Example")
    git(root, "config", "user.email", "test@example.test")
    git(root, "commit", "-qm", "initial", "--allow-empty")
    with Store(db_path()) as store:
        ws = workspaces.create(store, "team")
        workspaces.add_path(store, ws, root)
        store.use_workspace(ws.id)
        gp.save(store, gp.from_toml(POLICY))
    return root


def test_git_handles_syntax_stdin_and_exit_codes(repo):
    (repo / "a b").write_text("hello\n")
    assert proxy(repo, "add", "--pathspec-from-file=-", data=b"a b\n").returncode == 0
    p = proxy(repo.parent, "-C", repo.name, "commit", "-F", "-", data=b"from stdin\n")
    assert p.returncode == 0, p.stderr
    assert git(repo, "log", "-1", "--format=%s") == b"from stdin\n"
    assert proxy(repo, "commit", "--amend", "--no-edit").returncode == 0
    for args in [("status", "-sb"), ("log", "--pretty=format:%h %s", "-1"),
                 ("rev-parse", "--show-toplevel"), ("diff", "--exit-code", "HEAD~"),
                 ("branch", "--show-current"), ("worktree", "list"), ("tag", "--list"),
                 ("ls-remote", "--refs", "origin"), ("grep", "hello"),
                 ("-c", "alias.old=rev-parse HEAD~1", "old")]:
        expected = subprocess.run(["git", *args], cwd=repo, capture_output=True)
        actual = proxy(repo, *args)
        assert (actual.returncode, actual.stdout, actual.stderr) == (
            expected.returncode, expected.stdout, expected.stderr)


def test_remote_policy_uses_destination_before_any_update(repo):
    remote = repo.parent / "origin.git"
    for args in [("origin", "HEAD:main"), ("origin", "HEAD:topic", "HEAD:release/test"),
                 ("--no-verify", "origin", "HEAD:main")]:
        p = proxy(repo, "push", *args)
        assert p.returncode, p.stderr
        assert not git(remote, "for-each-ref")
    assert proxy(repo, "switch", "-c", "topic").returncode == 0
    p = proxy(repo, "push", "-u", "origin", "topic")
    assert p.returncode == 0, p.stderr
    assert git(repo, "rev-parse", "@{upstream}") == git(remote, "rev-parse", "topic")


def test_multiple_urls_still_allow_status_but_not_writes(repo):
    git(repo, "remote", "set-url", "--add", "origin", "https://other.test/example/project.git")
    result = proxy(repo, "status", "--short")
    assert result.returncode == 0 and result.stdout == git(repo, "status", "--short")
    assert proxy(repo, "switch", "-c", "other").returncode != 0
    assert git(repo, "branch", "--show-current") == b"develop\n"


def test_push_ask_is_bound_to_actual_tip(repo):
    args = ("push", "origin", "HEAD:review/one")
    def snapshot():
        p = proxy(repo, *args)
        assert p.returncode, p.stderr
        return next(json.loads(line)["snapshot"] for line in p.stderr.splitlines()
                    if line.startswith(b"{") and b'"snapshot"' in line)
    old = snapshot()
    git(repo, "commit", "--allow-empty", "-qm", "more")
    assert proxy(repo, *args, approval=old).returncode
    p = proxy(repo, *args, approval=snapshot())
    assert p.returncode == 0, p.stderr
    assert git(repo.parent / "origin.git", "rev-parse", "review/one") == git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize("channel", ["cli", "dashboard"])
def test_grant_owner(repo, channel):
    from jwu.web import access

    p = proxy(repo, "push", "origin", "develop")
    assert p.returncode
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        req, = gp.pending_grants(store)
        assert req["op"] == "push" and req["branch"] == "develop"
        assert f"запрос #{req['id']}" in p.stderr.decode()
        assert req["where"] == "main" and req["server"] == ""
        if channel == "cli":
            gp.answer_grant(store, req["id"], allow=True, via="cli",
                            expected_snapshot=gp.grant_snapshot(req, gp.load(store)))
        else:
            ws = store.get_workspace(store.workspace_id)
            item, = access.view(store, ws, "inbox", "", session="owner", writable=True)["requests"]
            assert item["detail"] == req["detail"] and item["detail"].startswith(gp.PROXY_GRANT_PREFIX)
            payload = dict(kind="git", id=req["id"], allow=True, snapshot=item["snapshot"])
            assert access.decide(store, ws, payload, session="owner")["status"] == "granted"
    p = proxy(repo, "push", "origin", "develop")
    assert p.returncode == 0, p.stderr
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        status = gp.grant_status(store, req["id"])
        assert status["status"] == "used" and status["result"] == "success"


def test_force_delete_and_deny(repo):
    git(repo, "commit", "--allow-empty", "-qm", "more")
    git(repo, "push", "origin", "HEAD:topic", "HEAD:main")
    remote = repo.parent / "origin.git"
    refs = git(remote, "for-each-ref")
    for args in [("--force", "origin", "HEAD~1:topic"), ("origin", ":topic"),
                 ("origin", "+HEAD~1:main")]:
        assert proxy(repo, "push", *args).returncode
        assert git(remote, "for-each-ref") == refs
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        assert {r["op"] for r in gp.pending_grants(store)} == {"remote_delete", "force_push"}


def test_existing_hook_runs_and_is_preserved(repo):
    hook = repo / ".git/hooks/pre-push"
    hook.write_text("#!/bin/sh\ncat > hook-input\nexit 1\n")
    hook.chmod(0o700)
    assert proxy(repo, "push", "origin", "HEAD:topic").returncode
    assert b"refs/heads/topic" in (repo / "hook-input").read_bytes()
    assert hook.exists()
    assert not git(repo.parent / "origin.git", "for-each-ref")


def test_external_command_gets_unchanged_arguments_after_explicit_rule(repo, monkeypatch):
    tool = repo.parent / "git-future-command"
    tool.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\ncat\nexit 17\n')
    tool.chmod(0o700)
    monkeypatch.setenv("PATH", str(repo.parent) + os.pathsep + os.environ["PATH"])
    p = proxy(repo, "future-command", "--new-option", "a b", "--", "*", data=b"input\n")
    assert p.returncode == 1 and not p.stdout
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        policy = gp.load(store)
        policy.ops["git:future-command"] = "allow"
        gp.save(store, policy)
    p = proxy(repo, "future-command", "--new-option", "a b", "--", "*", data=b"input\n")
    assert (p.returncode, p.stdout) == (17, b"--new-option\na b\n--\n*\ninput\n")


def test_flat_rules_round_trip_and_specificity(repo):
    policy = gp.from_toml(POLICY + """
[[git.rule]]
repo = "team/*"
branch = "release/test"
push = "ask"
"git:cherry-pick" = "deny"

[[git.rule]]
server = "example.test"
repo = "team/project"
push = "grant"
""")
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        gp.save(store, policy)
        loaded = gp.from_toml(gp.to_toml(gp.load(store)))
    def level(op, branch="release/test", server=""):
        return gp.decide(loaded, op, branch=branch, remote="team/project", server=server).level
    assert level("commit", "develop") == "allow"
    assert level("push", "other") == "allow"
    assert level("git:cherry-pick") == "deny"
    assert level("push") == "ask"
    assert level("push", server="example.test") == "grant"
    assert level("push", "release/other") == "deny"
    result = subprocess.run(
        [sys.executable, "-c", "from jwu.cli.main import app; app()", "--workspace", "team",
         "git", "policy", "check", "push", "--server", "example.test", "--repo", "team/project",
         "--branch", "release/test", "--where", "main"], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0 and "grant" in result.stdout, result.stderr


def test_registered_checkout_in_shared_jobs_dir(repo):
    jobs = repo.parent / "jobs"
    copy = jobs / "copy"
    git(repo, "worktree", "add", "-qb", "topic", copy)
    assert proxy(copy, "status").returncode == 0
    with Store(db_path()) as store:
        team = store.get_workspace_by_slug("team")
        other = workspaces.create(store, "other")
        for ws in (team, other):
            store.set_workspace_settings(ws.id, {"jobs.dir": str(jobs)})
        store.use_workspace(team.id)
        job = store.create_job("", "copy")
        store.register_job_worktree(job.id, str(copy), {"repo": str(repo), "branch": "topic"})
    p = proxy(jobs, "-C", "copy", "status")
    assert not p.returncode, p.stderr
    p = proxy(jobs, "-C", "copy", "push", "-u", "origin", "topic")
    assert not p.returncode, p.stderr
    assert proxy(copy, "push", "origin", "HEAD:main").returncode
    assert git(repo.parent / "origin.git", "for-each-ref", "--format=%(refname)") == b"refs/heads/topic\n"


def test_git_alias_and_multi_ref_push_are_checked(repo):
    git(repo, "config", "alias.publish", "push origin HEAD:main")
    assert proxy(repo, "publish").returncode
    assert proxy(repo, "push", "origin", "HEAD:develop", "HEAD:main").returncode
    assert not git(repo.parent / "origin.git", "for-each-ref")
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        assert not gp.pending_grants(store)


def test_local_ask_with_changed_index(repo):
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        policy = gp.load(store)
        policy.ops["commit"] = "ask"
        gp.save(store, policy)
    (repo / "file").write_text("one")
    git(repo, "add", ".")
    args = ("commit", "-m", "private message")
    p = proxy(repo, *args)
    assert p.returncode != 0
    token = json.loads(p.stderr.splitlines()[0])["snapshot"]
    (repo / "file").write_text("two")
    git(repo, "add", ".")
    p = proxy(repo, *args, approval=token)
    assert p.returncode != 0
    updated = json.loads(p.stderr.splitlines()[0])["snapshot"]
    assert proxy(repo, *args, approval=updated).returncode == 0
    assert git(repo, "show", "HEAD:file") == b"two"


def test_native_stash_tag_and_branch(repo):
    (repo / "new").write_text("unsaved")
    for args in [("stash", "push", "-u", "-m", "local"), ("stash", "pop"),
                 ("tag", "test-tag"), ("branch", "merged"), ("branch", "-d", "merged")]:
        p = proxy(repo, *args)
        assert p.returncode == 0, p.stderr
    assert (repo / "new").read_text() == "unsaved"
    assert git(repo, "rev-parse", "test-tag") == git(repo, "rev-parse", "HEAD")
    assert not git(repo, "branch", "--list", "merged")
    assert not git(repo.parent / "origin.git", "for-each-ref")


@pytest.mark.parametrize("flags", [("-d",), ("-qD",), ("--delete", "--"), ("--del",)])
def test_branch_delete_checks_every_target_before_git(repo, flags):
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        policy = gp.load(store)
        policy.rules.insert(0, gp.Rule(branch=["protected"], ops={"delete_branch": "deny"}))
        gp.save(store, policy)
    for name in ("ordinary", "protected"):
        git(repo, "branch", name)
    p = proxy(repo, "branch", *flags, "ordinary", "protected")
    assert p.returncode and b"protected" in p.stderr
    assert all(git(repo, "branch", "--list", name) for name in ("ordinary", "protected"))


def test_post_push_audit_failure_preserves_success(repo, monkeypatch, capsys):
    import sqlite3
    from jwu.core import git_command

    monkeypatch.chdir(repo)
    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("private")
    monkeypatch.setattr(gp, "audit", fail)
    assert git_command.run(["push", "origin", "HEAD:topic"]) == 0
    err = capsys.readouterr().err
    assert "аудита" in err and "private" not in err
    assert git(repo.parent / "origin.git", "rev-parse", "topic") == git(repo, "rev-parse", "HEAD")


def test_native_squash_after_merge_preserves_tree_and_previous_history(repo):
    git(repo, "branch", "backup/previous")
    git(repo, "switch", "-qc", "feature")
    for filename in ("one", "two"):
        (repo / filename).write_text(filename)
        git(repo, "add", filename)
        git(repo, "commit", "-qm", filename)
    git(repo, "switch", "-q", "develop")
    (repo / "upstream").write_text("base")
    git(repo, "add", "upstream")
    git(repo, "commit", "-qm", "upstream")
    git(repo, "switch", "-q", "feature")
    assert proxy(repo, "merge", "--no-edit", "develop").returncode == 0
    old = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "push", "-q", "origin", "feature")
    base = git(repo, "merge-base", "HEAD", "develop").strip().decode()
    assert proxy(repo, "reset", "--soft", base).returncode == 0
    assert git(repo, "rev-parse", "ORIG_HEAD").strip() == old
    assert proxy(repo, "commit", "-m", "combined").returncode == 0
    assert git(repo, "rev-list", "--count", "develop..HEAD").strip() == b"1"
    assert not git(repo, "diff", old, "HEAD")
    assert git(repo, "branch", "--list", "backup/*").strip() == b"backup/previous"
    assert proxy(repo, "push", "--force-with-lease", "origin", "feature").returncode
    assert git(repo.parent / "origin.git", "rev-parse", "feature").strip() == old


@pytest.mark.parametrize("op,rule", [("merge", "local_merge"), ("pull", "sync"),
                                      ("rebase", "sync"), ("reset", "history")])
def test_native_policy_inherits_legacy_restrictions(repo, op, rule):
    with Store(db_path()) as store:
        store.use_workspace(store.get_workspace_by_slug("team").id)
        policy = gp.load(store)
        policy.rules.insert(0, gp.Rule(branch=["develop"], ops={rule: "deny"}))
        gp.save(store, policy)
    result = proxy(repo, op, *(["--soft"] if op == "reset" else []), "HEAD")
    assert result.returncode and "запрещено политикой" in result.stderr.decode()


@pytest.mark.parametrize("argv", [
    ["clean", "-fdx"], ["restore", "."], ["worktree", "remove", "../peer"], ["worktree", "prune"],
    ["reset", "--hard"], ["apply", "--index"], ["diff", "--out=file"], ["show", "--output", "file"],
    ["-c", "alias.old=clean -fdx", "old"], ["-c", "core.hooksPath=other", "status"],
    ["--work-tree=other", "status"], ["branch", "--list", "-D", "foo"], ["tag", "--list", "-d", "foo"],
    ["stash", "drop"], ["push", "--no-verify", "origin", "HEAD"], ["init"], ["fetch", "--prune"], ["future-command"],
])
def test_refused_before_git(argv, monkeypatch):
    from jwu.core import git_command
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("Git must not run"))
    with pytest.raises(ValueError):
        git_command.run(argv)
