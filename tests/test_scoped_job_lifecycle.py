"""A shared MCP runs in one repository but serves jobs in several workspaces."""
import asyncio
import json
import sqlite3
import subprocess

import pytest

from jwu import mcp_server as mcp
from jwu.core import handoff, jobspace, workspaces
from jwu.core.store import Store


@pytest.fixture
def projects(tmp_path, monkeypatch):
    db = tmp_path / "test.db"
    registry = Store(db)
    work = registry.get_workspace_by_slug("work")
    jwu = registry.create_workspace("jwu", name="Jwu")
    for ws in (work, jwu):
        folder = tmp_path / ws.slug
        folder.mkdir()
        workspaces.add_path(registry, ws, folder)
    monkeypatch.chdir(tmp_path / "work")
    monkeypatch.setattr(mcp, "db_path", lambda: db)
    monkeypatch.setattr(mcp, "_base_store", registry)
    stores = {}
    monkeypatch.setattr(mcp, "_stores", stores)
    try:
        yield tmp_path
    finally:
        for store in stores.values():
            store.close()
        registry.close()


def test_shared_mcp_preserves_other_workspace_and_resources(projects, monkeypatch):
    assert mcp._resolve().slug == "work"
    for slug in ("work", "jwu"):
        result = asyncio.run(mcp.jwu_job_start(title="test", workspace=slug))
        assert (result["workspace"], result["id"]) == (slug, 1)
    folder = projects / "copy"
    folder.mkdir()
    changed = folder / "local.txt"
    changed.write_text("uncommitted")
    target = mcp._store_only("jwu")
    target.add_job_resource(1, "worktree", str(folder), {"repo": str(projects / "jwu"), "branch": "test-branch"})
    monkeypatch.setattr(jobspace, "cleanup", lambda *args: pytest.fail("default close called cleanup"))
    with pytest.raises(ValueError, match="jwu_job_reconcile"):
        asyncio.run(mcp.jwu_job_close(1, "finished", workspace="jwu", cleanup=True))
    assert target.get_job(1).status == "active"
    assert not target.get_job(1).records
    token = target.get_job(1).lifecycle_token
    with pytest.raises(ValueError, match="Нужен lifecycle_token"):
        asyncio.run(mcp.jwu_job_close(1, "finished", workspace="jwu"))
    with pytest.raises(ValueError, match="устарел"):
        asyncio.run(mcp.jwu_job_close(1, "finished", workspace="work", lifecycle_token=token))
    closed = asyncio.run(mcp.jwu_job_close(1, "finished", workspace="jwu", lifecycle_token=token))
    assert closed["closed"] and closed["cleanup"] is None
    assert target.get_job(1).status == "done"
    assert mcp._store_only("work").get_job(1).status == "active"
    assert changed.read_text() == "uncommitted"
    assert target.job_resources(1)[0]["ref"] == str(folder)
    records = target.get_job(1).records
    retry = asyncio.run(mcp.jwu_job_close(1, "finished", cleanup=True, workspace="jwu"))
    assert retry["already_closed"] and retry["cleanup"] is None
    assert target.get_job(1).records == records


def _context_job():
    store = mcp._store_only("jwu")
    job = store.create_job("JWU-67", "tracked")
    store.add_job_record(job.id, "changed", kind="phase", status="done", branch="topic", commit="abc")
    store.add_job_record(job.id, "verify", kind="todo")
    store.link_job_pr(job.id, 42, "jwu", "repo")
    store.add_note(job.task_key, "existing decision", kind="decision", pinned=True)
    store.add_note("jwu/repo#42", "waiting for review", kind="status")
    return store, job.id, [job.task_key, "jwu/repo#42"]


