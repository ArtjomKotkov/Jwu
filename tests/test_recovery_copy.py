import subprocess
from pathlib import Path

import pytest

from jwu.core import gitpolicy, linked_worktree, local_ops, recovery_copy as rc
from jwu.core.store import Store


def git(root, *args):
    return subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True).stdout


@pytest.fixture
def pair(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(root / "cfg"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "")
    repo = root / "main"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "remote", "add", "origin", "https://example.invalid/team/test.git")
    (repo / "a").write_bytes(b"base")
    (repo / "b").write_bytes(b"other")
    (repo / "empty").write_bytes(b"")
    (repo / ".gitignore").write_text("ignored\n")
    git(repo, "add", ".")
    git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
    with Store(root / "db") as store:
        store.add_workspace_path(store.workspace_id, str(repo))
        policy = gitpolicy.load(store)
        policy.ops["worktree_create"] = "allow"
        gitpolicy.save(store, policy)
        copies = []
        for session in ("old", "new"):
            with store.job_write():
                job = store.create_assigned_job(session, session, session)
            path = root / session
            git(repo, "worktree", "add", "-b", session, str(path))
            identity = linked_worktree.identify(rc._runner, path, source=repo)
            store.register_job_worktree(job.id, str(path), dict(repo=str(repo), branch=session,
                                        relation="owned", **identity.registration_meta()), session=session)
            copies.append(path)
        yield store, *copies


def call(pair, paths, token="", **kw):
    return rc.copy_changes(pair[0], 1, 2, paths, session="new", apply=bool(token),
                           user_approved=bool(token), preview_token=token, **kw)


def index(root):
    return Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "index"


def test_binary_and_recreated(pair):
    _, src, dst = pair
    (src / "a").write_bytes(b"\0stage")
    git(src, "add", "a")
    (src / "a").write_bytes(b"base")
    git(src, "rm", "b")
    (src / "b").write_bytes(b"recreated")
    (src / "new").write_bytes(b"new")
    (src / "ignored").write_bytes(b"secret")
    (src / "extra").write_bytes(b"extra")
    before = index(src).read_bytes()
    paths = ["a", "untracked:b", "untracked:new"]
    preview = call(pair, paths)
    assert preview["files"][0]["staged"] and preview["files"][0]["worktree"]
    assert preview["files"][1]["staged"] and preview["files"][1]["untracked"]
    assert not (dst / "new").exists()
    assert call(pair, paths, preview["preview_token"])["applied"]
    assert index(src).read_bytes() == before
    assert git(dst, "show", ":a") == b"\0stage"
    assert (dst / "a").read_bytes() == b"base"
    assert not git(dst, "ls-files", "b", "new")
    assert (dst / "b").read_bytes() == b"recreated"
    assert (dst / "new").read_bytes() == b"new"
    assert not (dst / "ignored").exists() and not (dst / "extra").exists()
    with pytest.raises(rc.CopyError):
        call(pair, paths, preview["preview_token"])


def test_owner_cli_checks_target_before_copy(pair, monkeypatch):
    from typer.testing import CliRunner
    from jwu.cli import main

    store, src, dst = pair
    monkeypatch.setenv("JWU_DB_PATH", store.path)
    monkeypatch.setenv("JWU_SESSION_NAME", "new")
    (src / "a").write_text("change")
    args = ["-W", "work", "job", "copy-changes", "1", "2", "--file", "a",
            "--lifecycle-token", store.get_job(2).lifecycle_token]
    runner = CliRunner()
    assert runner.invoke(main.app, args, input="y\n").exit_code != 0
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    assert runner.invoke(main.app, args[:-1]+["old"]).exit_code != 0
    assert runner.invoke(main.app, args + ["--apply"]).exit_code != 0
    result = runner.invoke(main.app, args)
    assert result.exit_code == 0, (result.output, result.exception)
    assert (dst / "a").read_bytes() == b"base"
    assert not store.get_job(2).records
    result = runner.invoke(main.app, args + ["--apply", "--writers-stopped"], input="y\n")
    assert result.exit_code == 0, (result.output, result.exception)
    assert (dst / "a").read_bytes() == b"change"
    assert "№1" in store.get_job(2).records[-1].text
    assert not store.get_job(1).records


