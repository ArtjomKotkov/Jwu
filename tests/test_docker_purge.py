"""Only the fake daemon below can receive Docker commands."""
import json

import pytest

from jwu.core import cleanup_instructions, docker_purge, job_access, jobcleanup, jobspace, resource_inventory
from jwu.core.docker_purge import purge, stop
from jwu.core.store import Store
from tests.test_jobcleanup import Docker


class Stand(Docker):
    def __init__(self):
        super().__init__()
        self.labels = {}
        self.container = {
            "Id": self.peer_id, "Name": "/worker", "Config": {"Labels": self.labels, "Env": ["secret"]},
            "State": {"Status": "exited", "Running": False, "Paused": False, "Restarting": False, "Dead": False},
            "HostConfig": {"AutoRemove": False}, "Mounts": [],
        }
        self.network = {"Id": "b" * 64, "Name": "lan", "Scope": "local", "Driver": "bridge",
                        "Labels": self.labels, "Containers": {}}
        self.image = {"Id": "sha256:" + "c" * 64, "RepoTags": ["demo:latest"], "RepoDigests": [],
                      "Config": {"Labels": self.labels}}
        self.volume = {"Name": "data", "Driver": "local", "Scope": "local", "Options": None,
                       "Labels": self.labels, "CreatedAt": "2026-12-12T01:02:03Z", "Mountpoint": "/srv/data"}
        self.fail = False
        self.on_stop = None
        self.extra_networks = ""
        self.mutations = []
        self.on_check = None

    def __call__(self, cmd):
        args = cmd[3:]
        if args[1:2] in (["rm"], ["stop"]):
            assert cmd[:3] == ["docker", "--host", self.endpoint]
            self.mutations.append(args)
            if args[1] == "stop" and not self.fail:
                self.container["State"].update(Status="exited", Running=False)
                if self.on_stop:
                    self.on_stop()
            return int(self.fail), "secret"
        if args == ["info", "--format", "{{.ID}}"] and self.on_check:
            self.on_check()
        if args == ["container", "ls", "--all", "--no-trunc", "--format", "{{.ID}} {{.Names}}"]:
            return 0, self.peer_id + " worker"
        if args == ["volume", "inspect", "--format", "{{.CreatedAt}}", "data"]:
            return 0, self.volume["CreatedAt"]
        if args[0:1] in (["network"], ["image"]) and args[1:4] == ["inspect", "--format", "{{.Id}}"]:
            return 0, getattr(self, args[0])["Id"]
        if args == ["volume", "inspect", "data"]:
            return 0, json.dumps([self.volume])
        if args[:2] == ["network", "ls"]:
            return 0, self.network["Id"] + " lan" + self.extra_networks
        if args[:3] == ["container", "inspect", "--format"]:
            return 0, "\n".join(json.dumps(self.peers[cid]) for cid in args[4:])
        if args[:3] == ["image", "inspect", "--format"]:
            return 0, json.dumps(self.image)
        if args[:3] == ["inspect", "--type", "network"]:
            return 0, json.dumps([self.network])
        return super().__call__(cmd)

    def add_peer(self):
        self.peers["f" * 64] = peer = {
            "Id": "f" * 64, "Name": "/peer", "Image": "sha256:" + "d" * 64, "Config": {"Image": "unrelated"},
            "State": {"Status": "exited"}, "Mounts": [], "NetworkSettings": {"Networks": {}},
            "HostConfig": {"NetworkMode": "default", "PidMode": "", "IpcMode": "", "Links": None,
                           "VolumesFrom": None, "Binds": None},
        }
        return peer


