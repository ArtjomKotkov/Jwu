"""No production Docker, database, worktree or stand is used by these tests."""
import asyncio
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import bounded_process, gitpolicy, jobcleanup, jobremoval, jobspace, todo
from jwu.core.store import JobWorktreeConflict, Store


class Docker:
    endpoint = "unix:///test/docker.sock"
    daemon = "test-daemon-1"
    socket = [1, 2, 3]
    peer_id = "a" * 64

    def __init__(self):
        self.calls = []
        self.peers = {}

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": self.endpoint}}}])
        assert cmd[:3] == ["docker", "--host", self.endpoint]
        args = cmd[3:]
        if args == ["info", "--format", "{{.ID}}"]:
            return 0, self.daemon
        if args == ["container", "ls", "-aq", "--no-trunc"]:
            return 0, "\n".join(self.peers)
        if args[:3] == ["inspect", "--type", "container"]:
            return 0, json.dumps([self.peers[ref] for ref in args[3:]])
        pytest.fail(f"unexpected operation: {cmd}")

    def bind(self, port):
        self.peers[self.peer_id] = {
            "Id": self.peer_id, "State": {"Running": False},
            "HostConfig": {"PortBindings": {"80/tcp": [{"HostPort": str(port)}]}},
            "NetworkSettings": {"Ports": None},
        }


@pytest.fixture
def env(tmp_path, monkeypatch, request):
    docker = Docker()
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setenv("JWU_SESSION_NAME", "test-owner")
    socket_identity = jobcleanup._socket_identity
    monkeypatch.setattr(jobcleanup, "_socket_identity",
                        lambda endpoint: docker.socket if endpoint.startswith("unix:") else socket_identity(endpoint))
    with Store(tmp_path / "jobcleanup.db") as store:
        job = store.create_job("TEST-1")
        if getattr(request, "param", "board") != "direct":
            store.add_job_record(job.id, f"{todo.SESSION_MARK} «test-owner»: TEST-1 — задача")
        yield store, job, docker


def _port(store, job, name="web"):
    # Only a temporary DB setting; allocation starts from a currently free ephemeral port.
    with closing(socket.socket()) as probe:
        probe.bind(("127.0.0.1", 0))
        base = probe.getsockname()[1]
    store.set_workspace_settings(store.workspace_id, {jobspace.PORTS_BASE_SETTING: str(base)})
    port = jobspace.allocate_ports(store, job.id, [name])[name]
    record = next(row for row in store.job_resources(job.id) if row["kind"] == "port" and row["ref"] == str(port))
    return record["id"], port


def _preview(store, job, docker, ids=None, session="test-owner"):
    return jobcleanup.preview(store, job.id, session=session, runner=docker, resource_ids=ids)


def _apply(store, job, docker, plan, session="test-owner", approved=True, discard=False):
    return jobcleanup.apply(store, job.id, session=session, runner=docker, preview_token=plan["preview_token"],
                            user_approved=approved, discard_local_changes=discard)


def test_exact_scoped_apply_from_second_connection_ignores_new_resources(env):
    store, job, docker = env
    rid, port = _port(store, job)
    plan = _preview(store, job, docker, [rid])
    assert plan["planned"] == [{"resource_id": rid, "kind": "port", "ref": str(port),
                                "identity": {"port": str(port), "daemon": docker.daemon}}]
    assert plan["preview_token"] and not plan["removed"]
    second = jobspace.allocate_ports(store, job.id, ["db"])["db"]
    assert second != port
    with Store(store.path, store.workspace_id) as other:
        report = _apply(other, job, docker, plan)
    assert [(r["resource_id"], r["ref"]) for r in report["removed"]] == [(rid, str(port))]
    assert [r["ref"] for r in store.job_resources(job.id)] == [str(second)]
    assert store.get_job(job.id).status == "active"
    with pytest.raises(jobspace.JobSpaceError, match="уже применялось"):
        _apply(store, job, docker, plan)


@pytest.mark.parametrize("change,reason", [
    ("stopped", "остановленного"), ("daemon", "состояние Docker"), ("socket", "состояние Docker"),
    ("replace", "регистрация изменилась"), ("meta", "регистрация изменилась"),
    ("dependent", "неподтверждёнными привязками"), ("other_workspace", "другой резерв"),
    ("bad_peers", "привязки всех"),
])
def test_changed_or_unverifiable_target_kept(env, change, reason):
    store, job, docker = env
    rid, port = _port(store, job)
    plan = _preview(store, job, docker)
    if change == "stopped":
        docker.bind(port)
    elif change == "daemon":
        docker.daemon = "another-daemon"
    elif change == "socket":
        docker.socket = [4, 5, 6]
    elif change == "replace":
        store.mark_job_resource_removed(rid)
        store.add_job_resource(job.id, "port", str(port), {"name": "replace"})
    elif change == "meta":
        with store.conn:
            store.conn.execute("UPDATE job_resources SET meta = ? WHERE id = ?", ('{"name":"new"}', rid))
    elif change == "dependent":
        store.add_job_resource(job.id, "compose", "any-project")
    elif change == "other_workspace":
        workspace = store.create_workspace("other", name="Test other")
        with Store(store.path, workspace.id) as foreign:
            other = foreign.create_job("OTHER-1")
            foreign.add_job_resource(other.id, "port", str(port), {"name": "another"})
    elif change == "bad_peers":
        docker.peers[docker.peer_id] = {"Id": docker.peer_id, "HostConfig": {}}
    report = _apply(store, job, docker, plan)
    assert report["blocked"] and not report["removed"]
    assert report["kept"][0]["resource_id"] == rid and reason in report["kept"][0]["reason"]
    assert any(r["ref"] == str(port) for r in store.job_resources(job.id))


def test_occupied_socket_is_not_released(env):
    store, job, docker = env
    rid, port = _port(store, job)
    plan = _preview(store, job, docker)
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as bound:
        bound.bind(("127.0.0.1", port))
        report = _apply(store, job, docker, plan)
        assert not report["removed"] and "порт занят" in report["kept"][0]["reason"]
        assert bound.getsockname()[1] == port
    assert store.job_resources(job.id)[0]["id"] == rid


def test_token_does_not_cross_workspace_and_owner_or_authorize_after_close(env):
    store, job, docker = env
    rid, _ = _port(store, job)
    assert not _preview(store, job, docker, session="not-owner")["planned"]
    plan = _preview(store, job, docker)
    with pytest.raises(jobspace.JobSpaceError, match="согласие"):
        _apply(store, job, docker, plan, approved=False)
    with pytest.raises(jobspace.JobSpaceError, match="тот же"):
        _apply(store, job, docker, plan, session="not-owner")
    foreign = store.create_workspace("foreign", name="Foreign")
    with Store(store.path, foreign.id) as scoped:
        other = scoped.create_job("OTHER-1")
        assert other.id == job.id and other.uid != job.uid
        with pytest.raises(jobspace.JobSpaceError, match="этой работы"):
            _apply(scoped, other, docker, plan)
    store.close_job(job.id, summary="closed, preserve resources", lifecycle_token=job.lifecycle_token)
    with pytest.raises(jobspace.JobSpaceError, match="активной работы"):
        _apply(store, job, docker, plan)
    assert store.job_resources(job.id)[0]["id"] == rid


def test_timeout_and_externally_selected_docker_refuse(env, monkeypatch):
    store, job, docker = env
    _port(store, job)
    monkeypatch.setenv("DOCKER_HOST", "ssh://outside")
    refused = _preview(store, job, docker)
    assert not docker.calls and "переопределён" in refused["kept"][0]["reason"]
    monkeypatch.delenv("DOCKER_HOST")
    plan = _preview(store, job, docker)
    with store.conn:
        store.conn.execute("UPDATE job_cleanup_previews SET expires_at = 0")
    with pytest.raises(jobspace.JobSpaceError, match="истекло"):
        _apply(store, job, docker, plan)


def test_empty_and_unsupported_types_do_not_contact_docker(env, tmp_path):
    store, job, docker = env
    assert not _preview(store, job, docker)["planned"]
    assert not docker.calls
    for kind in ("path", "network", "container", "volume", "image", "compose", "new-kind"):
        ref = str(tmp_path.resolve() / "outside") if kind == "path" else "outside"
        store.add_job_resource(job.id, kind, ref)
    plan = _preview(store, job, docker)
    assert not plan["preview_token"] and not plan["planned"] and len(plan["kept"]) == 7
    assert not docker.calls
    for ids in ([], [9999], [1, 1]):
        with pytest.raises(jobspace.JobSpaceError, match="ID ресурсов именно этой работы"):
            _preview(store, job, docker, ids)
    with pytest.raises(jobspace.JobSpaceError, match="Массовая уборка"):
        jobspace.cleanup(store, job.id, dry_run=False, runner=docker)
    assert not docker.calls


