"""Only an isolated store and a synthetic Docker client; no Compose or daemon access."""
import json
import subprocess
from copy import deepcopy
from types import SimpleNamespace

import pytest

from jwu.core import cleanup_instructions, compose_purge as cp, compose_stop as cs, job_access, jobspace
from jwu.core import resource_inventory
from jwu.core.store import Store
from tests.test_compose_stop import close, env as stand_env  # noqa: F401

DB = "a" * 64
ANON = "d" * 64
OWN = "sha256:" + "9" * 64
BASE = "sha256:" + "8" * 64
WHEN = "2026-12-27T13:08:12Z"


class Client:
    def __init__(self, env):
        self.d = d = env.docker
        self.project = project = jobspace.compose_project(env.job.uid)
        self.repo = project + "-db"
        self.removals = []
        self.on_remove = None
        self.uses = {}
        self.volumes = d.data
        self.networks = {d.net_id: dict(d.network, peers=[""])}
        extra = project + "_second"
        self.networks["1" * 64] = dict(d.network, id="1" * 64, name=extra, peers=[""],
                                       labels={cs._PROJECT: project, "com.docker.compose.network": "second"})
        self.images = {
            OWN: dict(id=OWN, labels={cs._PROJECT: project, cs._SERVICE: "db"},
                      tags=[self.repo + ":latest"], digests=[self.repo + "@" + OWN]),
            BASE: dict(id=BASE, labels={}, tags=["postgres:17"], digests=[]),
        }
        for cid, row in d.rows.items():
            del row["labels"][jobspace.LABEL]
            row.update(status="exited", running=False, nets={d.net: "", extra: ""})
            self.uses[cid] = dict(id=cid, image=OWN if cid == DB else BASE,
                                  ref=self.repo if cid == DB else "postgres:17", auto=False,
                                  created="2026-12-27T13:08:12.103960065Z", declared={})
        for i in range(1, 10):
            name = f"{project}_data{i}" if i <= 6 else str(i) * 64
            labels = {cs._PROJECT: project, "com.docker.compose.volume": f"data{i}"} if i <= 6 else {}
            volume = dict(self.volumes[ANON], id=name, labels=labels, path=f"/var/lib/docker/volumes/{name}/_data")
            self.volumes[name] = volume
            d.rows[DB]["mounts"].append(dict(Type="volume", Name=name, Source=volume["path"], Driver="local"))
        for mount in d.rows[DB]["mounts"]:
            if mount["Type"] == "volume":
                name = mount["Name"]
                self.volumes[name].update(created=WHEN, anonymous=len(name) == 64, config="hash")
                mount["Destination"] = "/data/" + name
                self.uses[DB]["declared"][mount["Destination"]] = {}
        self.objects = dict(container=d.rows, network=self.networks, image=self.images, volume=self.volumes)

    def other(self):
        row = self.d.foreign()
        self.uses[row["id"]] = dict(self.uses["c" * 64], id=row["id"])
        return row

    def __call__(self, cmd):
        assert not {"compose", "stop", "prune", "-f", "--force", "-v", "--volumes"}.intersection(cmd)
        if cmd == ["docker", "context", "inspect"] or cmd[3] == "info" or cmd[3:6] == ["container", "ls", "-aq"]:
            return self.d(cmd)
        assert cmd[:3] == ["docker", "--host", self.d.endpoint]
        kind, action, *args = cmd[3:]
        objects = self.objects[kind]
        if action == "ls":
            if kind == "image" and "--format" in args:
                assert "--all" in args and "--no-trunc" in args
                return 0, "\n".join(f"{oid[7:]} {tag}" for oid, image in objects.items() for tag in image["tags"])
            assert "--quiet" in args
            if "--filter" in args:
                assert args[-1] == "label=" + cs._PROJECT + "=" + self.project
                objects = {k: o for k, o in objects.items() if o["labels"].get(cs._PROJECT) == self.project}
            elif kind == "container":
                assert "--all" in args and "--no-trunc" in args
            return 0, "\n".join(objects)
        if action == "inspect":
            flag, template, *refs = args
            assert flag == "--format" and all(s not in template for s in (".Env", ".Cmd", ".Args", ".LogPath"))
            if template == cp._USE:
                objects = self.uses
            elif kind == "network" and refs[0].startswith(self.project + "_"):
                objects = {o["name"]: o for o in objects.values()}
            elif template == cs._VOLUME:
                objects = {k: {f: v for f, v in o.items() if f not in ("anonymous", "config")}
                           for k, o in objects.items()}
            if not set(refs) <= objects.keys():
                return 1, "private fixture"
            return 0, "\n".join(json.dumps(objects[key]) for key in refs)
        assert action == "rm"
        ref = args[-1]
        assert args == (["--no-prune", OWN] if kind == "image" else [ref])
        assert ref in objects and (kind == "volume" or len(ref.removeprefix("sha256:")) == 64)
        self.removals.append((kind, ref))
        if self.on_remove:
            result = self.on_remove(kind, ref)
            if result is not None:
                return result
        del objects[ref]
        return 0, "private fixture"