@pytest.fixture
def env(tmp_path, monkeypatch):
    docker = Stand()
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
    monkeypatch.setattr(jobcleanup, "_run", lambda cmd: pytest.fail("unexpected runner"))
    with Store(tmp_path / "test.db") as store:
        def register(kind, *, assigned=True, close=True, **extra):
            if assigned:
                with store.job_write():
                    job = store.create_assigned_job("fixture", "executor", "plan")
            else:
                job = store.create_job("FIX-1")
            docker.labels[jobspace.LABEL] = str(job.uid)
            if kind == "container":
                docker.peers[docker.peer_id] = docker.container
            ref = dict(container="worker", volume="data", image="demo", network="lan", compose="project")[kind]
            meta = resource_inventory.registration_meta(kind, "owned", runner=docker, ref=ref)
            docker.calls.clear()
            rid = store.add_job_resource(job.id, kind, ref, {**meta, **extra}, session="executor" if assigned else "")
            if close:
                store.close_job(job.id, lifecycle_token=job.lifecycle_token, session="executor" if assigned else "")
            return store.get_job(job.id), rid

        yield store, docker, register


@pytest.mark.parametrize("kind,args", [
    ("container", ["container", "rm", "a" * 64]),
    ("image", ["image", "rm", "--no-prune", "sha256:" + "c" * 64]),
    ("network", ["network", "rm", "b" * 64]),
    ("volume", ["volume", "rm", "data"]),
])
def test_one_exact_command_leaves_registration(env, kind, args):
    store, docker, register = env
    job, rid = register(kind)
    docker.add_peer()
    before = store.job_resources(job.id)
    with job_access.actor("executor", job.lifecycle_token):
        plan = purge(store, job.id, rid, runner=docker)
        assert plan["can_apply"] and plan["preview_token"] and plan["planned"][0]["losses"]
        assert not plan["applied"] and not docker.mutations and "secret" not in str(plan)
        result = purge(store, job.id, rid, dry_run=False, preview_token=plan["preview_token"], runner=docker)
    assert result["applied"] and result["reconcile_required"] and not result["can_apply"]
    assert not result["uncertain"] and "secret" not in str(result)
    assert docker.mutations == [args] and store.job_resources(job.id) == before


@pytest.mark.parametrize("status", ["created", "exited"])
def test_stop_only_skips_checked_inactive_container(env, status):
    store, docker, register = env
    job, rid = register("container")
    docker.container["State"]["Status"] = status
    with job_access.actor("executor", job.lifecycle_token):
        plan = stop(store, job.id, rid, runner=docker)
        assert plan["already_stopped"] and not plan["can_apply"] and not plan["preview_token"]
        docker.labels.clear()
        assert not stop(store, job.id, rid, runner=docker)["already_stopped"]
    assert not docker.mutations


def test_separate_graceful_stop_then_fresh_purge(env):
    store, docker, register = env
    job, rid = register("container")
    docker.container["State"].update(Status="running", Running=True, StartedAt="original")
    with job_access.actor("executor", job.lifecycle_token):
        args = store, job.id, rid
        assert not purge(*args, runner=docker)["can_apply"]
        plan = stop(*args, runner=docker)
        assert plan["can_apply"] and not plan["already_stopped"] and plan["planned"][0]["action"] == "stop"
        apply = dict(dry_run=False, preview_token=plan["preview_token"], runner=docker)
        assert not purge(*args, **apply)["applied"] and not docker.mutations
        result = stop(*args, **apply)
        assert result["applied"] and result["already_stopped"] and not result["uncertain"]
        assert not purge(*args, **apply)["applied"]
        assert docker.mutations == [["container", "stop", "--timeout", "-1", docker.peer_id]]
        remove = purge(*args, runner=docker)
        assert purge(*args, dry_run=False, preview_token=remove["preview_token"], runner=docker)["applied"]
    assert docker.mutations[-1] == ["container", "rm", docker.peer_id]


def test_local_image_digest_must_match_sole_repository_and_id(env):
    store, docker, register = env
    job, rid = register("image")
    iid = docker.image["Id"]
    with job_access.actor("executor", job.lifecycle_token):
        for digest in ("other@" + iid, "demo@sha256:" + "b" * 64):
            docker.image["RepoDigests"] = [digest]
            assert not purge(store, job.id, rid, runner=docker)["can_apply"]
        docker.image["RepoDigests"] = ["demo@" + iid]
        assert purge(store, job.id, rid, runner=docker)["can_apply"]
        other = store.create_job("FIX-12")
        store.add_job_resource(other.id, "image", "docker.io/library/demo@" + iid, {"relation": "attached"})
        assert not purge(store, job.id, rid, runner=docker)["can_apply"]