def _git(path, *args):
    return subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def worktree(tmp_path, env, monkeypatch):
    if shutil.which("lsof") is None:
        pytest.skip("real worktree removal integration requires lsof")
    # Do not inherit a host's Git hooks, aliases, filter or initialisation templates.
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "git-xdg"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    store, job, _ = env
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    jobs_dir = jobspace.set_jobs_dir(store, store.workspace_id, str(tmp_path / "copies"))
    copy = jobs_dir / jobspace.worktree_name(repo, job)
    _git(repo, "init", "--template=", "-b", "main")
    (repo / ".gitignore").write_text("reports/\n")
    (repo / "code.txt").write_text("baseline\n")
    _git(repo, "add", ".gitignore", "code.txt")
    _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "base")
    _git(repo, "worktree", "add", "-b", "topic", str(copy))
    # Redirect the live-origin probe to a disposable bare repo. No network.
    remote = tmp_path / "origin.git"
    _git(repo, "init", "--bare", "--template=", str(remote))
    board_job = jobcleanup._owner(store.get_job(job.id), "test-owner") is not None
    if board_job:
        _git(repo, "push", str(remote), "topic")
    _git(repo, "remote", "add", "origin", "https://example.invalid/team/repo.git")
    run = jobcleanup._run

    def test_origin(cmd):
        if cmd[0] == "git" and "ls-remote" in cmd and "--get-url" not in cmd:
            assert board_job, "direct cleanup must not query the remote"
            assert cmd[-2:] == ["https://example.invalid/team/repo.git", "refs/heads/topic"]
            return run(jobremoval._git(repo, "ls-remote", "--exit-code", "--refs", str(remote), cmd[-1]))
        return run(cmd)

    monkeypatch.setattr(jobcleanup, "_run", test_origin)
    policy = gitpolicy.load(store)
    policy.ops["worktree"] = "allow"
    gitpolicy.save(store, policy)
    rid = jobspace.register_resource(store, job.id, "worktree", str(copy))
    return repo, copy, rid


def _close_preview(store, job, **kw):
    return jobcleanup.preview(store, job.id, session="test-owner", after_close=True, **kw)


def _close_with(store, job, plan, session="test-owner"):
    return store.close_job(job.id, summary="test complete", cleanup_preview_token=plan["preview_token"], session=session)


def test_close_token_retry_validates_owner_and_exact_lifecycle(env):
    store, job, docker = env
    _port(store, job)
    plan = _close_preview(store, job, runner=docker)
    unused = _close_preview(store, job, runner=docker)
    unrelated = store.create_job("TEST-2")
    store.close_job(unrelated.id, lifecycle_token=unrelated.lifecycle_token)

    assert _close_with(store, job, plan) == (False, [job.task_key])
    after = store.get_job(job.id)
    notes = store.get_notes(job.task_key)
    resources = store.job_resources(job.id)
    calls = list(docker.calls)
    assert _close_with(store, job, plan) == (True, [])
    with pytest.raises(jobspace.JobSpaceError, match="той работы"):
        _close_with(store, unrelated, plan)
    with pytest.raises(jobspace.JobSpaceError, match="исходному превью"):
        _close_with(store, job, unused)
    with pytest.raises(jobspace.JobSpaceError, match="тот же подтверждённый владелец"):
        _close_with(store, job, plan, session="intruder")
    assert store.get_job(job.id) == after and store.get_notes(job.task_key) == notes

    store.add_job_record(job.id, f"{todo.SESSION_MARK} «next-owner»")
    store.add_job_record(job.id, f"{todo.SESSION_MARK} «test-owner»")
    with pytest.raises(jobspace.JobSpaceError, match="тот же подтверждённый владелец"):
        _close_with(store, job, plan)
    assert store.job_resources(job.id) == resources and docker.calls == calls