@pytest.fixture
def state(stand_env):
    close(stand_env)
    with job_access.actor("owner", stand_env.job.lifecycle_token):
        yield SimpleNamespace(**vars(stand_env), client=Client(stand_env))


def preview(s):
    return cp.purge(s.store, s.job.id, s.rid, runner=s.client)


def register_image(s, ref=OWN, **kwargs):
    meta = dict(relation="owned", image_id=OWN[7:], docker=[s.docker.endpoint, s.docker.daemon, s.docker.socket])
    meta.update(kwargs)
    with s.store.job_write():
        return s.store._record_job_resource(s.job.uid, "image", ref, meta)


@pytest.mark.parametrize("ref", ["full", "bare", "name", "tag"])
def test_compose_removes_own_registered_image_once_then_reconciles(state, monkeypatch, ref):
    from jwu.core import closed_cleanup, jobcleanup
    s, c = state, state.client
    monkeypatch.setattr(jobcleanup, "_run", c)
    rid = register_image(s, dict(full=OWN, bare=OWN[7:], name=c.repo, tag=c.repo + ":latest")[ref])
    def step(plan=None):
        options = {} if plan is None else dict(dry_run=False, **{
            k:plan[k] for k in ("action", "resource_id", "preview_token")})
        return closed_cleanup.cleanup(s.store, s.job.id, "owner", **options)
    plan = step()
    assert plan["can_apply"] and plan["action"] == "purge" and plan["resource_id"] == s.rid
    image, = [item for item in plan["preview"]["planned"] if item["kind"] == "image"]
    assert image["ref"] == OWN and image["image_resource_id"] == rid
    assert not c.removals
    assert step(plan)["removed"]
    calls = list(c.removals)
    assert calls.count(("image", OWN)) == 1 and set(c.images) == {BASE}
    assert calls.index(("image", OWN)) > max(n for n, (kind, _) in enumerate(calls) if kind == "container")
    assert rid in [row["id"] for row in s.store.job_resources(s.job.id)]
    check = step()
    assert check["can_apply"] and check["action"] == "reconcile" and check["resource_id"] == rid
    assert step(check)["removed"] and c.removals == calls
    assert rid not in [row["id"] for row in s.store.job_resources(s.job.id)]


@pytest.mark.parametrize("case", ["attached", "host", "missing", "wrong", "short", "duplicate",
                                  "consumer", "other-job", "extra-tag", "other-service", "changed"])
def test_registered_image_needs_exclusive_exact_binding(state, case):
    s, c = state, state.client
    options = {"attached": dict(relation="attached"), "host": dict(docker=["other", "host", []]),
               "missing": dict(image_id=""), "wrong": dict(image_id=BASE[7:])}
    rid = register_image(s, OWN[7:19] if case == "short" else OWN, **options.get(case, {}))
    if case == "duplicate":
        register_image(s, c.repo)
    if case == "consumer":
        c.uses[c.other()["id"]]["image"] = OWN
    if case == "other-job":
        with job_access.actor("", ""):
            other = s.store.create_job("other")
            s.store.add_job_resource(other.id, "image", OWN, {"relation": "owned", "image_id": OWN[7:],
                                     "docker": [s.docker.endpoint, s.docker.daemon, s.docker.socket]})
    if case == "extra-tag":
        c.images[OWN]["tags"].append("shared:latest")
    if case == "other-service":
        c.uses[DB]["ref"] = c.project + "-api"
    if case == "changed":
        plan = preview(s)
        assert plan["can_apply"]
        with s.store.conn:
            s.store.conn.execute("UPDATE job_resources SET ref=? WHERE id=?", (c.repo, rid))
        assert not apply(s, plan)["success"]
    else:
        assert not preview(s)["can_apply"]
    assert not c.removals


@pytest.mark.parametrize("lost", [DB, OWN])
def test_registered_image_recovery_after_interruption(state, lost):
    rid = register_image(state)
    _interrupt(state, lost)
    plan = preview(state)
    assert plan["resuming"] and plan["can_apply"]
    assert apply(state, plan)["success"]
    assert state.client.removals.count(("image", OWN)) == 1
    assert rid in [r["id"] for r in state.store.job_resources(state.job.id)]


def test_foreign_manifest_alias_blocks_registered_image(state):
    register_image(state)
    digest = "sha256:" + "7" * 64
    state.client.images[OWN]["digests"] = [state.client.repo + "@" + digest]
    with job_access.actor("", ""):
        other = state.store.create_job("foreign")
        state.store.add_job_resource(other.id, "image", "other@" + digest, {"relation": "attached"})
    assert not preview(state)["can_apply"] and not state.client.removals


