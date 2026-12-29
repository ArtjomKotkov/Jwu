"""Synthetic checkouts, local SQLite and fake Docker."""
from contextlib import contextmanager
import json
from pathlib import Path

import pytest

from jwu.core import checkout_recovery, gitops, jobcleanup, jobremoval, jobspace, resource_inventory
from jwu.core.store import JobWorktreeConflict, Store
from tests.test_job_worktree_remove import checkout as checkout
from tests.test_jobcleanup import Docker


@pytest.fixture
def registered(tmp_path):
    root = tmp_path.resolve()
    repo, tree = root / "repo", root / "checkout"
    admin = repo / ".git/worktrees/checkout"
    tree.mkdir()
    admin.mkdir(parents=True)
    (tree / ".git").write_text(f"gitdir: {admin}\n")
    (admin / "gitdir").write_text(f"{tree / '.git'}\n")
    with Store(root / "state.sqlite") as store:
        with store.job_write():
            job = store.create_assigned_job("test", "owner", "test")
            store._insert_job_resource(job.uid, "worktree", str(tree), {
                "branch": "topic", "repo": str(repo), "git_admin": str(admin), "relation": "owned",
            })
        yield store, job, store.job_worktree(job.id)


def test_closed_checkout_with_independent_path_after_compose_reconciliation(registered, monkeypatch):
    store, job, res = registered
    path = Path(res["ref"]).with_name("checkout-cache")
    path.write_text("preserve")
    rid = store.add_job_resource(job.id, "path", str(path), {"relation": "owned"}, session="owner")
    docker = Docker()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
    project = jobspace.compose_project(job.uid)
    compose = store.add_job_resource(job.id, "compose", project, {
        "relation": "owned", "docker": [docker.endpoint, docker.daemon, docker.socket],
    }, session="owner")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)

    def target():
        return store.job_worktree_removal_target(job.id, res["id"], res["ref"])

    def probe(cmd):
        assert not store.conn.in_transaction
        if cmd[4:5] == ["ls"]:
            assert cmd[-1] == f"label=com.docker.compose.project={project}"
            return 0, volume if cmd[3] == "volume" else ""
        return docker(cmd)

    volume = "data"
    with pytest.raises(JobWorktreeConflict, match=rf"compose #{compose}.*тома.*job reconcile") as exc:
        target()
    assert f"path #{rid}" not in str(exc.value)
    assert not resource_inventory.reconcile(store, job.id, [compose], runner=probe, owner=True)["can_apply"]
    volume = ""
    plan = resource_inventory.reconcile(store, job.id, [compose], runner=probe, owner=True)
    with pytest.raises(JobWorktreeConflict, match="compose"):
        target()  # A preview is not a retirement.
    resource_inventory.reconcile(store, job.id, [compose], runner=probe, owner=True,
                                 apply=True, preview_token=plan["preview_token"])
    with store.worktree_write():
        assert target().resource == res
        jobremoval.check_registry(store, res)
    assert path.read_text() == "preserve"
    assert {r["id"] for r in store.job_resources(job.id)} == {res["id"], rid}


def test_closed_copy_removal_preserves_separate_materials_and_registration(checkout):
    store, _, _, job, tree, _, _ = checkout
    materials = Path(tree["ref"]).with_name("materials")
    materials.mkdir()
    evidence = materials / "evidence.txt"
    evidence.write_text("keep")
    rid = store.add_job_resource(job.id, "path", str(materials), {"relation": "owned"}, session="owner")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    args = store, job.id, tree["id"], store.get_job(job.id).lifecycle_token
    plan = checkout_recovery.remove_closed(*args)
    assert not plan["local_losses"]
    result = checkout_recovery.remove_closed(*args, preview_token=plan["preview_token"])
    assert result["resource_retired"] and not result["branch_deleted"]
    assert not Path(tree["ref"]).exists() and evidence.read_text() == "keep"
    assert [r["id"] for r in store.job_resources(job.id)] == [rid]


