"""Only synthetic registrations and a fake Docker client. No cleanup actor or permissions."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from jwu.core import (cleanup_recovery as recovery, closed_cleanup, compose_purge, compose_stop,
                      jobcleanup, jobreports, jobspace, path_purge, recovery_inspect, resource_inventory)
from jwu.core.store import Store
from tests.test_docker_purge import Stand


def row(rid, kind, *, shared=False, relation="owned", ref="/secret", **meta):
    if kind in resource_inventory.DOCKER_KINDS:
        meta.setdefault("docker", ["secret", "daemon", [1, 2, 3]])
    return dict(id=rid, kind=kind, ref=ref, removed_at="", shared=shared,
                meta=dict(relation=relation, **meta))


@pytest.fixture
def job():
    return SimpleNamespace(id=4, uid=11, status="done", assigned_key="secret", closing_session="secret")


def fail(*args, **kwargs):
    pytest.fail("unexpected probe or mutation")


def test_registry_order_dependencies_and_no_live_probes(job, monkeypatch):
    items = [
        row(1, "worktree"), row(2, "path", scratch_id="secret", sealed="secret"),
        row(3, "report", ready={"secret": 1}), row(4, "port"),
        row(5, "image", shared=None, image_id="a" * 64), row(6, "volume", volume_created_at="secret"),
        row(7, "network", network_id="b" * 64), row(8, "container", container_id="c" * 64),
        row(9, "compose", shared=None), row(10, "path", ref="/secret/review-4-abcdefgh"),
    ]
    original = deepcopy(items)
    monkeypatch.setattr(compose_purge, "has_manifest", lambda *args: False)
    for module, attr in [(jobcleanup, "_run"), (recovery, "inspect_resource"), (path_purge, "_snapshot"),
                         (jobreports, "snapshot"), (recovery_inspect, "checkout_snapshot"),
                         (resource_inventory, "_shared"), (recovery.os.path, "lexists")]:
        monkeypatch.setattr(module, attr, fail)
    data = recovery.advice(None, job, items)
    assert items == original and data["read_only"] and not data["hold"]
    assert data["order"] == [9, 4]
    assert [r["kind"] for r in data["inspect"]] == [*closed_cleanup._ORDER[:-1], "path", "worktree"]
    hints = {i["inspect_resource_id"]: i for i in data["inspect"]}
    assert hints[1]["after"] == list(range(2, 11))
    assert hints[2]["after"] == hints[3]["after"] == hints[10]["after"] == [5, 6, 7, 8, 9]
    assert hints[5]["after"] == hints[6]["after"] == hints[7]["after"] == [8, 9]
    assert hints[8]["after"] == [9]
    assert hints[4]["when"] == {"free": "reconcile"}
    assert hints[8]["when"] == hints[9]["when"] == {"running": "stop", "stopped": "purge", "absent": "reconcile"}
    assert all(hints[i]["when"] == {"present": "purge", "absent": "reconcile"} for i in (1, 2, 3, 5, 6, 7))
    assert "фиксац" in hints[2]["check"] and "entries=1" in hints[10]["check"]
    assert "secret" not in str(data) and "token" not in str(data) and "can_apply" not in data
    assert recovery.advice(None, job, items[:7])["order"] == [7, 6, 5, 4]
    assert recovery.advice(None, job, items[:4])["order"] == [4, 3, 2]
    assert recovery.advice(None, job, items[:1])["order"] == [1]


def test_holds_do_not_unlock_dependents(job):
    items = [row(1, "compose", relation="attached"), row(2, "path"), row(3, "port", shared=True),
             row(4, "port", relation="unclassified"), row(5, "other"), row(6, "volume", docker=None),
             row(7, "image", image_id="short"), row(8, "port")]
    data = recovery.advice(None, job, items)
    assert data["order"] == [8]
    assert {i["resource_id"] for i in data["hold"] if i["reason"]} == {1, 3, 4, 5, 6, 7}
    assert data["inspect"][-1]["after"] == [1, 6, 7]
    job.assigned_key = ""
    assert len(recovery.advice(None, job, items)["hold"]) == len(items)


def test_missing_purge_evidence_still_allows_inspecting_absence(job):
    for r in [row(1, "path", scratch_id="secret"), row(2, "volume"), row(3, "report"),
              row(4, "image", ref="sha256:" + "a" * 64)]:
        assert recovery.advice(None, job, [r])["inspect"][0]["when"] == {"absent": "reconcile"}


@pytest.fixture
def observe(job, monkeypatch):
    monkeypatch.setattr(resource_inventory, "_shared", lambda db, j, r: r["shared"])
    monkeypatch.setattr(jobcleanup, "_run", fail)

    def inspect(*rows):
        db = SimpleNamespace(job_resources=lambda number, include_removed: rows, get_workspace_meta=lambda key: "")
        result = recovery.inspect_resource(db, job, rows[0]["id"])
        assert "secret" not in str(result) and "token" not in str(result)
        assert result["read_only"] and "can_apply" not in result
        return result

    return inspect


def test_port_shared_unknown_and_retired(observe, monkeypatch):
    monkeypatch.setattr(resource_inventory, "_check", lambda *a, **k: None)
    port = row(1, "port")
    assert observe(port)["advice"]["action"] == "reconcile"
    assert observe(dict(port, removed_at="then"))["advice"]["action"] == "none"
    assert observe(dict(port, shared=True))["advice"]["action"] == "hold"
    assert observe(row(2, "other"))["advice"]["action"] == "hold"
    with pytest.raises(ValueError):
        observe(row(3, "port", relation="attached"))


def test_inconclusive_docker_probe_cannot_become_a_removal_hint(observe, monkeypatch):
    def unavailable(*args):
        raise jobcleanup._Keep("secret")

    item = row(1, "container", shared=None, container_id="a" * 64)
    monkeypatch.setattr(resource_inventory, "_absent_docker", unavailable)
    monkeypatch.setattr(recovery, "_docker_state", fail)
    result = observe(item)
    assert result["state"] == "blocked"
    assert result["advice"] == {"action": "hold", "reason": result["reason"]}
    monkeypatch.setattr(resource_inventory, "_absent_docker", lambda *args: None)
    assert observe(item)["advice"]["action"] == "reconcile"


def test_scratch_uses_same_guards_and_redacts_failures(observe, monkeypatch):
    scratch = row(1, "path", scratch_id="secret", sealed="secret")
    monkeypatch.setattr(recovery.os.path, "lexists", lambda ref: True)
    calls = []
    def guard(*args, observing):
        assert observing
        calls.append("guard")
        return "secret"

    monkeypatch.setattr(path_purge, "_guard", guard)
    monkeypatch.setattr(path_purge, "_snapshot", lambda *args: (calls.append("snapshot"), {"": 0, "secret": 1}))
    monkeypatch.setattr(path_purge, "_idle", lambda path: calls.append("idle"))
    monkeypatch.setattr(path_purge, "_checked_tree", lambda *args: calls.append("checked"))
    result = observe(scratch)
    assert calls == ["guard", "snapshot", "idle", "checked"]
    assert result["entries"] == 1 and result["advice"]["action"] == "purge"
    assert observe(dict(scratch, removed_at="then"))["advice"]["action"] == "hold"

    def changed(*args):
        raise jobcleanup._Keep("secret" * 400)

    monkeypatch.setattr(path_purge, "_snapshot", changed)
    result = observe(scratch)
    assert result["state"] == "blocked" and result["advice"]["action"] == "hold"
    assert len(result["reason"]) < 150


def test_report_and_absent_path_wait_for_stand(observe, monkeypatch):
    monkeypatch.setattr(recovery.os.path, "lexists", lambda ref: True)
    monkeypatch.setattr(jobreports, "snapshot", lambda *args: {"secret": True})
    assert observe(row(1, "report", ready=True))["advice"]["action"] == "purge"
    monkeypatch.setattr(recovery.os.path, "lexists", lambda ref: False)
    monkeypatch.setattr(resource_inventory, "_absent_path", lambda *args: None)
    path = row(1, "path")
    wait = observe(path, row(2, "network", relation="attached"))["advice"]
    assert wait["action"] == "wait" and wait["after"] == [2]
    assert observe(path)["advice"]["action"] == "reconcile"
    assert observe(dict(path, removed_at="then"))["advice"]["action"] == "none"


@pytest.mark.parametrize("change", ["staged", "unstaged", "untracked", "ignored", "stash", "unknown"])
def test_checkout_requires_verified_counts(change, observe, monkeypatch):
    counts = dict(staged=0, unstaged=0, untracked=0)
    counts[change] = 1
    checkout = dict(state="unknown" if change == "unknown" else "verified", dirty=True, counts=counts)
    monkeypatch.setattr(recovery.os.path, "lexists", lambda ref: True)
    monkeypatch.setattr(recovery_inspect, "checkout_snapshot", lambda *args: checkout)
    result = observe(row(1, "worktree"))
    assert result["checkout"] == checkout and result["state"] == "present"
    assert result["advice"]["action"] == ("purge" if change in ("ignored", "stash") else "hold")


def test_compose_stop_then_resume_only_manifest_then_absent(job, observe, monkeypatch):
    def present(*args):
        raise jobcleanup._Keep("У проекта Compose ещё есть объекты")

    project = row(1, "compose", shared=None)
    monkeypatch.setattr(resource_inventory, "_absent_docker", present)
    monkeypatch.setattr(compose_purge, "has_manifest", lambda *args: False)
    data = dict(complete=True, planned=["secret"], containers=["secret"], reason="")
    monkeypatch.setattr(compose_stop, "inventory", lambda *args: data)
    assert observe(project)["advice"]["action"] == "stop"
    data.update(complete=False, reason="secret")
    assert observe(project)["advice"]["action"] == "hold"
    monkeypatch.setattr(compose_purge, "has_manifest", lambda *args: True)
    monkeypatch.setattr(compose_stop, "inventory", fail)
    assert "running" not in recovery.advice(None, job, [project])["inspect"][0]["when"]
    data.update(complete=True, resuming=True)
    monkeypatch.setattr(compose_purge, "inventory", lambda *args: data)
    result = observe(project)
    assert result["resuming"] and result["advice"]["action"] == "purge"
    data["planned"] = []
    assert observe(project)["advice"]["action"] == "hold"
    monkeypatch.setattr(resource_inventory, "_absent_docker", lambda *args: None)
    monkeypatch.setattr(compose_purge, "verify_absent", lambda *args: None)
    assert observe(project)["advice"]["action"] == "reconcile"


@pytest.mark.parametrize("kind,ref", [("container", "worker"), ("network", "lan"), ("volume", "data"), ("image", "demo")])
def test_independent_docker_requires_live_identity_and_label(tmp_path, monkeypatch, kind, ref):
    docker = Stand()

    def run(cmd):
        if cmd[3:5] == ["volume", "ls"]:
            return 0, "data"
        if cmd[3:5] == ["image", "ls"]:
            return 0, docker.image["Id"] + " demo:latest"
        return docker(cmd)

    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda endpoint: docker.socket)
    monkeypatch.setattr(jobcleanup, "_run", run)
    if kind == "container":
        docker.peers[docker.peer_id] = docker.container
    with Store(tmp_path / "fixture.db") as store:
        with store.job_write():
            job = store.create_assigned_job("test", "owner", "fixture")
        docker.labels[jobspace.LABEL] = str(job.uid)
        meta = resource_inventory.registration_meta(kind, "owned", runner=run, ref=ref)
        rid = store.add_job_resource(job.id, kind, ref, meta, session="owner")
        store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
        job = store.get_job(job.id)
        before = store.conn.total_changes
        items = resource_inventory.inventory(store, job)["items"]
        assert items[0]["shared"] is None
        assert recovery.advice(store, job, items)["order"] == [rid]

        def hint():
            result = recovery.inspect_resource(store, job, rid)
            assert "secret" not in str(result) and "token" not in str(result)
            return result["advice"]["action"]

        assert hint() == "purge"
        if kind == "container":
            docker.container["State"].update(Status="running", Running=True)
            assert hint() == "stop"
            docker.container["Config"]["StopSignal"] = "SIGKILL"
            assert hint() == "hold"
            docker.container["Config"].pop("StopSignal")
        docker.labels.clear()
        assert hint() == "hold"
        assert not docker.mutations and store.conn.total_changes == before