def test_concurrent_docker_claim_cannot_cross_compose_removal(state):
    register_image(state)
    with Store(state.store.path, state.store.workspace_id) as peer:
        other = peer.create_job("foreign")
        def claim(kind, key):
            if kind == "image":
                with job_access.actor("", ""), pytest.raises(ValueError, match="уборка Compose"):
                    peer.add_job_resource(other.id, "image", key, {"relation": "attached"})
        state.client.on_remove = claim
        assert apply(state, preview(state))["success"]
        assert not peer.job_resources(other.id)
        with job_access.actor("", ""):
            assert peer.add_job_resource(other.id, "image", BASE, {"relation": "attached"})


def test_auto_purges_and_reconciles_then_preserves_unverified_paths(state, monkeypatch):
    from jwu.core import cleanup_recovery, jobcleanup
    s = state
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    image = register_image(s)
    result = cleanup_recovery.auto(s.store, s.job.id, "owner", cleanup_recovery.scope(s.store, s.job),
                                   dry_run=False)
    assert [(r["resource_id"], r["action"]) for r in result["steps"]] == [(s.rid, "purge"), (image, "reconcile")]
    assert not result["complete"] and s.root.exists()
    assert s.client.removals.count(("image", OWN)) == 1 and set(s.client.images) == {BASE}
    assert all(r["kind"] == "path" for r in s.store.job_resources(s.job.id))


def test_auto_never_retries_uncertain_deletion(state, monkeypatch):
    from jwu.core import cleanup_recovery, jobcleanup
    s = state
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    s.client.on_remove = lambda *args: (1, "error")
    result = cleanup_recovery.auto(s.store, s.job.id, "owner", cleanup_recovery.scope(s.store, s.job),
                                   dry_run=False)
    assert result["uncertain"] and not result["complete"] and len(s.client.removals) == 1
    again = cleanup_recovery.auto(s.store, s.job.id, "owner", cleanup_recovery.scope(s.store, s.job),
                                  dry_run=False)
    assert again["uncertain"] and again["interrupted"][0]["resource_id"] == s.rid
    assert len(s.client.removals) == 1


def test_next_for_exited_stand_with_concurrent_telemetry(state, monkeypatch):
    from jwu.core import closed_cleanup, jobcleanup
    s = state
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    with Store(s.store.path, s.store.workspace_id) as writer:
        s.docker.on_scan = lambda: writer.set_meta("unrelated:telemetry", str(len(s.docker.calls)))
        proposal = closed_cleanup.cleanup(s.store, s.job.id, "owner")
        assert proposal["action"] == "purge" and proposal["can_apply"], proposal
        assert not s.docker.stops and not s.client.removals
        s.docker.on_scan = None
        applied = closed_cleanup.cleanup(s.store, s.job.id, "owner", dry_run=False,
                                         **{k: proposal[k] for k in ("action", "resource_id", "preview_token")})
        assert applied["removed"] and not s.docker.stops and len(s.client.removals) == 17


def test_next_recovers_interrupted_purge_without_stop(state, monkeypatch):
    from jwu.core import closed_cleanup, jobcleanup
    _interrupt(state, "c" * 64)
    monkeypatch.setattr(jobcleanup, "_run", state.client)
    proposal = closed_cleanup.cleanup(state.store, state.job.id, "owner")
    assert proposal["action"] == "purge" and proposal["can_apply"] and proposal["preview"]["resuming"]


def test_helper_finishes_interrupted_project_with_owner(state, monkeypatch):
    from jwu.core import cleanup_recovery as recovery, jobcleanup
    s = state
    _interrupt(s, DB)
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    observed = recovery.inspect_resource(s.store, s.job, s.rid)
    assert observed["resuming"] and "preview_token" not in observed
    args = s.store, s.job.id, "owner", [s.rid], recovery.scope(s.store, s.job)
    preview = recovery.follow(*args)
    result = recovery.follow(*args, dry_run=False, preview_token=preview["preview_token"])
    assert result["steps"] == [dict(resource_id=s.rid, action="purge", removed=True)]
    assert not result["complete"] and s.rid not in result["remaining"]
    assert recovery.inspect_resource(s.store, s.job, s.rid)["state"] == "absent"


def test_helper_pins_actual_compose_members_before_apply(state, monkeypatch):
    from jwu.core import cleanup_recovery as recovery, jobcleanup
    s = state
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    args = s.store, s.job.id, "owner", [s.rid], recovery.scope(s.store, s.job)
    preview = recovery.follow(*args)
    assert preview["can_apply"] and len(preview["planned"][0]["preview"]["planned"]) == 17
    original = s.client.uses[DB]["created"]
    s.client.uses[DB]["created"] = "2026-12-27T13:08:12.200000000Z"
    result = recovery.follow(*args, dry_run=False, preview_token=preview["preview_token"])
    assert result["uncertain"] and result["blocked"] and not s.client.removals
    s.client.uses[DB]["created"] = original
    with pytest.raises(ValueError):
        recovery.follow(*args, dry_run=False, preview_token=preview["preview_token"])
    assert not s.client.removals


