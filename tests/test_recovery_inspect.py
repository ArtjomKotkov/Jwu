"""Only disposable local Git repositories and an in-memory registry."""
import json
import os
import subprocess
from pathlib import Path

import pytest

from jwu.core import recovery_inspect as inspect
from jwu.core.store import Store


def git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True).strip()


@pytest.fixture
def copy(tmp_path, monkeypatch):
    for name in list(os.environ):
        if name.startswith("GIT_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = tmp_path.resolve() / "main"
    root = repo.parent / "private-checkout"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Synthetic")
    git(repo, "config", "user.email", "synthetic@example.invalid")
    (repo / "private-file").write_bytes(b"base")
    (repo / ".gitignore").write_text("private-output/\n")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "initial")
    git(repo, "worktree", "add", "-b", "private-branch", str(root))
    with Store(":memory:") as store:
        job = store.create_job("SYN-1")
        assert inspect.checkout_snapshot(store, job)["state"] == "absent"
        store.register_job_worktree(job.id, str(root), {"repo": str(repo), "branch": "private-branch"})
        store.conn.execute("PRAGMA query_only=ON")
        yield root, repo, store, job


def contents(folder):
    return {p: p.read_bytes() for p in folder.rglob("*") if p.is_file()}


def test_fetch_head_is_bound_without_exposing_its_contents(copy):
    root, repo, store, job = copy
    admin = repo / ".git/worktrees" / root.name
    first = inspect.checkout_snapshot(store, job)
    tree = store.job_worktree(job.id)
    previous = inspect.require_clean_tree(tree)
    (admin / "FETCH_HEAD").write_text("private-origin\n")
    observed = inspect.checkout_snapshot(store, job)
    assert observed["state"] == "verified" and observed["digest"] != first["digest"]
    assert inspect.require_clean_tree(tree) != previous
    assert "private-origin" not in str(observed)


def test_large_checkout_reads_through_last_byte(copy):
    root, _, store, job = copy
    path = root / "large"
    with path.open("wb") as f:
        f.truncate(140 * 1024 * 1024)
    git(root, "add", "large")
    git(root, "commit", "-m", "large fixture")
    clean = inspect.checkout_snapshot(store, job)
    assert clean["state"] == "verified" and clean["dirty"] is False
    with path.open("r+b") as f:
        f.seek(-1, os.SEEK_END)
        f.write(b"x")
    changed = inspect.checkout_snapshot(store, job)
    assert changed["state"] == "verified" and changed["counts"]["unstaged"] == 1
    assert changed["digest"] != clean["digest"]


def test_many_paths_keep_deadline_and_check_final_entry():
    from jwu.core import jobremoval
    scan = jobremoval._Scan(None)
    raw = "".join(f"100644 {'a'*40} 0\tf{i}\0" for i in range(50_001))
    assert len(jobremoval._entries(raw, index=True)) == 50_001
    for _ in range(50_001):
        scan.tick()
    with pytest.raises(jobremoval.Keep):
        jobremoval._entries(raw + "invalid\0", index=True)
    scan.deadline = 0
    with pytest.raises(jobremoval.Keep) as exc:
        scan.tick()
    assert inspect._probe_reason(exc.value) == "timeout"


def test_all_layers_and_no_writes(copy):
    root, repo, store, job = copy
    git(repo, "config", "status.showUntrackedFiles", "no")
    clean = inspect.checkout_snapshot(store, job)
    assert clean["state"] == "verified" and clean["dirty"] is False
    assert clean["head"] == git(root, "rev-parse", "HEAD")
    (repo / "private-file").write_text("other worktree")
    git(repo, "stash", "push", "-m", "private-message")
    tracked = root / "private-file"
    tracked.write_bytes(b"\0staged")
    git(root, "add", "private-file")
    tracked.write_bytes(b"base")
    (root / "private-\nnew").write_text("secret-contents")
    (root / "private-output").mkdir()
    ignored = root / "private-output" / "report"
    ignored.write_bytes(b"first")
    before = contents(repo.parent)
    snap = inspect.checkout_snapshot(store, job)
    assert snap["state"] == "verified" and snap["dirty"] is True
    assert snap["counts"] == dict(staged=1, unstaged=1, untracked=1, ignored=1, stash=1)
    assert snap["digest"] and snap["digest"] != clean["digest"]
    assert "private" not in json.dumps(snap) and "secret" not in json.dumps(snap)
    assert inspect.checkout_snapshot(store, job) == snap
    assert contents(repo.parent) == before
    ignored.write_bytes(b"other")
    assert inspect.checkout_snapshot(store, job)["digest"] != snap["digest"]