@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("position", ["parent", "equal", "nested", "case"])
def test_path_rechecked_against_both_removal_roots(registered, admin, position):
    store, job, res = registered
    root = Path(res["meta"]["git_admin"] if admin else res["ref"])
    conflict = {"parent": root.parent, "equal": root, "nested": root / "data",
                "case": root.with_name(root.name.swapcase()) / "data"}[position]
    rid = store.add_job_resource(job.id, "path", str(root.with_name("separate")),
                                 {"relation": "owned"}, session="owner")
    jobremoval.check_dependencies(store, job, res)
    jobremoval.check_registry(store, res)
    with store.conn:
        store.conn.execute("UPDATE job_resources SET ref=? WHERE id=?", (str(conflict), rid))
    with pytest.raises(jobremoval.Keep, match=rf"path #{rid}.*пересекается"):
        jobremoval.check_dependencies(store, job, res)
    with pytest.raises(jobremoval.Keep, match=("Git admin" if admin else "рабочая копия") + ".*пересекается"):
        jobremoval.check_registry(store, res)


@pytest.mark.parametrize("kind,meta", [
    ("path", {}), ("path", {"relation": "attached"}), ("compose", {}), ("container", {}),
    ("volume", {"relation": "owned"}), ("new-kind", {"relation": "owned"}),
])
def test_unverified_resource_still_blocks(registered, kind, meta):
    store, job, res = registered
    rid = store.add_job_resource(job.id, kind, str(Path(res["ref"]).with_name("other")), meta, session="owner")
    with pytest.raises(jobremoval.Keep, match=rf"неподтверждёнными связями.*{kind} #{rid}"):
        jobremoval.check_dependencies(store, job, res)


def test_separate_path_replaced_by_alias_is_not_independent(registered):
    store, job, res = registered
    alias = Path(res["ref"]).with_name("alias")
    store.add_job_resource(job.id, "path", str(alias), {"relation": "owned"}, session="owner")
    jobremoval.check_dependencies(store, job, res)
    alias.symlink_to(res["meta"]["git_admin"])
    with pytest.raises(jobremoval.Keep, match="симлинков"):
        jobremoval.check_dependencies(store, job, res)
    with pytest.raises(jobremoval.Keep, match="историческая запись"):
        jobremoval.check_registry(store, res)


def test_separate_report_does_not_hide_foreign_claim_or_reservation(registered):
    store, job, res = registered
    root = Path(res["ref"])
    with store.job_write():
        store._insert_job_resource(job.uid, "report", str(root.with_name("report")),
                                   {"relation": "owned", "purpose": "test"})
    jobremoval.check_dependencies(store, job, res)
    jobremoval.check_registry(store, res)
    other = store.create_job("OTHER")
    foreign = Path(res["meta"]["git_admin"]) / "private"
    store.add_job_resource(other.id, "path", str(foreign))
    with pytest.raises(jobremoval.Keep, match="Git admin.*пересекается") as exc:
        jobremoval.check_registry(store, res)
    assert str(foreign) not in str(exc.value)
    with store.conn:
        store.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, ?, ?, ?)",
                           (job.uid, str(root.with_name("pending")), res["meta"]["repo"], "next"))
    with pytest.raises(jobremoval.Keep, match="резервация"):
        jobremoval.check_dependencies(store, job, res)


def test_previous_owner_still_blocks(registered):
    store, job, res = registered
    prior = store.create_job("PRIOR")
    store.add_job_resource(prior.id, "volume", "data", {"relation": "owned"})
    inherited = {**res, "meta": {**res["meta"], "previous_jobs": [prior.uid]}}
    with pytest.raises(jobremoval.Keep, match=f"прежнего владельца копии .*№{prior.id}"):
        jobremoval.check_dependencies(store, job, inherited)