def test_partial_cleanup_requires_fresh_inventory_and_new_plan(state, monkeypatch):
    from jwu.core import cleanup_recovery as recovery, jobcleanup
    s = state
    monkeypatch.setattr(jobcleanup, "_run", s.client)
    args = s.store, s.job.id, "owner", [s.rid], recovery.scope(s.store, s.job)
    plan = recovery.follow(*args)
    other = recovery.follow(*args)
    s.client.on_remove = lambda kind, key: (1, "failure") if key == "b" * 64 else None
    partial = recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"])
    assert partial["uncertain"] and not partial["complete"] and partial["steps"]
    s.client.on_remove = None
    for original in (plan, other):
        with pytest.raises(ValueError):
            recovery.follow(*args, dry_run=False, preview_token=original["preview_token"])
    assert len(s.client.removals) == 2
    assert recovery.inspect_resource(s.store, s.job, s.rid)["resuming"]
    args = (*args[:-1], recovery.scope(s.store, s.job))
    new = recovery.follow(*args)
    assert recovery.follow(*args, dry_run=False, preview_token=new["preview_token"])["steps"][0]["removed"]


def apply(s, plan):
    return cp.purge(s.store, s.job.id, s.rid, runner=s.client, dry_run=False, preview_token=plan["preview_token"])


@pytest.mark.parametrize("legacy", [True, False])
def test_exact_removal_keeps_registry_and_base_images(state, legacy):
    s, c = state, state.client
    if not legacy:
        for row in c.d.rows.values():
            row["labels"][jobspace.LABEL] = str(s.job.uid)
    before = s.store.job_resources(s.job.id)
    plan = preview(s)
    assert plan["can_apply"] and "атомар" in plan["warning"] and not c.removals, plan["reason"]
    volumes = [x for x in plan["planned"] if x["kind"] == "volume"]
    assert len(volumes) == 11 and sum(v["anonymous"] for v in volumes) == 4
    assert "private fixture" not in str(plan) and str(s.root) not in str(plan)
    c.d.rows[DB]["mounts"].reverse()
    report = apply(s, plan)
    assert report["success"] and report["reconcile_required"] and not report["remaining"], report
    assert report["removed"] == plan["planned"] and not report["uncertain"] and not report["partial"]
    assert c.removals == [(x["kind"], x["ref"]) for x in plan["planned"]]
    assert not c.d.rows and not c.networks and not c.volumes and set(c.images) == {BASE}
    assert s.store.job_resources(s.job.id) == before and "private fixture" not in str(report)
    assert not apply(s, plan)["success"]


def test_no_probe_of_active_or_unassigned(stand_env):
    s = stand_env
    s.docker.calls.clear()
    with job_access.actor("owner", s.job.lifecycle_token):
        assert not cp.purge(s.store, s.job.id, s.rid, runner=s.docker)["can_apply"]
    close(s)
    with s.store.job_write():
        s.store.conn.execute("DELETE FROM job_assignments WHERE job_id=?", (s.job.uid,))
    with job_access.actor("owner", s.job.lifecycle_token):
        assert not cp.purge(s.store, s.job.id, s.rid, runner=s.docker)["can_apply"]
    assert not s.docker.calls


def test_only_closing_session_and_closed_generation(state):
    plan = preview(state)
    state.docker.calls.clear()
    for who, version in (("other", state.job.lifecycle_token), ("owner", "old"), ("owner", ""), ("", "")):
        with job_access.actor(who, version):
            assert not preview(state)["can_apply"] and apply(state, plan)["reason"]
    assert not state.docker.calls and not state.client.removals


def test_legacy_checkout_and_override_are_independently_bound(state, monkeypatch):
    s = state
    meta = dict(repo=str(s.root.parent / "repo"), branch="fixture", git_admin=str(s.root.parent / "admin"))
    with s.store.job_write():
        s.store.conn.execute("UPDATE job_resources SET kind='worktree',meta=? WHERE ref=?",
                             (json.dumps(dict(meta, relation="owned")), str(s.root)))
    checkout = SimpleNamespace(head="a" * 40, nodes=[1, 2], registration_meta=lambda: meta)

    def checked(root, repo, branch, runner):
        assert root == s.root and str(repo) == meta["repo"] and branch == "fixture"
        return checkout

    monkeypatch.setattr(jobspace, "_checked_worktree", checked)
    plan = preview(s)
    assert plan["can_apply"], plan["reason"]
    checkout.head = "b" * 40
    assert apply(s, plan)["reason"] and not s.client.removals