@pytest.mark.parametrize("failure", ["summary", "status", "render", "task_note", "pr_note", "commit"])
def test_close_rolls_back_every_write_and_retries(projects, monkeypatch, failure):
    store, job_id, keys = _context_job()
    before = store.get_job(job_id)
    notes_before = [store.get_notes(k) for k in keys]
    triggers = {
        "summary": "AFTER INSERT ON job_records WHEN NEW.kind = 'summary'",
        "status": "AFTER UPDATE OF status ON jobs WHEN NEW.status = 'done'",
        "task_note": "AFTER INSERT ON notes WHEN NEW.key = 'JWU-67'",
        "pr_note": "AFTER INSERT ON notes WHEN NEW.key = 'jwu/repo#42'",
    }

    def close():
        return asyncio.run(mcp.jwu_job_close(job_id, "  finished  ", workspace="jwu",
                                             lifecycle_token=before.lifecycle_token))

    with Store(projects / "test.db", store.workspace_id) as observer, monkeypatch.context() as fault:
        if failure in triggers:
            store.conn.execute(f"CREATE TEMP TRIGGER fail_close {triggers[failure]} "
                               "BEGIN SELECT RAISE(FAIL, 'forced failure'); END")
        elif failure == "render":
            def fail_render(_):
                raise RuntimeError("forced failure")

            fault.setattr(handoff, "summary_note", fail_render)
        elif failure == "commit":
            def deny_commit(action, name, *_):
                if action == sqlite3.SQLITE_TRANSACTION and name == "COMMIT":
                    return sqlite3.SQLITE_DENY
                return sqlite3.SQLITE_OK

            store.conn.set_authorizer(deny_commit)
        with pytest.raises((sqlite3.DatabaseError, RuntimeError), match="forced failure|not authorized"):
            close()
        assert not store.conn.in_transaction
        assert observer.get_job(job_id) == before
        assert [observer.get_notes(k) for k in keys] == notes_before

    # The trigger/authorizer belongs to the old connection. Retry as after an MCP restart.
    with Store(projects / "test.db", store.workspace_id) as retry_store, monkeypatch.context() as retry:
        retry.setitem(mcp._stores, store.workspace_id, retry_store)
        assert close()["context_notes"] == keys
        after = retry_store.get_job(job_id)
        assert after.status == "done"
        assert after.records[:-1] == before.records
        assert [(r.kind, r.text) for r in after.records if r.kind == "summary"] == [("summary", "finished")]
        notes_after = [retry_store.get_notes(k) for k in keys]
        expected = handoff.summary_note(handoff.collect(retry_store, after, offline=True))
        assert "git: topic@abc" in expected and "сделано: changed" in expected and "осталось: verify" in expected
        for prior, notes in zip(notes_before, notes_after):
            assert notes[:-1] == prior
            assert (notes[-1].kind, notes[-1].author, notes[-1].text) == ("context", "jwu", expected)
        assert close()["already_closed"]
        assert retry_store.get_job(job_id) == after
        assert [retry_store.get_notes(k) for k in keys] == notes_after


