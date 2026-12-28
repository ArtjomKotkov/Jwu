"""Обязательный аддон внешних запусков Claude Code: имитации без запуска клиента."""

import signal

import pytest

from jwu.core import statusline, sweep
from jwu.builtin import claude_workers as workers
from jwu.core.store import Store


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(workers, "logs_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(workers, "dated", lambda name, today=None: " ".join(name.split()))   # дата — в test_dated_name
    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    store.add_workspace_path(ws.id, str(tmp_path.resolve()))
    spawned = []

    def spawn(cmd, cwd, env_):
        spawned.append({"cmd": cmd, "cwd": cwd, "env": env_})
        return 4242

    yield store, ws, spawned, spawn
    store.close()


def test_start_records_worker_and_spawns_clean_session(env, tmp_path, monkeypatch):
    store, ws, spawned, spawn = env
    monkeypatch.setenv("CLAUDE_CODE_CHILD_SESSION", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "parent")
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setenv("JWU_LIFECYCLE_TOKEN", "old-generation")
    monkeypatch.setenv("JWU_GIT_APPROVAL", "old-approval")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "parent-chat")
    monkeypatch.setenv("JWU_WORKSPACE", "other")
    job = store.create_job("PROJ-1", "выгрузка")
    info = workers.start(store, "  PROJ-1 ·  выгрузка ", "1. PROJ-1 — jwu-start-job", cwd=str(tmp_path),
                         jobs=[job.id], workspace=ws.slug, spawn=spawn, claude="/bin/claude")
    name = workers.dated("PROJ-1 · выгрузка")
    assert info["name"] == name and info["pgid"] == 4242 and info["jobs"] == [job.id]
    assert info["orchestrator"] == "parent" and info["state"] == "starting"
    call = spawned[0]
    assert call["cwd"] == str(tmp_path)
    # метка дочерней сессии и id родителя не наследуются, имя на доске — имя воркера
    assert not any(k.startswith("CLAUDE_CODE_") or k == "CLAUDECODE" for k in call["env"])
    assert call["env"]["JWU_SESSION_NAME"] == name
    assert call["env"]["JWU_WORKSPACE"] == ws.slug
    assert not {"JWU_LIFECYCLE_TOKEN", "JWU_GIT_APPROVAL", "OPENCODE_SESSION_ID"}.intersection(call["env"])
    shell = call["cmd"][-1]
    assert call["cmd"][:2] == ["sh", "-c"] and shell.startswith("tail -f /dev/null | script -q")
    assert "--remote-control" in shell and f"'{name}'" in shell
    assert f"Ты — воркер jwu «{name}»" in shell and "Не дублируй статусы" in shell
    assert "1. PROJ-1 — jwu-start-job" in shell
    [w] = workers.list_workers(store, alive=lambda pgid: True)
    assert w["name"] == name and w["state"] == "starting"