def test_layers(pair):
    _, src, dst = pair
    (src / "a").write_text("staged")
    git(src, "add", "a")
    (src / "a").write_text("work")
    (src / "b").unlink()
    with pytest.raises(rc.CopyError):
        call(pair, ["worktree:a"])
    paths = ["staged:a", "worktree:b"]
    call(pair, paths, call(pair, paths)["preview_token"])
    assert (dst / "a").read_bytes() == git(dst, "show", ":a") == b"staged"
    assert not (dst / "b").exists() and git(dst, "show", ":b") == b"other"


def test_preserve_local_permissions(pair):
    _, src, dst = pair
    (src / "a").write_text("new")
    (dst / "a").chmod(0o640)
    call(pair, ["a"], call(pair, ["a"])["preview_token"])
    assert (dst / "a").stat().st_mode & 0o777 == 0o640


def test_target_intent_for_tracked_empty_file_is_not_clean(pair):
    _, src, dst = pair
    (src / "empty").write_text("change")
    git(src, "add", "empty")
    git(dst, "rm", "--cached", "empty")
    git(dst, "add", "-N", "empty")
    before = index(dst).read_bytes()
    with pytest.raises(rc.CopyError):
        call(pair, ["empty"])
    assert index(dst).read_bytes() == before and (dst / "empty").read_bytes() == b""


@pytest.mark.parametrize("victim", ["new-0", "candidate"])
def test_interrupt_after_candidate_unlink(pair, monkeypatch, victim):
    _, src, dst = pair
    (src / "a").write_text("new")
    git(src, "add", "a")
    token = call(pair, ["a"])["preview_token"]
    before = index(dst).read_bytes()
    unlink = Path.unlink

    def interrupt(path, *args, **kwargs):
        unlink(path, *args, **kwargs)
        if path.parent.name == "index.lock" and path.name == victim:
            raise KeyboardInterrupt

    monkeypatch.setattr(Path, "unlink", interrupt)
    with pytest.raises(KeyboardInterrupt):
        call(pair, ["a"], token)
    assert (dst / "a").read_bytes() == b"base" and index(dst).read_bytes() == before
    assert not index(dst).with_name("index.lock").exists()


@pytest.mark.parametrize("victim", ["a", "index"])
def test_interrupt_immediately_after_backup_rename(pair, monkeypatch, victim):
    _, src, dst = pair
    (src / "a").write_text("new")
    git(src, "add", "a")
    token = call(pair, ["a"])["preview_token"]
    before = index(dst).read_bytes()
    rename = rc.os.rename

    def interrupt(name, backup, **kw):
        rename(name, backup, **kw)
        if name == victim and backup.name.startswith("old-") and not backup.suffix:
            raise KeyboardInterrupt

    monkeypatch.setattr(rc.os, "rename", interrupt)
    with pytest.raises(KeyboardInterrupt):
        call(pair, ["a"], token)
    assert (dst / "a").read_bytes() == b"base" and index(dst).read_bytes() == before
    assert not index(dst).with_name("index.lock").exists()


def test_refusals(pair):
    store, src, dst = pair
    (src / "a").write_text("new")
    (src / "new").write_text("password=marker")
    (src / "ignored").write_text("x")
    (src / "link").symlink_to("a")
    for name in ("../a", ".git/config", "untracked:.env", "a*", "new", "untracked:new",
                 "untracked:link", "untracked:ignored", "/a", "b"):
        with pytest.raises(rc.CopyError) as e:
            call(pair, [name])
        assert "marker" not in str(e.value)
    with pytest.raises(rc.CopyError):
        rc.copy_changes(store, 1, 2, ["a"], session="old")
    token = call(pair, ["a"])["preview_token"]
    (src / "a").write_text("changed")
    with pytest.raises(rc.CopyError):
        call(pair, ["a"], token)
    (dst / "ignored").write_text("foreign")
    with pytest.raises(rc.CopyError):
        call(pair, ["a"])
    assert (dst / "a").read_bytes() == b"base"