def test_close_token_seal_failure_rolls_back_close(env):
    store, job, docker = env
    _port(store, job)
    plan = _close_preview(store, job, runner=docker)
    before = store.get_job(job.id)
    store.conn.execute("CREATE TEMP TRIGGER fail_close_seal AFTER UPDATE ON job_cleanup_previews "
                       "BEGIN SELECT RAISE(FAIL, 'forced seal failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="forced seal failure"):
        _close_with(store, job, plan)
    assert store.get_job(job.id) == before and not store.get_notes(job.task_key)
    assert not store.conn.in_transaction
    store.conn.execute("DROP TRIGGER fail_close_seal")
    assert _close_with(store, job, plan) == (False, [job.task_key])
    assert _close_with(store, job, plan) == (True, [])


def test_empty_after_close_preview_does_not_issue_token(env):
    store, job, _ = env
    plan = _close_preview(store, job)
    assert plan["requires_status"] == "done" and not plan["preview_token"]
    assert not any(plan[g] for g in ("planned", "kept", "removed"))


def _git_removal(cmd):
    return cmd[0] == "git" and any(cmd[i:i+2] == ["worktree", "remove"] for i in range(4, len(cmd)))


def _no_removal(cmd):
    assert not _git_removal(cmd)
    return jobcleanup._run(cmd)


def _admin_path(copy):
    return Path(_git(copy, "rev-parse", "--absolute-git-dir").strip())


def test_clean_closed_worktree_deleted_without_extra_approval(env, worktree):
    store, job, _ = env
    repo, copy, rid = worktree
    sibling = copy.with_name("other-copy")
    _git(repo, "worktree", "add", "-b", "other", str(sibling))
    head = _git(copy, "rev-parse", "HEAD").strip()
    admin = _admin_path(copy)
    plan = _close_preview(store, job)
    item, = plan["planned"]
    assert item["action"] == "remove" and item["identity"]["remote_head"] == head
    assert item["local_losses"] == [] and not item["requires_approval"]
    assert set(item) == {"action", "resource_id", "kind", "ref", "identity", "local_losses", "requires_approval", "loss_digest"}
    with pytest.raises(jobspace.JobSpaceError, match="статус должен быть done"):
        _apply(store, job, jobcleanup._run, plan, approved=False)
    _close_with(store, job, plan)
    assert copy.is_dir() and store.get_job(job.id).status == "done"
    commands = []

    def run_git(cmd):
        commands.append(cmd)
        return jobcleanup._run(cmd)

    with Store(store.path, store.workspace_id) as peer:
        result = _apply(peer, job, run_git, plan, approved=False)
    assert result["removed"] == [{"resource_id": rid, "kind": "worktree", "ref": str(copy),
                                  "head": head, "remote_head": head}]
    assert not result["kept"] and "moved" not in result
    commands = [cmd for cmd in commands if _git_removal(cmd)]
    assert len(commands) == 1 and commands[0][-4:] == ["worktree", "remove", "--", str(copy)]
    assert not copy.exists() and not admin.exists() and sibling.is_dir() and repo.is_dir()
    assert list(copy.parent.iterdir()) == [sibling]
    assert _git(repo, "rev-parse", "refs/heads/topic").strip() == head
    assert store.job_worktree(job.id) is None
    historical, = store.job_resources(job.id, include_removed=True)
    assert historical["id"] == rid and historical["ref"] == str(copy) and historical["removed_at"]
    audit = store.get_job(job.id).records[-1]
    assert audit.branch == "topic" and audit.commit == head and item["loss_digest"] in audit.text
    with pytest.raises(jobspace.JobSpaceError, match="уже применялось"):
        _apply(store, job, _no_removal, plan)


@pytest.mark.parametrize("draft", [False, True], ids=["committed-message", "private-draft"])
def test_normal_commit_admin_message_must_be_reconstructible(env, worktree, draft):
    store, job, _ = env
    repo, copy, rid = worktree
    _git(copy, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "published")
    _git(repo, "push", str(repo.parent / "origin.git"), "topic")
    message = _admin_path(copy) / "COMMIT_EDITMSG"
    assert message.read_text() == "published\n"
    if draft:
        message.write_text("private draft\n")
        result = _close_preview(store, job, runner=_no_removal)
        assert "возможен черновик" in result["kept"][0]["reason"]
        assert not result["preview_token"] and message.read_text() == "private draft\n"
    else:
        plan = _close_preview(store, job)
        assert not plan["planned"][0]["local_losses"]
        _close_with(store, job, plan)
        result = _apply(store, job, jobcleanup._run, plan, approved=False)
        assert result["removed"] and result["removed"][0]["resource_id"] == rid and not copy.exists(), result


@pytest.mark.parametrize("change", ["ignored", "untracked", "tracked", "staged", "locked", "deny", "grant",
                                     "path", "branch", "symlink", "head", "index", "dependent", "remote"])
def test_worktree_refuses_changes_since_preview(env, worktree, change):
    store, job, _ = env
    repo, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    if change == "ignored":
        (copy / "reports").mkdir()
        (copy / "reports/log").write_text("ignored")
    elif change == "untracked":
        (copy / "new").write_text("untracked")
    elif change in {"tracked", "staged"}:
        (copy / "code.txt").write_text("changed")
        if change == "staged":
            _git(copy, "add", "code.txt")
    elif change == "locked":
        _git(repo, "worktree", "lock", "--reason", "keep", str(copy))
    elif change in {"deny", "grant"}:
        policy = gitpolicy.load(store)
        policy.ops["worktree"] = change
        gitpolicy.save(store, policy)
    elif change == "path":
        other = store.create_job("TEST-2")
        store.add_job_resource(other.id, "path", str(copy / "nested"))
    elif change == "branch":
        _git(copy, "switch", "-c", "replacement")
    elif change == "symlink":
        alternate = copy.with_name("alternate")
        copy.rename(alternate)
        copy.symlink_to(alternate)
    elif change == "head":
        _git(copy, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "new")
    elif change == "index":
        _git(copy, "update-index", "--assume-unchanged", "code.txt")
    elif change == "dependent":
        store.add_job_resource(job.id, "compose", "possibly-a-writer")
    elif change == "remote":
        _git(repo.parent / "origin.git", "update-ref", "-d", "refs/heads/topic")
    result = _apply(store, job, _no_removal, plan)
    assert result["kept"][0]["resource_id"] == rid and not result["removed"] and copy.exists()
    assert store.job_resources(job.id)[0]["ref"] == str(copy)


def _local_changes(copy):
    (copy / "code.txt").write_text("staged")
    _git(copy, "add", "code.txt")
    (copy / "code.txt").write_text("working")
    (copy / "draft").write_text("not tracked")
    (copy / "reports").mkdir()
    (copy / "reports/log").write_text("ignored data")


@pytest.mark.parametrize("change", [None, "new-file", "same-path"])
def test_local_losses_require_exact_separate_approval(env, worktree, change):
    store, job, _ = env
    repo, copy, rid = worktree
    _local_changes(copy)
    head = _git(copy, "rev-parse", "HEAD").strip()
    plan = _close_preview(store, job)
    item, = plan["planned"]
    losses = {loss["path"]: loss["types"] for loss in item["local_losses"]}
    assert item["requires_approval"] and losses["code.txt"] == ["staged", "unstaged"]
    assert losses["draft"] == ["untracked"] and losses["reports/log"] == ["ignored"]
    _close_with(store, job, plan)
    for approved, discard in ((False, False), (True, False), (False, True)):
        with pytest.raises(jobspace.JobSpaceError, match="перечень локальных потерь"):
            _apply(store, job, _no_removal, plan, approved=approved, discard=discard)
        assert copy.is_dir()
    if change:
        (copy / ("new-file" if change == "new-file" else "draft")).write_text("after preview")
        report = _apply(store, job, _no_removal, plan, discard=True)
        assert not report["removed"] and copy.is_dir() and store.job_worktree(job.id)["id"] == rid
    else:
        calls = []

        def run_git(cmd):
            if _git_removal(cmd):
                calls.append(cmd)
            return jobcleanup._run(cmd)

        report = _apply(store, job, run_git, plan, discard=True)
        assert report["removed"] and report["removed"][0]["resource_id"] == rid and not copy.exists(), report
        assert len(calls) == 1 and calls[0][-5:] == ["worktree", "remove", "--force", "--", str(copy)]
        assert _git(repo, "rev-parse", "refs/heads/topic").strip() == head


def _new_commit_without_editor_state(copy):
    # Exercise reachability, not the independent refusal of COMMIT_EDITMSG.
    commit = _git(copy, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                  "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "local only").strip()
    _git(copy, "update-ref", "HEAD", commit)


def test_unpushed_head_refused_even_when_tracking_ref_is_current(env, worktree):
    store, job, _ = env
    repo, copy, _ = worktree
    _new_commit_without_editor_state(copy)
    _git(repo, "update-ref", "refs/remotes/origin/topic", "topic")
    plan = _close_preview(store, job, runner=_no_removal)
    assert not plan["planned"] and "удалённой ветке" in plan["kept"][0]["reason"]
    assert copy.is_dir()


def test_reflog_only_local_commit_is_not_treated_as_recoverable(env, worktree):
    store, job, _ = env
    _, copy, _ = worktree
    _new_commit_without_editor_state(copy)
    _git(copy, "reset", "--hard", "HEAD^")
    plan = _close_preview(store, job, runner=_no_removal)
    assert not plan["planned"] and "удалённой ветке" in plan["kept"][0]["reason"]
    assert copy.is_dir()


@pytest.mark.parametrize("change", ["local-data", "policy"])
def test_late_file_or_policy_change_after_arming_blocks_git_removal(env, worktree, monkeypatch, change):
    store, job, _ = env
    _, copy, _ = worktree
    _local_changes(copy)
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    arm = jobcleanup._arm_remove
    with Store(store.path, store.workspace_id) as peer:
        def mutate_after_arming(*args):
            arm(*args)
            if change == "local-data":
                (copy / "reports/log").write_text("new data after arming")
            else:
                policy = gitpolicy.load(peer)
                policy.ops["worktree"] = "deny"
                gitpolicy.save(peer, policy)

        monkeypatch.setattr(jobcleanup, "_arm_remove", mutate_after_arming)
        report = _apply(store, job, _no_removal, plan, discard=True)
        why = "перечень локальных потерь изменились" if change == "local-data" else "Git-политика worktree: deny"
        assert not report["removed"] and why in report["kept"][0]["reason"] and copy.is_dir()
        assert not peer.conn.execute("SELECT 1 FROM job_cleanup_reservations").fetchone()


def test_clean_worktree_still_requires_explicit_git_ask(env, worktree):
    store, job, _ = env
    _, copy, _ = worktree
    policy = gitpolicy.load(store)
    policy.ops["worktree"] = "ask"
    gitpolicy.save(store, policy)
    plan = _close_preview(store, job)
    assert plan["planned"][0]["requires_approval"] and not plan["planned"][0]["local_losses"]
    _close_with(store, job, plan)
    with pytest.raises(jobspace.JobSpaceError, match="Git-политики"):
        _apply(store, job, _no_removal, plan, approved=False)
    assert copy.is_dir()


def test_loss_inspection_lists_worktree_and_admin_and_binds_bytes(env, worktree):
    store, job, _ = env
    _, copy, _ = worktree
    (copy / "code.txt").write_text("staged")
    _git(copy, "add", "code.txt")
    (copy / "code.txt").write_text("working")
    (copy / "draft").write_text("not tracked")
    (copy / "reports").mkdir()
    (copy / "reports/log").write_text("ignored data")
    (copy / "reports/quoted\nname").write_text("more data")
    admin = _admin_path(copy)
    def reports():
        res = store.job_worktree(job.id)
        return jobremoval.snapshot(store, job, res, _no_removal)
    first = reports()
    losses = {loss["path"]: loss["types"] for loss in first["local_losses"]}
    assert losses == {"code.txt": ["staged", "unstaged"], "draft": ["untracked"], "reports": ["ignored"],
                      "reports/log": ["ignored"], "reports/quoted\nname": ["ignored"]}
    assert reports()["loss_digest"] == first["loss_digest"]
    (copy / "draft").write_text("changed bytes")
    second = reports()
    assert second["local_losses"] == first["local_losses"] and second["loss_digest"] != first["loss_digest"]
    (admin / "logs/HEAD").write_bytes((admin / "logs/HEAD").read_bytes() * 2)
    third = reports()
    assert third["git_admin_files"] != second["git_admin_files"] and third["loss_digest"] != second["loss_digest"]


@pytest.mark.parametrize("entry", ["config.worktree", "logs/other", "refs/custom", "custom", "index.lock"])
def test_unknown_admin_data_is_kept_without_running_git(env, worktree, entry):
    store, job, _ = env
    _, copy, _ = worktree
    item = _admin_path(copy) / entry
    item.parent.mkdir(parents=True, exist_ok=True)
    item.write_bytes(b"not verified or reconstructible")
    plan = _close_preview(store, job, runner=lambda cmd: pytest.fail(str(cmd)))
    assert not plan["preview_token"] and not plan["planned"]
    assert "неподдерживаемые данные Git admin" in plan["kept"][0]["reason"]
    assert "inspection" not in plan["kept"][0] and item.read_bytes() == b"not verified or reconstructible"


@pytest.mark.parametrize("target", ["file", "directory", "gitfile", "admin-file", "admin-directory"])
def test_xattrs_and_resource_forks_are_kept(env, worktree, target):
    store, job, _ = env
    _, copy, _ = worktree
    admin = _admin_path(copy)
    path = {"file": copy / "code.txt", "directory": copy, "gitfile": copy / ".git",
            "admin-file": admin / "index", "admin-directory": admin}[target]
    if sys.platform == "darwin":
        name = "com.apple.ResourceFork" if target == "file" else "test.jwu.retained"
        result = subprocess.run(["/usr/bin/xattr", "-w", name, "retained metadata", str(path)], capture_output=True)
        if result.returncode:
            pytest.skip(result.stderr.decode(errors="replace"))
    else:
        try:
            os.setxattr(path, "user.jwu.retained", b"retained metadata")
        except (AttributeError, OSError) as exc:
            pytest.skip(f"test filesystem does not support xattrs: {exc}")
    plan = _close_preview(store, job, runner=_no_removal)
    assert not plan["preview_token"] and not plan["planned"]
    assert "xattrs или resource fork" in plan["kept"][0]["reason"]
    assert "inspection" not in plan["kept"][0] and copy.is_dir()


@pytest.mark.parametrize("target", ["copy", "file", "nested", "admin", "admin-logs", "gitfile"])
def test_mount_identity_mismatch_fails_before_reading_or_scanning_mount(env, worktree, monkeypatch, target):
    store, job, _ = env
    _, copy, _ = worktree
    admin = _admin_path(copy)
    nested = copy / "nested"
    nested.mkdir()
    item = {"copy": copy, "file": copy / "code.txt", "nested": nested,
            "admin": admin, "admin-logs": admin / "logs", "gitfile": copy / ".git"}[target]
    info = item.stat()
    identity = info.st_dev, info.st_ino
    real_mount = jobremoval._Native.mount
    real_scandir, real_read = os.scandir, os.read

    def mounted(fd):
        value = os.fstat(fd)
        return (value.st_dev, value.st_ino) == identity

    def mount(self, fd):
        # Simulate a bind of an entry from the same filesystem: lstat/fstat
        # still show the real identical st_dev/inode, only mount identity differs.
        return ("different mount",) if mounted(fd) else real_mount(self, fd)

    def scandir(path):
        if isinstance(path, int):
            assert not mounted(path)
        return real_scandir(path)

    def read(fd, size):
        assert not mounted(fd)
        return real_read(fd, size)

    monkeypatch.setattr(jobremoval._Native, "mount", mount)
    monkeypatch.setattr(os, "scandir", scandir)
    monkeypatch.setattr(os, "read", read)
    plan = _close_preview(store, job, runner=_no_removal)
    assert not plan["preview_token"] and not plan["planned"]
    assert "отдельное монтирование" in plan["kept"][0]["reason"]


@pytest.mark.parametrize("legacy_kind,ref_name", [
    ("path", "relative"), ("worktree", "relative"), ("reservation", "relative"),
    ("path", "dotdot"), ("path", "symlink"),
])
def test_ambiguous_historical_paths_block_preview(env, worktree, legacy_kind, ref_name):
    store, job, _ = env
    repo, copy, rid = worktree
    ws = store.create_workspace("legacy", name="Legacy")
    alias = copy.parent / "alias"
    alias.symlink_to(copy, target_is_directory=True)
    ref = {"relative": "cache/generated", "dotdot": f"{copy}/../unknown", "symlink": str(alias)}[ref_name]
    with Store(store.path, ws.id) as peer:
        other = peer.create_job("LEGACY-1")
        with peer.conn:
            if legacy_kind == "reservation":
                peer.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, ?, ?, 'legacy')",
                                  (other.uid, ref, str(repo)))
            else:
                peer.conn.execute("INSERT INTO job_resources (workspace_id, job_id, kind, ref, created_at) "
                                  "VALUES (?, ?, ?, ?, 'old')", (ws.id, other.uid, legacy_kind, ref))
        result = _close_preview(store, job)
        assert not result["planned"] and result["kept"][0]["resource_id"] == rid
        assert "историческая запись" in result["kept"][0]["reason"]
        assert copy.is_dir()