@pytest.mark.parametrize("case", ["owner", "network", "paused", "auto", "compose", "signal", "shared"])
def test_stop_rejects_unsafe_or_unrelated_target(env, case):
    store, docker, register = env
    job, rid = register("network" if case == "network" else "container")
    docker.container["State"].update(Status="running", Running=True)
    if case == "paused":
        docker.container["State"]["Paused"] = True
    if case == "auto":
        docker.container["HostConfig"]["AutoRemove"] = True
    if case == "compose":
        docker.labels["com.docker.compose.project"] = "shared"
    if case == "signal":
        docker.container["Config"]["StopSignal"] = "SIGKILL"
    if case == "shared":
        docker.add_peer()["HostConfig"]["PidMode"] = "container:worker"
    with job_access.actor("other" if case == "owner" else "executor", job.lifecycle_token):
        result = stop(store, job.id, rid, runner=docker)
    assert result["reason"] and not result["can_apply"] and not result["already_stopped"] and not docker.mutations


@pytest.mark.parametrize("case", ["before", "after", "restarted", "error", "missing"])
def test_stop_guards_both_sides_of_command(env, case):
    store, docker, register = env
    job, rid = register("container")
    state = docker.container["State"]
    state.update(Status="running", Running=True, StartedAt="original")
    with job_access.actor("executor", job.lifecycle_token):
        plan = stop(store, job.id, rid, runner=docker)
        if case == "before":
            state["StartedAt"] = "replacement"
        elif case == "after":
            docker.on_stop = lambda: state.update(StartedAt="replacement")
        elif case == "restarted":
            docker.on_stop = lambda: state.update(Status="running", Running=True)
        elif case == "missing":
            docker.on_stop = docker.peers.clear
        else:
            docker.fail = True
        result = stop(store, job.id, rid, dry_run=False, preview_token=plan["preview_token"], runner=docker)
    assert not result["applied"] and not result["already_stopped"] and result["reason"]
    assert len(docker.mutations) == int(case != "before") and bool(result["uncertain"]) == (case != "before")


@pytest.mark.parametrize("case", ["active", "manual", "other", "stale", "attached", "legacy", "compose", "wrong-id"])
def test_denied_before_docker(env, case):
    store, docker, register = env
    job, rid = register("compose" if case == "compose" else "container",
                        assigned=case != "manual", close=case != "active",
                        relation={"attached": "attached", "legacy": None}.get(case, "owned"))
    with job_access.actor("another" if case == "other" else "executor",
                          "old" if case == "stale" else job.lifecycle_token):
        result = purge(store, job.id, rid + int(case == "wrong-id"), runner=docker)
    assert result["reason"] and result["kept"] and not result["can_apply"]
    assert not docker.calls and not docker.mutations


