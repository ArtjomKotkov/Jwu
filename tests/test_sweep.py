"""Sweep reports resources without taking action on worktrees or Docker."""

import json
import os
import subprocess
import time

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import jobcleanup, jobspace, resource_inventory, sweep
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


@pytest.fixture()
def docker(monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: [1, 2, 3])
    endpoint = "unix:///fake.sock"
    image = "sha256:" + "f" * 64
    responses = {"info": [(0, "daemon-1"), (0, "daemon-1")],
                 "label=com.docker.compose.project": (0, image),
                 "inspect": (0, json.dumps([image, "", "jwu-job999"]))}

    def run(cmd):
        if cmd == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": endpoint}}}])
        assert cmd[:3] == ["docker", "--host", endpoint]
        if cmd[3] == "info":
            return responses["info"].pop(0)
        kind, action = cmd[3:5]
        if action == "inspect":
            assert kind == "image" and cmd[-1] == image
            return responses["inspect"]
        assert action == "ls"
        return responses.get(cmd[-1] if kind == "image" else kind, (0, ""))

    return responses, run


def test_compose_image_and_shared_grid_are_report_only(env, docker):
    store, _, _ = env
    responses, run = docker
    jobs = [store.create_job(key) for key in ("APP-1", "APP-2")]
    for job in jobs:
        jobspace.register_resource(store, job.id, "container", "grid", relation="attached")
    store.set_job_status(jobs[0].id, "done")
    responses["container"] = (0, json.dumps(["a" * 64, str(jobs[0].uid), "selenium-grid"]))
    before = [resource_inventory.inventory(store, job) for job in jobs]
    assert all(r["items"][0]["shared"] for r in before)
    plan = sweep.scan(store, runner=run)
    assert plan["docker_inventory"] == {"complete": True, "errors": {}}
    assert plan["closed_jobs"][0]["items"][0].startswith("container ")
    assert [item["uid"] for item in plan["orphan_docker"]] == [999]
    assert plan["orphan_docker"][0]["items"][0].startswith("image sha256:")
    result = sweep.apply(store, sweep.GROUPS, force=True, runner=run, plan=plan)
    assert not any(result["done"].values())
    assert [resource_inventory.inventory(store, job) for job in jobs] == before


@pytest.mark.parametrize("info", [[(1, "private")], [(0, "daemon-1"), (0, "daemon-2")]])
def test_unknown_or_changed_daemon_discards_docker_results(env, docker, info):
    responses, run = docker
    responses["info"] = info
    plan = sweep.scan(env[0], runner=run)
    assert not plan["orphan_docker"] and not plan["docker_inventory"]["complete"]
    assert set(plan["docker_inventory"]["errors"]) == {"container", "image", "volume", "network"}
    assert "private" not in str(plan)


def test_partial_inventory_keeps_good_rows_and_hides_diagnostics(env, docker):
    responses, run = docker
    responses.update(volume=(124, "private"), network=(0, "invalid"),
                     container=(0, '["grid","13","jwu-job14"]\n["other","42",""]'),
                     inspect=(1, "private"))
    plan = sweep.scan(env[0], runner=run)
    assert [item["uid"] for item in plan["orphan_docker"]] == [42]
    assert not plan["docker_inventory"]["complete"]
    assert set(plan["docker_inventory"]["errors"]) == {"container", "image", "volume", "network"}
    assert "private" not in str(plan)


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


def test_temp_report_handles_legacy_and_scoped_attachments(env):
    store, _, _ = env
    root = sweep.temp_root()
    paths = [root / path for path in ("DEMO-1", "pr/P-r-1", "attachments/1-work/jira/DEMO-1",
                                      "attachments/2-other/bitbucket/P/r/1")]
    for p in paths:
        p.mkdir(parents=True)
        os.utime(p, (1, 1))
    (root / "attachments/3-link").symlink_to(root)
    result = sweep.scan(store, runner=no_docker)
    assert {row["path"] for row in result["temp"]} == set(map(str, paths))
    assert all(p.exists() for p in paths)


def test_mcp_inventory_excludes_unbound_and_other_workspace(env, monkeypatch):
    import asyncio
    from jwu import mcp_server as srv

    store, _, _ = env
    monkeypatch.setattr(srv, "db_path", lambda: store.path)
    monkeypatch.setattr(sweep, "_docker_inventory", lambda runner: pytest.fail("global scan"))
    other = store.create_workspace("another")
    for wid in (store.workspace_id, other.id):
        store.use_workspace(wid)
        job = store.create_job("DEMO-1")
        store.add_job_resource(job.id, "path", f"/demo/{wid}")
        store.set_job_status(job.id, "done")
        path = sweep.temp_root() / "attachments" / f"{wid}-{store.get_workspace(wid).slug}" / "jira/DEMO-1"
        path.mkdir(parents=True)
        os.utime(path, (1, 1))
    for call in (srv.jwu_sweep, srv.jwu_sweep_preview):
        result = asyncio.run(call(workspace="work"))
        assert result["scope"] == "workspace" and not result["docker_inventory"]["complete"]
        assert [row["workspace"] for row in result["closed_jobs"]] == ["work"]
        assert len(result["temp"]) == 1 and "another" not in str(result)
        assert f"/demo/{other.id}" not in str(result)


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
    incomplete = CliRunner().invoke(cli.app, ["sweep", "--only", "orphan_docker"])
    assert "Проверка Docker неполная" in incomplete.output
    assert "Убирать нечего" not in incomplete.output
    result = CliRunner().invoke(cli.app, ["sweep", "--only", "temp"])
    assert result.exit_code == 0 and "только отчёт" in result.output
    assert old.is_dir() and external.is_dir()


def test_silence_alone_never_releases_a_session(env):
    store, _, _ = env
    with store.job_write():
        job = store.create_assigned_job("APP-3", "Old-Owl", "в работе", task_key="APP-3")
    long_ago = "2020-01-01T00:00:00+00:00"
    store.set_meta("session:Old-Owl", json.dumps({"seen": long_ago, "pid": 0}))

    plan = sweep.scan(store, runner=no_docker)
    assert "dead_sessions" not in plan
    sweep.apply(store, ["dead_sessions"], runner=no_docker, plan=plan)
    assert store.get_job(job.id).status == "active"
    assert store.get_meta("session:Old-Owl")