@pytest.mark.parametrize("foreign", [False, True])
def test_failure(pair, monkeypatch, foreign):
    _, src, dst = pair
    (src / "a").write_text("new")
    git(src, "add", "a")
    before = index(dst).read_bytes()
    token = call(pair, ["a"])["preview_token"]
    original = rc._install

    def fail(fd, leaf, *args):
        if leaf == "index":
            if foreign:
                (dst / "a").write_text("foreign")
            raise OSError("interrupted")
        original(fd, leaf, *args)

    monkeypatch.setattr(rc, "_install", fail)
    with pytest.raises(rc.CopyError):
        call(pair, ["a"], token)
    assert index(dst).read_bytes() == before
    assert (dst / "a").read_text() == ("foreign" if foreign else "base")
    assert index(dst).with_name("index.lock").exists() == foreign


def test_stash_policy_and_approval(pair):
    store, src, dst = pair
    (src / "b").write_text("stash")
    git(src, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "stash", "push")
    stash = git(src, "rev-parse", "refs/stash")
    (src / "a").write_text("different")
    preview = call(pair, ["a"])
    with pytest.raises(rc.CopyError):
        rc.copy_changes(store, 1, 2, ["a"], session="new", apply=True,
                        preview_token=preview["preview_token"])
    policy = gitpolicy.load(store)
    policy.ops["add"] = "deny"
    gitpolicy.save(store, policy)
    with pytest.raises(rc.CopyError, match="Политика"):
        call(pair, ["a"], preview["preview_token"])
    assert (dst / "a").read_text() == "base"
    assert git(dst, "rev-parse", "refs/stash") == stash


def test_hidden_and_conflicted_index(pair):
    _, src, dst = pair
    (src / "a").write_text("change")
    git(dst, "update-index", "--assume-unchanged", "b")
    with pytest.raises(rc.CopyError, match="флаг"):
        call(pair, ["a"])
    git(dst, "update-index", "--no-assume-unchanged", "b")
    (src / "other").write_text("intent")
    git(src, "add", "-N", "other")
    with pytest.raises(rc.CopyError, match="добавление"):
        call(pair, ["a"])
    git(src, "add", "other")
    oid = git(src, "rev-parse", "HEAD:b").strip()
    subprocess.run(["git", "-C", str(src), "update-index", "--index-info"], check=True,
                   input=b"0 " + b"0" * len(oid) + b"\tb\n100644 " + oid + b" 2\tb\n")
    with pytest.raises(rc.CopyError, match="Конфликт"):
        call(pair, ["a"])


def test_postcheck_failure_restores_index_and_tree(pair, monkeypatch):
    _, src, dst = pair
    (src / "a").write_text("staged")
    git(src, "add", "a")
    (src / "a").write_text("work")
    (src / "extra").write_text("extra")
    paths = ["a", "untracked:extra"]
    before = index(dst).read_bytes()
    token = call(pair, paths)["preview_token"]
    check = rc._check_tree

    def race(ident, expected):
        check(ident, expected)
        if "extra" in expected:
            (src / "a").write_text("source changed")

    monkeypatch.setattr(rc, "_check_tree", race)
    with pytest.raises(rc.CopyError):
        call(pair, paths, token)
    assert (src / "a").read_text() == "source changed"
    assert index(dst).read_bytes() == before and (dst / "a").read_text() == "base"
    assert not (dst / "extra").exists() and not index(dst).with_name("index.lock").exists()


def test_owner_preview_other_connection_and_stale_generation(pair):
    store, src, dst = pair
    (src / "a").write_text("work")
    paths = ["worktree:a"]
    slug = store.get_workspace(store.workspace_id).slug
    with local_ops.scoped_workspace(store.path, slug, write=False) as (reader, _):
        preview = rc.copy_changes(reader, 1, 2, paths, session="new")
    assert preview == call(pair, paths)
    with store.job_write():
        store.conn.execute("UPDATE jobs SET lifecycle_token='next' WHERE num=2")
        store.conn.execute("UPDATE job_assignments SET lifecycle_token='next' WHERE session='new'")
    with pytest.raises(rc.CopyError, match="превью"):
        call(pair, paths, preview["preview_token"])
    assert (dst / "a").read_text() == "base"