def test_close_retry_after_lost_response_and_no_reopen(projects, monkeypatch):
    store, job_id, keys = _context_job()
    stamp = mcp._stamp

    def token():
        jobs = asyncio.run(mcp.jwu_jobs(task=keys[0], workspace="jwu"))
        return jobs[0]["lifecycle_token"]

    first_token = token()
    close_args = {"workspace": "jwu", "lifecycle_token": first_token}
    neighbor = mcp._store_only("work").create_job(keys[0], "same number in a different workspace")
    assert neighbor.id == job_id
    with pytest.raises(ValueError, match="устарел"):
        asyncio.run(mcp.jwu_job_close(job_id, "wrong workspace", workspace="work", lifecycle_token=first_token))
    assert mcp._store_only("work").get_job(job_id) == neighbor

    def lost_response(payload, ws):
        if payload.get("closed"):
            raise RuntimeError("response lost")
        return stamp(payload, ws)

    with monkeypatch.context() as fault:
        fault.setattr(mcp, "_stamp", lost_response)
        with pytest.raises(RuntimeError, match="response lost"):
            asyncio.run(mcp.jwu_job_close(job_id, "first close", **close_args))
    with Store(projects / "test.db", store.workspace_id) as observer, monkeypatch.context() as restarted:
        after = observer.get_job(job_id)
        notes = [observer.get_notes(k) for k in keys]
        assert after.status == "done" and [len(items) for items in notes] == [2, 2]
        restarted.setitem(mcp._stores, store.workspace_id, observer)
        retry = asyncio.run(mcp.jwu_job_close(job_id, "first close", **close_args))
        assert retry["already_closed"] and retry["context_notes"] == []
        assert observer.get_job(job_id) == after
        assert [observer.get_notes(k) for k in keys] == notes

        reopen_args = {"workspace": "jwu", "lifecycle_token": token()}
        with pytest.raises(ValueError, match="Статус изменить нельзя"):
            asyncio.run(mcp.jwu_job_reopen(job_id, **reopen_args))
        for status in ("active", "paused", "cancelled"):
            with pytest.raises(ValueError, match="Статус изменить нельзя"):
                asyncio.run(mcp.jwu_job_status(job_id, status, **reopen_args))
        duplicate = asyncio.run(mcp.jwu_job_close(job_id, "not the original summary", **reopen_args))
        assert duplicate["already_closed"] and duplicate["context_notes"] == []
        assert observer.get_job(job_id) == after
        assert [observer.get_notes(k) for k in keys] == notes


@pytest.mark.parametrize("initial", ["cancelled", "paused"])
def test_mcp_reopen_unchanged_and_replay_does_not_write(projects, initial):
    store, job_id, _ = _context_job()
    original = store.get_job(job_id)
    store.set_job_status(job_id, initial)
    args = {"workspace": "jwu", "lifecycle_token": store.get_job(job_id).lifecycle_token}
    assert asyncio.run(mcp.jwu_job_reopen(job_id, **args))["was"] == initial
    after = store.get_job(job_id)
    assert after.status == "active" and len(after.records) == len(original.records) + 1
    assert asyncio.run(mcp.jwu_job_reopen(job_id, **args))["was"] == "active"
    assert store.get_job(job_id) == after
    with pytest.raises(ValueError, match="устарел"):
        asyncio.run(mcp.jwu_job_close(job_id, "old request", **args))