def test_keep_unverified_external_path_and_release_independent_checkout(checkout):
    from jwu.core import closed_cleanup, job_access
    store, repo, _, job, tree, _, _ = checkout
    private = repo.parent / "evidence"
    private.mkdir(mode=0o700)
    log = private / "keep"
    log.write_text("test evidence")
    rid = store.add_job_resource(job.id, "path", str(private), {"relation":"owned"}, session="owner")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    job = store.get_job(job.id)
    peer = next(r for r in store.job_resources(job.id) if r["id"] == rid)
    assert not closed_cleanup.candidates([tree], missing=[peer])
    with job_access.actor("owner", job.lifecycle_token):
        args = store, job.id, "owner"
        proposal = closed_cleanup.cleanup(*args, resource_id=tree["id"])
        assert proposal["can_apply"] and proposal["action"] == "purge"
        result = closed_cleanup.cleanup(*args, dry_run=False,
                                        **{k:proposal[k] for k in ("resource_id", "action", "preview_token")})
        assert result["removed"] and not result["complete"] and result["remaining"] == [rid]
    assert log.read_text() == "test evidence" and not Path(tree["ref"]).exists()


@pytest.mark.parametrize("case", ["attached", "inside", "admin", "parent"])
def test_related_or_attached_path_keeps_checkout(registered, case):
    from jwu.core import closed_cleanup
    _, _, tree = registered
    root = Path(tree["ref"])
    target = dict(inside=root / "data", admin=Path(tree["meta"]["git_admin"]) / "log",
                  parent=root.parent, attached=root.parent / "peer")[case]
    path = dict(id=501, kind="path", ref=str(target), meta={"relation":"attached" if case=="attached" else "owned"})
    assert tree not in closed_cleanup.candidates([tree, path])


@pytest.mark.parametrize("case", ["absent", "network", "container", "renamed", "port", "daemon", "changed"])
def test_inherited_closed_checkout_checks_stand_without_touching_previous_job(checkout, monkeypatch, case):
    from jwu.core import closed_cleanup, job_access
    store, _, _, job, tree, _, _ = checkout
    prior = store.create_job("APP-1")
    docker = Docker()
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda _: docker.socket)
    host = [docker.endpoint, docker.daemon, [4, 5, 6]]
    data = {"relation": "owned", "docker": host}
    store.add_job_resource(prior.id, "container", "demo", {**data, "container_id": docker.peer_id})
    store.add_job_resource(prior.id, "network", "demo-net", data)
    store.add_job_resource(prior.id, "port", "41234", {"name": "app", "relation": "owned"})
    with store.job_write():
        original = store.job_worktree(job.id)["meta"]
        store.conn.execute("INSERT INTO job_resources(workspace_id,job_id,kind,ref,meta,created_at,removed_at) "
                           "VALUES(?,?,?,?,?,?,?)", (store.workspace_id, prior.uid, "worktree", tree["ref"],
                                                     json.dumps(original), prior.created_at, job.created_at))
        store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?",
                           (json.dumps(dict(original, previous_jobs=[prior.uid])), tree["id"]))
    store.close_job(prior.id, lifecycle_token=prior.lifecycle_token)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    saved = store.job_resources(prior.id)
    def run(cmd):
        assert not store.conn.in_transaction
        if "--format" in cmd and "ls" in cmd:
            if cmd[3] == case:
                return 0, "b" * 64 + (" demo" if case == "container" else " demo-net")
            if case == "renamed" and cmd[3] == "container":
                return 0, docker.peer_id + " renamed"
            return 0, ""
        return docker(cmd)
    monkeypatch.setattr(jobcleanup, "_run", run)
    held = set()
    @contextmanager
    def hold(ref):
        assert not held
        held.add(ref)
        try:
            yield
        finally:
            held.remove(ref)
    monkeypatch.setattr(jobcleanup, "_hold_free_port", hold)
    remove = gitops.linked_worktree.remove_registered
    def checked_remove(*args, **kwargs):
        assert held == {"41234"}
        return remove(*args, **kwargs)
    monkeypatch.setattr(gitops.linked_worktree, "remove_registered", checked_remove)
    if case == "port":
        docker.bind(41234)
    if case == "daemon":
        docker.daemon = "another-daemon"
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        def step(**kw):
            return closed_cleanup.cleanup(store, job.id, "owner", **kw)
        if case in ("absent", "changed"):
            plan = step()
            assert plan["can_apply"]
            if case == "changed":
                docker.bind(41234)
                with pytest.raises(gitops.GitOpError, match="порт прежнего"):
                    step(dry_run=False, action="purge", resource_id=tree["id"], preview_token=plan["preview_token"])
            else:
                assert step(dry_run=False, action="purge", resource_id=tree["id"],
                            preview_token=plan["preview_token"])["complete"]
        else:
            with pytest.raises(gitops.GitOpError, match="прежнего"):
                step()
    assert not held and Path(tree["ref"]).exists() == (case != "absent")
    assert store.job_resources(prior.id) == saved


