"""Git-операции под политикой (core.gitops) — на настоящем временном репозитории с bare origin."""

import os
import subprocess

import pytest

from jwu.core import gitops as go
from jwu.core import gitpolicy as gp
from jwu.core import jobspace
from jwu.core.store import Store


def sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "proj" / "app.git"
    origin.mkdir(parents=True)
    sh(origin, "init", "-q", "--bare", "-b", "develop")
    work = tmp_path / "work"
    sh(tmp_path, "clone", "-q", str(origin), str(work))
    for k, v in (("user.email", "t@t"), ("user.name", "t"), ("commit.gpgsign", "false")):
        sh(work, "config", k, v)
    (work / "a.txt").write_text("1\n")
    sh(work, "add", "-A")
    sh(work, "commit", "-qm", "init")
    sh(work, "push", "-q", "origin", "develop")
    sh(work, "remote", "set-head", "origin", "develop")
    return work


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "s.db")
    s.use_workspace(s.get_workspace_by_slug("work").id)
    yield s
    s.close()


def as_job(store, path):
    job = store.create_job("PROJ-1", "x")
    store.conn.execute(
        "INSERT INTO job_resources (workspace_id, job_id, kind, ref, meta, created_at) VALUES (?, ?, 'worktree', ?, '{}', 'now')",
        (store.workspace_id, job.id, str(path)))
    store.conn.commit()
    return job


def enable_telegram(store):
    policy = gp.load(store)
    policy.grant_via = ["telegram", "cli"]
    gp.save(store, policy)


def expected(plan):
    return {key: plan[key] for key in ("expected_head", "expected_remote_sha", "expected_destination")}


def reviewed_push(ctx, **kwargs):
    return go.push(ctx, **expected(go.push(ctx, dry_run=True)), **kwargs)


def test_context_knows_repo_where_and_target(store, repo):
    ctx = go.context(store, str(repo))
    assert ctx.remote == "proj/app" and ctx.branch == "develop" and ctx.where == "main" and ctx.job_id is None
    assert not gp.load(store).repo("proj/app")
    assert not store.conn.execute("SELECT 1 FROM git_policy").fetchone()
    job = as_job(store, repo)
    ctx = go.context(store, str(repo))
    assert ctx.where == "job" and ctx.job_id == job.id


