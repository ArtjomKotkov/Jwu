import socket
from pathlib import Path

import pytest

from jwu import skills_install
from jwu.core import cleanup_recovery as recovery, closed_cleanup, job_access, jobcleanup, jobspace
from jwu.core.store import Store
from jwu.install_files import Installation


def test_opencode_cleanup_keeps_one_helper_until_blockage_is_resolved():
    from jwu import mcp_server
    root = Path(mcp_server.__file__).parent
    instructions = [mcp_server.mcp.instructions, mcp_server.jwu_closed_cleanup_step.__doc__]
    instructions.extend((root / "skill_bundles" / "opencode" / name / "SKILL.md").read_text()
                        for name in ("jwu-close-job", "jwu-cleanup"))
    for text in instructions:
        normalized = " ".join(text.replace("`", "").split())
        assert "без субагентов" in normalized
        assert "Если штатная уборка встала, передай весь остаток jwu-job-cleaner до завершения" in normalized
        assert "Не вызывай помощника после успешных шагов" in normalized
        assert "При новом препятствии продолжай с тем же помощником" in normalized
        assert "Не вызывай помощника повторно" not in normalized
        assert "Верни результат помощнику" not in normalized and "Верни помощнику" not in normalized
    assert "Без промежуточных отчётов" in instructions[0]
    cleaner = (root / "agents" / "jwu-job-cleaner.md").read_text()
    assert "Веди весь остаток до завершения" in cleaner
    assert "скорректируй план" in cleaner
    assert "После каждого прохода" not in cleaner


def test_opencode_job_cleaner_has_only_inventory(tmp_path):
    plan = Installation()
    skills_install.plan_agents(plan, tmp_path, "opencode")
    agent, = [item for item in plan.changes() if item.path.name == "jwu-job-cleaner.md"]
    text = agent.after[0].decode()
    head, body = text[4:].split("\n---\n", 1)
    assert 'effect: deny' in head and head.count("effect: allow") == 1
    assert 'action: "jwu_jwu_job_resources"' in head
    assert "alternative_ids" in body and "complete=true" in body


def _register_ports(store, job, busy):
    # A port assigned for TCP loopback may already be in use on UDP or IPv6.
    def available():
        for _ in range(20):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            if jobspace._port_free(port):
                return port
        pytest.fail("No free TCP/UDP port")

    busy.bind(("127.0.0.1", available()))
    busy.listen()
    ports = [busy.getsockname()[1], available()]
    for port in ports:
        store.add_job_resource(job.id, "port", str(port), {"name": "test", "relation": "owned"}, session="owner")
    return ports


def test_independent_port_released_while_first_is_busy(tmp_path, monkeypatch):
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    with Store(tmp_path / "state.db") as store, socket.socket() as busy:
        with store.job_write():
            job = store.create_assigned_job("task", "owner", "fixture")
        ports = _register_ports(store, job, busy)
        ids = [row["id"] for row in store.job_resources(job.id)]
        store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
        with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
            def step(**kw):
                return closed_cleanup.cleanup(store, job.id, "owner", **kw)
            blocked = step()
            assert not blocked["can_apply"] and blocked["alternative_ids"] == ids[1:]
            plan = step(resource_id=ids[1])
            assert plan["can_apply"] and plan["action"] == "reconcile"
            with pytest.raises(ValueError):
                step(resource_id=ids[0], action="reconcile", dry_run=False, preview_token=plan["preview_token"])
            result = step(resource_id=ids[1], action="reconcile", dry_run=False, preview_token=plan["preview_token"])
            assert not result["complete"] and result["remaining"] == ids[:1]
            assert busy.getsockname()[1] == ports[0] and not step()["can_apply"]
            busy.close()
            plan = step()
            assert step(resource_id=ids[0], action="reconcile", dry_run=False,
                        preview_token=plan["preview_token"])["complete"]


def test_dependencies_and_foreign_resources_are_not_candidates():
    rows = [dict(id=i, kind=k, meta={"relation": "attached" if i == 0 else "owned"})
            for i, k in enumerate(["compose", "worktree", "path", "port", "volume"])]
    assert closed_cleanup.candidates(rows) == [rows[3]]
    assert closed_cleanup.candidates(rows[1:3]) == [rows[2]]
    assert closed_cleanup.candidates(rows[:2]) == []


