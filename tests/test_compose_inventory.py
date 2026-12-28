"""All Docker state and workspace registrations here are synthetic."""
import asyncio
import json
from copy import deepcopy

import pytest
from typer.testing import CliRunner

from jwu import mcp_server
from jwu.cli import main as cli
from jwu.core import cleanup_instructions, compose_inventory, jobcleanup, jobspace, sweep
from jwu.core.store import Store
from tests.test_jobcleanup import Docker


@pytest.fixture
def env(tmp_path, monkeypatch):
    docker = Docker()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
    monkeypatch.setattr(sweep, "temp_root", lambda: tmp_path / "attachments")
    with Store(tmp_path / "data.db") as store:
        monkeypatch.setenv("JWU_DB_PATH", store.path)
        job = store.create_job("FIX-12")
        project = jobspace.compose_project(job.uid)
        name = project + "_kafka_data"
        path = "/var/lib/docker/volumes/" + name + "/_data"
        labels = {"com.docker.compose.project": project}
        volume = {"Name": name, "Driver": "local", "Scope": "local", "Options": None,
                  "CreatedAt": "2026-12-04T01:02:03Z", "Labels": dict(labels), "Mountpoint": path}
        obj = {"Id": docker.peer_id, "Name": "/broker", "Config": {"Labels": {**labels, "jwu.job": str(job.uid)},
                                                                   "Env": ["secret-fixture"]},
               "HostConfig": {"Binds": None, "VolumesFrom": None},
               "State": {"Status": "exited", "Running": False, "Restarting": False,
                         "Paused": False, "Dead": False, "FinishedAt": "2026-12-05T01:02:03Z"},
               "Mounts": [{"Type": "volume", "Name": name, "Driver": "local", "Source": path}]}
        docker.peers[obj["Id"]] = obj

        def run(cmd):
            if cmd[3:] == ["volume", "inspect", name]:
                return 0, json.dumps([volume])
            return docker(cmd)

        monkeypatch.setattr(jobcleanup, "_run", run)
        jobspace.register_resource(store, job.id, "compose", project, runner=run, relation="owned")
        store.close_job(job.id, lifecycle_token=job.lifecycle_token)
        yield store, job, docker, obj, volume


def test_scoped_review_and_owner_recheck(env, monkeypatch):
    store, job, docker, obj, volume = env
    before = store.job_resources(job.id)
    report = asyncio.run(mcp_server.jwu_sweep_preview(workspace="work"))
    data = report["compose_data"]
    assert data["complete"] and not data["can_apply"]
    item, = data["proposals"]
    assert item["container_id"] == obj["Id"] and item["volume"] == volume["Name"]
    assert not item["can_apply"] and item["reason"] and len(item["losses"]) == 2
    assert "secret-fixture" not in str(report) and volume["Mountpoint"] not in str(report)
    args = ["--workspace", "work", "job", "compose-review", str(job.id), "--container-id", obj["Id"],
            "--volume", volume["Name"], "--preview-token", item["preview_token"]]
    assert CliRunner().invoke(cli.app, args).exit_code != 0
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    result = CliRunner().invoke(cli.app, args)
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout) == item
    cleanup_instructions.update(store, "fixture", "", dashboard_admin=True)
    assert CliRunner().invoke(cli.app, args).exit_code != 0
    assert store.job_resources(job.id) == before and list(docker.peers) == [obj["Id"]]


@pytest.mark.parametrize("case", ["other-daemon", "socket", "active", "anonymous", "other-job", "other-project",
                                  "missing-label", "driver", "shared", "bind", "registration", "partial"])
def test_unsafe_or_unknown_never_proposed(env, case):
    store, job, docker, obj, volume = env
    if case == "other-daemon":
        docker.daemon = "different-daemon"
    elif case == "socket":
        docker.socket = [4, 5, 6]
    elif case == "active":
        obj["State"].update(Status="running", Running=True)
    elif case == "anonymous":
        obj["Mounts"][0]["Name"] = "a" * 64
    elif case == "other-job":
        volume["Labels"]["jwu.job"] = "4444"
    elif case == "other-project":
        volume["Labels"]["com.docker.compose.project"] = "elsewhere"
    elif case == "missing-label":
        del obj["Config"]["Labels"]["jwu.job"]
    elif case == "driver":
        volume["Options"] = {"type": "nfs"}
    elif case == "registration":
        other = store.create_workspace("private")
        with Store(store.path, other.id) as peer:
            jobspace.register_resource(peer, peer.create_job("OTHER-12").id, "volume", volume["Name"],
                                       relation="attached")
    else:
        peer = deepcopy(obj)
        peer.update(Id="e" * 64, Name="/private")
        peer["Config"]["Labels"] = {}
        docker.peers[peer["Id"]] = peer
        if case == "bind":
            peer["Mounts"] = [{"Type": "bind", "Source": volume["Mountpoint"] + "/child"}]
        elif case == "partial":
            del peer["Mounts"]
    data = compose_inventory.inspect_closed(store, [job.id])
    assert not data["proposals"] and (data["excluded"] or data.get("error"))
    assert "private" not in str(data)


def test_docker_may_list_same_mounts_in_different_order(env):
    store, job, docker, obj, volume = env
    obj["Mounts"].append({"Type":"bind","Source":"/tmp/unrelated"})
    before = compose_inventory.inspect_closed(store, [job.id])
    obj["Mounts"].reverse()
    after = compose_inventory.inspect_closed(store, [job.id])
    assert before["proposals"] and before["proposals"] == after["proposals"]


def test_replacement_invalidates_owner_review(env):
    store, job, docker, obj, volume = env
    item, = compose_inventory.inspect_closed(store, [job.id])["proposals"]
    volume["CreatedAt"] = "2026-12-12T01:02:03Z"
    with pytest.raises(ValueError):
        compose_inventory.verify(store, job.id, obj["Id"], volume["Name"], item["preview_token"])


def test_role_change_and_new_consumer_invalidate_review(env):
    store, job, docker, obj, volume = env
    item, = compose_inventory.inspect_closed(store, [job.id])["proposals"]
    store.set_meta(cleanup_instructions.CHAT_KEY, json.dumps({"id": "replacement"}))
    with pytest.raises(ValueError):
        compose_inventory.verify(store, job.id, obj["Id"], volume["Name"], item["preview_token"])
    item, = compose_inventory.inspect_closed(store, [job.id])["proposals"]
    peer = deepcopy(obj)
    peer.update(Id="f" * 64, Name="/other")
    docker.peers[peer["Id"]] = peer
    with pytest.raises(ValueError):
        compose_inventory.verify(store, job.id, obj["Id"], volume["Name"], item["preview_token"])


def test_no_host_probe_for_attached_or_active(env, monkeypatch):
    store, job, _, _, _ = env
    other = store.create_job("FIX-23")
    store.add_job_resource(other.id, "compose", jobspace.compose_project(other.uid), {"relation": "owned"})
    with store.job_write():
        store.conn.execute("UPDATE job_resources SET meta=? WHERE job_id=?", ('{"relation":"attached"}', job.uid))
    monkeypatch.setattr(jobcleanup, "_run", lambda _: pytest.fail("unexpected Docker command"))
    result = compose_inventory.inspect_closed(store, [job.id, other.id])
    assert not result["proposals"] and [row["job_id"] for row in result["excluded"]] == [job.id]