def test_inherited_checkout_leaves_previous_owners_report_intact(checkout):
    store, _, _, job, tree, _, _ = checkout
    prior = store.create_job("PRIOR")
    report = Path(tree["ref"]).with_name("prior-report")
    report.mkdir()
    (report / "test.log").write_text("passed")
    with store.job_write():
        rid = store._insert_job_resource(prior.uid, "report", str(report), {"relation": "owned", "purpose": "test"})
        meta = {**store.job_worktree(job.id)["meta"], "previous_jobs": [prior.uid]}
        store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?", (json.dumps(meta), tree["id"]))
    store.close_job(prior.id, lifecycle_token=prior.lifecycle_token)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    args = store, job.id, tree["id"], store.get_job(job.id).lifecycle_token
    preview = checkout_recovery.remove_closed(*args)
    assert checkout_recovery.remove_closed(*args, preview_token=preview["preview_token"])["resource_retired"]
    assert [r["id"] for r in store.job_resources(prior.id)] == [rid]
    assert (report / "test.log").read_text() == "passed"


@pytest.mark.parametrize("case", ["nested", "admin", "attached", "worker", "port"])
def test_previous_owner_dependencies_still_checked(registered, case):
    store, job, res = registered
    prior = store.create_job("PRIOR")
    inherited = {**res, "meta": {**res["meta"], "previous_jobs": [prior.uid]}}
    root = Path(res["ref"])
    report = {"nested": root / "report", "admin": Path(res["meta"]["git_admin"]) / "report"}.get(
        case, root.with_name("report"))
    with store.job_write():
        store._insert_job_resource(prior.uid, "report", str(report),
                                   {"relation": "attached" if case == "attached" else "owned"})
    if case == "worker":
        store.set_workspace_meta("worker:demo", json.dumps({"jobs": [prior.id]}))
    if case == "port":
        store.add_job_resource(prior.id, "port", "41234", {"relation": "owned", "name": "app"})
    with pytest.raises(jobremoval.Keep, match="прежнего владельца"):
        jobremoval.check_dependencies(store, job, inherited)


@pytest.mark.parametrize("when", ["before-preview", "after-preview", "after-reservation"])
def test_pending_worker_prevents_removal_even_after_preview(checkout, monkeypatch, when):
    store, _, _, job, tree, _, _ = checkout
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    args = store, job.id, tree["id"], store.get_job(job.id).lifecycle_token
    token = "" if when == "before-preview" else checkout_recovery.remove_closed(*args)["preview_token"]

    def launch():
        store.set_workspace_meta("worker:demo", json.dumps({"state": "running", "jobs": [job.id],
                                                            "job_tokens": {str(job.id): job.lifecycle_token}}))

    if when == "after-reservation":
        reserve = store.reserve_worktree_removal

        def race(*args, **kwargs):
            attempt = reserve(*args, **kwargs)
            launch()
            return attempt

        monkeypatch.setattr(store, "reserve_worktree_removal", race)
    else:
        launch()
    monkeypatch.setattr(gitops.linked_worktree, "remove_registered", lambda *a, **kw: pytest.fail("unsafe removal"))
    with pytest.raises(gitops.GitOpError, match="воркера"):
        checkout_recovery.remove_closed(*args, preview_token=token)
    assert Path(tree["ref"]).is_dir() and store.job_worktree(job.id)["id"] == tree["id"]
    assert not store.conn.execute("SELECT 1 FROM worktree_removals").fetchone()