@pytest.mark.parametrize("marker", ["MERGE_HEAD", "index.lock", "rebase-merge", "sequencer", "CHERRY_PICK_HEAD"])
def test_operation(copy, marker):
    root, _, store, job = copy
    admin = Path(git(root, "rev-parse", "--absolute-git-dir"))
    (admin / marker).touch()
    snap = inspect.checkout_snapshot(store, job)
    assert snap["state"] == "blocked" and snap["operation"]
    assert snap["dirty"] is None and not snap["digest"]


def test_filters_and_fsmonitor_never_run(copy):
    root, repo, store, job = copy
    (root / ".gitattributes").write_text("* filter=unsafe\n")
    git(repo, "config", "filter.unsafe.clean", "touch private-marker")
    git(repo, "config", "core.fsmonitor", "touch private-marker")
    before = contents(repo.parent)
    assert inspect.checkout_snapshot(store, job)["state"] == "blocked"
    assert contents(repo.parent) == before


def test_unknown_and_stale(copy, monkeypatch):
    _, _, store, job = copy
    monkeypatch.setattr(inspect.bounded_process, "run", lambda *a, **k: (128, b"", b"private-error"))
    snap = inspect.checkout_snapshot(store, job)
    assert snap["state"] == "unknown" and snap["dirty"] is None
    assert "private" not in json.dumps(snap)
    job.lifecycle_token = "stale"
    assert inspect.checkout_snapshot(store, job)["state"] == "blocked"


def test_incomplete_index_never_looks_clean(copy):
    root, repo, store, job = copy
    (root / "pending").write_bytes(b"")
    git(root, "add", "-N", "pending")
    before = contents(repo.parent)
    snapshot = inspect.checkout_snapshot(store, job)
    assert snapshot["state"] == "blocked" and snapshot["operation"] == "intent_to_add"
    assert contents(repo.parent) == before


def test_case_collision_and_hidden_index(copy):
    root, _, store, job = copy
    git(root, "update-index", "--assume-unchanged", "private-file")
    assert inspect.checkout_snapshot(store, job)["state"] == "blocked"
    git(root, "update-index", "--no-assume-unchanged", "private-file")
    (root / "private-file").rename(root / "PRIVATE-FILE")
    assert inspect.checkout_snapshot(store, job)["operation"] == "collision"


def test_change_between_scans(copy, monkeypatch):
    root, _, store, job = copy
    original = inspect._observe

    def race(*args):
        result = original(*args)
        (root / "private-file").write_bytes(b"edit")
        return result

    monkeypatch.setattr(inspect, "_observe", race)
    assert inspect.checkout_snapshot(store, job)["operation"] == "changed"


def test_deleted_then_recreated_and_stash_only(copy):
    root, repo, store, job = copy
    (repo / "private-file").write_text("stash")
    git(repo, "stash", "push")
    stash = inspect.checkout_snapshot(store, job)
    assert stash["dirty"] and stash["counts"]["stash"] == 1
    git(root, "rm", "--cached", "private-file")
    snap = inspect.checkout_snapshot(store, job)
    assert snap["counts"] == dict(staged=1, unstaged=0, untracked=1, ignored=0, stash=1)
    assert snap["digest"] != stash["digest"]


def test_unsupported_file_and_missing_checkout(copy):
    root, repo, store, job = copy
    (root / "private-link").symlink_to(repo / "private-file")
    snap = inspect.checkout_snapshot(store, job)
    assert snap["state"] == "blocked" and snap["dirty"] is None
    root.rename(root.with_name("gone"))
    assert inspect.checkout_snapshot(store, job)["state"] == "unknown"
