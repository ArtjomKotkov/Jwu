"""Lost receipts are examined with an in-memory Docker stand and a temporary store."""
import json

import pytest

from jwu.core import cleanup_proof, closed_cleanup, job_access, jobcleanup, jobspace
from jwu.core.docker_purge import purge, recovery_identity, stop
from jwu.core.jobremoval import Keep
from jwu.core.store import Store
from tests.test_docker_purge import env as env


class Scan:
    def __init__(self, stand):
        self.stand = stand
        self.active = "0"
        self.absent = False
        self.layers = {stand.image["Id"]: ["sha256:" + "1" * 64]}
        self.calls = []

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd == ["docker", "context", "inspect"]:
            return self.stand(cmd)
        assert cmd[:3] == ["docker", "--host", self.stand.endpoint]
        kind, action, *args = cmd[3:]
        assert action in ("inspect", "ls", "--type", "--format", "df")
        if kind == "system":
            assert cmd[3:] == ["system", "df", "--format", "{{json .}}"]
            return 0, json.dumps({"Type": "Build Cache", "Active": self.active})
        if action == "ls" and "--quiet" in args:
            assert "--filter" not in args
            if self.absent:
                return 0, ""
            ids = {"container": self.stand.peers, "volume": ["data"],
                   "network": [self.stand.network["Id"]], "image": self.layers}
            return 0, "\n".join(ids[kind])
        if self.absent and action == "ls" and "--format" in args:
            return 0, ""
        if kind == "image" and action == "inspect" and ".RootFS.Layers" in args[1]:
            return 0, "\n".join(json.dumps(dict(Id=i, Layers=self.layers[i])) for i in args[2:])
        return self.stand(cmd)


def lost(env, kind, **meta):
    store, stand, register = env
    job, rid = register(kind, close=False, **meta)
    row, = store.job_resources(job.id)
    store.close_job(job.id, lifecycle_token=job.lifecycle_token, session="executor")
    with store.job_write():
        store.conn.execute("DELETE FROM job_resources WHERE id=?", (rid,))
    return store, store.get_job(job.id), row, Scan(stand)


def recover(env, monkeypatch, kind):
    store, job, row, scan = lost(env, kind)
    monkeypatch.setattr(jobcleanup, "_run", scan)
    with job_access.actor("executor", job.lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "executor")
        assert plan["action"] == "recover" and plan["can_apply"], plan
        result = closed_cleanup.cleanup(store, job.id, "executor", action="recover", resource_id=row["id"],
                                        dry_run=False, preview_token=plan["preview_token"])
        assert not result["complete"] and result["recovered"]
    return store, job, row, scan


def test_recover_requires_new_preview_after_resume(env, monkeypatch):
    from jwu.core import job_decision
    store, job, row, scan = lost(env, "container")
    monkeypatch.setattr(jobcleanup, "_run", scan)
    with job_access.actor("executor", job.lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "executor")
        for request in (False, True):
            job_decision.update(store, job.id, job.lifecycle_token, "executor",
                                job_decision.completion(store, job)["revision"], request, None, dry_run=False)
        with pytest.raises(ValueError):
            closed_cleanup.cleanup(store, job.id, "executor", action="recover", resource_id=row["id"],
                                   dry_run=False, preview_token=plan["preview_token"])
    assert not store.job_resources(job.id)
    assert cleanup_proof.missing(store, job)


def test_recover_container_restores_only_registry(env, monkeypatch):
    store, job, row, scan = recover(env, monkeypatch, "container")
    assert store.job_resources(job.id) == [dict(row, meta=dict(row["meta"], recovered=True))]
    assert not cleanup_proof.missing(store, job)
    assert all("rm" not in cmd and "stop" not in cmd for cmd in scan.calls)