@pytest.mark.parametrize("case", ["valid", "unlabelled", "legacy", "too-early", "no-record", "wrong-root", "foreign", "changed",
                                  "other-project", "bind", "public", "hardlink", "late", "symlink", "late-reg"])
def test_private_override_is_input_only(state, monkeypatch, case):
    from datetime import datetime, timedelta, timezone
    from jwu.core import path_purge
    s = state
    base = s.root.parent / "temp"
    legacy = case in ("legacy", "too-early", "late-reg")
    folder = base / (s.client.project + "-run" if legacy else "arbitrary-run")
    folder.mkdir(parents=True, mode=0o700)
    external = folder / "extra.yaml"
    external.write_text("services: {}")
    external.chmod(0o600)
    monkeypatch.setattr(path_purge, "_roots", lambda: () if case == "wrong-root" else (base,))
    meta = dict(repo=str(s.root.parent / "repo"), branch="fixture", git_admin=str(s.root.parent / "admin"))
    checkout = SimpleNamespace(head="a" * 40, nodes=[1, 2], registration_meta=lambda: meta)
    monkeypatch.setattr(jobspace, "_checked_worktree", lambda *a: checkout)
    if case == "public":
        external.chmod(0o644)
    if case == "hardlink":
        (folder / "copy").hardlink_to(external)
    if case == "symlink":
        link = folder / "link.yaml"
        link.symlink_to(external)
        external = link
    with s.store.job_write():
        s.store.conn.execute("UPDATE job_resources SET kind='worktree',meta=? WHERE ref=?",
                             (json.dumps(dict(meta, relation="owned")), str(s.root)))
        if case == "late-reg" or (case != "late" and not legacy):
            when = datetime.now(timezone.utc) + timedelta(seconds=1)
            s.store.conn.execute("UPDATE job_resources SET created_at=? WHERE id=?", (when.isoformat(), s.rid))
        if case != "no-record":
            s.store._insert_job_record(s.job.id, f"Evidence: {folder}/test.log")
    for row in s.docker.rows.values():
        if case != "unlabelled" and not legacy:
            row["labels"][jobspace.LABEL] = str(s.job.uid)
        row["labels"][cs._FILES] = f"{s.root}/compose.yml,{external}"
    if legacy:
        created = datetime.fromtimestamp(external.stat().st_ctime, timezone.utc)
        with s.store.job_write():
            s.store._insert_job_record(s.job.id, "closed", kind="summary")
        for cid, row in s.docker.rows.items():
            row["created"] = (created + timedelta(microseconds=-1000 if case == "too-early" else 1)).isoformat()
            s.client.uses[cid]["created"] = row["created"]
        for volume in s.client.volumes.values():
            volume["created"] = created.isoformat()
    if case == "foreign":
        with job_access.actor("", ""):
            s.store.add_job_resource(s.store.create_job("peer").id, "path", str(folder), {"relation":"owned"})
    if case == "other-project":
        s.client.other()["labels"][cs._FILES] = str(external)
    if case == "bind":
        s.docker.rows[DB]["mounts"].append({"Type":"bind", "Source":str(folder)})
    plan = preview(s)
    if case in ("valid", "changed", "legacy"):
        assert plan["can_apply"], plan["reason"]
        if case == "changed":
            external.write_text("different")
        assert apply(s, plan)["success"] == (case != "changed")
    else:
        assert not plan["can_apply"]
    assert bool(s.client.removals) == (case in ("valid", "legacy"))
    assert external.exists() and not any(r["ref"] == str(folder) for r in s.store.job_resources(s.job.id))


def test_last_volume_identity_check_after_consumer_scan(state):
    s, c = state, state.client
    plan = preview(s)
    target = next(x["ref"] for x in plan["planned"] if x["kind"] == "volume")

    def swap(cmd):
        if cmd[3:7] == ["volume", "inspect", "--format", cp._VOLUME] and cmd[7:] == [target]:
            c.volumes[target]["created"] = "2026-12-27T13:08:15Z"
        return c(cmd)

    report = cp.purge(s.store, s.job.id, s.rid, runner=swap, dry_run=False, preview_token=plan["preview_token"])
    assert report["partial"] and report["reason"] and report["remaining"][0]["ref"] == target
    assert not any(kind == "volume" for kind, _ in c.removals)