def test_commit_allowed_in_job_copy_blocked_on_develop(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    (repo / "a.txt").write_text("2\n")
    with pytest.raises(go.Blocked) as e:                 # develop — «общие ветки»: commit = ask
        go.commit(ctx, "fix")
    assert e.value.level == "ask" and "user_approved" in e.value.retry
    assert sh(repo, "diff", "--cached") == ""            # отказ ничего не трогает
    go.switch(ctx, "PROJ-1-fix", create=True)
    res = go.commit(ctx, "PROJ-1: fix")
    assert res["committed"] and sh(repo, "log", "-1", "--format=%s") == "PROJ-1: fix"
    recs = [r.text for r in store.get_job(ctx.job_id).records]
    assert any("⛔ политика" in t for t in recs) and any("коммит" in t for t in recs)


def test_other_workspace_rejected_before_policy(store, repo):
    from jwu.core import workspaces

    ws = store.get_workspace(store.workspace_id)
    other = workspaces.create(store, "other")
    workspaces.add_path(store, other, repo)
    store.use_workspace(ws.id)
    with pytest.raises(go.GitOpError, match="workspace"):
        go.context(store, str(repo), require_workspace=True)
    assert not store.conn.execute("SELECT 1 FROM git_policy").fetchone()


def test_server_rule_denies_indexing_before_add(store, repo):
    sh(repo, "remote", "set-url", "origin", "https://git.example.test/proj/app.git")
    gp.save(store, gp.from_toml("""
        [git]
        default = "allow"
        [[git.rule]]
        server = "git.example.test"
        add = "deny"
    """))
    (repo / "a.txt").write_text("change")
    with pytest.raises(go.Blocked) as denied:
        go.commit(go.context(store, str(repo)), "message", files=["a.txt"], user_approved=True)
    assert denied.value.op == "add" and not sh(repo, "diff", "--cached")


def test_commit_rechecks_content_after_gate(store, repo, monkeypatch):
    ctx = go.context(store, str(repo))
    (repo / "a.txt").write_text("change")
    gate = go.gate_all
    def change(*args, **kwargs):
        gate(*args, **kwargs)
        (repo / "a.txt").write_text("other")
    monkeypatch.setattr(go, "gate_all", change)
    with pytest.raises(go.GitOpError, match="содержимое"):
        go.commit(ctx, "message", files=["a.txt"], user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == ctx.head and not sh(repo, "diff", "--cached")


@pytest.mark.parametrize("shared", ["0", "1"])
def test_mcp_commit_preview_and_stale_file(store, repo, monkeypatch, shared):
    import asyncio
    from jwu import mcp_server as mcp
    from jwu.core import workspaces

    ws = store.get_workspace(store.workspace_id)
    workspaces.add_path(store, ws, repo)
    monkeypatch.setattr(mcp, "_store_only", lambda workspace: store)
    monkeypatch.setattr(mcp, "_resolve", lambda workspace: ws)
    monkeypatch.setattr(mcp, "_measure", lambda *args: None)
    monkeypatch.setattr(mcp, "_registry", lambda: store)
    monkeypatch.setenv("JWU_MCP_SHARED", shared)
    path = repo / "a.txt"
    path.write_text("one")
    args = dict(path=str(repo), workspace=ws.slug, files=["a.txt"], message="reviewed")
    def call(**kwargs):
        return asyncio.run(mcp.jwu_git_commit(**{**args, **kwargs}))

    head = sh(repo, "rev-parse", "HEAD")
    index = (repo / ".git/index").read_bytes()
    plan = call()
    assert plan["head"] == head and not plan["committed"] and plan["files"] == args["files"]
    assert (repo / ".git/index").read_bytes() == index
    with pytest.raises(ValueError):
        call(dry_run=False, user_approved=True)
    approval = dict(dry_run=False, user_approved=True, expected_plan=plan["plan_id"])
    with pytest.raises(ValueError, match="превью"):
        call(**approval, message="other")
    path.write_text("two")
    with pytest.raises(ValueError, match="превью"):
        call(**approval)
    assert (repo / ".git/index").read_bytes() == index and sh(repo, "rev-parse", "HEAD") == head
    approval["expected_plan"] = call()["plan_id"]
    assert call(**approval)["committed"] and sh(repo, "show", "HEAD:a.txt") == "two"


@pytest.mark.parametrize("available", [True, False])
def test_dashboard_only_requires_available_channel(store, repo, available):
    policy = gp.Policy(grant_via=["dashboard"], ops={"push": "grant"})
    policy.rules.append(gp.Rule(where="job", ops={"push": "deny"}))
    gp.save(store, policy)
    with pytest.raises(go.Blocked) as exc:
        go.gate(go.context(store, str(repo)), "push", detail="x" * (4096 if available else 4097))
    assert ("jwu_git_grant_wait" in exc.value.ask_user) is available
    if available:
        assert "Dashboard" in exc.value.ask_user
    else:
        assert "нет подтверждённого канала" in exc.value.reason


@pytest.mark.parametrize("where", ["main", "job"])
def test_dashboard_uses_verified_origin_and_copy_through_commit(store, repo, where):
    from jwu.web import access

    ws = store.get_workspace(store.workspace_id)
    if where == "job":
        as_job(store, repo)
    policy = gp.Policy(ops={"commit": "deny"}, repos=[
        gp.Repo(remote="@*.test/proj/*", rules=[
            gp.Rule(name="review", where=where, branch=["dev*"], ops={"commit": "grant"}),
            gp.Rule(ops={"commit": "deny"}),
        ]),
    ])
    gp.save(store, policy)
    (repo / "a.txt").write_text("review me\n")

    def context(host):
        sh(repo, "remote", "set-url", "origin", f"https://user:private@{host}/proj/app.git")
        return go.context(store, str(repo), notify=lambda *_: pytest.fail("Telegram is opt-in"))

    def commit(ctx):
        return go.commit(ctx, "test change", files=["a.txt"])

    def blocked(host):
        with pytest.raises(go.Blocked) as exc:
            commit(context(host))
        assert f"Dashboard → Согласования → запрос #{exc.value.grant_id}" in exc.value.ask_user
        assert f"jwu -W {ws.slug} git grant {exc.value.grant_id}" in exc.value.ask_user
        return exc.value.grant_id

    first = blocked("one.test")
    second = blocked("two.test")
    assert first != second and blocked("one.test") == first
    inbox = access.view(store, ws, "inbox", "", session="owner", writable=True)["requests"]
    row = next(item for item in inbox if item["id"] == first)
    assert (row["where"], row["server"]) == (where, "one.test")
    assert row["rule"] == "репозиторий @*.test/proj/* · review: grant"
    assert row["detail"].startswith(gp.PROXY_GRANT_PREFIX)
    assert "private" not in str(inbox) + store.get_workspace_meta(f"grant.context.{first}")
    payload = dict(kind="git", id=first, snapshot=row["snapshot"], allow=True)
    for extra in (dict(where=where), dict(server="one.test"), dict(id=second)):
        with pytest.raises(ValueError):
            access.decide(store, ws, {**payload, **extra}, session="owner")
    assert access.decide(store, ws, payload, session="owner")["status"] == "granted"
    assert blocked("two.test") == second
    assert gp.grant_status(store, first)["status"] == "granted"
    assert commit(context("one.test"))["committed"]
    assert gp.grant_status(store, first)["status"] == "used"
    assert gp.grant_status(store, second)["status"] == "pending"
    assert sh(repo, "show", "HEAD:a.txt") == "review me"


def test_server_binding_without_server_rules_and_ambiguous_origin(store, repo):
    sh(repo, "remote", "set-url", "origin", "git@one.test:proj/app.git")
    with pytest.raises(go.Blocked) as first:
        go.gate(go.context(store, str(repo)), "tag", detail="v1")
    sh(repo, "remote", "set-url", "origin", "git@two.test:proj/app.git")
    with pytest.raises(go.Blocked) as second:
        go.gate(go.context(store, str(repo)), "tag", detail="v1")
    assert first.value.grant_id != second.value.grant_id
    sh(repo, "remote", "set-url", "--add", "origin", "git@three.test:proj/app.git")
    ambiguous = go.context(store, str(repo))
    assert go.status(ambiguous)["branch"] == "develop"
    with pytest.raises(go.GitOpError, match="origin"):
        go.gate(ambiguous, "tag", detail="v1")
    with pytest.raises(go.GitOpError, match="origin"):
        go.switch(ambiguous, "other", create=True)
    assert sh(repo, "branch", "--show-current") == "develop"
    assert len(gp.pending_grants(store)) == 2


def test_patch_recheck_preserves_new_claim(store, repo, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace
    import time

    monkeypatch.setattr(go, "patch_dir", lambda: repo.parent / "patches")
    path = Path(go._save_patch(go.context(store, str(repo)), "saved", "contents"))
    monkeypatch.setattr(go, "time", SimpleNamespace(time=lambda: time.time() + 365 * 86400))
    preview = go.patch_cleanup(store)
    assert preview["patches"][0]["path"] == str(path)
    job = store.create_job("APP-9", "keep")
    store.add_job_resource(job.id, "path", str(path))
    with pytest.raises(ValueError, match="пересекается"):
        go.patch_cleanup(store, preview_token=preview["preview_token"], user_approved=True)
    assert path.read_text() == "contents\n"


def test_main_folder_commit_needs_yes(store, repo):
    ctx = go.context(store, str(repo))
    sh(repo, "switch", "-qc", "PROJ-2-x")
    ctx.refresh()
    (repo / "b.txt").write_text("b")
    with pytest.raises(go.Blocked):
        go.commit(ctx, "b")
    assert go.commit(ctx, "b", user_approved=True)["committed"]


def test_explicit_commit_rejects_other_staged_files_before_staging(store, repo):
    ctx = go.context(store, str(repo))
    (repo / "a.txt").write_text("approved\n")
    (repo / " other.txt").write_text("unapproved\n")
    sh(repo, "add", "--", " other.txt")
    head = sh(repo, "rev-parse", "HEAD")
    index = sh(repo, "write-tree")
    with pytest.raises(go.GitOpError, match="в индексе"):
        go.commit(ctx, "approved only", files=["a.txt"], user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == head
    assert sh(repo, "write-tree") == index


def test_bound_commit_and_push_from_job_copy(store, repo, tmp_path):
    job = store.create_job("PROJ-1", "x")
    copy = tmp_path / "jobs" / "copy"
    sh(repo, "worktree", "add", "-qb", "PROJ-1-fix", str(copy))
    store.add_job_resource(job.id, "worktree", str(copy), {"repo": str(repo), "branch": "PROJ-1-fix"})
    ctx = go.context(store, str(copy))
    (copy / "a.txt").write_text("2\n")
    (copy / "unrelated.txt").write_text("leave me alone\n")
    head = sh(copy, "rev-parse", "HEAD")
    with pytest.raises(go.GitOpError, match="рабочая копия"):
        go.commit(ctx, "fix", job_id=job.id + 1, files=["a.txt"], user_approved=True)
    with pytest.raises(go.GitOpError, match="подтверждение"):
        go.commit(ctx, "fix", job_id=job.id, files=["a.txt"])
    sh(copy, "switch", "-qc", "wrong-branch")
    with pytest.raises(go.GitOpError, match="ветка не совпадает"):
        go.commit(go.context(store, str(copy)), "fix", job_id=job.id, files=["a.txt"], user_approved=True)
    sh(copy, "switch", "-q", "PROJ-1-fix")
    assert sh(copy, "rev-parse", "HEAD") == head
    assert sh(copy, "diff", "--cached") == ""
    plan = go.commit(ctx, "fix", job_id=job.id, files=["a.txt"], dry_run=True)
    assert plan["job_id"] == job.id and plan["head"] == head and plan["files"] == ["a.txt"]
    result = go.commit(ctx, "fix", job_id=job.id, files=["a.txt"], user_approved=True,
                       expected_plan=plan["plan_id"])
    assert result["committed"] and sh(copy, "show", "--format=", "--name-only", "HEAD") == "a.txt"
    assert (copy / "unrelated.txt").exists()
    (copy / "unrelated.txt").unlink()
    plan = jobspace.push_worktree(store, job, str(copy), dry_run=True)
    assert jobspace.push_worktree(store, job, str(copy), user_approved=True, **expected(plan))["pushed"]
    assert sh(copy, "ls-remote", "origin", "refs/heads/PROJ-1-fix").split()[0] == sh(copy, "rev-parse", "HEAD")


def test_explicit_commit_uses_literal_file_names_and_rejects_empty_list(store, repo):
    ctx = go.context(store, str(repo))
    (repo / "[a].txt").write_text("literal")
    (repo / "a.txt").write_text("not selected")
    with pytest.raises(go.GitOpError, match="хотя бы один файл"):
        go.commit(ctx, "empty", files=[], user_approved=True)
    res = go.commit(ctx, "literal only", files=["[a].txt"], user_approved=True)
    assert res["committed"] and sh(repo, "show", "--format=", "--name-only", "HEAD") == "[a].txt"
    assert sh(repo, "status", "--porcelain") == "M a.txt"


def test_explicit_commit_preserves_cr_lf_and_spaces_in_names(store, repo, monkeypatch):
    names = [" [a]\n.txt", " [a]\r.txt", " leading.txt"]
    for name in names:
        (repo / name).write_text("approved")
    (repo / "a.txt").write_text("leave unchanged in commit")
    sh(repo, "--literal-pathspecs", "add", "--", names[1])
    ctx = go.context(store, str(repo))
    with pytest.raises(go.GitOpError, match="Лишние файлы в индексе"):
        go.commit(ctx, "LF only", files=[names[0]], user_approved=True)

    run = subprocess.run

    def warn(args, **kwargs):
        result = run(args, **kwargs)
        if args[3:8] == ["diff", "--cached", "--no-renames", "--name-status", "-z"]:
            result.stderr = b"warning: not a pathname\r\n"
        return result

    monkeypatch.setattr(subprocess, "run", warn)
    assert go.commit(ctx, "exact names", files=names, user_approved=True)["committed"]
    paths = subprocess.check_output(["git", "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", "HEAD"], cwd=repo)
    assert set(paths.split(b"\0")[:-1]) == {os.fsencode(name) for name in names}
    assert sh(repo, "log", "-1", "--format=%P") == sh(repo, "rev-parse", "HEAD^")
    assert sh(repo, "status", "--porcelain") == "M a.txt"
    assert not go.commit(ctx, "nothing selected changed", files=names, user_approved=True)["committed"]


@pytest.mark.parametrize("malformed", [False, True])
def test_explicit_commit_refuses_unreadable_index_diff(store, repo, monkeypatch, malformed):
    ctx = go.context(store, str(repo))
    head = ctx.head
    (repo / "a.txt").write_text("approved but not staged")
    index = (repo / ".git/index").read_bytes()
    run = subprocess.run

    def fail(args, **kwargs):
        if args[3:8] == ["diff", "--cached", "--no-renames", "--name-status", "-z"]:
            if malformed:
                return subprocess.CompletedProcess(args, 0, b"M\0a.txt", b"")
            raise subprocess.CalledProcessError(1, args, output=b"", stderr=b"error reading index")
        return run(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(go.GitOpError, match="Не удалось проверить индекс"):
        go.commit(ctx, "fix", files=["a.txt"], user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == head
    assert (repo / ".git/index").read_bytes() == index


def test_push_ask_then_approved(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "a.txt").write_text("3\n")
    go.commit(ctx, "PROJ-1: three")
    plan = go.push(ctx, dry_run=True)
    assert plan["new_branch"] and len(plan["commits"]) == 1 and not plan["pushed"]
    with pytest.raises(go.Blocked) as e:
        go.push(ctx, **expected(plan))
    assert e.value.level == "ask"
    with pytest.raises(go.GitOpError, match="превью"):
        go.push(ctx, user_approved=True)
    for key in expected(plan):
        with pytest.raises(go.GitOpError, match="превью"):
            go.push(ctx, user_approved=True, **{**expected(plan), key: "wrong"})
    assert go.push(ctx, user_approved=True, **expected(plan))["pushed"]
    assert sh(repo, "ls-remote", "origin", "PROJ-1-fix")
    assert sh(repo, "rev-parse", "--abbrev-ref", "@{upstream}") == "origin/PROJ-1-fix"


def test_push_uses_checked_sha_even_if_head_moves_at_send(store, repo, monkeypatch):
    from jwu.core import todo

    sh(repo, "switch", "-qc", "topic")
    sh(repo, "commit", "-qm", "verified", "--allow-empty")
    ctx = go.context(store, str(repo))
    def runner(cmd):
        if cmd[3] == "push":
            sh(repo, "commit", "-qm", "later", "--allow-empty")
        return go._run(cmd)
    def fail(*args, **kwargs):
        raise RuntimeError("private")
    ctx.runner = runner
    monkeypatch.setattr(todo, "mark_dirty", fail)
    result = reviewed_push(ctx, user_approved=True)
    assert result["pushed"] and result["warnings"] and "private" not in str(result["warnings"])
    assert sh(repo, "rev-parse", "@{upstream}") == ctx.head != sh(repo, "rev-parse", "HEAD")


def test_push_refuses_changed_remote_before_grant(store, repo):
    sh(repo, "commit", "-qm", "first", "--allow-empty")
    first = sh(repo, "rev-parse", "HEAD")
    sh(repo, "commit", "-qm", "second", "--allow-empty")
    ctx = go.context(store, str(repo))
    plan = go.push(ctx, dry_run=True)
    sh(repo, "push", "origin", f"{first}:refs/heads/develop")
    with pytest.raises(go.GitOpError, match="превью"):
        go.push(ctx, user_approved=True, **expected(plan))
    assert not gp.pending_grants(store)
    assert sh(repo, "ls-remote", "origin", "refs/heads/develop").split()[0] == first


def test_push_grant_exact_destination(store, repo, monkeypatch):
    sh(repo, "commit", "-qm", "local", "--allow-empty")
    ctx = go.context(store, str(repo))
    url = sh(repo, "remote", "get-url", "origin")
    other = repo.parent / "other" / "proj" / "app.git"
    sh(repo, "clone", "--bare", url, str(other))
    monkeypatch.setattr(gp, "remote_server", lambda _: "one.example.test")
    legacy = gp.grant_direct(store, remote=ctx.remote, branch=ctx.branch, op="push", head=ctx.head)
    def request():
        with pytest.raises(go.Blocked) as exc:
            reviewed_push(ctx, user_approved=True)
        return exc.value.grant_id
    first = request()
    assert gp.grant_status(store, legacy["id"])["status"] == "granted"
    row, = gp.pending_grants(store)
    assert "one.example.test" in row["detail"] and url not in row["detail"]
    gp.answer_grant(store, first, allow=True, via="cli")
    sh(repo, "remote", "set-url", "origin", str(other))
    second = request()
    monkeypatch.setattr(gp, "remote_server", lambda _: "two.example.test")
    assert request() != second
    assert gp.grant_status(store, first)["status"] == "granted"
    assert sh(other, "rev-parse", "develop") != ctx.head


def test_push_to_develop_needs_grant_not_just_yes(store, repo):
    enable_telegram(store)
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    sent = []
    ctx.notify = lambda st, req: sent.append(req) or True
    (repo / "a.txt").write_text("4\n")
    go.commit(ctx, "four", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        reviewed_push(ctx, user_approved=True)                 # «да» не хватает
    b = e.value.to_dict()
    assert b["blocked"] == "grant" and b["grant_id"] and "jwu -W work git grant" in b["ask_user"] and len(sent) == 1
    with pytest.raises(go.Blocked):                      # повтор — тот же запрос, без второго уведомления
        reviewed_push(ctx, user_approved=True)
    assert len(sent) == 1
    gp.answer_grant(store, b["grant_id"], allow=True, via="cli")
    assert reviewed_push(ctx, user_approved=True)["pushed"]
    state = gp.grant_status(store, b["grant_id"])
    assert state["status"] == "used" and state["result"] == "success"
    (repo / "a.txt").write_text("5\n")
    go.commit(ctx, "five", user_approved=True)
    ctx.refresh()
    with pytest.raises(go.Blocked):                      # допуск одноразовый и на тот HEAD
        reviewed_push(ctx, user_approved=True)


def test_grant_partial_operation_is_unknown_without_retry(store):
    calls = []

    def runner(cmd):
        calls.append(cmd[3])
        return (124, "timeout") if cmd[3] == "push" else (0, "")

    ctx = go.Ctx(store, ".", ".", "example/app", "topic", "abc", "job", gp.ensure(store), runner=runner)
    gid = gp.grant_direct(store, remote=ctx.remote, branch=ctx.branch, head=ctx.head, op="tag")["id"]
    @gp.audited_operation
    def partial_write():
        go.gate(ctx, "tag")
        ctx.git("tag", "test")
        ctx.git("push", "origin", "refs/tags/test")

    with pytest.raises(go.GitOpError, match="timeout"):
        partial_write()
    assert calls == ["tag", "push"]
    state = gp.grant_status(store, gid)
    assert state["status"] == "used" and state["result"] == "unknown"
    assert gp.available_grant(store, remote=ctx.remote, branch=ctx.branch, head=ctx.head, op="tag") is None


def test_audit_failure_after_git_never_repeats_write(store, capsys):
    calls = []
    ctx = go.Ctx(store, ".", ".", "example/app", "topic", "abc", "job", gp.ensure(store),
                 runner=lambda cmd: calls.append(cmd[3]) or (0, ""))
    gid = gp.grant_direct(store, remote=ctx.remote, branch=ctx.branch, head=ctx.head, op="tag")["id"]
    store.conn.execute("CREATE TRIGGER fail_result BEFORE INSERT ON git_audit "
                       "WHEN NEW.decision LIKE 'result:%' BEGIN SELECT RAISE(ABORT,'unavailable'); END")
    @gp.audited_operation
    def write():
        go.gate(ctx, "tag")
        ctx.git("tag", "test")

    write()
    assert calls == ["tag"] and "Сверьте состояние Git" in capsys.readouterr().err
    assert gp.grant_status(store, gid)["result"] == "unknown"
    assert not store.conn.in_transaction


def test_changed_policy_stops_grant_before_git(store):
    ctx = go.Ctx(store, ".", ".", "example/app", "topic", "abc", "job", gp.ensure(store),
                 runner=lambda cmd: pytest.fail("Git should not run"))
    gid = gp.grant_direct(store, remote=ctx.remote, branch=ctx.branch, head=ctx.head, op="tag")["id"]
    policy = gp.load(store)
    policy.ops["tag"] = "deny"
    gp.save(store, policy)
    with pytest.raises(gp.PolicyError, match="изменилась"):
        go.gate(ctx, "tag")
    assert gp.grant_status(store, gid)["status"] != "used"


def test_push_master_denied(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "master", create=True)
    (repo / "a.txt").write_text("m\n")
    with pytest.raises(go.Blocked) as e:                 # и коммит в master запрещён
        go.commit(ctx, "m", user_approved=True)
    assert e.value.level == "deny"
    sh(repo, "commit", "-qam", "m")                      # закоммитили мимо jwu — пуш всё равно нет
    ctx.refresh()
    with pytest.raises(go.Blocked) as e:
        reviewed_push(ctx, user_approved=True)
    assert e.value.level == "deny" and "прод-ветки" in e.value.rule


@pytest.mark.parametrize("op", ["sync", "git:merge"])
def test_sync_uses_stricter_legacy_or_native_rule(store, repo, op):
    ctx = go.context(store, str(repo))
    ctx.policy.rules.insert(0, gp.Rule(ops={"sync": "allow", "git:merge": "allow", op: "deny"}))
    with pytest.raises(go.Blocked) as refusal:
        go.sync(ctx, target="develop", user_approved=True)
    assert refusal.value.level == "deny" and not go.backups(ctx)


def test_ordinary_push_respects_server_policy(store, repo, monkeypatch):
    ctx = go.context(store, str(repo))
    go.switch(ctx, "topic", create=True)
    sh(repo, "commit", "-qm", "local", "--allow-empty")
    ctx.refresh()
    monkeypatch.setattr(gp, "remote_server", lambda url: "git.example.test")
    ctx.policy = gp.from_toml("""
        [git]
        default = "allow"
        [[git.rule]]
        server = "git.example.test"
        push = "deny"
    """)
    with pytest.raises(go.Blocked) as refusal:
        reviewed_push(ctx, user_approved=True)
    assert refusal.value.level == "deny" and not sh(repo, "ls-remote", "origin", "refs/heads/topic")


def test_sync_backup_and_undo(store, repo, tmp_path):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "mine.txt").write_text("m")
    go.commit(ctx, "mine")
    other = tmp_path / "other"
    sh(tmp_path, "clone", "-q", "-b", "develop", str(tmp_path / "proj" / "app.git"), str(other))
    for k, v in (("user.email", "o@o"), ("user.name", "o")):
        sh(other, "config", k, v)
    (other / "theirs.txt").write_text("t")
    sh(other, "add", "-A")
    sh(other, "commit", "-qm", "theirs")
    sh(other, "push", "-q", "origin", "develop")
    before = ctx.head
    res = go.sync(ctx)
    assert res["ok"] and res["mode"] == "merge" and (repo / "theirs.txt").exists()
    assert res["backup"].startswith(go.BACKUP_PREFIX)
    with pytest.raises(go.Blocked):
        go.undo(ctx, res["backup"])
    go.undo(ctx, res["backup"], user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == before and not (repo / "theirs.txt").exists()


def test_sync_conflict_then_abort(store, repo, tmp_path, monkeypatch):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "a.txt").write_text("mine\n")
    go.commit(ctx, "mine")
    other = tmp_path / "other"
    sh(tmp_path, "clone", "-q", "-b", "develop", str(tmp_path / "proj" / "app.git"), str(other))
    for k, v in (("user.email", "o@o"), ("user.name", "o")):
        sh(other, "config", k, v)
    (other / "a.txt").write_text("theirs\n")
    sh(other, "commit", "-qam", "theirs")
    sh(other, "push", "-q", "origin", "develop")
    res = go.sync(ctx)
    assert not res["ok"] and res["conflicts"] == ["a.txt"]
    assert go.status(ctx)["in_progress"] == "merge"
    (repo / "a.txt").write_text("resolved\n")
    head, incoming = ctx.head, sh(repo, "rev-parse", "MERGE_HEAD")
    index = (repo / ".git/index").read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(go, "gate", lambda *a, **kw: pytest.fail("commit must not spend a grant"))
        for files in (["a.txt"], None):
            with pytest.raises(go.GitOpError, match="jwu_git_sync.*continue"):
                go.commit(ctx, "merge", files=files, user_approved=True)
            assert sh(repo, "rev-parse", "HEAD") == head
            assert sh(repo, "rev-parse", "MERGE_HEAD") == incoming
            assert (repo / ".git/index").read_bytes() == index
    go.sync_abort(ctx)
    assert go.status(ctx)["in_progress"] == ""


def test_discard_backup_restores_dirty(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "a.txt").write_text("dirty\n")
    with pytest.raises(go.Blocked):
        go.discard(ctx)
    res = go.discard(ctx, user_approved=True)
    assert (repo / "a.txt").read_text() == "1\n"
    go.undo(ctx, res["backup"], user_approved=True)
    assert (repo / "a.txt").read_text() == "dirty\n"


def test_history_refuses_pushed(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "a.txt").write_text("x\n")
    go.commit(ctx, "x")
    assert go.reset_to(ctx, "HEAD~1", user_approved=True)["ok"]
    assert sh(repo, "status", "--porcelain")                 # правки остались в дереве
    go.commit(ctx, "x again")
    reviewed_push(ctx, user_approved=True)
    with pytest.raises(go.GitOpError, match="origin"):
        go.amend(ctx, "y", user_approved=True)
    with pytest.raises(go.GitOpError, match="origin"):
        go.reset_to(ctx, "HEAD~1", user_approved=True)


def test_status_and_log(store, repo):
    ctx = go.context(store, str(repo))
    st = go.status(ctx)
    assert st["branch"] == "develop" and st["target"] == "develop" and st["guard"] is True
    assert go.log(ctx, n=5)["commits"][0]["subject"] == "init"


def test_grant_without_bot_does_not_claim_sent(store, repo):
    enable_telegram(store)
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    ctx.notify = lambda st, req: False                   # бот у воркспейса не настроен
    (repo / "a.txt").write_text("6\n")
    go.commit(ctx, "six", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        reviewed_push(ctx, user_approved=True)
    assert "Telegram" not in e.value.ask_user and "jwu -W work git grant" in e.value.ask_user


class DeliveryRejected(RuntimeError):
    delivery_unknown = False


@pytest.mark.parametrize("fallback", ["dashboard", "cli"])
def test_delivery_limit_keeps_other_channels_live(store, repo, monkeypatch, fallback):
    from jwu.core import gitgrant
    from jwu.web import access

    policy = gp.load(store)
    policy.grant_via = ["telegram", fallback]
    gp.save(store, policy)
    attempts = []

    def rejected(st, req):
        attempts.append(req["id"])
        raise DeliveryRejected("private")

    monkeypatch.setattr(gitgrant, "notify", rejected)
    ctx = go.context(store, str(repo), notify=rejected)
    with pytest.raises(go.Blocked) as exc:
        go.gate(ctx, "tag", detail="v1")
    gid = exc.value.grant_id
    for _ in range(gp.NOTIFY_ATTEMPTS + 1):
        assert gitgrant.resend_pending(store) == 0
    with pytest.raises(go.Blocked) as again:
        go.gate(ctx, "tag", detail="v1")
    assert again.value.grant_id == gid and "Telegram" not in again.value.ask_user
    assert attempts == [gid] * gp.NOTIFY_ATTEMPTS
    assert gp.grant_status(store, gid)["status"] == "pending"
    if fallback == "cli":
        gp.answer_grant(store, gid, via="cli", allow=True)
    else:
        ws = store.get_workspace(store.workspace_id)
        row, = access.view(store, ws, "inbox", "", session="owner", writable=True)["requests"]
        access.decide(store, ws, dict(kind="git", id=gid, snapshot=row["snapshot"], allow=True), session="owner")
    go.gate(ctx, "tag", detail="v1")
    assert gp.grant_status(store, gid)["status"] == "used"


def test_disable_telegram_stops_pending_retries(store, repo, monkeypatch):
    from jwu.core import gitgrant

    enable_telegram(store)
    attempts = []

    def rejected(st, req):
        attempts.append(req["id"])
        raise DeliveryRejected()

    monkeypatch.setattr(gitgrant, "notify", rejected)
    with pytest.raises(go.Blocked) as exc:
        go.gate(go.context(store, str(repo), notify=rejected), "tag")
    req, = gp.pending_grants(store)
    policy = gp.load(store)
    policy.grant_via = ["cli", "dashboard"]
    gp.save(store, policy)
    assert gitgrant.resend_pending(store) == 0
    assert gp.notify_grant(store, req, rejected) == "skipped"
    assert attempts == [exc.value.grant_id]
    assert gp.grant_status(store, req["id"])["status"] == "pending"
    with pytest.raises(gp.PolicyError, match="выключен"):
        gp.answer_grant(store, req["id"], via="telegram", allow=True)


@pytest.mark.parametrize("daemon_first", [False, True])
@pytest.mark.parametrize("marked", [False, True])
def test_unknown_grant_delivery_never_replayed(store, repo, monkeypatch, daemon_first, marked):
    from jwu.core import gitgrant

    enable_telegram(store)
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    attempts = []

    def uncertain(st, req):
        attempts.append(req["id"])
        error = RuntimeError("secret-token message-body")
        if marked:
            error.delivery_unknown = True
        raise error

    monkeypatch.setattr(gitgrant, "notify", uncertain)
    ctx.notify = None if daemon_first else uncertain
    with pytest.raises(go.Blocked) as first:
        go.gate(ctx, "push", user_approved=True)
    gid = first.value.grant_id
    if daemon_first:
        assert gitgrant.resend_pending(store) == 0
    else:
        assert "доставка не подтверждена" in first.value.ask_user
    ctx.notify = uncertain
    with pytest.raises(go.Blocked) as again:
        go.gate(ctx, "push", user_approved=True)
    assert again.value.grant_id == gid and "доставка не подтверждена" in again.value.ask_user
    assert gitgrant.resend_pending(store) == 0
    assert attempts == [gid]
    assert [r["id"] for r in gp.pending_grants(store)] == [gid]
    log = gp.audit_log(store)
    assert [r["decision"] for r in log if r["decision"].startswith("grant:notify")] == ["grant:notify_unknown"]
    assert not any(r["decision"] == go.NOTIFIED for r in log)
    assert "secret-token" not in str(log) and "message-body" not in str(log)


def test_grant_notify_failure_logged_and_resent_by_daemon(store, repo, monkeypatch):
    """Явный отказ из сессии — ошибка в журнале, запрос досылает демон, один раз."""
    from jwu.core import gitgrant

    enable_telegram(store)
    as_job(store, repo)
    ctx = go.context(store, str(repo))

    def boom(st, req):
        raise DeliveryRejected("secret-token message-body")

    ctx.notify = boom
    (repo / "a.txt").write_text("7\n")
    go.commit(ctx, "seven", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        reviewed_push(ctx, user_approved=True)
    assert "демон jwu попробует ещё" in e.value.ask_user
    log = gp.audit_log(store)
    assert any(r["decision"] == "grant:notify_failed" and "DeliveryRejected" in r["detail"] for r in log)
    assert "secret-token" not in str(log) and "message-body" not in str(log)
    sent = []
    monkeypatch.setattr(gitgrant, "notify", lambda st, req: sent.append(req["id"]) or True)
    assert gitgrant.resend_pending(store) == 1 and sent == [e.value.grant_id]
    assert gitgrant.resend_pending(store) == 0                  # отметка «отправлено» — второй раз не шлём
    with pytest.raises(go.Blocked):                             # и сессия при повторе не шлёт сама
        reviewed_push(ctx, user_approved=True)
    assert sent == [e.value.grant_id]


def test_grant_request_dropped_after_three_failed_sends(store, repo, monkeypatch):
    """Бот не отвечает: три попытки (сессия + демон), дальше запрос снят — копии в чате не множатся."""
    from jwu.core import gitgrant

    policy = gp.load(store)
    policy.grant_via = ["telegram"]
    gp.save(store, policy)
    as_job(store, repo)
    ctx = go.context(store, str(repo))

    def boom(st, req):
        raise DeliveryRejected("отказ")

    ctx.notify = boom
    (repo / "a.txt").write_text("8\n")
    go.commit(ctx, "eight", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        reviewed_push(ctx, user_approved=True)                       # попытка 1
    gid = e.value.grant_id
    monkeypatch.setattr(gitgrant, "notify", boom)
    gitgrant.resend_pending(store)                              # попытка 2
    assert [r["id"] for r in gp.pending_grants(store)] == [gid]
    gitgrant.resend_pending(store)                              # попытка 3 — снят
    assert gp.pending_grants(store) == []
    assert any(r["decision"] == "grant:dropped" for r in gp.audit_log(store))
    assert gitgrant.resend_pending(store) == 0
    with pytest.raises(go.Blocked) as e2:                       # повтор — новый запрос
        reviewed_push(ctx, user_approved=True)
    assert e2.value.grant_id != gid


def test_undo_preserves_staging_and_fails_closed(store, repo, monkeypatch):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    (repo / "a.txt").write_text("index\n")
    sh(repo, "add", "a.txt")
    (repo / "a.txt").write_text("working\n")
    ref = go.discard(ctx, user_approved=True)["backup"]
    ctx.policy.ops["history"] = "deny"
    with pytest.raises(go.Blocked):
        go.undo(ctx, ref, user_approved=True)
    ctx.policy.ops["history"] = "ask"
    go.undo(ctx, ref, user_approved=True)
    assert sh(repo, "show", ":a.txt") == "index"
    assert (repo / "a.txt").read_text() == "working\n"
    original = ctx.runner
    for action in ("create", "apply"):
        def fail(cmd):
            if cmd[3:5] == ["stash", action]:
                return 1, "fault"
            return original(cmd)
        monkeypatch.setattr(ctx, "runner", fail)
        with pytest.raises(go.GitOpError, match="fault" if action == "create" else "не полностью"):
            go.undo(ctx, ref, user_approved=True)
        if action == "create":
            assert (repo / "a.txt").read_text() == "working\n"
        else:
            assert any("-undo" in item["ref"] for item in go.backups(ctx))


@pytest.mark.parametrize("omit_deletion", [False, True])
def test_merge_commit_with_already_staged_deletions(store, repo, tmp_path, omit_deletion):
    deleted = [f"old {i}.txt" for i in range(5)]
    conflicts = [f"resolve-{i}.txt" for i in range(3)]
    for name in deleted + conflicts:
        (repo / name).write_text("base")
    sh(repo, "add", "-A")
    sh(repo, "commit", "-qm", "base")
    copy = tmp_path / "job"
    sh(repo, "worktree", "add", "-qb", "fix/issue", str(copy))
    job = store.create_job("PROJ-1", "merge fix")
    store.add_job_resource(job.id, "worktree", str(copy), {"repo": str(repo), "branch": "fix/issue"})
    sh(repo, "rm", "--", *deleted)
    for name in conflicts:
        (repo / name).write_text("incoming")
        (copy / name).write_text("ours")
    sh(repo, "commit", "-qam", "incoming")
    sh(copy, "commit", "-qam", "ours")
    ours, incoming = sh(copy, "rev-parse", "HEAD"), sh(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        sh(copy, "merge", "--no-edit", incoming)
    assert sh(copy, "rev-parse", "MERGE_HEAD") == incoming
    for name in conflicts:
        (copy / name).write_text("resolved")
    (copy / "new-test").write_text("test")
    (copy / "unrelated").write_text("keep untracked")
    ctx = go.context(store, str(copy))
    chosen = conflicts + ["new-test"] + deleted
    if omit_deletion:
        index = sh(copy, "ls-files", "--stage", "-z")
        with pytest.raises(go.GitOpError, match="Лишние файлы в индексе"):
            go.commit(ctx, "merge", files=chosen[:-1], user_approved=True, job_id=job.id)
        assert sh(copy, "ls-files", "--stage", "-z") == index
        assert sh(copy, "rev-parse", "HEAD") == ours
        assert sh(copy, "rev-parse", "MERGE_HEAD") == incoming
        return
    assert go.commit(ctx, "merge", files=chosen, user_approved=True, job_id=job.id)["committed"]
    assert sh(copy, "log", "-1", "--format=%P").split() == [ours, incoming]
    assert set(sh(copy, "diff", "--name-only", "--no-renames", ours, "HEAD").splitlines()) == set(chosen)
    assert all(sh(copy, "show", f"HEAD:{f}") == "resolved" for f in conflicts)
    assert sh(copy, "show", "HEAD:new-test") == "test"
    assert sh(copy, "status", "--porcelain") == "?? unrelated"


def begin_empty_merge(repo):
    ours = sh(repo, "rev-parse", "HEAD")
    sh(repo, "switch", "-qc", "incoming")
    sh(repo, "commit", "-qm", "incoming", "--allow-empty")
    incoming = sh(repo, "rev-parse", "HEAD")
    sh(repo, "switch", "-q", "develop")
    sh(repo, "merge", "--no-ff", "--no-commit", incoming)
    return ours, incoming


@pytest.mark.parametrize("files", [["a.txt", "example.txt"], None])
def test_merge_checks_markers_only_in_unmerged_files(store, repo, files):
    (repo / "example.txt").write_text("documentation\n")
    sh(repo, "add", "example.txt")
    sh(repo, "commit", "-qm", "base")
    sh(repo, "switch", "-qc", "incoming")
    (repo / "a.txt").write_text("theirs\n")
    sh(repo, "commit", "-qam", "theirs")
    incoming = sh(repo, "rev-parse", "HEAD")
    sh(repo, "switch", "-q", "develop")
    (repo / "a.txt").write_text("ours\n")
    sh(repo, "commit", "-qam", "ours")
    head = sh(repo, "rev-parse", "HEAD")
    with pytest.raises(subprocess.CalledProcessError):
        sh(repo, "merge", "--no-edit", incoming)
    (repo / "example.txt").write_text("<<<<<<< example in documentation\n")
    ctx = go.context(store, str(repo))
    index = (repo / ".git/index").read_bytes()
    with pytest.raises(go.GitOpError, match="a.txt"):
        go.commit(ctx, "merge", files=files, user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == head
    assert sh(repo, "rev-parse", "MERGE_HEAD") == incoming
    assert (repo / ".git/index").read_bytes() == index

    (repo / "a.txt").write_text("resolved  \n")
    assert go.commit(ctx, "merge", files=files, user_approved=True)["committed"]
    assert sh(repo, "log", "-1", "--format=%P").split() == [head, incoming]
    assert sh(repo, "show", "HEAD:example.txt") == "<<<<<<< example in documentation"


def test_merge_refuses_hidden_extra_staged_gitlink_before_add(store, repo):
    ours, incoming = begin_empty_merge(repo)
    sh(repo, "config", "diff.ignoreSubmodules", "all")
    sh(repo, "update-index", "--add", "--cacheinfo", f"160000,{incoming},hidden")
    assert sh(repo, "diff", "--cached", "--name-only") == ""
    assert sh(repo, "diff", "--cached", "--name-only", "--ignore-submodules=none") == "hidden"
    (repo / "a.txt").write_text("approved but not staged")
    index = (repo / ".git/index").read_bytes()
    ctx = go.context(store, str(repo))
    with pytest.raises(go.GitOpError, match="Лишние файлы в индексе: 'hidden'"):
        go.commit(ctx, "merge", files=["a.txt"], user_approved=True)
    assert (repo / ".git/index").read_bytes() == index
    assert sh(repo, "rev-parse", "HEAD") == ours
    assert sh(repo, "rev-parse", "MERGE_HEAD") == incoming


def test_merge_without_tree_changes_still_needs_policy_approval(store, repo):
    ours, incoming = begin_empty_merge(repo)
    tree = sh(repo, "rev-parse", "HEAD^{tree}")
    assert sh(repo, "write-tree") == tree
    (repo / "unrelated").write_text("keep untracked")
    ctx = go.context(store, str(repo))
    with pytest.raises(go.Blocked) as denied:
        go.commit(ctx, "merge", files=["a.txt"])
    assert denied.value.level == "ask"
    assert sh(repo, "rev-parse", "HEAD") == ours
    assert sh(repo, "rev-parse", "MERGE_HEAD") == incoming
    assert sh(repo, "write-tree") == tree
    assert go.commit(ctx, "merge", files=["a.txt"], user_approved=True)["committed"]
    assert sh(repo, "log", "-1", "--format=%P").split() == [ours, incoming]
    assert sh(repo, "rev-parse", "HEAD^{tree}") == tree
    assert sh(repo, "status", "--porcelain") == "?? unrelated"


def test_merge_with_only_already_staged_deletion(store, repo):
    sh(repo, "switch", "-qc", "incoming")
    sh(repo, "rm", "--", "a.txt")
    sh(repo, "commit", "-qm", "delete a.txt")
    incoming = sh(repo, "rev-parse", "HEAD")
    sh(repo, "switch", "-q", "develop")
    ours = sh(repo, "rev-parse", "HEAD")
    sh(repo, "merge", "--no-ff", "--no-commit", incoming)
    assert not (repo / "a.txt").exists()
    assert sh(repo, "status", "--porcelain") == "D  a.txt"
    ctx = go.context(store, str(repo))
    run = ctx.runner

    def without_add(args):
        assert args[3:5] != ["--literal-pathspecs", "add"]
        return run(args)

    ctx.runner = without_add
    result = go.commit(ctx, "merge staged deletion", files=["a.txt"], user_approved=True)
    assert result["committed"] and result["files"] == ["D\ta.txt"]
    assert sh(repo, "log", "-1", "--format=%P").split() == [ours, incoming]
    assert sh(repo, "ls-tree", "--name-only", "HEAD") == ""