_DEPENDENT_RESOURCES = ["compose", "container", "network", "volume", "path", "port", "new-kind"]


def _dependent_ref(kind, copy):
    return {"path": str(copy.with_name("stand-files")), "port": "43371"}.get(kind, "stand")


@pytest.mark.parametrize("kind", [*_DEPENDENT_RESOURCES, "foreign-path"])
def test_dependency_registered_after_snapshot_prevents_removal(env, worktree, monkeypatch, kind):
    store, job, _ = env
    _, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    snapshot = jobremoval.snapshot
    with Store(store.path, store.workspace_id) as peer:
        other = peer.create_job("RACE-1")

        def register_after_snapshot(*args):
            result = snapshot(*args)
            assert not store.conn.in_transaction
            row = peer.conn.execute("SELECT phase FROM job_cleanup_reservations WHERE resource_id = ?", (rid,)).fetchone()
            assert row["phase"] == "checking"
            if kind == "foreign-path":
                peer.add_job_resource(other.id, "path", str(copy.with_name(copy.name.swapcase()) / "cache"))
            else:
                peer.add_job_resource(job.id, kind, _dependent_ref(kind, copy))
            return result

        monkeypatch.setattr(jobremoval, "snapshot", register_after_snapshot)
        report = _apply(store, job, _no_removal, plan)
        why = "пересекается" if kind == "foreign-path" else "неподтверждёнными связями"
        assert not report["removed"] and why in report["kept"][0]["reason"] and copy.is_dir()
        assert not peer.conn.execute("SELECT 1 FROM job_cleanup_reservations").fetchone()


def test_armed_removal_blocks_dependencies_but_not_other_jobs(env, worktree):
    store, job, _ = env
    repo, copy, rid = worktree
    unrelated = store.create_job("TEST-2")
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    ws = store.create_workspace("peer", name="Peer")
    with Store(store.path, store.workspace_id) as peer, Store(store.path, ws.id) as cross_scope:
        same_number = cross_scope.create_job("PEER-1")
        assert same_number.id == job.id and same_number.uid != job.uid

        def run_git(cmd):
            if _git_removal(cmd):
                assert not store.conn.in_transaction
                for kind in _DEPENDENT_RESOURCES:
                    with pytest.raises(JobWorktreeConflict, match="не завершено удаление"):
                        peer.add_job_resource(job.id, kind, _dependent_ref(kind, copy))
                with pytest.raises(ValueError, match="Статус изменить нельзя"):
                    peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
                with pytest.raises(JobWorktreeConflict, match="не завершено удаление"):
                    peer.add_job_record(job.id, f"{todo.SESSION_MARK} «next-owner»")
                with pytest.raises(JobWorktreeConflict, match="незавершённым удалением"):
                    peer.add_job_resource(unrelated.id, "path", str(copy / "cache"))
                assert peer.add_job_resource(unrelated.id, "compose", "peer-stand")
                assert cross_scope.add_job_resource(same_number.id, "container", "peer-stand")
            return jobcleanup._run(cmd)

        report = _apply(store, job, run_git, plan)
        assert report["removed"] and report["removed"][0]["resource_id"] == rid and not copy.exists(), report
        for kind in _DEPENDENT_RESOURCES:
            assert peer.add_job_resource(job.id, kind, _dependent_ref(kind, copy))
        with pytest.raises(ValueError, match="Статус изменить нельзя"):
            peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)


@pytest.mark.parametrize("lock_kind", ["loose-ref", "packed-ref", "packed-refs"])
@pytest.mark.parametrize("when", ["before-preview", "after-preview", "after-arming"])
def test_common_git_locks_keep_worktree_in_place(env, worktree, monkeypatch, lock_kind, when):
    store, job, _ = env
    repo, copy, rid = worktree
    common = repo / ".git"
    ref = common / "refs/heads/topic"
    if lock_kind != "loose-ref":
        _git(repo, "pack-refs", "--all", "--prune")
        assert not ref.exists() and "refs/heads/topic" in (common / "packed-refs").read_text()
        ref.parent.mkdir(parents=True, exist_ok=True)
    lock = common / "packed-refs.lock" if lock_kind == "packed-refs" else ref.with_name(ref.name + ".lock")
    if when == "before-preview":
        lock.write_text("foreign lock")
        report = _close_preview(store, job, runner=_no_removal)
        assert not report["planned"] and not report["preview_token"]
    else:
        plan = _close_preview(store, job)
        _close_with(store, job, plan)
        if when == "after-preview":
            lock.write_text("foreign lock")
        else:
            arm = jobcleanup._arm_remove

            def arm_then_lock(*args):
                arm(*args)
                lock.write_text("foreign lock")

            monkeypatch.setattr(jobcleanup, "_arm_remove", arm_then_lock)
        report = _apply(store, job, _no_removal, plan)
    assert report["kept"][0]["resource_id"] == rid and "замок Git" in report["kept"][0]["reason"]
    assert not report["removed"] and copy.is_dir() and lock.read_text() == "foreign lock"
    assert not store.conn.execute("SELECT 1 FROM job_cleanup_reservations").fetchone()


@pytest.mark.parametrize("after_preview", [False, True], ids=["preview", "apply"])
@pytest.mark.parametrize("probe", [(0, "reftable"), (0, "--show-ref-format"), (2, "")])
def test_removal_requires_confirmed_files_ref_backend(env, worktree, after_preview, probe):
    store, job, _ = env
    _, copy, rid = worktree

    def unsupported(cmd):
        if cmd[-2:] == ["rev-parse", "--show-ref-format"]:
            return probe
        return _no_removal(cmd)

    if after_preview:
        plan = _close_preview(store, job)
        _close_with(store, job, plan)
        report = _apply(store, job, unsupported, plan)
    else:
        report = _close_preview(store, job, runner=unsupported)
        assert not report["preview_token"] and not report["planned"]
    assert report["kept"][0]["resource_id"] == rid and "формат ссылок Git" in report["kept"][0]["reason"]
    assert not report["removed"] and copy.is_dir()