@pytest.mark.parametrize("case", [
    "daemon", "socket", "endpoint", "registration", "active", "auto", "config", "mixed", "network",
    "volume", "external", "anonymous", "reused", "explicit", "undeclared", "driver",
    "shared", "configured", "bind", "foreign-image", "other-tag", "digest", "base", "orphan", "unlabelled",
    "container-reg", "volume-reg", "network-reg", "image-reg", "image-name-reg", "compose-reg",
])
def test_unproven_ownership_fails_closed(state, case):
    s, c = state, state.client
    d, obj = c.d, c.d.rows[DB]
    if case == "daemon":
        d.daemon = "replacement"
    elif case == "socket":
        d.socket = [9, 8, 7]
    elif case == "endpoint":
        d.endpoint = "unix:///other.sock"
    elif case == "registration":
        s.rid += 1
    elif case == "active":
        obj.update(status="running", running=True)
    elif case == "auto":
        c.uses[DB]["auto"] = True
    elif case == "config":
        s.override.unlink()
    elif case == "mixed":
        obj["labels"][jobspace.LABEL] = "other"
    elif case == "network":
        c.networks[d.net_id]["peers"].append("e" * 64)
    elif case == "volume":
        c.volumes[d.volume]["labels"][cs._PROJECT] = "foreign"
    elif case == "external":
        c.volumes[d.volume]["labels"].clear()
    elif case == "anonymous":
        c.volumes[ANON]["anonymous"] = False
    elif case == "reused":
        c.volumes[ANON]["created"] = "2026-12-20T12:01:01Z"
    elif case == "explicit":
        obj["binds"] = [ANON + ":/data"]
    elif case == "undeclared":
        c.uses[DB]["declared"] = {}
    elif case == "driver":
        c.volumes[ANON]["custom"] = True
    elif case == "shared":
        c.other()["mounts"] = deepcopy(obj["mounts"])
    elif case == "configured":
        c.other()["configured"] = [dict(Type="volume", Source=d.volume)]
    elif case == "bind":
        c.other()["binds"] = [c.volumes[ANON]["path"] + ":/data"]
    elif case == "foreign-image":
        c.uses[c.other()["id"]]["image"] = OWN
    elif case == "other-tag":
        c.images[OWN]["tags"].append("shared:latest")
    elif case == "unlabelled":
        c.images[OWN]["labels"].clear()
    elif case == "digest":
        c.images[OWN]["digests"] = ["other@" + OWN]
    elif case == "base":
        c.images[BASE]["labels"] = dict(c.images[OWN]["labels"])
    elif case == "orphan":
        c.volumes["extra"] = dict(c.volumes[d.volume], id="extra")
    else:
        kind = case.partition("-")[0]
        ref = {"container": DB[:12], "volume": ANON, "network": d.net, "compose": c.project,
               "image": "docker.io/library/" + c.repo if case == "image-name-reg" else OWN[7:19]}[kind]
        with Store(s.store.path, s.store.create_workspace("private").id) as peer, job_access.actor("", ""):
            jobspace.register_resource(peer, peer.create_job("other").id, kind, ref, relation="attached")
    plan = preview(s)
    assert plan["reason"] and not plan["can_apply"] and not plan["preview_token"] and not c.removals


@pytest.mark.parametrize("case", ["expiry", "token", "instructions", "replaced", "config", "consumer", "image"])
def test_changed_snapshot_or_expired_token_never_starts(state, case, monkeypatch):
    s, c = state, state.client
    plan = preview(s)
    assert plan["can_apply"]
    if case == "expiry":
        monkeypatch.setattr(cp.time, "time", lambda: plan["expires_at"])
    elif case == "token":
        plan["preview_token"] = "0" * 64
    elif case == "instructions":
        cleanup_instructions.update(s.store, "keep", "", dashboard_admin=True)
    elif case == "replaced":
        c.volumes[c.d.volume]["created"] = "2026-12-27T13:08:13Z"
    elif case == "config":
        s.override.write_text("changed")
    elif case == "consumer":
        c.other()["binds"] = [ANON + ":/data"]
    elif case == "image":
        c.images[OWN]["digests"] = []
    assert apply(s, plan)["reason"] and not c.removals


@pytest.mark.parametrize("case", ["timeout", "error", "still-present", "consumer", "socket", "replaced", "reappears"])
def test_partial_result_stops_at_first_uncertainty(state, case):
    s, c = state, state.client
    plan = preview(s)
    first, second = [x["ref"] for x in plan["planned"] if x["kind"] == "volume"][:2]
    saved = deepcopy(c.volumes[first])

    def change(kind, ref):
        if kind != "volume" or ref != first:
            return
        if case == "timeout":
            raise subprocess.TimeoutExpired(["synthetic"], 1)
        if case == "error":
            return 1, "private fixture"
        if case == "still-present":
            return 0, "private fixture"
        if case == "socket":
            c.d.socket = [6, 7, 8]
        if case == "consumer":
            c.uses["e" * 64] = dict(c.uses["c" * 64], id="e" * 64)
            c.d.rows["e" * 64] = dict(id="e" * 64, labels={}, name="/foreign", mode="bridge", nets={},
                                       mounts=[], binds=[second + ":/data"], configured=None, links=None,
                                       ipc="", pid="", **{"from": None})
        if case == "replaced":
            c.volumes[second]["config"] = "replacement"
        if case == "reappears":
            def on_scan():
                c.volumes[first] = saved
            c.d.on_scan = on_scan

    c.on_remove = change
    result = apply(s, plan)
    assert result["partial"] and not result["success"] and result["reason"] and not result["reconcile_required"]
    assert c.removals[-1] == ("volume", first) and second in c.volumes and c.networks
    assert result["uncertain"] and result["removed"] + result["remaining"] == plan["planned"]
    assert "private fixture" not in str(result)