def test_auto_only_closer_fresh_scope_and_free_ports(tmp_path, monkeypatch):
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    with Store(tmp_path / "auto.db") as db, socket.socket() as busy:
        with db.job_write():
            job = db.create_assigned_job("auto", "owner", "test")
        _register_ports(db, job, busy)
        db.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
        closed = db.get_job(job.id)
        expected = recovery.scope(db, closed)
        rows = db.job_resources(job.id)
        with job_access.actor("other", closed.lifecycle_token), pytest.raises(ValueError):
            recovery.auto(db, job.id, "other", expected, dry_run=False)
        with job_access.actor("owner", closed.lifecycle_token):
            args = db, job.id, "owner"
            for invalid in ("", "stale"):
                with pytest.raises(ValueError):
                    recovery.auto(*args, invalid, dry_run=False)
            assert not recovery.auto(*args, expected)["steps"]
            assert db.job_resources(job.id) == rows
            result = recovery.auto(*args, expected, dry_run=False)
            assert not result["complete"] and result["remaining"] == [rows[0]["id"]]
            assert rows[0]["id"] in result["blocked"]
            assert result["steps"] == [dict(resource_id=rows[1]["id"], action="reconcile", removed=True)]
            busy.close()
            with pytest.raises(ValueError):
                recovery.auto(*args, expected, dry_run=False)
            assert recovery.auto(*args, recovery.scope(db, closed), dry_run=False)["complete"]


def test_auto_keeps_attached_and_unsealed_materials(tmp_path, monkeypatch):
    from jwu.core import path_purge, scratch
    monkeypatch.setattr(path_purge, "_roots", lambda: (tmp_path.resolve(),))
    monkeypatch.setattr(path_purge, "_idle", lambda path: None)
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    with Store(tmp_path / "demo.db") as db:
        with db.job_write():
            job = db.create_assigned_job("task", "owner", "fixture")
        path = tmp_path.resolve() / "draft"
        with job_access.actor("owner", job.lifecycle_token):
            rid = scratch.create(db, job.id, "owner", str(path), ["draft.txt"])
            (path / "draft.txt").write_text("hold")
            peer = db.add_job_resource(job.id, "path", str(tmp_path / "peer"), {"relation":"attached"}, session="owner")
        db.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
        job = db.get_job(job.id)
        with job_access.actor("owner", job.lifecycle_token):
            result = recovery.auto(db, job.id, "owner", recovery.scope(db, job), dry_run=False)
            assert not result["complete"] and not result["steps"] and result["remaining"] == [rid, peer]
            assert (path / "draft.txt").read_text() == "hold"


def test_helper_recovers_free_ports_and_rechecks_remainder(tmp_path, monkeypatch):
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    with Store(tmp_path / "test.db") as db, socket.socket() as busy:
        with db.job_write():
            job = db.create_assigned_job("test", "owner", "test")
        _register_ports(db, job, busy)
        db.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
        job = db.get_job(job.id)
        ids = [row["id"] for row in db.job_resources(job.id)]
        scope = recovery.scope(db, job)
        def run(order=ids, expected=scope, **args):
            return recovery.follow(db, job.id, "owner", order, expected, **args)
        assert recovery.inspect_resource(db, job, ids[0])["state"] == "blocked"
        assert recovery.inspect_resource(db, job, ids[1])["state"] == "free"
        with pytest.raises(ValueError):
            recovery.inspect_resource(db, job, 999)
        with job_access.actor("other", job.lifecycle_token), pytest.raises(ValueError):
            run()
        with job_access.actor("owner", job.lifecycle_token):
            for invalid in [[], [ids[0]]*2, [True], [999]]:
                with pytest.raises(ValueError):
                    run(invalid)
            token = run()["preview_token"]
            with pytest.raises(ValueError):
                run(ids[::-1], dry_run=False, preview_token=token)
            assert len(db.job_resources(job.id)) == 2
            result = run(dry_run=False, preview_token=token)
            assert not result["complete"] and result["remaining"] == ids[:1] and ids[0] in result["blocked"]
            assert recovery.inspect_resource(db, job, ids[1])["retired"]
            with pytest.raises(ValueError):
                run(dry_run=False, preview_token=token)
            busy.close()
            new_scope = recovery.scope(db, job)
            preview = run(ids[:1], new_scope)
            assert run(ids[:1], new_scope, dry_run=False, preview_token=preview["preview_token"])["complete"]
            assert not db.job_resources(job.id)
