"""Sweep reports resources without taking action on worktrees or Docker."""

import json
import os
import subprocess
import time

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import jobspace, sweep, todo
from jwu.core.store import Store


def git(*args, cwd):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def no_docker(cmd, cwd=None):
    if cmd[0] == "docker":
        return 1, "no docker"
    return jobspace._run(cmd, cwd)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(sweep, "temp_root", lambda: tmp_path / "tmpjwu")
    monkeypatch.setattr(jobspace, "require_space", lambda *a, **k: None)
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-b", "main", cwd=repo)
    (repo / "a").write_text("1")
    git("add", ".", cwd=repo)
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "i", cwd=repo)
    git("init", "--bare", "-b", "main", str(tmp_path / "remote.git"), cwd=tmp_path)
    git("remote", "add", "origin", str(tmp_path / "remote.git"), cwd=repo)
    git("push", "origin", "main", cwd=repo)
    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    jobspace.set_jobs_dir(store, ws.id, str(tmp_path / "jobs"))
    yield store, repo, tmp_path
    store.close()


def _tree(repo, path, branch):
    git("worktree", "add", "-b", branch, str(path), cwd=repo)


def test_scan_finds_orphans_and_keeps_open_and_unsaved(env):
    store, repo, tmp = env
    open_job = store.create_job("APP-1", "открытая")
    closed = store.create_job("APP-2", "закрытая")
    store.set_job_status(closed.id, "done")
    jobs = tmp / "jobs"
    _tree(repo, jobs / f"repo-job{open_job.uid}-APP-1", "b1")       # открытая — не трогаем
    _tree(repo, jobs / f"repo-job{closed.uid}-APP-2", "b2")         # закрытая — убрать
    _tree(repo, jobs / "repo-job999-APP-9", "b9")                  # работы нет — убрать, но тут незакоммиченное
    (jobs / "repo-job999-APP-9" / "x").write_text("dirty")
    old = tmp / "tmpjwu" / "APP-5"
    old.mkdir(parents=True)
    os.utime(old, (time.time() - 3 * 86400,) * 2)
    (tmp / "tmpjwu" / "APP-6").mkdir()                              # свежая — не трогаем

    plan = sweep.scan(store, runner=no_docker)
    assert [i["job_id"] for i in plan["orphan_worktrees"]] == [closed.id]
    assert [(k["job_id"], k["uid"]) for k in plan["kept"]] == [(None, 999)]   # папки — по внутреннему id
    assert [i["path"] for i in plan["temp"]] == [str(old)]

    res = sweep.apply(store, sweep.GROUPS, runner=no_docker, plan=plan)
    assert res["errors"] == ["orphan_worktrees: только отчёт, ресурсы сохранены", "temp: только отчёт, ресурсы сохранены"]
    assert (jobs / f"repo-job{closed.uid}-APP-2").exists() and old.is_dir()
    assert not res["done"]["temp"]
    assert (jobs / f"repo-job{open_job.uid}-APP-1").exists() and (jobs / "repo-job999-APP-9").exists()

    res = sweep.apply(store, ["orphan_worktrees"], force=True, runner=no_docker)
    assert res["errors"] and (jobs / "repo-job999-APP-9").exists()


def test_temp_plan_cannot_delete_resources_or_paths_registered_after_scan(env):
    store, repo, tmp = env
    root = sweep.temp_root().resolve()
    root.mkdir()
    paths = [root / name for name in ("path", "ancestor", "worktree", "reservation", "stale")]
    plain, ancestor, copy, reserved, stale = paths
    for path in (plain, ancestor, reserved, stale):
        path.mkdir()
    _tree(repo, copy, "temp-copy")
    for path in paths:
        (path / "keep").write_text("keep")
        os.utime(path, (time.time() - 3 * 86400,) * 2)
    jobs = [store.create_job(f"APP-{n}") for n in range(1, 6)]
    store.add_job_resource(jobs[0].id, "path", str(plain))
    store.add_job_resource(jobs[1].id, "path", str(ancestor / "nested"))
    jobspace.register_resource(store, jobs[2].id, "worktree", str(copy))
    store.reserve_job_worktree(jobs[3].id, jobs[3].uid, str(reserved), str(repo.resolve()), "pending")

    plan = sweep.scan(store, runner=no_docker)
    assert {item["path"] for item in plan["temp"]} == {str(p) for p in paths}
    store.add_job_resource(jobs[4].id, "path", str(stale))
    # Even a forged plan pointing above the temp root is only a report.
    plan["temp"].append({"path": str(tmp)})
    res = sweep.apply(store, ["temp"], force=True, runner=no_docker, plan=plan)
    assert res == {"done": {"temp": []}, "errors": ["temp: только отчёт, ресурсы сохранены"]}
    assert all((path / "keep").read_text() == "keep" for path in paths)
    assert store.job_worktree(jobs[2].id)["ref"] == str(copy)
    assert store.conn.execute("SELECT ref FROM job_worktree_reservations").fetchone()["ref"] == str(reserved)


def test_temp_cli_reports_without_prompting_or_following_pr_symlink(env, monkeypatch):
    store, _, tmp = env
    root = sweep.temp_root()
    old, external = root / "old", tmp / "outside" / "old-pr"
    for path in (old, external):
        path.mkdir(parents=True)
        os.utime(path, (time.time() - 3 * 86400,) * 2)
    (root / "pr").symlink_to(external.parent, target_is_directory=True)
    plan = sweep.scan(store, runner=no_docker)
    assert [item["path"] for item in plan["temp"]] == [str(old)]

    monkeypatch.setattr(sweep, "scan", lambda _: plan)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    result = CliRunner().invoke(cli.app, ["sweep", "--only", "temp"])
    assert result.exit_code == 0 and "только отчёт" in result.output
    assert old.is_dir() and external.is_dir()


def test_dead_session_released_only_after_long_silence(env):
    store, _, _ = env
    job = store.create_job("APP-3", "в работе")
    store.add_job_record(job.id, f"{todo.SESSION_MARK} «Old-Owl»", kind="note")
    long_ago = "2020-01-01T00:00:00+00:00"
    store.set_meta(todo.SESSION_META + "Old-Owl", json.dumps({"seen": long_ago, "pid": 0}))
    from datetime import datetime, timezone
    store.set_meta(todo.SESSION_META + "Just-Now", json.dumps({"seen": datetime.now(timezone.utc).isoformat(), "pid": 0}))

    plan = sweep.scan(store, runner=no_docker)
    assert [(s["session"], s["jobs"]) for s in plan["dead_sessions"]] == [("Old-Owl", [job.id])]
    sweep.apply(store, ["dead_sessions"], runner=no_docker, plan=plan)
    assert store.get_job(job.id).status == "paused"
    assert "Just-Now" in todo.sessions(store)
