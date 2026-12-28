"""Synthetic Docker metadata, temporary SQLite stores and actor contexts only."""
import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace

import pytest

from jwu.core import compose_stop as cs, job_access, jobcleanup, jobspace
from jwu.core.store import Store


class Docker:
    endpoint = "unix:///synthetic/docker.sock"
    daemon = "daemon-fixture"
    socket = [1, 2, 3]
    net_id = "f" * 64

    def __init__(self, job, root, override):
        self.calls, self.stops, self.rows = [], [], {}
        self.failure = self.on_stop = self.on_scan = None
        project = jobspace.compose_project(job.uid)
        self.net = project + "_default"
        self.network = dict(id=self.net_id, name=self.net, driver="bridge", scope="local",
                            labels={cs._PROJECT: project, "com.docker.compose.network": "default"})
        self.volume = project + "_db"
        self.data = {}
        for name in (self.volume, "d" * 64):
            labels = {cs._PROJECT: project, "com.docker.compose.volume": "db"} if name == self.volume else {}
            self.data[name] = dict(id=name, path="/var/lib/docker/volumes/" + name + "/_data",
                                   labels=labels, driver="local", scope="local", custom=False,
                                   created="2026-12-27T13:08:12.123456789Z")
        for char, service in (("a", "db"), ("b", "api"), ("c", "init")):
            cid = char * 64
            tags = {cs._PROJECT: project, cs._SERVICE: service, cs._DIR: str(root), jobspace.LABEL: str(job.uid),
                    cs._FILES: f"{root}/compose.yml,{override}", cs._DEPENDS: "db:service_started:false" if char == "b" else ""}
            mounts = []
            if char == "a":
                mounts = [{"Type": "volume", "Name": n, "Source": v["path"], "Driver": "local"}
                          for n, v in self.data.items()]
                mounts.append({"Type": "bind", "Source": "/host_mnt" + str(root / "db.conf")})
            self.rows[cid] = dict(id=cid, name="/" + project + "-" + service + "-1", labels=tags,
                                  status="exited" if char == "c" else "running", running=char != "c",
                                  auto=False, stop_signal="SIGINT" if char == "a" else "",
                                  started="morning", finished="previous", unstable=False, mounts=mounts,
                                  binds=None, configured=None, links=None, mode=self.net, ipc="private", pid="",
                                  nets={self.net: "" if char == "c" else self.net_id}, **{"from": None})

    def foreign(self):
        row = deepcopy(self.rows["c" * 64])
        row.update(id="e" * 64, labels={}, name="/other", mode="bridge", nets={"bridge": ""})
        self.rows[row["id"]] = row
        return row

    def __call__(self, cmd):
        self.calls.append(cmd)
        if cmd == ["docker", "context", "inspect"]:
            return 0, json.dumps([{"Endpoints": {"docker": {"Host": self.endpoint}}}])
        assert cmd[:3] == ["docker", "--host", self.endpoint]
        args = cmd[3:]
        if args == ["info", "--format", "{{.ID}}"]:
            return 0, self.daemon
        if args == ["container", "ls", "-aq", "--no-trunc"]:
            if self.on_scan:
                self.on_scan()
            return 0, "\n".join(self.rows)
        if args[:4] == ["volume", "inspect", "--format", "{{.CreatedAt}}"]:
            return 0, self.data[args[4]]["created"]
        if args[1:3] == ["inspect", "--format"]:
            assert "Env" not in args[3] and "Cmd" not in args[3]
            if args[0] == "container":
                assert ".HostConfig.AutoRemove" in args[3] and "StopSignal" in args[3]
            net = dict(self.network, peers=[k for k, r in self.rows.items() if r["running"] and self.net in r["nets"]])
            objects = {"container": self.rows, "network": {self.net: net}, "volume": self.data}[args[0]]
            return 0, "\n".join(json.dumps(objects[key]) for key in args[4:])
        assert args[:-1] == ["container", "stop", "--timeout", "-1"]
        cid = args[-1]
        assert self.rows[cid]["running"]
        self.stops.append(cid)
        if self.failure and len(self.stops) == 2:
            if self.failure == "timeout":
                raise subprocess.TimeoutExpired(cmd, 5)
            return int(self.failure == "error"), "untrusted response"
        self.rows[cid].update(status="exited", running=False, finished="now", nets={self.net: ""})
        if self.on_stop:
            self.on_stop()
        return 0, cid


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.setattr(jobcleanup, "_run", lambda _: pytest.fail("unexpected real command"))
    root, files = tmp_path.resolve() / "checkout", tmp_path.resolve() / "files"
    root.mkdir()
    files.mkdir()
    override = files / "compose.override.yaml"
    for file in (root / "compose.yml", root / "db.conf", override):
        file.write_text("not executable YAML")
    with Store(tmp_path / "fixture.db") as store:
        with store.job_write():
            job = store.create_assigned_job("stand", "owner", "test")
        docker = Docker(job, root, override)
        monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
        for path in (root, files):
            jobspace.register_resource(store, job.id, "path", str(path), relation="owned", session="owner")
        rid = jobspace.register_resource(store, job.id, "compose", jobspace.compose_project(job.uid),
                                         relation="owned", session="owner", runner=docker)
        yield SimpleNamespace(store=store, job=job, docker=docker, root=root, override=override, rid=rid)


