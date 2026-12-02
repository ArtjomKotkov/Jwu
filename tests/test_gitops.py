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


def test_context_knows_repo_where_and_target(store, repo):
    ctx = go.context(store, str(repo))
    assert ctx.remote == "proj/app" and ctx.branch == "develop" and ctx.where == "main" and ctx.job_id is None
    assert gp.load(store).repo("proj/app").target == "develop"      # репозиторий заведён сам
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
    result = go.commit(ctx, "fix", job_id=job.id, files=["a.txt"], user_approved=True)
    assert result["committed"] and sh(copy, "show", "--format=", "--name-only", "HEAD") == "a.txt"
    assert (copy / "unrelated.txt").exists()
    (copy / "unrelated.txt").unlink()
    assert jobspace.push_worktree(store, job, str(copy), user_approved=True)["pushed"]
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
        go.push(ctx)
    assert e.value.level == "ask"
    assert go.push(ctx, user_approved=True)["pushed"]
    assert sh(repo, "ls-remote", "origin", "PROJ-1-fix")


def test_push_to_develop_needs_grant_not_just_yes(store, repo):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    sent = []
    ctx.notify = lambda st, req: sent.append(req) or True
    (repo / "a.txt").write_text("4\n")
    go.commit(ctx, "four", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        go.push(ctx, user_approved=True)                 # «да» не хватает
    b = e.value.to_dict()
    assert b["blocked"] == "grant" and b["grant_id"] and "jwu git grant" in b["ask_user"] and len(sent) == 1
    with pytest.raises(go.Blocked):                      # повтор — тот же запрос, без второго уведомления
        go.push(ctx, user_approved=True)
    assert len(sent) == 1
    gp.answer_grant(store, b["grant_id"], allow=True, via="cli")
    assert go.push(ctx, user_approved=True)["pushed"]
    (repo / "a.txt").write_text("5\n")
    go.commit(ctx, "five", user_approved=True)
    ctx.refresh()
    with pytest.raises(go.Blocked):                      # допуск одноразовый и на тот HEAD
        go.push(ctx, user_approved=True)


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
        go.push(ctx, user_approved=True)
    assert e.value.level == "deny" and "прод-ветки" in e.value.rule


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
    go.push(ctx, user_approved=True)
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
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    ctx.notify = lambda st, req: False                   # бот у воркспейса не настроен
    (repo / "a.txt").write_text("6\n")
    go.commit(ctx, "six", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        go.push(ctx, user_approved=True)
    assert "Telegram" not in e.value.ask_user and "jwu git grant" in e.value.ask_user


def test_grant_notify_failure_logged_and_resent_by_daemon(store, repo, monkeypatch):
    """Бот не ответил из сессии — ошибка в журнале, запрос досылает демон, один раз."""
    from jwu.core import gitgrant

    as_job(store, repo)
    ctx = go.context(store, str(repo))

    def boom(st, req):
        raise RuntimeError("Telegram недоступен: timed out")

    ctx.notify = boom
    (repo / "a.txt").write_text("7\n")
    go.commit(ctx, "seven", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        go.push(ctx, user_approved=True)
    assert "демон jwu попробует ещё" in e.value.ask_user
    log = gp.audit_log(store)
    assert any(r["decision"] == "grant:notify_failed" and "timed out" in r["detail"] for r in log)
    sent = []
    monkeypatch.setattr(gitgrant, "notify", lambda st, req: sent.append(req["id"]) or True)
    assert gitgrant.resend_pending(store) == 1 and sent == [e.value.grant_id]
    assert gitgrant.resend_pending(store) == 0                  # отметка «отправлено» — второй раз не шлём
    with pytest.raises(go.Blocked):                             # и сессия при повторе не шлёт сама
        go.push(ctx, user_approved=True)
    assert sent == [e.value.grant_id]


def test_grant_request_dropped_after_three_failed_sends(store, repo, monkeypatch):
    """Бот не отвечает: три попытки (сессия + демон), дальше запрос снят — копии в чате не множатся."""
    from jwu.core import gitgrant

    as_job(store, repo)
    ctx = go.context(store, str(repo))

    def boom(st, req):
        raise RuntimeError("timed out")

    ctx.notify = boom
    (repo / "a.txt").write_text("8\n")
    go.commit(ctx, "eight", user_approved=True)
    with pytest.raises(go.Blocked) as e:
        go.push(ctx, user_approved=True)                       # попытка 1
    gid = e.value.grant_id
    monkeypatch.setattr(gitgrant, "notify", boom)
    gitgrant.resend_pending(store)                              # попытка 2
    assert [r["id"] for r in gp.pending_grants(store)] == [gid]
    gitgrant.resend_pending(store)                              # попытка 3 — снят
    assert gp.pending_grants(store) == []
    assert any(r["decision"] == "grant:dropped" for r in gp.audit_log(store))
    assert gitgrant.resend_pending(store) == 0
    with pytest.raises(go.Blocked) as e2:                       # повтор — новый запрос
        go.push(ctx, user_approved=True)
    assert e2.value.grant_id != gid


# --- сквош ------------------------------------------------------------------ #


def _branch_with_commits(store, repo, n=3):
    as_job(store, repo)
    ctx = go.context(store, str(repo))
    go.switch(ctx, "PROJ-1-fix", create=True)
    for i in range(n):
        (repo / f"f{i}.txt").write_text(str(i))
        go.commit(ctx, f"шаг {i}")
    return ctx


def test_squash_dry_run_shows_commits_and_changes_nothing(store, repo):
    ctx = _branch_with_commits(store, repo)
    head = ctx.head
    res = go.squash(ctx, dry_run=True)
    assert not res["squashed"] and [c.split(" ", 1)[1] for c in res["commits"]] == ["шаг 0", "шаг 1", "шаг 2"]
    assert len(res["files"]) == 3 and res["pushed"] == 0
    assert sh(repo, "rev-parse", "HEAD") == head and go.backups(ctx) == []


def test_squash_needs_yes_then_keeps_tree_and_backups(store, repo):
    ctx = _branch_with_commits(store, repo)
    old = ctx.head
    with pytest.raises(go.Blocked):                       # history в копии работы — «да»
        go.squash(ctx, "PROJ-1: всё сразу")
    res = go.squash(ctx, "PROJ-1: всё сразу", user_approved=True)
    assert res["squashed"] and sh(repo, "rev-list", "--count", "origin/develop..HEAD") == "1"
    assert sh(repo, "log", "-1", "--format=%s") == "PROJ-1: всё сразу"
    assert sh(repo, "diff", old, "HEAD") == ""            # содержимое то же
    assert res["backup_branch"].startswith("backup/PROJ-1-fix-")
    assert sh(repo, "rev-parse", res["backup_branch"]) == old
    assert "next" not in res                              # ничего не было на origin
    assert any("сквош 3 коммитов" in r.text for r in store.get_job(ctx.job_id).records)
    go.undo(ctx, res["backup"], user_approved=True)
    assert sh(repo, "rev-parse", "HEAD") == old


def test_squash_skips_merged_target_and_warns_about_force(store, repo, tmp_path):
    ctx = _branch_with_commits(store, repo, n=2)
    sh(repo, "push", "-q", "origin", "PROJ-1-fix")
    other = tmp_path / "other"
    sh(tmp_path, "clone", "-q", "-b", "develop", str(tmp_path / "proj" / "app.git"), str(other))
    for k, v in (("user.email", "o@o"), ("user.name", "o")):
        sh(other, "config", k, v)
    (other / "theirs.txt").write_text("t")
    sh(other, "add", "-A")
    sh(other, "commit", "-qm", "theirs")
    sh(other, "push", "-q", "origin", "develop")
    go.sync(ctx)                                          # merge develop в ветку
    (repo / "late.txt").write_text("l")
    go.commit(ctx, "после мержа")
    res = go.squash(ctx, "PROJ-1: итог", user_approved=True)
    assert "theirs" not in " ".join(res["commits"]) and res["pushed"] >= 2 and "force" in res["next"]
    assert sh(repo, "diff", "--name-only", "origin/develop", "HEAD").split() == ["f0.txt", "f1.txt", "late.txt"]


def test_squash_refuses_dirty_tree_target_and_single_commit(store, repo):
    ctx = go.context(store, str(repo))
    with pytest.raises(go.GitOpError, match="целевая ветка"):
        go.squash(ctx, "x", user_approved=True)
    ctx = _branch_with_commits(store, repo, n=1)
    assert "нечего" in go.squash(ctx, "x", user_approved=True)["reason"]
    (repo / "dirty.txt").write_text("d")
    with pytest.raises(go.GitOpError, match="несохранённое"):
        go.squash(ctx, "x", user_approved=True)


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