def test_reconcile_missing_child_first_then_remove_closed_copy(checkout):
    store, _, _, job, tree, _, _ = checkout
    root = Path(tree["ref"])
    child = root / "gone"
    rid = store.add_job_resource(job.id, "path", str(child), {"relation": "owned"}, session="owner")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    args = store, job.id, tree["id"], store.get_job(job.id).lifecycle_token
    plan = resource_inventory.reconcile(store, job.id, [rid], owner=True)
    assert plan["can_apply"] and plan["planned"][0]["action"] == "unregister"
    with pytest.raises(gitops.GitOpError, match="пересекается"):
        checkout_recovery.remove_closed(*args)
    child.write_text("preserve")
    with pytest.raises(jobspace.JobSpaceError):
        resource_inventory.reconcile(store, job.id, [rid], owner=True, apply=True, preview_token=plan["preview_token"])
    assert child.read_text() == "preserve" and len(store.job_resources(job.id)) == 2
    child.unlink()
    fresh = resource_inventory.reconcile(store, job.id, [rid], owner=True)
    resource_inventory.reconcile(store, job.id, [rid], owner=True, apply=True, preview_token=fresh["preview_token"])
    assert root.is_dir() and [r["id"] for r in store.job_resources(job.id)] == [tree["id"]]
    preview = checkout_recovery.remove_closed(*args)
    assert checkout_recovery.remove_closed(*args, preview_token=preview["preview_token"])["resource_retired"]


@pytest.mark.parametrize("case", ["foreign", "attached", "legacy", "attached-tree", "no-admin", "admin", "gitfile",
                                  "shared", "reserved", "removing", "alias", "present"])
def test_missing_child_exception_does_not_hide_other_claims(registered, case):
    store, job, res = registered
    root = Path(res["ref"])
    peer = store.create_job("OTHER")
    path = {"admin": Path(res["meta"]["git_admin"]) / "gone", "gitfile": root / ".git"}.get(case, root / "gone")
    owner = peer if case == "foreign" else job
    meta = {} if case == "legacy" else {"relation": "attached" if case == "attached" else "owned"}
    rid = store.add_job_resource(owner.id, "path", str(path), meta, session="owner")
    if case == "present":
        path.touch()
    if case == "alias":
        path.symlink_to(root / "missing")
    if case == "shared":
        store.add_job_resource(peer.id, "path", str(path / "shared"), {"relation": "attached"})
    with store.conn:
        if case in {"attached-tree", "no-admin"}:
            updated = dict(res["meta"])
            if case == "no-admin":
                del updated["git_admin"]
            else:
                updated["relation"] = "attached"
            store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?",
                               (json.dumps(updated), res["id"]))
        if case == "reserved":
            store.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, ?, ?, ?)",
                               (peer.uid, str(root), res["meta"]["repo"], "other"))
        if case == "removing":
            store.conn.execute("INSERT INTO worktree_removals VALUES (?, ?, ?, ?, ?, ?, ?)",
                               (str(root), "attempt", res["meta"]["repo"], res["meta"]["git_admin"],
                                "topic", "a" * 40, "now"))
    refused = resource_inventory.reconcile(store, owner.id, [rid], owner=True, confirm_owned=case == "legacy")
    assert not refused["can_apply"] and not refused["planned"]
    assert rid in {r["id"] for r in store.job_resources(owner.id)}
