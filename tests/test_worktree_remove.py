"""Уборка рабочих копий под политикой: jwu_git_worktree_remove, хук, sweep."""

import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from jwu.core import gitguard as gg
from jwu.core import gitops as go
from jwu.core import gitpolicy as gp
from jwu.core import sweep
from jwu.core.store import Store


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr("jwu.core.jobremoval.check_mounts", lambda *args: None)
    monkeypatch.setattr(go, "patch_dir", lambda: tmp_path / "backups")
    origin = tmp_path / "proj" / "app.git"
    origin.mkdir(parents=True)
    sh(origin, "init", "-q", "--bare", "-b", "main")
    repo = tmp_path / "app"
    sh(tmp_path, "clone", "-q", str(origin), str(repo))
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        sh(repo, "config", k, v)
    (repo / "a.txt").write_text("1\n")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "init")
    sh(repo, "push", "-q", "origin", "main")
    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    store.add_workspace_path(ws.id, str(repo))
    yield store, repo, tmp_path
    store.close()


def agent_tree(repo, name="agent-abc"):
    """Как harness: копия в .claude/worktrees на ветке worktree-<имя>, правки — в индексе."""
    path = repo / ".claude" / "worktrees" / name
    sh(repo, "worktree", "add", "-q", "-b", f"worktree-{name}", str(path))
    (path / "a.txt").write_text("changed\n")
    (path / "new.txt").write_text("new\n")
    sh(path, "add", "-A")
    (path / "loose.txt").write_text("untracked\n")          # и неотслеживаемое — тоже в бэкап
    return path


def test_policy_knows_worktree_op(env):
    store = env[0]
    pol = gp.ensure(store)
    assert "worktree" in gp.OPS and pol.ops["worktree"] == "ask"
    pol.rules.insert(0, gp.Rule(name="main владельца", branch=["main"], ops={"worktree": "allow"}))
    pol = gp.save(store, pol)
    assert gp.decide(pol, "worktree", branch="main", where="main").level == "allow"
    assert gp.decide(pol, "worktree", branch="dev", where="main").level == "ask"


def test_remove_agent_tree_with_staged_changes(env):
    store, repo, tmp = env
    path = agent_tree(repo)
    with pytest.raises(go.Blocked) as e:
        go.worktree_remove(store, str(path))
    assert e.value.level == "ask" and path.exists()
    res = go.worktree_remove(store, str(path), user_approved=True)
    assert res["ok"] and not path.exists() and res["branch"] == "worktree-agent-abc" and not res["branch_deleted"]
    assert res["branch_kept"] and "worktree-agent-abc" in sh(repo, "branch", "--list")
    assert "agent-abc" not in sh(repo, "worktree", "list")
    b = res["backup"]
    assert b["files"] == 3 and b["ref"].startswith(go.BACKUP_PREFIX) and "-worktree-agent-abc" in b["ref"]
    assert sh(repo, "rev-parse", "--verify", b["ref"])
    # патч накладывается на main — правки агента не потеряны
    sh(repo, "apply", "--index", b["patch"])
    assert (repo / "a.txt").read_text() == "changed\n" and (repo / "loose.txt").exists()
    # undo по бэкапу копии не сбрасывает main, а подсказывает, как вернуть
    ctx = go.context(store, str(repo))
    with pytest.raises(go.GitOpError, match="бэкап убранной копии"):
        go.undo(ctx, b["ref"], user_approved=True)


def test_allowed_by_rule_without_yes(env):
    store, repo, _ = env
    pol = gp.ensure(store)
    pol.rules.insert(0, gp.Rule(name="main владельца", branch=["main"], ops={"worktree": "allow"}))
    gp.save(store, pol)
    path = agent_tree(repo, "agent-x")
    with pytest.raises(go.Blocked):
        go.worktree_remove(store, str(path))
    pol.rules.insert(0, gp.Rule(name="копия", branch=["worktree-agent-x"], ops={"worktree": "allow"}))
    gp.save(store, pol)
    assert go.worktree_remove(store, str(path))["ok"] and not path.exists()


def test_refuses_outside_allowed_places_and_non_worktrees(env):
    store, repo, tmp = env
    other = tmp / "elsewhere"
    sh(repo, "worktree", "add", "-q", "-b", "side", str(other))
    with pytest.raises(go.GitOpError, match="только копии"):
        go.worktree_remove(store, str(other), user_approved=True)
    assert other.exists()
    plain = repo / ".claude" / "worktrees" / "not-a-tree"
    plain.mkdir(parents=True)
    with pytest.raises(go.GitOpError, match="не рабочая копия"):
        go.worktree_remove(store, str(plain), user_approved=True)