@pytest.mark.parametrize("close", [False, True], ids=["handoff-save", "status-done"])
def test_other_mcp_handoff_paths_never_save_only_one_note(projects, close):
    store, job_id, keys = _context_job()
    before = store.get_job(job_id)
    notes_before = [store.get_notes(k) for k in keys]

    def run():
        if close:
            return asyncio.run(mcp.jwu_job_status(job_id, "done", workspace="jwu",
                                                  lifecycle_token=before.lifecycle_token))
        return asyncio.run(mcp.jwu_job_handoff(job_id, offline=True, save=True, workspace="jwu"))

    store.conn.execute("CREATE TEMP TRIGGER fail_note AFTER INSERT ON notes WHEN NEW.key = 'jwu/repo#42' "
                       "BEGIN SELECT RAISE(FAIL, 'forced failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="forced failure"):
        run()
    assert not store.conn.in_transaction
    assert store.get_job(job_id) == before
    assert [store.get_notes(k) for k in keys] == notes_before
    store.conn.execute("DROP TRIGGER temp.fail_note")
    assert run()["context_notes"] == keys
    assert [len(store.get_notes(k)) for k in keys] == [2, 2]
    assert store.get_job(job_id).status == ("done" if close else "active")
    if close:
        retry = run()
        assert retry["already_closed"] and retry["context_notes"] == []
        assert [len(store.get_notes(k)) for k in keys] == [2, 2]
    assert store.get_job(job_id).records == before.records


@pytest.mark.parametrize("workspace", [None, "", " ", "unknown-slug"])
def test_no_implicit_workspace_on_job_write(projects, workspace):
    store = mcp._store_only("work")
    job = store.create_job("", "keep open")
    with pytest.raises((ValueError, workspaces.WorkspaceError)):
        asyncio.run(mcp.jwu_job_close(job.id, "not permitted", workspace=workspace))
    assert store.get_job(job.id).status == "active"
    with pytest.raises((ValueError, workspaces.WorkspaceError)):
        asyncio.run(mcp.jwu_job_start(title="not permitted", workspace=workspace))
    assert len(store.list_jobs()) == 1


def test_journal_rejects_foreign_checkout_before_reading_head(projects, monkeypatch):
    store = mcp._store_only("jwu")
    job = store.create_job("", "keep")
    monkeypatch.setattr(mcp.gitinfo, "head_state", lambda *a: pytest.fail("read foreign Git info"))
    with pytest.raises(ValueError, match="cwd"):
        asyncio.run(mcp.jwu_job_add(job.id, "bad", cwd=str(projects / "work"), workspace="jwu"))
    assert not store.get_job(job.id).records
    result = asyncio.run(mcp.jwu_job_add(job.id, "ok", workspace="jwu"))
    assert (result["branch"], result["commit"]) == ("", "")


def _git(root, *args, check=True):
    return subprocess.run(["git", "-C", str(root), "-c", "core.hooksPath=/dev/null",
                           "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                           "-c", "commit.gpgSign=false", "-c", "rerere.enabled=false", *args],
                          check=check, capture_output=True, text=True)


@pytest.fixture
def journal_worktree(projects):
    store = mcp._store_only("jwu")
    job = store.create_job("", "tracked")
    project = projects / "jwu"
    copy = projects / "allocated-copy"
    _git(project, "init", "--template=", "-b", "main")
    (project / "tracked.txt").write_text("base\n")
    _git(project, "add", "tracked.txt")
    _git(project, "commit", "-m", "base")
    _git(project, "worktree", "add", "-b", "job-topic", str(copy))

    def record(root):
        return asyncio.run(mcp.jwu_job_add(job.id, "status", cwd=str(root), workspace="jwu"))

    def register(source=project):
        store.add_job_resource(job.id, "worktree", str(copy), {"repo": str(source), "branch": "job-topic"})

    return project, copy, register, record, lambda: store.get_job(job.id).records


def test_journal_reads_only_the_registered_worktree_after_allocation(journal_worktree):
    project, copy, register, record, records = journal_worktree
    assert record(project)["branch"] == "main"
    register()
    with pytest.raises(ValueError, match="cwd"):
        record(project)
    entry = record(copy)
    assert (entry["branch"], entry["commit"]) == ("job-topic", _git(copy, "rev-parse", "HEAD").stdout[:12])
    assert len(records()) == 2


def test_journal_rejects_clone_at_registered_worktree_path(journal_worktree):
    project, copy, register, record, records = journal_worktree
    register()
    _git(project, "worktree", "remove", str(copy))
    _git(project, "clone", "--template=", "-b", "job-topic", str(project), str(copy))
    with pytest.raises(ValueError, match="Git не подтвердил"):
        record(copy)
    assert not records()


@pytest.mark.parametrize("mismatch", ["branch", "detached", "main", "linked-source", "missing-backlink"])
def test_journal_rejects_wrong_worktree_identity(journal_worktree, mismatch):
    project, copy, register, record, records = journal_worktree
    if mismatch == "main":
        other = project.parent / "other-repo"
        _git(project, "clone", "--template=", str(project), str(other))
        register(source=other)
    elif mismatch == "linked-source":
        other = project.parent / "other-worktree"
        _git(project, "worktree", "add", "--detach", str(other))
        register(source=other)
    elif mismatch == "missing-backlink":
        register()
        (project / ".git" / "worktrees" / copy.name / "gitdir").unlink()
    else:
        register()
        _git(copy, "checkout", "--detach" if mismatch == "detached" else "-b",
             "HEAD" if mismatch == "detached" else "foreign-topic")
    with pytest.raises(ValueError, match="(?i)ветку|репозитори|Git не подтвердил"):
        record(copy)
    assert not records()


@pytest.mark.parametrize("backend", ["--merge", "--apply"])
@pytest.mark.parametrize("branch", ["job-topic", "foreign-topic"])
def test_journal_accepts_detached_head_only_in_rebase_of_registered_branch(journal_worktree, backend, branch):
    project, copy, register, record, records = journal_worktree
    register()
    if branch != "job-topic":
        _git(copy, "checkout", "-b", branch)
    for root, line in [(project, "upstream"), (copy, "local")]:
        (root / "tracked.txt").write_text(f"{line}\n")
        _git(root, "commit", "-am", line)
    conflict = _git(copy, "rebase", backend, "main", check=False)
    assert conflict.returncode == 1, conflict.stderr
    assert _git(copy, "symbolic-ref", "-q", "HEAD", check=False).returncode == 1
    if branch == "job-topic":
        entry = record(copy)
        assert (entry["branch"], entry["commit"]) == ("", _git(copy, "rev-parse", "HEAD").stdout[:12])
        assert len(records()) == 1
    else:
        with pytest.raises(ValueError, match="ветку"):
            record(copy)
        assert not records()


def test_mcp_reopen_rolls_back_when_phase_write_fails(projects):
    store = mcp._store_only("jwu")
    job = store.create_job("", "tracked")
    store.set_job_status(job.id, "cancelled")
    before = store.get_job(job.id)
    with store.conn:
        store.conn.execute("CREATE TEMP TRIGGER deny_reopen_phase BEFORE INSERT ON job_records "
                           "BEGIN SELECT RAISE(ABORT, 'test phase failure'); END")
    with pytest.raises(sqlite3.IntegrityError, match="test phase failure"):
        asyncio.run(mcp.jwu_job_reopen(job.id, workspace="jwu", lifecycle_token=before.lifecycle_token))
    assert store.get_job(job.id) == before
    assert not store.conn.in_transaction


@pytest.mark.parametrize("slot, error", [
    ("reserved", "зарезервирована"),
    ("duplicate", "несколько записей"),
    ("malformed", "Неоднозначная запись"),
    ("ownership", "путь пересекается"),
])
def test_journal_rejects_unusable_slots_without_reading_git(projects, monkeypatch, slot, error):
    store = mcp._store_only("jwu")
    job = store.create_job("", "tracked")
    project = projects / "jwu"
    copy = projects / "allocated-copy"
    copy.mkdir()
    meta = {"repo": str(project), "branch": "test-branch"}
    if slot == "reserved":
        assert store.reserve_job_worktree(job.id, job.uid, str(copy), str(project), "test-branch") is None
    else:
        if slot in {"duplicate", "ownership"}:
            store.add_job_resource(job.id, "worktree", str(copy), meta)
        if slot == "duplicate":
            store.conn.execute("DROP TRIGGER job_worktree_slot_insert")  # existing legacy duplicate
        uid = store.create_job("", "other").uid if slot == "ownership" else job.uid
        with store.conn:
            store.conn.execute(
                "INSERT INTO job_resources (workspace_id, job_id, kind, ref, meta, created_at) "
                "VALUES (?, ?, 'worktree', ?, ?, 'old')",
                (store.workspace_id, uid, str(copy), json.dumps({} if slot == "malformed" else meta)),
            )

    for reader in ("find_repo_root", "head_state"):
        monkeypatch.setattr(mcp.gitinfo, reader, lambda *_: pytest.fail("Git read for an unusable slot"))
    for root in (project, copy):
        with pytest.raises(ValueError, match=error):
            asyncio.run(mcp.jwu_job_add(job.id, "not written", cwd=str(root), workspace="jwu"))
    assert not store.get_job(job.id).records
    note = asyncio.run(mcp.jwu_job_add(job.id, "no Git requested", workspace="jwu"))
    assert (note["branch"], note["commit"]) == ("", "")