class Crash(BaseException):
    """Simulate loss of the caller after Docker committed but before Jwu could checkpoint."""


def _interrupt(s, ref):
    plan = preview(s)
    assert plan["can_apply"], plan["reason"]
    assert not cp.has_manifest(s.store, s.job.id, s.rid)

    def crash(kind, key):
        assert not s.store.conn.in_transaction
        if key == ref:
            with Store(s.store.path, s.store.workspace_id) as other:
                assert cp.has_manifest(other, s.job.id, s.rid)
                raw = other.get_meta(cp._key(other, s.job.uid, s.rid))
                assert all(text not in raw for text in (
                    s.job.lifecycle_token, str(s.root), str(s.override), s.client.d.endpoint, "private fixture",
                    "postgres:17", "Mounts", "declared", "labels", "/var/lib/docker", "owner",
                ))
                assert ANON in raw and OWN in raw and DB in raw
            del s.client.objects[kind][key]
            raise Crash

    s.client.on_remove = crash
    with pytest.raises(Crash):
        apply(s, plan)
    s.client.on_remove = None
    return plan


def _reconcile(s, **kwargs):
    return resource_inventory.reconcile(s.store, s.job.id, [s.rid], runner=s.client, **kwargs)


@pytest.mark.parametrize("service", [DB, "b" * 64])
def test_resume_with_different_service_overrides(state, service):
    extra = state.override.with_name("extra.yml")
    extra.write_text("service override")
    state.docker.rows[service]["labels"][cs._FILES] += "," + str(extra)
    _interrupt(state, DB)
    plan = preview(state)
    assert plan["can_apply"] and plan["resuming"], plan
    if service != DB:
        extra.write_text("changed after interruption")
        assert not preview(state)["can_apply"]
        assert not apply(state, plan)["success"] and state.client.removals == [("container", DB)]
    else:
        assert apply(state, plan)["success"]


@pytest.mark.parametrize("version", [1, 2, 3])
def test_resume_project_in_another_chat(state, version):
    _interrupt(state, DB)
    key = cp._key(state.store, state.job.uid, state.rid)
    saved = json.loads(state.store.get_meta(key))
    saved.pop("checksum")
    if version == 1:
        saved.pop("configs")
    saved["version"] = version
    if version < 3:
        row = next(r for r in state.store.job_resources(state.job.id) if r["id"] == state.rid)
        saved["binding"] = cp._binding(state.store, state.job, row, legacy=True)
    saved["checksum"] = cp.jobcleanup._hash(saved)
    state.store.set_meta(key, json.dumps(saved))
    state.store.reopen_job(state.job.id, session="new", lifecycle_token=state.job.lifecycle_token, assign_current=True)
    with job_access.actor("new", state.job.lifecycle_token):
        assert apply(state, preview(state))["success"]
    assert state.client.removals.count(("container", DB)) == 1


@pytest.mark.parametrize("lost", [DB, "c" * 64, ANON, OWN, "1" * 64])
def test_restart_resumes_exact_remainder_without_original_consumers(state, lost):
    s = state
    original = _interrupt(s, lost)
    attempted = list(s.client.removals)
    with Store(s.store.path, s.store.workspace_id) as reopened:
        s = SimpleNamespace(**{**vars(s), "store": reopened})
        with job_access.actor("other", s.job.lifecycle_token):
            report = cp.inventory(reopened, s.job.id, s.rid, runner=s.client)
            assert report["complete"] and report["resuming"] and "preview_token" not in report, report
            assert not preview(s)["can_apply"]
        assert not apply(s, original)["success"] and s.client.removals == attempted
        assert not _reconcile(s)["can_apply"]
        plan = preview(s)
        assert plan["can_apply"] and plan["resuming"], plan["reason"]
        assert plan["planned"] == report["planned"] == original["planned"][len(attempted):]
        if lost in (DB, "c" * 64):
            assert {v["ref"] for v in plan["planned"] if v.get("anonymous")} == {
                ANON, "7" * 64, "8" * 64, "9" * 64,
            }
        done = apply(s, plan)
        assert done["success"] and not done["remaining"], done["reason"]
        assert s.client.removals == [(i["kind"], i["ref"]) for i in original["planned"]]
        assert not s.client.volumes and set(s.client.images) == {BASE}
        proof = _reconcile(s)
        assert proof["can_apply"] and proof["planned"][0]["manifest_digest"], proof
        assert _reconcile(s, apply=True, preview_token=proof["preview_token"])["removed"]