def test_job_branch_is_left_for_a_separate_operation(env):
    from jwu.core import jobspace

    store, repo, tmp = env
    jobspace.set_jobs_dir(store, store.workspace_id, str(tmp / "jobs"))
    path = tmp / "jobs" / "app-job7"
    sh(repo, "worktree", "add", "-q", "-b", "PROJ-7-fix", str(path))
    pol = gp.ensure(store)
    pol.ops["worktree"] = "allow"
    gp.save(store, pol)
    res = go.worktree_remove(store, str(path))
    assert res["ok"] and not path.exists() and not res["branch_deleted"]
    assert res["branch_kept"] and "PROJ-7-fix" in sh(repo, "branch", "--list")


def test_prune_from_repo_root_only_reports_and_does_not_lock_unrelated_writes(env):
    import shutil

    store, repo, _ = env
    path = agent_tree(repo, "agent-gone")
    shutil.rmtree(path)
    before = sh(repo, "worktree", "list", "--porcelain")
    assert str(path) in before
    other = store.create_workspace("other", name="Other")
    policy = gp.load(store)
    policy.ops["worktree"] = "grant"
    gp.save(store, policy)
    entered, resume = Event(), Event()

    def report():
        with Store(store.path, store.workspace_id) as reader:
            def runner(cmd):
                assert not reader.conn.in_transaction
                assert cmd[3:5] == ["worktree", "list"]
                entered.set()
                assert resume.wait(10)
                return go._run(cmd)

            return go.worktree_remove(reader, str(repo), runner=runner)

    with ThreadPoolExecutor(max_workers=1) as pool, Store(store.path, other.id) as writer:
        pending = pool.submit(report)
        assert entered.wait(10)
        try:
            writer.conn.execute("PRAGMA busy_timeout=0")
            assert writer.create_job("OTHER-1").id == 1
        finally:
            resume.set()
        res = pending.result(timeout=10)

    assert res["ok"] and res["report_only"] and res["prunable"] == [str(path)]
    assert res["pruned"] == [] and res["removed"] is None
    assert sh(repo, "worktree", "list", "--porcelain") == before
    assert gp.pending_grants(store) == []


def test_proxy_preserves_busy_branch(env, monkeypatch, capsys):
    import json
    from jwu.cli.git_proxy import run

    store, repo, _ = env
    agent_tree(repo, "agent-busy")
    monkeypatch.setenv("JWU_DB_PATH", store.path)
    before = sh(repo, "rev-parse", "worktree-agent-busy")
    args = ["-C", str(repo), "branch", "-D", "worktree-agent-busy"]
    with pytest.raises(ValueError, match="согласие"):
        run(args)
    preview = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert preview["operation"] == "delete_branch" and preview["branch"] == "worktree-agent-busy"
    monkeypatch.setenv("JWU_GIT_APPROVAL", preview["snapshot"])
    assert run(args) != 0
    assert sh(repo, "rev-parse", "worktree-agent-busy") == before


@pytest.mark.parametrize("cmd", ["git worktree remove --force .claude/worktrees/agent-a", "git worktree prune",
                                 "git -C . worktree remove x"])
def test_hook_sends_worktree_to_tool(env, cmd):
    store, repo, tmp = env
    v = gg.check(cmd, str(repo), store, [str(tmp / "s.db")])
    assert not v.allow and "jwu_git_worktree_remove" in v.reason


def test_hook_sends_plain_worktree_add_to_protected_create(env):
    store, repo, tmp = env
    verdict = gg.check("git worktree add -b topic copy", str(repo), store, [str(tmp / "s.db")])
    assert not verdict.allow and "jwu_job_worktree" in verdict.reason


def test_hook_lets_list_and_ignores_heredoc_data(env):
    store, repo, tmp = env
    db = [str(tmp / "s.db")]
    assert gg.check("git worktree list --porcelain", str(repo), store, db).allow
    assert gg.check("cat > f.py <<'EOF'\ngit push\ngit worktree remove x\nEOF\necho ok", str(repo), store, db).allow
    assert gg.check("python3 - <<'PY'\ngit commit -m x\nPY", str(repo), store, db).allow
    assert not gg.check("bash <<EOF\ngit push\nEOF", str(repo), store, db).allow          # тело читает shell
    assert not gg.check("cat <<EOF\n$(git push)\nEOF", str(repo), store, db).allow       # подстановка выполнится
    assert gg.check("cat <<'EOF'\n$(git push)\nEOF", str(repo), store, db).allow          # в кавычках — данные
    assert not gg.check("cat > f <<'EOF'\nx\nEOF\ngit push", str(repo), store, db).allow  # после тела — команда