@pytest.mark.parametrize("kind,case", [("image", "derived"), ("volume", "build"), ("container", "builder")])
def test_recovered_resource_rechecks_build_dependencies_at_preview_and_apply(env, monkeypatch, kind, case):
    store, job, row, scan = recover(env, monkeypatch, kind)
    operation = stop if kind == "container" else purge
    if kind == "container":
        scan.stand.container["State"].update(Status="running", Running=True)
    args = store, job.id, row["id"]
    with job_access.actor("executor", job.lifecycle_token):
        plan = operation(*args)
        assert plan["can_apply"], plan
        if case == "derived":
            scan.layers["sha256:" + "e" * 64] = scan.layers[scan.stand.image["Id"]] + ["sha256:" + "2" * 64]
        elif case == "build":
            scan.active = "1"
        else:
            scan.stand.labels["com.docker.buildkit.worker"] = "builder"
        result = operation(*args, dry_run=False, preview_token=plan["preview_token"])
        assert not result["applied"] and result["kept"]
        assert not operation(*args)["can_apply"]
    assert not scan.stand.mutations and store.job_resources(job.id)[0]["id"] == row["id"]


def test_recovered_image_gains_dependent_during_apply(env):
    store, stand, register = env
    job, rid = register("image", recovered=True)
    scan = Scan(stand)
    with job_access.actor("executor", job.lifecycle_token):
        plan = purge(store, job.id, rid, runner=scan)
        assert plan["can_apply"], plan
        checks = iter([False, True])

        def runner(cmd):
            if cmd[3:5] == ["image", "ls"] and next(checks):
                scan.layers["sha256:" + "e" * 64] = scan.layers[stand.image["Id"]] + ["sha256:" + "2" * 64]
            return scan(cmd)

        result = purge(store, job.id, rid, dry_run=False, preview_token=plan["preview_token"], runner=runner)
    assert len(scan.layers) == 2 and not result["applied"] and result["kept"]
    assert not stand.mutations


@pytest.mark.parametrize("kind", ["container", "image", "network", "volume"])
@pytest.mark.parametrize("absent", [False, True])
def test_observe_without_writing_or_granting_access(env, kind, absent, monkeypatch):
    store, job, row, scan = lost(env, kind)
    scan.absent = absent
    scan.stand.labels["unrelated"] = "secret"
    scan.stand.add_peer()
    monkeypatch.setattr(jobcleanup, "_run", scan)
    changes = store.conn.total_changes
    result = recovery_identity(store, job, row)
    if absent:
        assert result == {"state": "absent"}
    else:
        assert set(result) == {"state", "identity"}
        assert result["state"] == ("stopped" if kind == "container" else "present")
        assert jobcleanup._FULL_ID.fullmatch(result["identity"])
    assert recovery_identity(store, job, row, scan) == result
    assert cleanup_proof.inspect(store, job, row)["state"] == result["state"]
    assert store.conn.total_changes == changes and not store.job_resources(job.id, include_removed=True)
    assert "secret" not in str(result) and not scan.stand.mutations
    assert not any(".Env" in str(cmd) or ".Cmd" in str(cmd) for cmd in scan.calls)


def test_running_container_is_bound_to_this_start(env):
    store, job, row, scan = lost(env, "container")
    state = scan.stand.container["State"]
    state.update(Status="running", Running=True, StartedAt="first")
    one = recovery_identity(store, job, row, scan)
    assert one["state"] == "running"
    state.update(StartedAt="second")
    assert recovery_identity(store, job, row, scan)["identity"] != one["identity"]
    scan.stand.container["Config"]["StopSignal"] = "SIGKILL"
    with pytest.raises(Keep):
        recovery_identity(store, job, row, scan)
    assert not scan.stand.mutations