def test_packed_branch_removed_without_its_lock_and_other_ref_lock_untouched(env, worktree):
    store, job, _ = env
    repo, copy, rid = worktree
    _git(repo, "pack-refs", "--all", "--prune")
    refs = repo / ".git/refs/heads"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "main.lock").touch()
    assert not (refs / "topic").exists()
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    report = _apply(store, job, jobcleanup._run, plan)
    assert report["removed"] and report["removed"][0]["resource_id"] == rid and not copy.exists(), report
    assert (refs / "main.lock").is_file() and not (refs / "topic").exists()
    assert not (refs / "topic.lock").exists() and not (repo / ".git/packed-refs.lock").exists()


def test_worktree_with_open_file_refuses_preview_then_apply(env, worktree):
    store, job, _ = env
    _, copy, _ = worktree
    with (copy / "code.txt").open() as f:
        plan = _close_preview(store, job)
        assert not plan["planned"] and "открытые файлы" in plan["kept"][0]["reason"]
        assert f.read() == "baseline\n"
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    with (copy / "code.txt").open("a"):
        result = _apply(store, job, jobcleanup._run, plan)
    assert not result["removed"] and "открытые файлы" in result["kept"][0]["reason"]


@pytest.mark.parametrize("failure", ["admin", "mount", "inaccessible", "busy", "no-lsof"])
def test_final_gate_leaves_worktree_when_late_checks_fail(env, worktree, monkeypatch, failure):
    store, job, _ = env
    _, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    admin = _admin_path(copy)
    stamp = (copy / "code.txt").stat()
    arm = jobcleanup._arm_remove
    open_files = []

    def is_tracked(node):
        return (node.st_dev, node.st_ino) == (stamp.st_dev, stamp.st_ino)

    def arm_then_change(*args):
        arm(*args)
        if failure == "admin":
            (admin / "config.worktree").write_text("auxiliary data")
        elif failure == "mount":
            mount = jobremoval._Native.mount
            monkeypatch.setattr(jobremoval._Native, "mount", lambda self, fd:
                                ("new mount",) if is_tracked(os.fstat(fd)) else mount(self, fd))
        elif failure == "inaccessible":
            plain = jobremoval._Native.plain_metadata

            def unavailable(self, fd, node, name):
                if is_tracked(node):
                    raise PermissionError("metadata not readable")
                return plain(self, fd, node, name)

            monkeypatch.setattr(jobremoval._Native, "plain_metadata", unavailable)
        elif failure == "busy":
            open_files.append((copy / "code.txt").open())
        else:
            run = bounded_process.run

            def unsupported(cmd, *args, **kwargs):
                if cmd[0] == "lsof":
                    raise FileNotFoundError("lsof not installed")
                return run(cmd, *args, **kwargs)

            monkeypatch.setattr(bounded_process, "run", unsupported)

    monkeypatch.setattr(jobcleanup, "_arm_remove", arm_then_change)
    try:
        report = _apply(store, job, _no_removal, plan, approved=False)
    finally:
        for file in open_files:
            file.close()
    reason = {"admin": "данные Git admin", "mount": "отдельное монтирование", "busy": "открытые файлы",
              "inaccessible": "не удалось подтвердить состояние", "no-lsof": "через lsof"}[failure]
    kept, = report["kept"]
    assert reason in kept["reason"] and "state" not in kept and not report["removed"]
    assert (copy / "code.txt").read_text() == "baseline\n" and store.job_worktree(job.id)["id"] == rid
    assert jobcleanup._reservation(store, rid) is None


def test_armed_port_retains_checks_after_close(env):
    store, job, docker = env
    rid, port = _port(store, job)
    plan = _close_preview(store, job, runner=docker)
    _close_with(store, job, plan)
    with closing(socket.socket(socket.AF_INET, socket.SOCK_DGRAM)) as taken:
        taken.bind(("127.0.0.1", port))
        report = _apply(store, job, docker, plan)
    assert report["blocked"] and not report["removed"] and store.job_resources(job.id)[0]["id"] == rid


def test_ordinary_close_does_not_arm_cleanup_preview(env):
    store, job, docker = env
    rid, _ = _port(store, job)
    plan = _close_preview(store, job, runner=docker)
    store.close_job(job.id, summary="ordinary close", lifecycle_token=store.get_job(job.id).lifecycle_token)
    with pytest.raises(jobspace.JobSpaceError, match="исходным preview_token"):
        _apply(store, job, docker, plan)
    assert store.job_resources(job.id)[0]["id"] == rid


def test_port_finishes_if_a_peer_writes_ordinary_note_after_binding(env, monkeypatch):
    store, job, docker = env
    rid, _ = _port(store, job)
    plan = _close_preview(store, job, runner=docker)
    _close_with(store, job, plan)
    finish = jobcleanup._finish

    def finish_after_note(*args):
        with Store(store.path, store.workspace_id) as peer:
            peer.add_job_record(job.id, "ordinary note after the final port probe")
            with peer.conn:
                peer.conn.execute("UPDATE jobs SET updated_at = 'test-new-time' WHERE id = ?", (job.uid,))
        return finish(*args)

    monkeypatch.setattr(jobcleanup, "_finish", finish_after_note)
    result = _apply(store, job, docker, plan)
    assert not result["kept"] and result["removed"][0]["resource_id"] == rid
    assert not store.job_resources(job.id) and jobcleanup._reservation(store, rid) is None


def _old_worktree_plan(store, job, rid):
    # Simulate an already-issued receipt with a valid generation/owner; this
    # lets the test exercise the deletion boundary rather than token expiry.
    token = "a" * 64
    res = next(r for r in store.job_resources(job.id) if r["id"] == rid)
    entry = {"resource": res, "snapshot": {"head": "1" * 40, "remote_head": "1" * 40,
                                             "policy": ["allow"], "local_losses": [],
                                             "branch": "topic", "loss_digest": "1" * 64}}
    current = store.get_job(job.id)
    plan = {"entries": [entry], "kept": [], "claim": jobcleanup._owner(current, "test-owner"),
            "session": "test-owner", "job_generation": current.lifecycle_token,
            "after_close": True, "closed_generation": None}
    with store.conn:
        store.conn.execute("INSERT INTO job_cleanup_previews VALUES (?, ?, ?, ?, ?)",
                           (jobcleanup._hash(token), store.workspace_id, job.uid, time.time() + 60, jobcleanup._json(plan)))
    return {"preview_token": token}, entry


def test_legacy_worktree_receipt_cannot_arm_or_call_git_even_with_approval(env, worktree, monkeypatch):
    store, job, _ = env
    _, copy, rid = worktree
    plan, _ = _old_worktree_plan(store, job, rid)
    _close_with(store, job, plan)
    (copy / "late-file").write_text("new data after confirmation")
    forbidden = lambda *args, **kwargs: pytest.fail("must not arm or attempt a worktree removal")
    with pytest.raises(jobremoval.Keep, match="устарело"):
        jobremoval.remove(store, job, forbidden, store.job_worktree(job.id), {},
                          user_approved=True, discard_local_changes=True)
    monkeypatch.setattr(jobremoval, "remove", forbidden)
    report = _apply(store, job, forbidden, plan)
    assert not report["removed"] and "устарело" in report["kept"][0]["reason"]
    assert not store.conn.execute("SELECT 1 FROM job_cleanup_reservations").fetchone()
    assert store.job_worktree(job.id)["id"] == rid
    assert (copy / "late-file").read_text() == "new data after confirmation"


@pytest.mark.parametrize("change", ["note", "attempt", "target", "owner", "generation", "audit-failure"])
def test_worktree_finish_checks_exact_effect_not_ordinary_note(env, worktree, monkeypatch, change):
    store, job, _ = env
    _, copy, rid = worktree
    receipt, entry = _old_worktree_plan(store, job, rid)
    _close_with(store, job, receipt)
    receipt = receipt["preview_token"]
    attempt = jobcleanup._hash(receipt)
    current, plan, entries = jobcleanup._reserve(store, job.id, receipt, "test-owner", user_approved=True,
                                                  discard_local_changes=False)
    assert entries == [entry]
    with store.conn:
        store.conn.execute("UPDATE job_cleanup_reservations SET phase = 'removing' WHERE resource_id = ?", (rid,))
    monkeypatch.setattr(jobremoval, "confirm_paths_absent", lambda res, snap: None)
    with Store(store.path, store.workspace_id) as peer:
        before = peer.get_job(job.id)
        peer.add_job_record(job.id, "ordinary note while cleanup is finishing")
        assert peer.get_job(job.id).lifecycle_token == before.lifecycle_token
        with peer.conn:
            # Make the timestamps different even on a 1-second clock. A real
            # unrelated note is already present; the precision is incidental.
            peer.conn.execute("UPDATE jobs SET updated_at = 'test-another-time' WHERE id = ?", (job.uid,))
            if change == "target":
                other = {**entry, "snapshot": {**entry["snapshot"], "head": "2" * 40}}
                peer.conn.execute("UPDATE job_cleanup_reservations SET entry = ? WHERE resource_id = ?",
                                  (jobcleanup._json(other), rid))
            elif change == "attempt":
                peer.conn.execute("UPDATE job_cleanup_reservations SET attempt = 'different' WHERE resource_id = ?", (rid,))
            elif change == "owner":
                # Simulate a mismatched durable arm, not a normal claim API
                # that itself already refuses to write while armed.
                peer.conn.execute("UPDATE job_cleanup_reservations SET claim = 0 WHERE resource_id = ?", (rid,))
            elif change == "generation":
                peer.conn.execute("UPDATE jobs SET lifecycle_token = 'new-generation' WHERE id = ?", (job.uid,))
    kept = []
    if change == "audit-failure":
        store.conn.execute("CREATE TEMP TRIGGER deny_worktree_audit BEFORE INSERT ON job_records "
                           "BEGIN SELECT RAISE(ABORT, 'test audit failure'); END")
        with pytest.raises(sqlite3.IntegrityError, match="test audit failure"):
            jobcleanup._finish(store, current, plan, "test-owner", attempt, entries, kept)
    elif change == "generation":
        with pytest.raises(jobspace.JobSpaceError, match="Работа изменилась"):
            jobcleanup._finish(store, current, plan, "test-owner", attempt, entries, kept)
    else:
        removed = jobcleanup._finish(store, current, plan, "test-owner", attempt, entries, kept)
        if change == "note":
            assert removed[0]["resource_id"] == rid and not kept
            assert not store.job_resources(job.id) and jobcleanup._reservation(store, rid) is None
            return
        assert not removed and kept[0]["state"] == "uncertain"
    assert store.job_worktree(job.id)["id"] == rid and jobcleanup._reservation(store, rid)["phase"] == "removing"