def preview(env, **kwargs):
    return cs.stop(env.store, env.job.id, env.rid, runner=env.docker, **kwargs)


def apply(env, plan):
    return preview(env, dry_run=False, preview_token=plan["preview_token"])


def inventory(env):
    return cs.inventory(env.store, env.job.id, env.rid, runner=env.docker)


def close(env):
    env.store.close_job(env.job.id, session="owner", lifecycle_token=env.job.lifecycle_token)
    env.job = env.store.get_job(env.job.id)


@pytest.mark.parametrize("changed", [False, True])
def test_restore_project_only_with_live_job_labels(env, monkeypatch, changed):
    from jwu.core import closed_cleanup, job_access

    close(env)
    monkeypatch.setattr(jobcleanup, "_run", env.docker)
    with env.store.conn:
        env.store.conn.execute("DELETE FROM job_resources WHERE id=?", (env.rid,))
    with job_access.actor("owner", env.job.lifecycle_token):
        plan = closed_cleanup.cleanup(env.store, env.job.id, "owner")
        assert plan["action"] == "recover" and plan["can_apply"], plan
        if changed:
            for container in env.docker.rows.values():
                del container["labels"][jobspace.LABEL]
        result = closed_cleanup.cleanup(env.store, env.job.id, "owner", action="recover",
                                        resource_id=env.rid, dry_run=False, preview_token=plan["preview_token"])
        assert not result["complete"] and not env.docker.stops
        assert bool(result.get("recovered")) == (not changed)


@pytest.mark.parametrize("labelled", [False, True])
def test_service_specific_override_is_checked_and_pinned(env, labelled):
    if not labelled:
        for row in env.docker.rows.values():
            del row["labels"][jobspace.LABEL]
    extra = env.override.with_name("extra.yaml")
    extra.write_text("service specific")
    env.docker.rows["b" * 64]["labels"][cs._FILES] += "," + str(extra)
    close(env)
    with job_access.actor("owner", env.job.lifecycle_token):
        assert str(extra) in inventory(env)["config_files"]
        plan = preview(env)
        assert plan["can_apply"], plan
        extra.write_text("changed")
        assert not apply(env, plan)["stopped"] and not env.docker.stops
        assert len(apply(env, preview(env))["stopped"]) == 2


@pytest.mark.parametrize("case", ["foreign", "other-base", "absent", "duplicate", "other-dir"])
def test_different_service_must_share_base_and_own_every_override(env, case):
    tags = env.docker.rows["b" * 64]["labels"]
    foreign = env.root.parent / "foreign.yml"
    foreign.write_text("outside")
    if case == "foreign":
        tags[cs._FILES] += "," + str(foreign)
    elif case == "other-base":
        other = env.root / "other.yml"
        other.write_text("different project")
        tags[cs._FILES] = str(other)
    elif case == "absent":
        del tags[cs._FILES]
    elif case == "duplicate":
        tags[cs._FILES] += "," + str(env.override)
    else:
        tags[cs._DIR] = str(env.override.parent)
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not preview(env)["can_apply"] and not env.docker.stops