def test_reconcile_cannot_hide_an_unlabelled_survivor_or_replacement(state):
    s, c = state, state.client
    _interrupt(s, DB)
    original = c.volumes[ANON]
    for objects in c.objects.values():
        objects.clear()
    c.volumes[ANON] = original
    assert not _reconcile(s)["can_apply"] and not _reconcile(s, owner=True, verify_host=True)["can_apply"]
    del c.volumes[ANON]
    proof = _reconcile(s)
    assert proof["can_apply"] and preview(s)["needs_reconcile"]
    c.volumes[ANON] = dict(original, created="2027-01-01T00:00:00Z")
    with pytest.raises(jobspace.JobSpaceError):
        _reconcile(s, apply=True, preview_token=proof["preview_token"])
    assert not preview(s)["can_apply"] and s.rid in {r["id"] for r in s.store.job_resources(s.job.id)}


@pytest.mark.parametrize("case", ["tampered", "invalid", "new-peer", "foreign", "changed", "socket", "recreated",
                                  "config", "registration", "generation"])
def test_recovery_rejects_unknown_or_changed_objects(state, case):
    s, c = state, state.client
    _interrupt(s, ANON if case == "recreated" else DB)
    attempted = list(c.removals)
    key = cp._key(s.store, s.job.uid, s.rid)
    if case == "tampered":
        saved = json.loads(s.store.get_meta(key))
        del saved["members"]["volume"][ANON]
        s.store.set_meta(key, json.dumps(saved))
    elif case == "invalid":
        s.store.set_meta(key, "private fixture")
    elif case == "new-peer":
        c.other()["labels"] = dict(c.d.rows["c" * 64]["labels"])
    elif case == "foreign":
        c.other()["binds"] = [ANON + ":/shared"]
    elif case == "changed":
        c.volumes[ANON]["created"] = "2027-01-01T00:00:00Z"
    elif case == "socket":
        c.d.socket = [4, 5, 6]
    elif case == "config":
        s.override.write_text("changed since original preview")
    elif case == "registration":
        with s.store.job_write():
            s.store.conn.execute("UPDATE job_resources SET created_at='new' WHERE id=?", (s.rid,))
    elif case == "generation":
        with s.store.job_write():
            s.store.conn.execute("UPDATE jobs SET lifecycle_token='new' WHERE id=?", (s.job.uid,))
        with job_access.actor("owner", "new"):
            assert not preview(s)["can_apply"]
    elif case == "recreated":
        # Recreate an already checkpointed identity with the very same second-resolution metadata.
        name = "7" * 64
        c.volumes[name] = dict(id=name, path=f"/var/lib/docker/volumes/{name}/_data", labels={},
                               driver="local", scope="local", custom=False, created=WHEN, anonymous=True, config="hash")
    report = preview(s)
    assert not report["can_apply"] and not report["preview_token"] and "private fixture" not in str(report)
    assert not _reconcile(s)["can_apply"] and c.removals == attempted


def test_crash_after_last_rm_needs_only_reconciliation(state):
    _interrupt(state, state.docker.net_id)
    assert preview(state)["needs_reconcile"] and not preview(state)["can_apply"]
    assert _reconcile(state)["can_apply"]


def test_unlabelled_volume_reappearing_during_label_probe_keeps_registration(state):
    s = state
    volume = deepcopy(s.client.volumes[ANON])
    _interrupt(s, s.docker.net_id)
    proof = _reconcile(s)
    assert proof["can_apply"]

    def replace(cmd):
        if cmd[3:5] == ["volume", "ls"] and "--filter" in cmd:
            s.client.volumes[ANON] = volume
        return s.client(cmd)

    with pytest.raises(jobspace.JobSpaceError):
        resource_inventory.reconcile(s.store, s.job.id, [s.rid], runner=replace, apply=True,
                                     preview_token=proof["preview_token"])
    assert any(r["id"] == s.rid for r in s.store.job_resources(s.job.id))


def test_cannot_start_without_committing_manifest_or_with_concurrent_remover(state):
    s = state
    plan = preview(s)
    with cp._exclusive(s.store):
        assert apply(s, plan)["reason"] and not s.client.removals
    with s.store.job_write():
        s.store.conn.execute("CREATE TRIGGER no_manifest BEFORE INSERT ON meta "
                             "BEGIN SELECT RAISE(ABORT, 'private fixture'); END")
    assert apply(s, plan)["reason"] and not s.client.removals
    assert not cp.has_manifest(s.store, s.job.id, s.rid)