def test_close_token_cannot_cross_job_or_lifecycle(env, worktree):
    store, job, _ = env
    plan = _close_preview(store, job)
    other = store.create_job("TEST-2")
    with pytest.raises(jobspace.JobSpaceError, match="этой работы"):
        _close_with(store, other, plan)
    store.set_job_status(job.id, "paused")
    store.set_job_status(job.id, "active")
    with pytest.raises(jobspace.JobSpaceError, match="Работа изменилась"):
        _close_with(store, job, plan)
    assert store.get_job(job.id).status == "active"


@pytest.mark.parametrize("applied", [True, False])
def test_uncertain_git_removal_retains_registry_and_never_replays(env, worktree, applied):
    store, job, _ = env
    _, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)

    def uncertain(cmd):
        if _git_removal(cmd):
            if applied:
                assert jobcleanup._run(cmd)[0] == 0
            return 2, ""
        return jobcleanup._run(cmd)

    result = _apply(store, job, uncertain, plan)
    assert not result["removed"] and result["kept"][0]["state"] == "uncertain"
    assert copy.exists() != applied and store.job_resources(job.id)[0]["id"] == rid
    with Store(store.path, store.workspace_id) as peer:
        with peer.conn:
            peer.conn.execute("UPDATE job_cleanup_reservations SET expires_at = 0 WHERE resource_id = ?", (rid,))
        pending = _close_preview(peer, job, runner=_no_removal)
        assert pending["kept"][0]["state"] == "uncertain" and not pending["preview_token"]
        with pytest.raises(ValueError, match="Статус изменить нельзя"):
            peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
        with pytest.raises(jobspace.JobSpaceError, match="уже применялось"):
            _apply(peer, job, _no_removal, plan)


def test_exit_zero_does_not_release_registry_without_proof_of_removal(env, worktree):
    store, job, _ = env
    _, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)

    def false_success(cmd):
        return (0, "") if _git_removal(cmd) else jobcleanup._run(cmd)

    result = _apply(store, job, false_success, plan, approved=False)
    assert not result["removed"] and result["kept"][0]["state"] == "uncertain"
    assert copy.is_dir() and store.job_worktree(job.id)["id"] == rid
    assert jobcleanup._reservation(store, rid)["phase"] == "removing"


def test_confirmed_removal_with_failed_audit_keeps_durable_fence(env, worktree):
    store, job, _ = env
    _, copy, rid = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    with store.conn:
        store.conn.execute("CREATE TRIGGER block_removal_audit BEFORE INSERT ON job_records "
                           "WHEN NEW.text LIKE 'Удалена рабочая копия%' BEGIN SELECT RAISE(ABORT, 'audit refused'); END")
    report = _apply(store, job, jobcleanup._run, plan)
    assert not copy.exists() and not report["removed"] and report["kept"][0]["state"] == "uncertain"
    assert store.job_resources(job.id)[0]["id"] == rid
    row = store.conn.execute("SELECT phase FROM job_cleanup_reservations WHERE resource_id = ?", (rid,)).fetchone()
    assert row["phase"] == "removing"


@pytest.mark.parametrize("change_owner", [False, True], ids=["reopen", "claim"])
def test_claim_while_checking_blocks_removal_but_rejected_reopen_does_not(env, worktree, monkeypatch, change_owner):
    store, job, _ = env
    _, copy, _ = worktree
    plan = _close_preview(store, job)
    _close_with(store, job, plan)
    snapshot = jobremoval.snapshot
    with Store(store.path, store.workspace_id) as peer:
        def revalidate(*args):
            expected = snapshot(*args)
            if change_owner:
                peer.add_job_record(job.id, f"{todo.SESSION_MARK} «next-owner»")
            else:
                with pytest.raises(ValueError, match="Статус изменить нельзя"):
                    peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
            return expected

        monkeypatch.setattr(jobremoval, "snapshot", revalidate)
        if change_owner:
            with pytest.raises(jobspace.JobSpaceError, match="тот же подтверждённый владелец"):
                _apply(store, job, _no_removal, plan)
            assert copy.is_dir()
        else:
            assert _apply(store, job, jobcleanup._run, plan)["removed"]
            assert not copy.exists() and peer.get_job(job.id).status == "done"
        assert not peer.conn.execute("SELECT 1 FROM job_cleanup_reservations").fetchone()