def test_legacy_override_is_not_authority_for_other_files(tmp_path, monkeypatch):
    from datetime import timedelta, timezone
    from pathlib import Path
    now = cs.datetime.now(timezone.utc)
    root = tmp_path / "work/.tmp-work"
    root.mkdir(parents=True)
    monkeypatch.setattr(cs.pwd, "getpwuid", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    checkout = tmp_path / "copy"
    path = root / "app-123-compose.override.yml"
    path.write_text("services: {}")
    path.chmod(0o600)
    job = SimpleNamespace(task_key="APP-123", status="done", records=[],
                          created_at=(now - timedelta(minutes=5)).isoformat())
    rows = [dict(kind="worktree", ref=str(checkout), meta={"relation":"owned"}),
            dict(kind="compose", created_at=(now + timedelta(minutes=1)).isoformat())]
    store = SimpleNamespace(list_jobs=lambda **_: [job])
    assert cs._legacy_override(store, rows, job, path, checkout)
    assert not cs._legacy_override(store, rows, job, Path(str(path) + ".bak"), checkout)
    assert not cs._legacy_override(store, rows, job, path, tmp_path)
    store.list_jobs = lambda **_: [job, job]
    assert not cs._legacy_override(store, rows, job, path, checkout)


@pytest.mark.parametrize("legacy,closed", [(False, False), (False, True), (True, True)])
def test_exact_stop_preserves_resources_and_dependencies(env, legacy, closed):
    if legacy:
        for row in env.docker.rows.values():
            del row["labels"][jobspace.LABEL]
    if closed:
        close(env)
    before = env.store.job_resources(env.job.id)
    report = inventory(env)
    assert report["complete"] and report["legacy"] is legacy, report
    assert report["networks"] == {env.docker.net: env.docker.net_id}
    assert report["volumes"] == sorted(env.docker.data) and len(report["containers"]) == 3
    assert not report["can_apply"] and "preview_token" not in report
    assert not preview(env)["can_apply"]
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not apply(env, {"preview_token": report["snapshot_digest"]})["stopped"]
        plan = preview(env)
        assert plan["can_apply"] and plan["planned"] == report["planned"]
        assert not env.docker.stops
        env.docker.rows["a" * 64]["mounts"].reverse()
        done = apply(env, plan)
        assert not done["reason"] and not done["partial"] and not done["uncertain"], done
        assert done["stopped"] == env.docker.stops == ["b" * 64, "a" * 64]
        assert not preview(env)["can_apply"] and not apply(env, plan)["stopped"]
    assert env.store.job_resources(env.job.id) == before
    assert env.override.read_text() == "not executable YAML"
    assert len(env.docker.rows) == 3 and inventory(env)["complete"]


@pytest.mark.parametrize("closed", [True, False])
def test_wrong_actor_or_version_cannot_probe_or_apply(env, closed):
    if closed:
        close(env)
    with job_access.actor("owner", env.job.lifecycle_token):
        plan = preview(env)
    env.docker.calls.clear()
    for who, version in [("another", env.job.lifecycle_token), ("owner", ""), ("owner", "old"), ("", "")]:
        with job_access.actor(who, version):
            assert not preview(env)["can_apply"] and apply(env, plan)["reason"]
    assert not env.docker.calls


def test_read_only_manual_assignment_never_authorizes_stop(env):
    with env.store.job_write():
        env.store.conn.execute("DELETE FROM job_assignments WHERE job_id=?", (env.job.uid,))
    assert inventory(env)["complete"]
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not preview(env)["can_apply"]
    assert not env.docker.stops


def test_inventory_uses_read_only_store_with_no_change_of_actor(env):
    from jwu.core.local_ops import scoped_workspace

    close(env)
    with job_access.actor("foreign", "wrong"):
        with scoped_workspace(env.store.path, "work", write=False) as (store, _):
            report = cs.inventory(store, env.job.id, env.rid, runner=env.docker)
            assert report["complete"] and not report["can_apply"] and store.conn.total_changes == 0
            assert [c["service"] for c in report["planned"]] == ["api", "db"]
        assert not preview(env)["can_apply"]
    assert not env.docker.stops


def test_apply_rejects_pinned_read_snapshot(env):
    from jwu.core.local_ops import scoped_workspace

    with job_access.actor("owner", env.job.lifecycle_token):
        plan = preview(env)
        with scoped_workspace(env.store.path, "work", write=False) as (store, _):
            result = cs.stop(store, env.job.id, env.rid, dry_run=False,
                             preview_token=plan["preview_token"], runner=env.docker)
            assert result["reason"] and not env.docker.stops


@pytest.mark.parametrize("field,value", [
    ("auto", True), ("auto", 0), ("auto", None), ("stop_signal", "SIGKILL"), ("stop_signal", "KILL"),
    ("stop_signal", "9"), ("stop_signal", "sigkill"), ("stop_signal", 9), ("stop_signal", None),
])
def test_unsafe_stop_configuration_refuses_entire_plan(env, field, value):
    with job_access.actor("owner", env.job.lifecycle_token):
        plan = preview(env)
        assert plan["can_apply"]
        # The database is last in the order; no service may be stopped before this is discovered.
        row = env.docker.rows["a" * 64]
        if value is None:
            del row[field]
        else:
            row[field] = value
        assert not inventory(env)["complete"]
        assert not preview(env)["can_apply"]
        assert apply(env, plan)["reason"] and not env.docker.stops


@pytest.mark.parametrize("signal", ["", "SIGTERM", "TERM", "15", "SIGINT", "INT", "2"])
def test_known_stop_signals_and_original_volume(env, signal):
    d = env.docker
    d.rows["a" * 64]["stop_signal"] = signal
    jobspace.register_resource(env.store, env.job.id, "volume", d.volume, relation="owned",
                               session="owner", runner=d)
    close(env)
    with job_access.actor("owner", env.job.lifecycle_token):
        result = apply(env, preview(env))
    assert not result["reason"] and len(result["stopped"]) == 2


@pytest.mark.parametrize("created", [
    None, "", "<no value>", "2026-02-31T00:00:00Z", "0001-01-01T00:00:00Z",
    "2026-12-27T13:08:12.123456788Z",
])
def test_separately_registered_volume_requires_proven_original_instance(env, created):
    d = env.docker
    meta = {"relation": "owned", "docker": [d.endpoint, d.daemon, d.socket]}
    if created is not None:
        meta["volume_created_at"] = created
        if created != "2026-12-27T13:08:12.123456788Z":
            d.data[d.volume]["created"] = created
    env.store.add_job_resource(env.job.id, "volume", d.volume, meta, session="owner")
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not inventory(env)["complete"]
        assert not preview(env)["can_apply"] and not d.stops


@pytest.mark.parametrize("case", [
    "daemon", "socket", "host", "stale", "project", "mixed", "mislabel", "service", "dir", "files",
    "symlink", "deleted", "alias", "shared", "foreign-network", "foreign-mount", "foreign-path",
    "foreign-namespace", "network-id", "network-label", "volume-label", "volume-driver", "unsteady",
    "malformed", "volume-reg", "network-reg", "container-reg", "another-path", "pending",
])
def test_refuse_partial_identity_and_dependencies(env, case):
    d = env.docker
    row = d.rows["a" * 64]
    if case in ("dir", "files", "symlink", "deleted"):
        for r in d.rows.values():
            del r["labels"][jobspace.LABEL]
    if case == "daemon":
        d.daemon = "different-daemon"
    elif case == "socket":
        d.socket = [4, 5, 6]
    elif case == "host":
        d.endpoint = "unix:///other/docker.sock"
    elif case == "stale":
        env.rid += 1
    elif case == "project":
        row["labels"][cs._PROJECT] = "elsewhere"
    elif case == "mixed":
        del row["labels"][jobspace.LABEL]
    elif case == "mislabel":
        row["labels"][jobspace.LABEL] = "foreign"
    elif case == "service":
        del row["labels"][cs._SERVICE]
    elif case == "dir":
        for r in d.rows.values():
            r["labels"][cs._DIR] = str(env.root.parent)
    elif case == "files":
        for r in d.rows.values():
            r["labels"][cs._FILES] = str(env.root / "compose.yml") + "," + str(env.root.parent / "external.yml")
    elif case == "symlink":
        env.override.unlink()
        env.override.symlink_to(env.root / "compose.yml")
    elif case == "deleted":
        env.override.unlink()
    elif case == "alias":
        d.foreign()["name"] = "/" + row["id"]
    elif case == "foreign-network":
        d.foreign()["nets"] = {d.net: ""}
    elif case == "foreign-mount":
        d.foreign()["binds"] = [d.volume + ":/data"]
    elif case == "foreign-path":
        d.foreign()["mounts"] = [{"Type": "bind", "Source": "/host_mnt" + str(env.root)}]
    elif case == "foreign-namespace":
        d.foreign()["mode"] = "container:" + row["id"][:12]
    elif case == "network-id":
        d.network["id"] = "1" * 64
    elif case == "network-label":
        d.network["labels"][cs._PROJECT] = "other"
    elif case == "volume-label":
        d.data[d.volume]["labels"][jobspace.LABEL] = "other"
    elif case == "volume-driver":
        d.data[d.volume]["custom"] = True
    elif case == "unsteady":
        row["unstable"] = True
    elif case == "malformed":
        del d.foreign()["mounts"]
    elif case == "pending":
        env.store.conn.execute("INSERT INTO job_cleanup_reservations VALUES (?,?,?,?,?,?,?,?)",
                               (env.rid, env.store.workspace_id, env.job.uid, "x", 10, 100, "checking", "{}"))
        env.store.conn.commit()
    else:
        kind, ref = {"volume-reg": ("volume", d.volume), "network-reg": ("network", d.net),
                     "container-reg": ("container", row["id"][:12]), "another-path": ("path", str(env.root)),
                     "shared": ("compose", jobspace.compose_project(env.job.uid))}[case]
        ws = env.store.create_workspace("private")
        with Store(env.store.path, ws.id) as other:
            other.add_job_resource(other.create_job("OTHER-3").id, kind, ref, {"relation": "attached"})
    with job_access.actor("owner", env.job.lifecycle_token):
        refused = preview(env)
        assert not refused["can_apply"] and refused["reason"] and not refused["preview_token"]
        assert not inventory(env)["complete"]
    assert not d.stops


@pytest.mark.parametrize("change", ["restart", "file", "volume", "close", "notes", "late-peer"])
def test_snapshot_change_before_apply(env, change):
    with job_access.actor("owner", env.job.lifecycle_token):
        plan = preview(env)
        assert plan["can_apply"]
        if change == "restart":
            env.docker.rows["a" * 64]["started"] = "afternoon"
        elif change == "file":
            env.override.write_text("new")
        elif change == "volume":
            env.docker.data[env.docker.volume]["created"] = "today"
        elif change == "close":
            close(env)
        elif change == "notes":
            env.store.set_meta("dashboard:cleanup", "changed")
        else:
            env.docker.foreign()["nets"] = {env.docker.net: ""}
        assert apply(env, plan)["reason"] and not env.docker.stops


def test_drift_during_observation(env):
    def restart():
        row = env.docker.rows["b" * 64]
        row["started"] += "x"

    env.docker.on_scan = restart
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not preview(env)["can_apply"]
        assert not inventory(env)["complete"]
    assert not env.docker.stops


def test_new_mount_during_last_probe_blocks_first_stop(env):
    scans = 0

    def attach():
        nonlocal scans
        scans += 1
        if scans == 4:
            env.docker.foreign()["binds"] = [env.docker.volume + ":/data"]

    with job_access.actor("owner", env.job.lifecycle_token):
        plan = preview(env)
        env.docker.on_scan = attach
        result = apply(env, plan)
    assert result["reason"] and not result["partial"] and not env.docker.stops


def test_unverified_worktree_only_returns_observed_ids(env, monkeypatch):
    with env.store.job_write():
        meta = dict(relation="owned", repo=str(env.root.parent), branch="test")
        env.store.conn.execute("UPDATE job_resources SET kind='worktree',meta=? WHERE ref=?",
                               (json.dumps(meta), str(env.root)))

    def blocked(*args):
        raise jobspace.JobSpaceError("untrusted Git response")

    monkeypatch.setattr(jobspace, "_checked_worktree", blocked)
    report = inventory(env)
    assert not report["complete"] and not report["planned"] and "untrusted" not in str(report)
    assert {c["container_id"] for c in report["containers"]} == set(env.docker.rows)
    with job_access.actor("owner", env.job.lifecycle_token):
        assert not preview(env)["can_apply"]
    assert not env.docker.stops


@pytest.mark.parametrize("failure", ["error", "timeout", "false-success"])
def test_partial_failure_does_not_claim_unverified_stop(env, failure):
    env.docker.failure = failure
    with job_access.actor("owner", env.job.lifecycle_token):
        result = apply(env, preview(env))
    assert result["partial"] and result["stopped"] == ["b" * 64]
    assert result["uncertain"] == ["a" * 64] and "untrusted" not in str(result)


def test_new_consumer_after_first_action_blocks_the_second(env):
    def join():
        env.docker.foreign()["nets"] = {env.docker.net: ""}

    env.docker.on_stop = join
    with job_access.actor("owner", env.job.lifecycle_token):
        result = apply(env, preview(env))
    assert result["partial"] and result["uncertain"] == env.docker.stops == ["b" * 64]
    assert not result["stopped"]