def test_hook_ignores_non_bash_tools(env, monkeypatch, capsys):
    import io
    import json

    store, repo, tmp = env
    monkeypatch.setenv("JWU_DB_PATH", str(tmp / "s.db"))
    for tool in ("EnterWorktree", "ExitWorktree", "Agent"):
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(
            {"tool_name": tool, "tool_input": {"command": "git worktree add x"}, "cwd": str(repo)})))
        gg.main()
    assert capsys.readouterr().out == ""


def test_sweep_finds_idle_agent_trees_but_does_not_remove_them(env):
    store, repo, tmp = env
    path = agent_tree(repo, "agent-old")
    fresh = agent_tree(repo, "agent-fresh")
    runner = lambda cmd: (1, "") if cmd[0] == "docker" else go._run(cmd)  # noqa: E731
    later = time.time() + 3 * 3600
    plan = sweep.scan(store, runner=runner, now=later)
    found = [i["path"] for i in plan["orphan_worktrees"] if i.get("kind") == "agent"]
    assert str(path) in found and str(fresh) in found                   # обе «старые» через 3 часа
    plan_now = sweep.scan(store, runner=runner)
    assert not [i for i in plan_now["orphan_worktrees"] if i.get("kind") == "agent"]   # сейчас — живые
    plan["orphan_worktrees"] = [i for i in plan["orphan_worktrees"] if i["path"] == str(path)]
    res = sweep.apply(store, ["orphan_worktrees"], runner=runner, plan=plan)
    assert path.exists() and fresh.exists() and not res["done"]["orphan_worktrees"]
    assert res["errors"] and not sh(repo, "for-each-ref", "refs/jwu/backup/")


def test_cli_rule_with_worktree_op(env, monkeypatch):
    from typer.testing import CliRunner

    from jwu.cli import main as cli

    store, repo, tmp = env
    monkeypatch.setenv("JWU_DB_PATH", str(tmp / "s.db"))
    run = lambda *a: CliRunner().invoke(cli.app, ["-W", "work", "git", *a])  # noqa: E731
    r = run("rule", "add", "--repo", "demo/demo", "--branch", "main", "--at", "1", "--name", "main владельца",
            "--op", "commit=allow", "--op", "push=ask", "--op", "force_push=deny", "--op", "history=ask",
            "--op", "sync=ask", "--op", "discard=ask", "--op", "delete_branch=allow", "--op", "worktree=allow")
    assert "нет" in r.output or r.exit_code == 2                    # репозитория в политике ещё нет
    assert run("repo", "set", "demo/demo").exit_code == 0
    r = run("rule", "add", "--repo", "demo/demo", "--branch", "main", "--at", "1", "--name", "main владельца",
            "--op", "commit=allow", "--op", "push=ask", "--op", "force_push=deny", "--op", "history=ask",
            "--op", "sync=ask", "--op", "discard=ask", "--op", "delete_branch=allow", "--op", "worktree=allow")
    assert r.exit_code == 0, r.output
    out = " ".join(run("policy", "show").output.split())
    assert "main владельца" in out and "worktree allow" in out
    r = run("policy", "check", "worktree", "--repo", "demo/demo", "--branch", "main", "--where", "main")
    text = " ".join(r.output.split())
    assert "allow" in text and "main владельца" in text


def test_removes_tree_locked_by_claude_code(env):
    store, repo, _ = env
    path = agent_tree(repo, "agent-locked")
    reason = "claude agent agent-locked (pid 1 start Thu Nov  5 08:39:28 2026)"
    sh(repo, "worktree", "lock", "--reason", reason, str(path))
    res = go.worktree_remove(store, str(path), user_approved=True)
    assert res["ok"] and not path.exists() and res["unlocked"] == reason
    assert "agent-locked" not in sh(repo, "worktree", "list") and res["backup"]["files"] == 3


def test_harness_tree_locked_without_reason_is_unlocked(env):
    store, repo, _ = env
    path = agent_tree(repo, "agent-bare")
    sh(repo, "worktree", "lock", str(path))
    res = go.worktree_remove(store, str(path), user_approved=True)
    assert res["ok"] and not path.exists() and res["unlocked"] == "без причины"