@pytest.mark.parametrize("kind,case", [
    ("container", "running"), ("container", "auto"), ("container", "consumer"), ("container", "partial"),
    ("container", "compose"), ("container", "daemon"), ("container", "socket"), ("container", "label"),
    ("container", "id"), ("image", "id"), ("network", "id"), ("image", "consumer"), ("image", "tags"),
    ("network", "consumer"), ("network", "endpoint"), ("network", "alias"), ("network", "stopped"),
    ("volume", "consumer"), ("volume", "bind"), ("volume", "configured"),
    ("volume", "replaced"), ("volume", "legacy"), ("volume", "external"),
])
def test_ambiguous_or_used_is_kept(env, kind, case):
    store, docker, register = env
    job, rid = register(kind, **({"volume_created_at": None} if case == "legacy" else {}))
    peer = docker.add_peer()
    if case == "running":
        docker.container["State"].update(Running=True)
    elif case == "auto":
        docker.container["HostConfig"]["AutoRemove"] = True
    elif case == "partial":
        del peer["HostConfig"]
    elif case == "compose":
        docker.labels["com.docker.compose.project"] = "project"
    elif case == "label":
        docker.labels[jobspace.LABEL] = "another"
    elif case == "daemon":
        docker.daemon = "another-daemon"
    elif case == "socket":
        docker.socket = [4, 5, 6]
    elif case == "id":
        getattr(docker, kind)["Id"] = "e" * 64
    elif case == "tags":
        docker.image["RepoTags"].append("shared:v1")
    elif case == "endpoint":
        docker.network["Containers"] = {"other": {}}
    elif case == "alias":
        docker.extra_networks = "\n" + "e" * 64 + " " + docker.network["Id"]
    elif case == "stopped":
        peer["NetworkSettings"]["Networks"]["lan"] = {"NetworkID": ""}
    elif case == "configured":
        peer["HostConfig"]["Mounts"] = [{"Type": "volume", "Source": "data"}]
    elif case == "bind":
        peer["HostConfig"]["Binds"] = ["/srv/data/child:/app"]
    elif case == "replaced":
        docker.volume["CreatedAt"] = "2026-12-15T10:00:00Z"
    elif case == "external":
        docker.volume["Options"] = {"device": "/other"}
    elif case == "consumer":
        peer["HostConfig"].update(NetworkMode="lan" if kind == "network" else "container:worker")
        peer["Image"] = docker.image["Id"]
        peer["Mounts"] = [{"Type": "volume", "Name": "data", "Source": "/srv/data"}]
    with job_access.actor("executor", job.lifecycle_token):
        plan = purge(store, job.id, rid, runner=docker)
    assert not plan["can_apply"] and not plan["preview_token"] and plan["kept"] and not docker.mutations


@pytest.mark.parametrize("kind,alias", [("image", "docker.io/library/demo:latest"), ("container", "a" * 12),
                                       ("network", "b" * 64), ("volume", "data")])
def test_alias_in_another_workspace(env, kind, alias):
    store, docker, register = env
    job, rid = register(kind)
    with Store(store.path, store.create_workspace("another").id) as peer:
        peer.add_job_resource(peer.create_job("FIX-12").id, kind, alias, {"relation": "attached"})
    with job_access.actor("executor", job.lifecycle_token):
        assert not purge(store, job.id, rid, runner=docker)["can_apply"]


@pytest.mark.parametrize("case", ["missing", "expired", "modified", "instructions", "race", "registry", "failed"])
def test_apply_revalidates_and_never_retries(env, case, monkeypatch):
    store, docker, register = env
    job, rid = register("container")
    with job_access.actor("executor", job.lifecycle_token):
        token = purge(store, job.id, rid, runner=docker)["preview_token"]
        assert token
        if case == "missing":
            token = ""
        elif case == "expired":
            monkeypatch.setattr(docker_purge.time, "time", lambda: int(token[:8], 16) + docker_purge._TTL)
        elif case == "modified":
            docker.container["State"]["FinishedAt"] = "changed"
        elif case == "instructions":
            cleanup_instructions.update(store, "keep", "", dashboard_admin=True)
        elif case == "race":
            checks = iter([None, True, None, None])

            def replace():
                if next(checks):
                    docker.labels.clear()

            docker.on_check = replace
        elif case == "registry":
            docker.on_check = lambda: store.mark_job_resource_removed(rid)
        elif case == "failed":
            docker.fail = True
        result = purge(store, job.id, rid, dry_run=False, preview_token=token, runner=docker)
    assert not result["applied"] and result["reason"] and "secret" not in str(result)
    assert len(docker.mutations) == int(case == "failed")
    assert bool(result["uncertain"]) == (case == "failed")


def test_preview_does_not_accept_a_replaced_volume_during_scan(env):
    store, docker, register = env
    job, rid = register("volume")
    checks = iter([None, True, None, None])

    def change():
        if next(checks):
            docker.volume["CreatedAt"] = "2026-12-14T11:22:33Z"

    docker.on_check = change
    with job_access.actor("executor", job.lifecycle_token):
        result = purge(store, job.id, rid, runner=docker)
    assert not result["can_apply"] and not result["preview_token"] and not docker.mutations