def test_start_validates_name_task_and_folder(env, tmp_path):
    store, ws, spawned, spawn = env
    with pytest.raises(workers.WorkerError, match="имя"):
        workers.start(store, " ", "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    with pytest.raises(workers.WorkerError, match="длиннее"):
        workers.start(store, "x" * 61, "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    with pytest.raises(workers.WorkerError, match="Пустое"):
        workers.start(store, "w", "  ", cwd=str(tmp_path), spawn=spawn, claude="c")
    with pytest.raises(workers.WorkerError, match="Папки"):
        workers.start(store, "w", "задание", cwd=str(tmp_path / "nope"), spawn=spawn, claude="c")
    assert spawned == []


def test_live_name_is_taken(env, tmp_path, monkeypatch):
    store, ws, spawned, spawn = env
    workers.start(store, "w", "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    monkeypatch.setattr(workers, "_alive", lambda pgid: True)
    with pytest.raises(workers.WorkerError, match="уже работает"):
        workers.start(store, "w", "ещё", cwd=str(tmp_path), spawn=spawn, claude="c")
    monkeypatch.setattr(workers, "_alive", lambda pgid: False)
    with pytest.raises(workers.WorkerError, match="сверки"):
        workers.start(store, "w", "ещё", cwd=str(tmp_path), spawn=spawn, claude="c")


def test_report_and_derived_states(env, tmp_path, monkeypatch):
    store, ws, spawned, spawn = env
    for name in ("a", "b", "c", "d"):
        workers.start(store, name, "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    monkeypatch.setenv("JWU_WORKER_LAUNCH", spawned[0]["env"]["JWU_WORKER_LAUNCH"])
    with store.job_write():
        job = store.create_assigned_job("A-1", "a", "task")
    workers.report(store, "a", "working", "фазы идут\nвторая строка", jobs=[job.id])
    monkeypatch.setenv("JWU_WORKER_LAUNCH", spawned[1]["env"]["JWU_WORKER_LAUNCH"])
    workers.report(store, "b", "waiting", "согласовать план")
    monkeypatch.setenv("JWU_WORKER_LAUNCH", spawned[2]["env"]["JWU_WORKER_LAUNCH"])
    workers.report(store, "c", "done", "PR создан")
    with pytest.raises(workers.WorkerError, match="не бывает"):
        workers.report(store, "a", "sleeping")
    with pytest.raises(workers.WorkerError, match="нет"):
        workers.report(store, "zzz", "working")
    alive = {"a": True, "b": True, "c": False, "d": False}
    by_pg = {}
    for w in workers.list_workers(store, alive=lambda pg: True):
        by_pg[w["name"]] = w
    items = workers.list_workers(store, alive=lambda pg: True)
    assert by_pg["a"]["note"] == "фазы идут" and by_pg["a"]["jobs"] == [job.id]
    # «d» не отчитывался и процесса нет → упал; «c» готов — процесс и не нужен
    raw = {w["name"]: w for w in items}
    states = {n: workers._view({**raw[n], "state": raw[n]["state"]}, lambda pg, n=n: alive[n])["state"]
              for n in raw}
    assert states == {"a": "working", "b": "waiting", "c": "done", "d": "dead"}
    assert [w["name"] for w in items][0] == "b"           # ждущий пользователя — первым
    assert workers.summary(items) == {"working": 1, "waiting": 1, "done": 1, "starting": 1}


def test_silent_when_no_report_for_long(env, tmp_path):
    store, ws, spawned, spawn = env
    info = workers.start(store, "w", "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    info["state"], info["updated"] = "working", "2020-01-01T00:00:00+00:00"
    with store.job_write():
        workers._write(store, info)
    assert workers.get(store, "w", alive=lambda pg: True)["state"] == "silent"


def test_stop_refuses_open_jobs_then_force_pauses(env, tmp_path):
    store, ws, spawned, spawn = env
    job = store.create_job("PROJ-1", "выгрузка")
    workers.start(store, "w", "задание", cwd=str(tmp_path), jobs=[job.id], workspace=ws.slug,
                  spawn=spawn, claude="c")
    killed = []
    state = {"alive": True}

    def kill(pgid, sig):
        killed.append((pgid, sig))
        state["alive"] = False

    with pytest.raises(workers.WorkerError, match="открыты работы #"):
        workers.stop(store, "w", preview_token=workers.stop_preview(store, "w")["preview_token"],
                     kill=kill, alive=lambda pg: state["alive"], sleep=lambda s: None)
    assert killed == []
    token = workers.stop_preview(store, "w", force=True)["preview_token"]
    res = workers.stop(store, "w", preview_token=token, force=True, kill=kill, alive=lambda pg: state["alive"], sleep=lambda s: None)
    assert killed == [(4242, signal.SIGTERM)]
    assert res["paused_jobs"] == [job.id] and store.get_job(job.id).status == "paused"
    assert workers.list_workers(store) == []


def test_paused_manual_job_waits_for_worker_stop(env, tmp_path):
    store, ws, _, spawn = env
    job = store.create_job("PROJ-1")
    workers.start(store, "old", "task", cwd=str(tmp_path), jobs=[job.id], workspace=ws.slug,
                  spawn=spawn, claude="c")
    store.set_job_status(job.id, "paused")
    with pytest.raises(ValueError, match="воркера"):
        store.reopen_job(job.id, lifecycle_token=store.get_job(job.id).lifecycle_token)
    token = workers.stop_preview(store, "old", force=True)["preview_token"]
    result = workers.stop(store, "old", force=True, preview_token=token, alive=lambda pgid: False)
    assert result["paused_jobs"] == [] and store.get_job(job.id).status == "paused"
    store.reopen_job(job.id, lifecycle_token=store.get_job(job.id).lifecycle_token)
    assert store.get_job(job.id).status == "active"


def test_stop_done_worker_without_force(env, tmp_path):
    store, ws, spawned, spawn = env
    job = store.create_job("PROJ-1", "выгрузка")
    workers.start(store, "w", "задание", cwd=str(tmp_path), jobs=[job.id], workspace=ws.slug,
                  spawn=spawn, claude="c")
    store.set_job_status(job.id, "done")
    res = workers.stop(store, "w", preview_token=workers.stop_preview(store, "w")["preview_token"],
                       kill=lambda pg, sig: None, alive=lambda pg: False, sleep=lambda s: None)
    assert res == {"name": "w", "stopped": True, "paused_jobs": []}


def test_workspace_boundaries_and_stale_launch(env, tmp_path, monkeypatch):
    store, ws, _, spawn = env
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "alpha")
    first = workers.start(store, "w", "task", cwd=str(tmp_path), spawn=spawn, claude="c")
    token = workers.stop_preview(store, "w")["preview_token"]
    other = store.create_workspace("other", name="Other")
    nested = tmp_path / "other"
    nested.mkdir()
    store.add_workspace_path(other.id, str(nested.resolve()))
    store.use_workspace(other.id)
    assert not workers.list_workers(store)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "beta")
    with pytest.raises(workers.WorkerError, match="workspace"):
        workers.start(store, "w", "other", cwd=str(tmp_path), spawn=spawn, claude="c")
    assert not workers.list_workers(store)
    workers.start(store, "w", "other", cwd=str(nested), spawn=spawn, claude="c")
    with pytest.raises(workers.WorkerError, match="превью"):
        workers.stop(store, "w", preview_token=token, alive=lambda _: False)
    store.use_workspace(ws.id)
    assert workers.list_workers(store)[0]["orchestrator"] == "alpha"
    workers.stop(store, "w", preview_token=token, alive=lambda _: False)
    second = workers.start(store, "w", "task", cwd=str(tmp_path), spawn=spawn, claude="c")
    assert first["launch_id"] != second["launch_id"]
    monkeypatch.setenv("JWU_WORKER_LAUNCH", first["launch_id"])
    with pytest.raises(workers.WorkerError, match="сменился"):
        workers.report(store, "w", "done")
    with pytest.raises(workers.WorkerError, match="превью"):
        workers.stop(store, "w", preview_token=token, kill=lambda *_: pytest.fail("stale signal"), alive=lambda _: True)
    assert workers.get(store, "w", alive=lambda _: True)["launch_id"] == second["launch_id"]


def test_unconfirmed_stop_preserves_assignment(env, tmp_path):
    store, _, _, spawn = env
    with store.job_write():
        job = store.create_assigned_job("A-1", "w", "task")
    workers.start(store, "w", "task", cwd=str(tmp_path), jobs=[job.id], spawn=spawn, claude="c")
    token = workers.stop_preview(store, "w", force=True)["preview_token"]
    with pytest.raises(workers.WorkerError, match="не подтверждена"):
        workers.stop(store, "w", force=True, preview_token=token, kill=lambda *_: None,
                     alive=lambda _: True, sleep=lambda _: None)
    assert workers.get(store, "w", alive=lambda _: True)["state"] == "stuck"
    assert store.get_job(job.id).assigned_session == "w"
    assert store.get_job(job.id).status == "active"


def test_cli_mcp_same_preview_and_no_implicit_write(env, tmp_path, monkeypatch):
    import asyncio
    import json
    from contextlib import nullcontext
    from typer.testing import CliRunner
    from jwu import mcp_server as srv
    from jwu.cli import main

    store, ws, _, spawn = env
    monkeypatch.setattr(main, "_store", lambda: nullcontext(store))
    monkeypatch.setattr(srv, "_job_write_store", lambda _: store)
    monkeypatch.setattr(srv, "_resolve", lambda _: ws)
    workers.start(store, "w", "task", cwd=str(tmp_path), spawn=spawn, claude="c")
    with store.job_write():
        job = store.create_assigned_job("A-1", "s", "first")
    runner = CliRunner()
    result = runner.invoke(main.app, ["worker", "stop", "w", "--json"])
    assert result.exit_code == 0, result.exception
    preview = asyncio.run(srv.jwu_worker_stop("w", workspace=ws.slug))
    assert json.loads(result.stdout)["preview_token"] == preview["preview_token"]
    assert runner.invoke(main.app, ["worker", "stop", "w", "--yes"]).exit_code == 1
    with pytest.raises((workers.WorkerError, ValueError), match="превью"):
        asyncio.run(srv.jwu_worker_stop("w", workspace=ws.slug, user_approved=True, preview_token="old"))
    assert not hasattr(srv, "jwu_todo_release")
    assert runner.invoke(main.app, ["worker", "release", "s"]).exit_code != 0
    assert store.get_job(job.id).status == "active"


def test_changed_process_identity_blocks_signal(env, tmp_path, monkeypatch):
    store, _, _, spawn = env
    info = workers.start(store, "w", "task", cwd=str(tmp_path), spawn=spawn, claude="c")
    info["identity"] = "original"
    with store.job_write():
        workers._write(store, info)
    token = workers.stop_preview(store, "w")["preview_token"]
    monkeypatch.setattr(workers, "_identity", lambda pid: "different")
    monkeypatch.setattr(workers.os, "kill", lambda *_: pytest.fail("wrong process"))
    with pytest.raises(workers.WorkerError, match="исходный процесс"):
        workers.stop(store, "w", preview_token=token)
    assert workers._read(store, "w")["state"] == "stuck"


def test_legacy_worker_is_read_only_in_original_workspace(env):
    import json

    store, ws, _, _ = env
    raw = json.dumps({"name": "old", "workspace": ws.slug, "pgid": 123, "state": "working"})
    store.set_meta("worker:old", raw)
    view = workers.get(store, "old", alive=lambda _: pytest.fail("unknown process"))
    assert view["state"] == "stuck" and view["manual_review"] and view["alive"] is None
    assert workers.requires_review(store, ws)
    with pytest.raises(workers.WorkerError, match="сверка"):
        workers.stop_preview(store, "old")
    store.use_workspace(store.create_workspace("other", name="Other").id)
    assert not workers.requires_review(store, store.get_workspace(store.workspace_id))
    assert workers.list_workers(store) == []
    assert store.get_meta("worker:old") == raw


def test_foreign_host_and_isolated_memory_copy(env, tmp_path, monkeypatch):
    from jwu.core import memory

    store, ws, _, spawn = env
    monkeypatch.setattr(workers.platform, "node", lambda: "machine-a")
    with store.job_write():
        job = store.create_assigned_job("A-1", "w", "task", task_key="A-1")
    store.add_job_record(job.id, "checkpoint")
    store.add_job_resource(job.id, "port", "18765", session="w")
    workers.start(store, "w", "task", cwd=str(tmp_path), jobs=[job.id], spawn=spawn, claude="c")
    token = workers.stop_preview(store, "w", force=True)["preview_token"]
    memory.export_memory(store, tmp_path / "export")
    monkeypatch.setattr(workers.platform, "node", lambda: "machine-b")
    with pytest.raises(workers.WorkerError, match="сверка"):
        workers.stop(store, "w", preview_token=token, force=True, alive=lambda _: False)
    with Store(tmp_path / "other.db") as peer:
        memory.import_memory(peer, tmp_path / "export")
        peer.use_workspace(peer.get_workspace_by_slug(ws.slug).id)
        copied = peer.get_job(job.id)
        assert copied.records[0].text == "checkpoint" and copied.status == "active"
        assert not copied.assigned_session and not peer.job_resources(copied.id)
        assert not workers.list_workers(peer)
        with pytest.raises(ValueError, match="устарел"):
            peer.transition_job(copied.id, "paused", lifecycle_token=job.lifecycle_token)
    assert store.get_job(job.id).assigned_session == "w" and store.job_resources(job.id)


def test_assignment_changes_during_stop(env, tmp_path):
    store, ws, _, spawn = env
    job = store.create_job("A-1")
    workers.start(store, "w", "task", cwd=str(tmp_path), jobs=[job.id], spawn=spawn, claude="c")
    token = workers.stop_preview(store, "w", force=True)["preview_token"]
    signals = []

    def interrupt(*args):
        with Store(store.path, ws.id) as peer:
            with pytest.raises(workers.WorkerError):
                workers.stop_preview(peer, "w")
            peer.set_job_status(job.id, "paused")
            with pytest.raises(ValueError, match="воркера"):
                peer.reopen_job(job.id, lifecycle_token=peer.get_job(job.id).lifecycle_token)
        signals.append(args)

    with pytest.raises(workers.WorkerError, match="изменились"):
        workers.stop(store, "w", force=True, preview_token=token, kill=interrupt, alive=lambda _: not signals)
    assert len(signals) == 1 and store.get_job(job.id).status == "paused"
    assert workers.get(store, "w", alive=lambda _: False)["state"] == "dead"


def test_session_url_from_log_with_escapes(tmp_path):
    log = tmp_path / "w.log"
    log.write_text("\x1b[2m·\x1b[0m Connecting\n\x1b]8;;https://claude.ai/code/session_011abc?from=cli\x07link\x1b]8;;\x07\n"
                   "Continue at https://claude.ai/code/session_022Def\n")
    assert workers.session_url(str(log)) == "https://claude.ai/code/session_022Def"
    assert workers.session_url(str(tmp_path / "none.log")) == ""


def test_statusline_shows_workers_only_in_orchestrator(env, tmp_path, monkeypatch):
    store, ws, spawned, spawn = env
    monkeypatch.setattr(workers, "_alive", lambda pgid: True)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-1")
    assert not statusline.workers_lines(store, "sid-1")
    workers.start(store, "PROJ-1 · выгрузка", "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    workers.start(store, "Сборки · PR 12–14", "задание", cwd=str(tmp_path), spawn=spawn, claude="c")
    monkeypatch.setenv("JWU_WORKER_LAUNCH", spawned[0]["env"]["JWU_WORKER_LAUNCH"])
    workers.report(store, "PROJ-1 · выгрузка", "waiting", "согласовать план")
    monkeypatch.setenv("JWU_WORKER_LAUNCH", spawned[1]["env"]["JWU_WORKER_LAUNCH"])
    workers.report(store, "Сборки · PR 12–14", "working", "сборка 2/3")
    assert statusline.workers_lines(store, "other-session") == []
    assert statusline.workers_lines(store, "") == []
    lines = statusline.workers_lines(store, "sid-1")
    plain = [workers._ANSI.sub("", ln) for ln in lines]
    assert plain[0].startswith("воркеры  2") and "⏳ 1 ждут тебя" in plain[0] and "⚙ 1 работают" in plain[0]
    assert plain[1].startswith("  ⏳ PROJ-1 · выгрузка") and "ждёт: согласовать план" in plain[1]
    assert plain[2].startswith("  ⚙ Сборки · PR 12–14") and "сборка 2/3" in plain[2]
    text = statusline.render({"session_id": "sid-1", "cwd": str(tmp_path)}, store, with_claude=False)
    assert "PROJ-1 · выгрузка" in text


def test_statusline_install_sets_refresh_interval(tmp_path):
    store = Store(tmp_path / "s.db")
    path = tmp_path / "settings.json"
    statusline.install(store, path, command="jwu statusline")
    import json

    assert json.loads(path.read_text())["statusLine"]["refreshInterval"] == statusline.REFRESH_SECONDS
    store.close()


def test_sweep_reports_dead_workers_without_stopping_them(env, tmp_path, monkeypatch):
    store, ws, spawned, spawn = env
    job = store.create_job("PROJ-1", "выгрузка")
    workers.start(store, "w", "задание", cwd=str(tmp_path), jobs=[job.id], workspace=ws.slug,
                  spawn=spawn, claude="c")
    monkeypatch.setattr(workers, "_alive", lambda pgid: False)
    monkeypatch.setattr(sweep.jobspace, "jobs_dir", lambda store, wid: None)
    runner = lambda cmd: (1, "")  # noqa: E731 — docker нет
    plan = sweep.scan(store, runner=runner)
    assert plan["dead_workers"] == [{"session": "w", "jobs": [job.id], "seen_ago": plan["dead_workers"][0]["seen_ago"]}]
    res = sweep.apply(store, ["dead_workers"], runner=runner, plan=plan)
    assert res["done"]["dead_workers"] == []
    assert store.get_job(job.id).status == "active" and workers.list_workers(store)


def test_tree_finds_children_of_root(monkeypatch):
    class R:
        stdout = "  10     1\n  11    10\n  12    11\n  13     1\n"

    monkeypatch.setattr(workers.subprocess, "run", lambda *a, **k: R())
    assert sorted(workers._tree(10)) == [10, 11, 12]


def test_legacy_registration_does_not_direct_new_workers(env, tmp_path, monkeypatch):
    store = env[0]
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    store.set_workspace_meta("orchestrator", '{"session_id":"sid-1"}')
    info = workers.start(store, "w", "task", cwd=str(tmp_path), spawn=env[3], claude="c")
    assert not info["orchestrator"] and not statusline.workers_lines(store, "sid-1")


def test_dated_name():
    from datetime import datetime

    day = datetime(2026, 10, 29)
    assert workers.dated("Ревью · PR 12", day) == "29.10 · Ревью · PR 12"
    assert workers.dated("29.10 · Ревью · PR 12", day) == "29.10 · Ревью · PR 12"   # второй раз не добавляет
    assert workers.dated("  ", day) == ""