def test_foreign_lock_refused_before_backup(env):
    store, repo, _ = env
    path = agent_tree(repo, "agent-held")
    sh(repo, "worktree", "lock", "--reason", "на флешке", str(path))
    with pytest.raises(go.GitOpError, match="не Claude Code.*на флешке"):
        go.worktree_remove(store, str(path), user_approved=True)
    assert path.exists() and "agent-held" in sh(repo, "worktree", "list")
    assert not sh(repo, "for-each-ref", "refs/jwu/backup/")


def test_legacy_job_cleanup_never_unlocks_a_registered_worktree(env):
    from jwu.core import jobspace

    store, repo, tmp = env
    held, ours = tmp / "jobs" / "app-job8", tmp / "jobs" / "app-job9"
    jobs = {}
    for p, b in ((held, "PROJ-8"), (ours, "PROJ-9")):
        sh(repo, "worktree", "add", "-q", "-b", b, str(p))
        jobs[p] = store.create_job(b).id
        store.add_job_resource(jobs[p], "worktree", str(p), {"repo": str(repo), "branch": b})
    sh(repo, "worktree", "lock", "--reason", "claude agent agent-y (pid 1 start x)", str(ours))
    sh(repo, "worktree", "lock", "--reason", "держу", str(held))
    runner = lambda cmd: (1, "") if cmd[0] == "docker" else go._run(cmd)  # noqa: E731
    for path in (ours, held):
        with pytest.raises(go.GitOpError, match="Копия зарегистрирована"):
            go.worktree_remove(store, str(path), user_approved=True, runner=runner)
        rep = jobspace.cleanup(store, jobs[path], dry_run=True, runner=runner)
        assert rep.kept and not rep.removed and path.exists()
        with pytest.raises(jobspace.JobSpaceError, match="Массовая уборка"):
            jobspace.cleanup(store, jobs[path], dry_run=False, force=True, runner=runner)
    assert go.tree_lock(str(repo), str(held)) == "держу"
    assert go.tree_lock(str(repo), str(ours)).startswith("claude agent")


def test_exact_removal_allows_peer_writes_but_blocks_registration_of_the_same_path(env):
    from jwu.core import jobspace

    store, repo, tmp = env
    path = agent_tree(repo)
    unrelated = agent_tree(repo, "agent-peer")
    alias = tmp / "alias"
    alias.symlink_to(path.parent, target_is_directory=True)
    workspace = store.create_workspace("peer")
    checks = []

    with Store(store.path, workspace.id) as peer:
        peer.conn.execute("PRAGMA busy_timeout = 0")

        def runner(cmd):
            assert not store.conn.in_transaction, cmd
            if cmd[3:] == ["add", "-A"]:
                rows = peer.conn.execute("SELECT ref FROM worktree_removals").fetchall()
                assert [row["ref"] for row in rows] == [str(path.resolve())]
                job = peer.create_job("PEER-1")
                with pytest.raises(jobspace.JobSpaceError, match="бронью удаления"):
                    jobspace.register_resource(peer, job.id, "worktree", str(alias / path.name))
                with pytest.raises(jobspace.JobSpaceError, match="бронью удаления"):
                    jobspace.register_resource(peer, job.id, "path", str(path.resolve()))
                rid = jobspace.register_resource(peer, job.id, "worktree", str(unrelated))
                checks.append((job.id, rid))
            return go._run(cmd)

        assert go.worktree_remove(store, str(alias / path.name), user_approved=True, runner=runner)["ok"]
        [(jid, rid)] = checks
        assert peer.job_worktree(jid)["id"] == rid and unrelated.exists()
        assert not path.exists() and not peer.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


@pytest.mark.parametrize("reported_success", [True, False])
def test_exact_removal_keeps_reservation_when_git_and_disk_do_not_agree(env, reported_success):
    store, repo, _ = env
    path = agent_tree(repo)
    remove = ["worktree", "remove", "--force", str(path.resolve())]

    def runner(cmd):
        if cmd[3:] == remove:
            if reported_success:
                return 0, ""  # no removal despite success
            assert go._run(cmd)[0] == 0
            return 124, "unknown result"  # removal took effect but was not confirmed
        return go._run(cmd)

    with pytest.raises(go.GitOpError, match="Не удалось подтвердить исход операции.*Не повторяйте"):
        go.worktree_remove(store, str(path), user_approved=True, runner=runner)
    assert path.exists() == reported_success
    assert "worktree-agent-abc" in sh(repo, "branch", "--list")
    assert sh(repo, "for-each-ref", "refs/jwu/backup/")
    with Store(store.path, store.workspace_id) as observer:
        row = observer.conn.execute("SELECT * FROM worktree_removals").fetchone()
        assert row["ref"] == str(path.resolve()) and row["branch"] == "worktree-agent-abc" and row["head"]
        with pytest.raises(go.GitOpError, match="бронью удаления"):
            go.worktree_remove(observer, str(path), user_approved=True)
        with pytest.raises(go.GitOpError, match="бронью удаления|резервация удаления"):
            go.worktree_remove(observer, str(repo), user_approved=True)