def test_mcp_cli_scoped_contract_and_separate_close(env, monkeypatch):
    store, job, docker = env
    rid, _ = _port(store, job)
    monkeypatch.setattr(jobcleanup, "_run", docker)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    monkeypatch.setattr(mcp, "_job_write_store", lambda workspace: store)
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, "_resolve", lambda slug: workspace)
    prefix = ["--workspace", workspace.slug, "job"]
    runner = CliRunner()
    bare = runner.invoke(cli.app, ["job", "cleanup", str(job.id)])
    assert bare.exit_code == 1
    preview = runner.invoke(cli.app, [*prefix, "cleanup", str(job.id), "--json", "--resource-id", str(rid)])
    assert preview.exit_code == 0, preview.exception
    token = json.loads(preview.stdout)["preview_token"]
    invalid = runner.invoke(cli.app, [*prefix, "cleanup", str(job.id), "--apply", token])
    assert invalid.exit_code == 1 and store.job_resources(job.id)
    no_close = runner.invoke(cli.app, [*prefix, "done", str(job.id), "--cleanup"])
    assert no_close.exit_code == 1 and store.get_job(job.id).status == "active"
    no_delete = runner.invoke(cli.app, [*prefix, "delete", str(job.id), "--yes", "--force"])
    assert no_delete.exit_code == 1 and store.job_resources(job.id)
    inventory = asyncio.run(mcp.jwu_job_cleanup(job.id, workspace=workspace.slug, resource_ids=[rid]))
    assert inventory["kept"][0]["resource_id"] == rid and not inventory["preview_token"]
    with pytest.raises(ValueError, match="MCP не подтверждает владельца"):
        asyncio.run(mcp.jwu_job_cleanup(job.id, dry_run=False, workspace=workspace.slug,
                                        preview_token=token, user_approved=True))
    result = runner.invoke(cli.app, [*prefix, "cleanup", str(job.id), "--apply", token, "--yes", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)["removed"][0]["resource_id"] == rid
    assert not store.job_resources(job.id) and store.get_job(job.id).status == "active"


@pytest.mark.parametrize("local_changes", [False, True])
def test_cli_clean_without_ask_and_local_losses_only_with_exact_consent(env, worktree, monkeypatch, local_changes):
    store, job, _ = env
    _, copy, rid = worktree
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    workspace = store.get_workspace(store.workspace_id)
    prefix, runner = ["--workspace", workspace.slug, "job"], CliRunner()
    cleanup = [*prefix, "cleanup", str(job.id)]
    if local_changes:
        _local_changes(copy)
        display = runner.invoke(cli.app, [*cleanup, "--after-close"])
        assert display.exit_code == 0, display.exception
        for label in ("Будут потеряны", "'code.txt': staged, unstaged", "'draft': untracked", "'reports/log': ignored"):
            assert label in display.stdout
    preview = runner.invoke(cli.app, [*cleanup, "--after-close", "--json"])
    assert preview.exit_code == 0, preview.exception
    token = json.loads(preview.stdout)["preview_token"]
    closed = runner.invoke(cli.app, [*prefix, "done", str(job.id), "--summary", "finished", "--cleanup-preview", token])
    assert closed.exit_code == 0, closed.output
    apply = [*cleanup, "--apply", token, "--json"]
    if local_changes:
        assert runner.invoke(cli.app, [*apply, "--yes"]).exit_code == 1 and copy.is_dir()
        apply += ["--yes", "--discard-local-changes"]
    result = runner.invoke(cli.app, apply)
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["removed"][0]["resource_id"] == rid and not copy.exists()


def test_shared_mcp_refuses_close_token_and_local_cli_handoff_works(env, monkeypatch):
    store, job, docker = env
    rid, _ = _port(store, job)
    monkeypatch.setattr(jobcleanup, "_run", docker)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    monkeypatch.setattr(mcp, "_job_write_store", lambda workspace: store)
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, "_resolve", lambda slug: workspace)
    prefix, runner = ["--workspace", workspace.slug, "job"], CliRunner()
    forged = f"{todo.SESSION_MARK} «spoof»"
    with pytest.raises(ValueError, match="штатном взятии"):
        asyncio.run(mcp.jwu_job_add(job.id, forged, workspace=workspace.slug))
    assert runner.invoke(cli.app, [*prefix, "add", str(job.id), forged, "--no-git"]).exit_code == 1
    result = runner.invoke(cli.app, [*prefix, "cleanup", str(job.id), "--after-close", "--json", "--resource-id", str(rid)])
    assert result.exit_code == 0, result.exception
    plan = json.loads(result.stdout)
    assert plan["requires_status"] == "done"
    token = plan["preview_token"]
    with pytest.raises(ValueError, match="MCP не подтверждает владельца"):
        asyncio.run(mcp.jwu_job_close(job.id, "finished", workspace=workspace.slug, cleanup_preview_token=token))
    assert store.get_job(job.id).status == "active" and store.job_resources(job.id)[0]["id"] == rid
    close_args = [*prefix, "done", str(job.id), "--summary", "finished", "--cleanup-preview", token]
    assert runner.invoke(cli.app, close_args, env={"JWU_SESSION_NAME": "not-owner"}).exit_code == 1
    assert store.get_job(job.id).status == "active"
    closed = runner.invoke(cli.app, close_args)
    assert closed.exit_code == 0, closed.exception
    result = runner.invoke(cli.app, [*prefix, "cleanup", str(job.id), "--apply", token, "--yes", "--json"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["removed"][0]["resource_id"] == rid
    assert not store.job_resources(job.id) and store.get_job(job.id).status == "done"


def test_local_cli_close_token_requires_explicit_workspace(env, monkeypatch):
    store, job, docker = env
    _port(store, job)
    monkeypatch.setattr(jobcleanup, "_run", docker)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    monkeypatch.setattr(mcp, "_job_write_store", lambda workspace: store)
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, "_resolve", lambda slug: workspace)
    runner = CliRunner()
    inventory = asyncio.run(mcp.jwu_job_cleanup(job.id, after_close=True, workspace=workspace.slug))
    assert not inventory["preview_token"] and not inventory["planned"] and not docker.calls
    preview = runner.invoke(cli.app, ["--workspace", workspace.slug, "job", "cleanup", str(job.id), "--after-close", "--json"])
    assert preview.exit_code == 0, preview.exception
    plan = json.loads(preview.stdout)
    args = ["job", "done", str(job.id), "--summary", "finished", "--cleanup-preview", plan["preview_token"]]
    assert runner.invoke(cli.app, args).exit_code == 1
    both = runner.invoke(cli.app, ["--workspace", workspace.slug, *args, "--lifecycle-token", job.lifecycle_token])
    assert both.exit_code == 1 and "либо" in both.output
    assert store.get_job(job.id).status == "active"
    result = runner.invoke(cli.app, ["--workspace", workspace.slug, *args])
    assert result.exit_code == 0, result.exception
    assert store.get_job(job.id).status == "done" and store.job_resources(job.id)
    after, notes = store.get_job(job.id), store.get_notes(job.task_key)
    repeated = runner.invoke(cli.app, ["--workspace", workspace.slug, *args])
    assert repeated.exit_code == 0 and "уже завершена" in repeated.stdout
    assert store.get_job(job.id) == after and store.get_notes(job.task_key) == notes
    assert store.job_resources(job.id)
    applied = runner.invoke(cli.app, ["--workspace", workspace.slug, "job", "cleanup", str(job.id),
                                     "--apply", plan["preview_token"], "--yes", "--json"])
    assert applied.exit_code == 0, applied.exception
    assert json.loads(applied.stdout)["removed"] and not store.job_resources(job.id)


def test_owner_epoch_is_checked_even_when_same_role_is_reassigned(env):
    store, job, docker = env
    rid, _ = _port(store, job)
    plan = _preview(store, job, docker)
    store.add_job_record(job.id, f"{todo.SESSION_MARK} «next-owner»")
    store.add_job_record(job.id, f"{todo.SESSION_MARK} «test-owner»")
    with pytest.raises(jobspace.JobSpaceError, match="тот же подтверждённый владелец"):
        _apply(store, job, docker, plan)
    assert store.job_resources(job.id)[0]["id"] == rid


def test_failed_port_audit_rolls_back_release_but_does_not_replay_consumed_token(env):
    store, job, docker = env
    rid, _ = _port(store, job)
    plan = _preview(store, job, docker)
    with store.conn:
        store.conn.execute("CREATE TEMP TRIGGER deny_audit BEFORE INSERT ON job_records "
                           "BEGIN SELECT RAISE(ABORT, 'test audit failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="test audit failure"):
        _apply(store, job, docker, plan)
    assert store.job_resources(job.id)[0]["id"] == rid
    with Store(store.path, store.workspace_id) as other:
        with pytest.raises(jobspace.JobSpaceError, match="уже применялось"):
            _apply(other, job, docker, plan)
        assert _apply(other, job, docker, _preview(other, job, docker))["removed"][0]["resource_id"] == rid


def test_apply_revalidates_selected_docker_context_before_any_daemon_call(env):
    store, job, docker = env
    _port(store, job)
    plan = _preview(store, job, docker)
    docker.endpoint = "ssh://external.example.invalid"
    docker.calls.clear()
    report = jobcleanup.apply(store, job.id, session="test-owner", preview_token=plan["preview_token"],
                              user_approved=True, runner=docker)
    assert not report["removed"] and "не локальный" in report["kept"][0]["reason"]
    assert docker.calls == [["docker", "context", "inspect"]]


def test_port_probe_allows_unrelated_write_but_prevents_duplicate_cleanup(env):
    store, job, docker = env
    rid, _ = _port(store, job)
    first = _preview(store, job, docker)
    second = _preview(store, job, docker)
    with Store(store.path, store.workspace_id) as peer:
        peer.conn.execute("PRAGMA busy_timeout = 0")

        def concurrent(cmd):
            assert not store.conn.in_transaction
            if cmd == ["docker", "context", "inspect"]:
                peer.create_job("UNRELATED")
                competing = _apply(peer, job, lambda _: pytest.fail("duplicate probed Docker"), second)
                assert competing["kept"][0]["resource_id"] == rid and not competing["removed"]
            return docker(cmd)

        assert _apply(store, job, concurrent, first)["removed"][0]["resource_id"] == rid
        assert not peer.job_resources(job.id)


def test_port_rechecks_registry_changed_during_docker_probe(env):
    store, job, docker = env
    rid, port = _port(store, job)
    plan = _preview(store, job, docker)
    with Store(store.path, store.workspace_id) as peer:
        def concurrent(cmd):
            if cmd == ["docker", "context", "inspect"]:
                with peer.conn:
                    peer.conn.execute("UPDATE job_resources SET meta = ? WHERE id = ?", (json.dumps({"name": "new"}), rid))
            return docker(cmd)

        report = _apply(store, job, concurrent, plan)
    assert not report["removed"] and "регистрация изменилась" in report["kept"][0]["reason"]
    assert store.job_resources(job.id)[0]["ref"] == str(port)


@pytest.mark.parametrize("kind", ["filemode", "same-stat", "autocrlf"])
def test_hidden_tracked_changes_are_shown_as_losses(env, worktree, kind):
    store, job, _ = env
    _, copy, _ = worktree
    file = copy / "code.txt"
    if kind == "filemode":
        _git(copy, "config", "core.filemode", "false")
        file.chmod(0o755)
        assert not _git(copy, "status", "--porcelain")
    elif kind == "same-stat":
        _git(copy, "config", "core.trustctime", "false")
        _git(copy, "config", "core.checkStat", "minimal")
        saved = file.stat()
        file.write_bytes(b"modified\n")  # same size, then restore mtime
        os.utime(file, ns=(saved.st_atime_ns, saved.st_mtime_ns))
    else:
        _git(copy, "config", "core.autocrlf", "true")
        file.write_bytes(b"baseline\r\n")
        assert _git(copy, "hash-object", "--path=code.txt", "code.txt") == _git(copy, "rev-parse", "HEAD:code.txt")

    def fake_clean_status(cmd):
        # Force a clean porcelain result for both stat-cache and filtered bytes:
        # the independent byte/mode check must still reject this checkout.
        if "--porcelain=v1" in cmd and kind != "filemode":
            return 0, ""
        return jobcleanup._run(cmd)

    report = _close_preview(store, job, runner=fake_clean_status)
    assert report["planned"][0]["local_losses"] == [{"path": "code.txt", "types": ["unstaged"]}]
    assert report["planned"][0]["requires_approval"] and report["preview_token"]


@pytest.mark.parametrize("fd", [1, 2])
def test_subprocess_output_limit_stops_child_while_running(tmp_path, fd):
    marker = tmp_path / "completed"
    script = "import os, sys\nfor _ in range(128): os.write(int(sys.argv[1]), b'x'*65536)\nopen(sys.argv[2], 'w').close()"
    with pytest.raises(bounded_process.OutputLimitExceeded):
        bounded_process.run([sys.executable, "-c", script, str(fd), str(marker)], max_output=1024)
    assert not marker.exists()


def test_subprocess_combines_budget_and_retains_small_streams():
    cmd = [sys.executable, "-c", "import os; os.write(1, b'out'); os.write(2, b'err')"]
    assert bounded_process.run(cmd, max_output=6) == (0, b"out", b"err")
    with pytest.raises(bounded_process.OutputLimitExceeded):
        bounded_process.run(cmd, max_output=5)


@pytest.mark.parametrize("env", ["direct"], indirect=True)
class TestDirectWorktree:
    local = jobcleanup.LocalCliSession("")

    def plan(self, store, job, rid):
        return jobcleanup.preview(store, job.id, session=self.local, after_close=True, resource_ids=[rid])

    def test_scoped_cli_unpublished_topic_integrated_in_local_main(self, env, worktree, monkeypatch):
        store, job, _ = env
        repo, copy, rid = worktree
        _new_commit_without_editor_state(copy)
        _git(repo, "merge", "--ff-only", "topic")
        _git(repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "--allow-empty", "-m", "later on main")
        head, main = (_git(repo, "rev-parse", ref).strip() for ref in ("refs/heads/topic", "refs/heads/main"))
        assert head != main and not _git(repo.parent / "origin.git", "for-each-ref", "refs/heads")
        note = store.add_job_record(job.id, "Historical direct job, with no board assignment")
        policy = gitpolicy.load(store)
        policy.ops["worktree"] = "ask"
        gitpolicy.save(store, policy)
        workspace = store.get_workspace(store.workspace_id)
        monkeypatch.delenv("JWU_SESSION_NAME")
        monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
        monkeypatch.setattr(mcp, "_job_write_store", lambda workspace: store)
        monkeypatch.setattr(mcp, "_resolve", lambda slug: workspace)
        args = ["--workspace", workspace.slug, "job"]
        cleanup = [*args, "cleanup", str(job.id)]
        runner = CliRunner()
        inventory = asyncio.run(mcp.jwu_job_cleanup(job.id, workspace=workspace.slug, after_close=True, resource_ids=[rid]))
        assert not inventory["planned"] and not inventory["preview_token"]
        assert not json.loads(runner.invoke(cli.app, [*cleanup, "--after-close", "--json"]).stdout)["preview_token"]
        preview = runner.invoke(cli.app, [*cleanup, "--after-close", "--resource-id", str(rid), "--json"])
        assert preview.exit_code == 0, preview.output
        plan = json.loads(preview.stdout)
        assert not plan["kept"], plan
        item, = plan["planned"]
        assert item["requires_approval"] and not item["local_losses"]
        assert item["identity"] == {"repo": str(repo), "branch": "topic", "head": head, "remote": "team/repo",
                                    "main_ref": "refs/heads/main", "main_head": main}
        token = plan["preview_token"]
        with pytest.raises(ValueError, match="MCP не подтверждает владельца"):
            asyncio.run(mcp.jwu_job_close(job.id, "done", workspace=workspace.slug, cleanup_preview_token=token))
        with pytest.raises(jobspace.JobSpaceError, match="локальный CLI"):
            _close_with(store, job, plan, session="")
        close = runner.invoke(cli.app, [*args, "done", str(job.id), "--summary", "done", "--cleanup-preview", token])
        assert close.exit_code == 0 and store.get_job(job.id).status == "done" and copy.is_dir(), close.output
        with pytest.raises(ValueError, match="MCP не подтверждает владельца"):
            asyncio.run(mcp.jwu_job_cleanup(job.id, dry_run=False, workspace=workspace.slug, preview_token=token, user_approved=True))
        with pytest.raises(jobspace.JobSpaceError, match="локальный CLI"):
            _apply(store, job, _no_removal, plan, session="test-owner")
        apply = [*cleanup, "--apply", token, "--json"]
        assert runner.invoke(cli.app, apply).exit_code == 1 and copy.is_dir()
        result = runner.invoke(cli.app, [*apply, "--yes"])
        assert result.exit_code == 0 and json.loads(result.stdout)["removed"][0]["resource_id"] == rid, result.output
        assert not copy.exists() and not store.job_resources(job.id)
        assert _git(repo, "rev-parse", "refs/heads/topic").strip() == head
        assert _git(repo, "rev-parse", "refs/heads/main").strip() == main
        records = store.get_job(job.id).records
        assert note in records and not any(todo.looks_like_claim(r.text) for r in records)

    @pytest.mark.parametrize("change,reason", [("unmerged", "история"), ("reflog", "история"), ("dirty", "потерь"),
        ("stash", "stash"), ("draft", "черновик"), ("claim", "владельца"), ("malformed", "владельца")])
    def test_no_local_proof(self, env, worktree, change, reason):
        store, job, _ = env
        _, copy, rid = worktree
        if change in {"unmerged", "reflog"}:
            _new_commit_without_editor_state(copy)
            if change == "reflog":
                _git(copy, "reset", "--hard", "HEAD^")
        elif change == "dirty":
            _local_changes(copy)
        elif change == "stash":
            (copy / "code.txt").write_text("not integrated")
            _git(copy, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "stash", "push")
        elif change == "draft":
            (_admin_path(copy) / "COMMIT_EDITMSG").write_text("private draft")
        else:
            store.add_job_record(job.id, f"{todo.SESSION_MARK} «other»" if change == "claim" else f" {todo.SESSION_MARK} ?")
        report = self.plan(store, job, rid)
        assert not report["preview_token"] and reason in report["kept"][0]["reason"], report
        assert copy.is_dir() and store.job_worktree(job.id)["id"] == rid

    @pytest.mark.parametrize("when", ["before-close", "before-apply"])
    def test_claim_invalidates_receipt(self, env, worktree, when):
        store, job, _ = env
        _, copy, rid = worktree
        plan = self.plan(store, job, rid)
        if when == "before-apply":
            _close_with(store, job, plan, session=self.local)
        store.add_job_record(job.id, f"{todo.SESSION_MARK} «test-owner»")
        new_role = jobcleanup.LocalCliSession("test-owner")
        with pytest.raises(jobspace.JobSpaceError, match="локальный CLI"):
            if when == "before-close":
                _close_with(store, job, plan, session=new_role)
            else:
                _apply(store, job, _no_removal, plan, session=new_role)
        assert copy.is_dir() and store.job_worktree(job.id)["id"] == rid
        assert store.get_job(job.id).status == ("active" if when == "before-close" else "done")

    def test_close_rechecks_selected_registry_row(self, env, worktree):
        store, job, _ = env
        _, copy, rid = worktree
        plan = self.plan(store, job, rid)
        with store.job_write():
            store.conn.execute("UPDATE job_resources SET created_at = 'replaced' WHERE id = ?", (rid,))
        with pytest.raises(jobspace.JobSpaceError, match="регистрация изменилась"):
            _close_with(store, job, plan, session=self.local)
        assert store.get_job(job.id).status == "active" and copy.is_dir()

    @pytest.mark.parametrize("change", ["main", "deny", "dirty"])
    def test_late_change_preserves_copy(self, env, worktree, change, monkeypatch):
        store, job, _ = env
        repo, copy, rid = worktree
        plan = self.plan(store, job, rid)
        _close_with(store, job, plan, session=self.local)
        arm = jobcleanup._arm_remove

        def change_after_arm(*args):
            arm(*args)
            if change == "main":
                _new_commit_without_editor_state(repo)  # even a still-reachable, advanced main is a new proof
            elif change == "dirty":
                (copy / "draft").write_text("keep me")
            else:
                policy = gitpolicy.load(store)
                policy.ops["worktree"] = "deny"
                gitpolicy.save(store, policy)

        monkeypatch.setattr(jobcleanup, "_arm_remove", change_after_arm)
        report = _apply(store, job, _no_removal, plan, session=self.local)
        assert report["kept"] and not report["removed"] and copy.is_dir() and store.job_worktree(job.id)["id"] == rid

    def test_report_and_port_still_need_board_owner(self, env):
        store, job, _ = env
        port, _ = _port(store, job)
        # Model a pre-existing registry row; direct jobs cannot start reports either.
        with store.job_write():
            report = store._insert_job_resource(job.uid, "report", "test", {})
        for rid in (port, report):
            plan = self.plan(store, job, rid)
            assert plan["kept"][0]["resource_id"] == rid and not plan["preview_token"]