@pytest.mark.parametrize("kind,case", [
    ("volume", "replaced"), ("volume", "mount"), ("network", "consumer"),
    ("container", "consumer"), ("image", "consumer"), ("container", "compose"),
    ("image", "builder"), ("image", "base"), ("image", "partial"), ("image", "tag"),
    ("network", "label"), ("container", "changed-id"), ("container", "race"),
    ("network", "build"), ("volume", "unknown-build"), ("container", "daemon"),
    ("volume", "socket"), ("network", "endpoint"),
])
def test_ambiguous_ownership_or_state(env, kind, case):
    store, job, row, scan = lost(env, kind)
    stand = scan.stand
    if case == "replaced":
        stand.volume["CreatedAt"] = "2026-12-13T01:02:03Z"
    elif case == "mount":
        stand.add_peer()["HostConfig"]["Binds"] = ["/srv/data/child:/app"]
    elif case == "consumer":
        peer = stand.add_peer()
        peer["HostConfig"].update(NetworkMode="lan" if kind == "network" else "container:worker")
        peer["Image"] = stand.image["Id"]
    elif case == "compose":
        stand.labels["com.docker.compose.project"] = "project"
    elif case == "builder":
        stand.labels["com.docker.buildx.builder"] = "build"
    elif case == "base":
        scan.layers["sha256:" + "e" * 64] = ["sha256:" + "1" * 64, "sha256:" + "2" * 64]
    elif case == "partial":
        scan.layers["sha256:" + "e" * 64] = None
    elif case == "tag":
        stand.image["RepoTags"].append("shared:v1")
    elif case == "label":
        stand.labels[jobspace.LABEL] = "other"
    elif case == "changed-id":
        stand.container["Id"] = "e" * 64
    elif case == "race":
        stand.on_check = lambda: stand.container["State"].update(FinishedAt=len(scan.calls))
    elif case in ("build", "unknown-build"):
        scan.active = "1" if case == "build" else "secret"
    else:
        scan.absent = True
        setattr(stand, case, [3, 2, 1] if case == "socket" else "another-" + case)
    with pytest.raises(Keep) as error:
        recovery_identity(store, job, row, scan)
    assert "secret" not in str(error.value) and not stand.mutations


@pytest.mark.parametrize("absent", [True, False])
def test_conflicting_alias_from_another_workspace(env, absent):
    store, job, row, scan = lost(env, "image")
    scan.absent = absent
    with Store(store.path, store.create_workspace("peer").id) as peer:
        peer.add_job_resource(peer.create_job("OTHER-1").id, "image", "docker.io/library/demo:latest",
                              {"relation": "attached"})
    with pytest.raises(Keep):
        recovery_identity(store, job, row, scan)


@pytest.mark.parametrize("case", ["uid", "receipt", "kind", "attached", "id", "retired", "reused"])
def test_no_probe_for_invalid_or_existing_registration(env, case):
    store, job, row, scan = lost(env, "container")
    if case == "uid":
        job.uid += 1
    elif case == "receipt":
        row["ref"] = "other"
    elif case == "kind":
        row["kind"] = "compose"
    elif case == "attached":
        row["meta"]["relation"] = "attached"
    elif case == "id":
        del row["meta"]["container_id"]
    else:
        with store.job_write():
            store.conn.execute("INSERT INTO job_resources(id,workspace_id,job_id,kind,ref,created_at,removed_at) "
                               "VALUES (?,?,?,'volume','other','now',?)",
                               (row["id"], store.workspace_id, job.uid, "now" if case == "retired" else ""))
    with pytest.raises(Keep):
        recovery_identity(store, job, row, scan)
    assert not scan.calls


@pytest.mark.parametrize("case", ["error", "invalid", "replacement"])
def test_missing_id_does_not_imply_absence(env, case):
    store, job, row, scan = lost(env, "container")
    scan.absent = True

    def runner(cmd):
        if cmd[3:5] == ["container", "ls"] and "--format" in cmd:
            return {"error": (1, "secret"), "invalid": (0, "secret"),
                    "replacement": (0, "b" * 64 + " worker")}[case]
        return scan(cmd)

    with pytest.raises(Keep) as error:
        recovery_identity(store, job, row, runner)
    assert "secret" not in str(error.value)