def test_exact_removal_releases_reservation_after_read_only_recheck_fails(env, monkeypatch):
    store, repo, tmp = env
    path = agent_tree(repo)
    real_allowed_place = go.allowed_place

    def allowed_place(*args):
        # Simulate the workspace setting changing after the first check.
        return not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone() and real_allowed_place(*args)

    monkeypatch.setattr(go, "allowed_place", allowed_place)
    with pytest.raises(go.GitOpError, match="удаление не выполнено"):
        go.worktree_remove(store, str(path), user_approved=True)
    assert path.exists() and not (tmp / "backups").exists()
    assert not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


def test_exact_removal_respects_a_path_owned_by_another_workspace(env):
    store, repo, tmp = env
    path = agent_tree(repo)
    workspace = store.create_workspace("peer")
    with Store(store.path, workspace.id) as peer:
        job = peer.create_job("PEER-1")
        peer.add_job_resource(job.id, "path", str(path.resolve()))
        with pytest.raises(go.GitOpError, match="путём, зарегистрированным за работой"):
            go.worktree_remove(store, str(path), user_approved=True)
        assert path.exists() and not (tmp / "backups").exists()
        assert not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


def test_exact_removal_detects_foreign_path_below_an_aliased_parent(env, monkeypatch):
    store, repo, tmp = env
    path = agent_tree(repo).resolve()
    alias = tmp.resolve() / "alias-mount"
    alias.mkdir()
    # Simulate a bind mount without requiring Linux, privileges, or a real mount.
    # Only the parent identity is shared: the other resource need not exist yet.
    lstat = Path.lstat
    parent_info = lstat(path.parent)
    monkeypatch.setattr(Path, "lstat", lambda node: parent_info if node == alias else lstat(node))

    workspace = store.create_workspace("peer")
    with Store(store.path, workspace.id) as peer:
        job = peer.create_job("PEER-1")
        peer.add_job_resource(job.id, "path", str(alias / path.name / "protected"))
        with pytest.raises(go.GitOpError, match="путём, зарегистрированным за работой"):
            go.worktree_remove(store, str(path), user_approved=True)
        assert path.exists() and not (tmp / "backups").exists()
        assert not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


@pytest.mark.parametrize("branch", ["worktree-agent-abc", "PROJ-7-fix"])
def test_exact_removal_keeps_ref_advanced_after_backup(env, branch):
    store, repo, tmp = env
    ref = f"refs/heads/{branch}"
    path = (repo / ".claude" / "worktrees" / "advance").resolve()
    sh(repo, "worktree", "add", "-b", branch, str(path))
    old = sh(path, "rev-parse", "HEAD")
    (path / "a.txt").write_text("needs backup\n")
    new = sh(repo, "commit-tree", "-p", old, "-m", "advanced by another writer", "HEAD^{tree}")

    def runner(cmd):
        if cmd[3:] == ["worktree", "remove", "--force", str(path)]:
            # The caller already checked checkout identity and prepared its backup.
            sh(repo, "update-ref", ref, new, old)
        return go._run(cmd)

    res = go.worktree_remove(store, str(path), user_approved=True, runner=runner)
    assert not path.exists() and res["backup"]["patch"] and (tmp / "backups").is_dir()
    assert not res["branch_deleted"]
    assert sh(repo, "rev-parse", ref) == new
    assert res["branch_kept"]


def test_exact_removal_never_runs_after_a_backup_error(env):
    store, repo, _ = env
    path = agent_tree(repo)

    def runner(cmd):
        assert cmd[3:5] != ["worktree", "remove"]
        return (1, "index not saved") if cmd[3:] == ["add", "-A"] else go._run(cmd)

    with pytest.raises(go.GitOpError, match="Не удалось подтвердить.*index not saved"):
        go.worktree_remove(store, str(path), user_approved=True, runner=runner)
    assert path.exists() and store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()
