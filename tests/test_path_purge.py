"""Only synthetic directories, Docker replies and lsof results."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jwu.core import (bounded_process, cleanup_instructions, job_access, jobcleanup, jobremoval,
                      jobspace, path_purge, resource_inventory)
from jwu.core.store import Store
from tests.test_jobcleanup import Docker


@pytest.fixture
def state(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "work/.tmp-work"
    root.mkdir(parents=True)
    docker = Docker()
    monkeypatch.setattr(path_purge, "_roots", lambda: (root,))
    monkeypatch.setattr(jobcleanup, "_socket_identity", lambda endpoint: docker.socket)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
    monkeypatch.delenv("DOCKER_HOST", raising=False)

    def idle(cmd, **kwargs):
        assert cmd[0] == "lsof" and Path(cmd[-1]).parent == root
        return 1, b"", b""

    monkeypatch.setattr(bounded_process, "run", idle)
    with Store(tmp_path / "fixture.db") as store:
        with store.job_write():
            store.conn.execute("UPDATE sqlite_sequence SET seq=41 WHERE name='jobs'")
            if not store.conn.execute("SELECT 1 FROM sqlite_sequence WHERE name='jobs'").fetchone():
                store.conn.execute("INSERT INTO sqlite_sequence VALUES ('jobs',41)")
            job = store.create_assigned_job("task", "owner", "fixture")
        path = root / f"jwu-job{job.uid}"
        path.mkdir()
        (path / "reports").mkdir()
        (path / "reports/test.log").write_text("passed")
        (path / "run.sh").write_text("echo ok")
        (path / "compose.override.yaml").write_text("services: {}")
        rid = jobspace.register_resource(store, job.id, "path", str(path), relation="owned", session="owner")
        yield store, job, rid, path, docker


@pytest.fixture
def closed(state):
    store, job, *_ = state
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        yield state


def run(state, token=None):
    store, job, rid, _, docker = state
    return path_purge.purge(store, job.id, rid, runner=docker, dry_run=token is None, preview_token=token or "")


def review_fixture(state, case="valid"):
    store, _, _, standard, docker = state
    with store.job_write():
        job = store.create_assigned_job("review", "reviewer", "review")
    path = standard.parent / f"review-{job.id}-abc_d123"
    if case == "wrong-number":
        path = standard.parent / f"review-{job.uid}-abc_d123"
    path.mkdir(mode=0o700)
    if case != "no-pr":
        store.link_job_pr(job.id, 12, "DEMO", "catalog")
    if case == "ambiguous":
        store.link_job_pr(job.id, 12, "DEMO", "other")
    head = "a" * 40
    body = "=== demo.py\n    7     7 │ demo\n    8       │-old\n          8 │+new\n"
    if case == "notes":
        body = "=== demo.py\nprivate notes 7 │ +demo\n"
    info = dict(pr=13 if case == "wrong-pr" else 12, files=["other.py" if case == "files" else "demo.py"],
                head=head, chars=len(body), lines=body.count("\n") + 1)
    name = "pr-12-abc12345.diff"
    file = path / name
    file.write_text("unrelated notes" if case == "foreign" else json.dumps(info) + "\n" + body)
    file.chmod(0o600)
    if case == "extra":
        (path / "notes").write_text("keep")
    elif case == "hardlink":
        os.link(file, standard.parent / "keep")
    elif case == "symlink":
        file.unlink()
        file.symlink_to(standard / "run.sh")
    elif case == "public":
        path.chmod(0o755)
    elif case == "public-file":
        file.chmod(0o644)
    if case != "no-summary":
        revision = head[:10] + ("b" if case == "wrong-head" else "")
        summary = {"repo": f"other-catalog#12 на {revision}", "project": f"OTHER/catalog#12 на {revision}",
                   "unrelated": f"catalog#12 на deadbeef00, other#13 на {revision}"}
        store.add_job_record(job.id, summary.get(case, f"catalog#12 на {revision}"), "summary")
    if case == "no-identity":
        rid = store.add_job_resource(job.id, "path", str(path), {"relation":"owned"}, session="reviewer")
    else:
        rid = jobspace.register_resource(store, job.id, "path", str(path), relation="owned", session="reviewer")
    if case == "replaced":
        path.rename(standard.parent / "original")
        path.mkdir(mode=0o700)
    if case == "changed":
        file.write_text(json.dumps(info) + "\n" + body.replace("demo", "edit"))
    store.close_job(job.id, session="reviewer", lifecycle_token=job.lifecycle_token)
    return store, store.get_job(job.id), rid, path, docker


@pytest.mark.skipif(not hasattr(os.stat_result, "st_birthtime"), reason="requires recorded birth time")
def test_review_diff_follow_then_reconcile(state, monkeypatch):
    from jwu.core import cleanup_recovery as recovery
    store, job, rid, path, docker = review_fixture(state)
    monkeypatch.setattr(jobcleanup, "_run", docker)
    assert recovery.inspect_resource(store, job, rid)["entries"] == 1
    args = store, job.id, "reviewer", [rid], recovery.scope(store, job)
    with job_access.actor("reviewer", job.lifecycle_token):
        preview = recovery.follow(*args)
        assert preview["can_apply"] and path.is_dir()
        assert preview["planned"][0]["preview"]["planned"][0]["entries"] == ["pr-12-abc12345.diff"]
        result = recovery.follow(*args, dry_run=False, preview_token=preview["preview_token"])
        assert result["complete"] and not result["blocked"], result
        assert not path.exists() and not store.job_resources(job.id)
        assert store.get_job(job.id).records and state[3].is_dir()


@pytest.mark.parametrize("case", ["wrong-number", "no-pr", "ambiguous", "wrong-pr", "foreign",
                                  "extra", "hardlink", "symlink", "public", "public-file", "no-summary",
                                  "wrong-head", "no-identity", "replaced", "changed", "notes",
                                  "files", "repo", "project", "unrelated"])
def test_reject_unproven_review_path(state, case):
    fixture = review_fixture(state, case)
    store, job, rid, path, _ = fixture
    with job_access.actor("reviewer", job.lifecycle_token):
        preview = run(fixture)
        assert not preview["can_apply"] and not preview["preview_token"], case
        assert path.is_dir() and store.job_resources(job.id)[0]["id"] == rid


@pytest.mark.skipif(not hasattr(os.stat_result, "st_birthtime"), reason="requires recorded birth time")
def test_review_path_rechecks_preview(state):
    fixture = review_fixture(state)
    store, job, rid, path, _ = fixture
    with job_access.actor("reviewer", job.lifecycle_token):
        preview = run(fixture)
        assert preview["can_apply"], preview
        (path / "other").write_text("keep")
        assert run(fixture, preview["preview_token"])["blocked"]
        assert len(list(path.iterdir())) == 2 and store.job_resources(job.id)


def test_registration_path_hint_uses_internal_id(state):
    _, job, _, path, _ = state
    assert not path_purge.registration_warning(job, "path", str(path), "owned")
    assert not path_purge.registration_warning(job, "path", str(path.parent), "attached")
    assert not path_purge.registration_warning(job, "volume", "one", "owned")
    for other in (path.parent / "scratch", path.parent / f"jwu-job{job.id}", path.parent.parent / path.name):
        assert path.name in path_purge.registration_warning(job, "path", str(other), "owned")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS metadata")
@pytest.mark.parametrize("case", ["valid", "unknown", "public", "changed", "other-dir"])
def test_macos_private_scratch_artifacts(state, case):
    store, job, _, path, _ = state
    path.chmod(0o755 if case == "public" else 0o700)
    child = path / ("other" if case == "other-dir" else "xcshareddata")
    child.mkdir()
    child.chmod(0o777)
    for name, attr in [("screenshot.png", "com.apple.metadata:kMDItemIsScreenCapture"),
                       ("report.ips", "SubmissionPolicy"), ("build.tracev3", "com.apple.logd.metadata")]:
        file = child / name
        file.write_text("synthetic")
        subprocess.run(["/usr/bin/xattr", "-w", attr, "fixture", str(file)], check=True)
    if case == "unknown":
        subprocess.run(["/usr/bin/xattr", "-w", "test.unknown", "x", str(file)], check=True)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        plan = run(state)
        if case in ("unknown", "public", "other-dir"):
            assert not plan["can_apply"] and file.exists()
            return
        assert plan["can_apply"], plan["reason"]
        if case == "changed":
            subprocess.run(["/usr/bin/xattr", "-w", attr, "changed", str(file)], check=True)
        result = run(state, plan["preview_token"])
        assert bool(result["removed"]) == (case == "valid")
        assert path.exists() == (case == "changed")


def test_large_scratch_receipt_is_bounded_and_covers_hidden_tail(state, monkeypatch):
    from jwu.core import closed_cleanup
    store, job, rid, path, docker = state
    for i in range(120):
        (path / f"screen-{i:03}.png").write_text("image")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    row = next(r for r in store.job_resources(job.id) if r["id"] == rid)
    monkeypatch.setattr(jobcleanup, "_run", docker)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        plan = closed_cleanup._step(store, job, row, "purge")
        item, = plan["planned"]
        assert item["entry_count"] == 124 and item["entries_truncated"] and len(item["entries"]) == 10
        (path / "screen-119.png").write_text("changed")
        result = closed_cleanup._step(store, job, row, "purge", apply=True, token=plan["preview_token"])
        assert not result["removed"] and path.exists()


def test_one_shot_legacy_tree_then_separate_reconcile(closed):
    store, job, rid, path, _ = closed
    assert job.uid == 42 and job.id != job.uid and path.name == "jwu-job42"
    preview = run(closed)
    assert preview["can_apply"], preview["reason"]
    assert preview["planned"][0]["entries"] == ["compose.override.yaml", "reports", "reports/test.log", "run.sh"]
    meta = store.job_resources(job.id)[0]["meta"]
    assert path.is_dir() and meta["relation"] == "owned" and meta["directory"][1] == path.stat().st_ino
    assert meta["closed_at"] == store.get_job(job.id).updated_at
    token = preview["preview_token"]
    with Store(store.path, store.workspace_id) as other:
        result = run((other, *closed[1:]), token)
    assert result["removed"] == preview["planned"] and result["needs_reconcile"], result
    assert not path.exists() and not result["remaining"] and store.job_resources(job.id)
    with pytest.raises(jobspace.JobSpaceError):
        run(closed, token)
    proposal = resource_inventory.reconcile(store, job.id, [rid])
    assert proposal["can_apply"]
    resource_inventory.reconcile(store, job.id, [rid], apply=True, preview_token=proposal["preview_token"])
    assert not store.job_resources(job.id)


def test_helper_checks_scratch_and_never_skips_session_guard(closed, monkeypatch):
    from jwu.core import cleanup_recovery as recovery
    db, job, rid, path, docker = closed
    monkeypatch.setattr(jobcleanup, "_run", docker)
    job = db.get_job(job.id)
    assert recovery.inspect_resource(db, job, rid)["entries"] == 4
    args = db, job.id, "owner", [rid], recovery.scope(db, job)
    def busy(paths):
        raise ValueError("another chat")
    plan = recovery.follow(*args)
    result = recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"], check_paths=busy)
    assert result["blocked"][rid] == "another chat" and not result["complete"] and path.exists()
    with pytest.raises(ValueError, match="уже применён"):
        recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"])
    plan = recovery.follow(*args)
    (path / "new").write_text("after close")
    result = recovery.follow(*args, dry_run=False, preview_token=plan["preview_token"])
    assert not result["complete"] and result["blocked"] and path.exists()
    assert not recovery.follow(*args)["can_apply"]


def test_protocol_changes_do_not_extend_cleanup_cutoff(closed):
    store, job, _, path, _ = closed
    store.add_workspace_path(store.workspace_id, str(path.parent.parent))
    assert run(closed)["can_apply"]
    (path / "run.sh").write_text("new changes after close")
    store.add_job_record(job.id, "Стенд остановлен")
    assert not run(closed)["can_apply"]
    assert path.exists()


def test_requires_closed_assigned_job_and_current_generation(state):
    store, job, rid, path, _ = state
    with job_access.actor("owner", job.lifecycle_token), pytest.raises(jobspace.JobSpaceError):
        run(state)
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    generation = store.get_job(job.id).lifecycle_token
    for session, token in (("owner", ""), ("owner", job.lifecycle_token), ("another", generation)):
        with job_access.actor(session, token), pytest.raises(jobspace.JobSpaceError):
            run(state)
    with pytest.raises(jobspace.JobSpaceError):
        run(state)
    with job_access.actor("owner", generation):
        with pytest.raises(jobspace.JobSpaceError):
            run(state, "")
        with pytest.raises(jobspace.JobSpaceError):
            path_purge.purge(store, job.id, True)
        with store.job_write():
            store.conn.execute("UPDATE job_resources SET meta=? WHERE id=?", ('{"relation":"attached"}', rid))
        with pytest.raises(jobspace.JobSpaceError):
            run(state)
    assert path.is_dir()


@pytest.mark.parametrize("change", ["workspace", "ancestor", "descendant", "mount", "busy", "lsof_error",
                                    "scope", "new", "changed", "symlink", "hardlink", "fifo", "git", "daemon"])
def test_changed_or_busy_after_preview(closed, change, monkeypatch):
    store, job, _, path, docker = closed
    token = run(closed)["preview_token"]
    outside = path.parent / "outside"
    outside.write_text("keep")
    if change == "workspace":
        store.add_workspace_path(store.workspace_id, str(path / "reports"))
    elif change in {"ancestor", "descendant"}:
        peer = store.create_job("peer")
        store.add_job_resource(peer.id, "path", str(path.parent if change == "ancestor" else path / "new"))
    elif change == "mount":
        real = jobremoval._Native.mount
        inode = (path / "reports").stat().st_ino
        monkeypatch.setattr(jobremoval._Native, "mount",
                            lambda self, fd: -1 if os.fstat(fd).st_ino == inode else real(self, fd))
    elif change in {"busy", "lsof_error"}:
        evidence = (0, b"p100", b"") if change == "busy" else (1, b"", b"warning")
        monkeypatch.setattr(bounded_process, "run", lambda *a, **kw: evidence)
    elif change == "scope":
        cleanup_instructions.update(store, "keep logs", "", dashboard_admin=True)
    elif change == "new":
        (path / "new").touch()
    elif change == "changed":
        (path / "reports/test.log").write_text("failed")
    elif change == "symlink":
        (path / "reports/link").symlink_to(outside)
    elif change == "hardlink":
        os.link(outside, path / "reports/link")
    elif change == "fifo":
        os.mkfifo(path / "reports/fifo")
    elif change == "git":
        (path / "reports/.git").mkdir()
    else:
        docker.daemon = "another-daemon"
    result = run(closed, token)
    assert result["blocked"] and result["remaining"] == [str(path)] and not result["removed"], result
    assert (path / "compose.override.yaml").exists() and (path / "reports/test.log").exists()
    assert outside.read_text() == "keep" and store.job_resources(job.id)
    with pytest.raises(jobspace.JobSpaceError):
        run(closed, token)


@pytest.mark.parametrize("change", ["wrong_uid", "wrong_root", "replacement", "root_link", "early_registration"])
def test_legacy_registration_is_not_authority_for_an_arbitrary_path(closed, change):
    store, job, rid, path, _ = closed
    if change == "replacement":
        path.rename(path.parent / "old")
        path.mkdir()
    elif change == "root_link":
        path.rename(path.parent / "old")
        path.symlink_to(path.parent / "old")
    elif change == "early_registration":
        with store.job_write():
            store.conn.execute("UPDATE job_resources SET created_at=? WHERE id=?", (job.created_at, rid))
    else:
        destination = path.parent / f"jwu-job{job.id}" if change == "wrong_uid" else path.parent.parent / path.name
        path.rename(destination)
        path = destination
        with store.job_write():
            store.conn.execute("UPDATE job_resources SET ref=? WHERE id=?", (str(path), rid))
    result = run(closed)
    assert not result["can_apply"] and not result["preview_token"] and result["kept"], result
    assert path.exists()


def test_registered_compose_requires_reconciliation_and_host_check(state):
    store, job, _, path, docker = state
    project = jobspace.compose_project(job.uid)
    rid = jobspace.register_resource(store, job.id, "compose", project, relation="owned", runner=docker,
                                     session="owner")
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        assert "Compose" in run(state)["reason"]
        store.mark_job_resource_removed(rid)
        objects = ["survivor"]

        def runner(cmd):
            if "--filter" in cmd:
                assert cmd[-1] == "label=com.docker.compose.project=" + project
                return 0, "".join(objects)
            return docker(cmd)

        scoped = (*state[:-1], runner)
        assert not run(scoped)["can_apply"]
        objects.clear()
        preview = run(scoped)
        assert preview["can_apply"], preview["reason"]
        objects.append("recreated")
        assert run(scoped, preview["preview_token"])["blocked"]
        assert path.is_dir()


@pytest.mark.parametrize("mounted", [True, False])
def test_attached_container_only_blocks_path_it_uses(state, mounted):
    from jwu.core import closed_cleanup
    store, job, rid, path, docker = state
    store.add_job_resource(job.id, "container", docker.peer_id, {"relation":"attached"}, session="owner")
    docker.peers[docker.peer_id] = {"Id": docker.peer_id, "State": {"Running": False},
                                    "Config": {"Labels": {}}, "HostConfig": {},
                                    "Mounts": [{"Type":"bind","Source":str(path) if mounted else "/other"}]}
    store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        assert [r["id"] for r in closed_cleanup.candidates(store.job_resources(job.id))] == [rid]
        assert run(state)["can_apply"] is not mounted
        assert len(store.job_resources(job.id)) == 2


@pytest.mark.parametrize("kind", ["bind", "config", "project", "configured", "other"])
def test_stopped_container_is_still_a_consumer(closed, kind):
    _, job, _, path, docker = closed
    token = run(closed)["preview_token"]
    labels, mounts, host = {}, [], {}
    if kind == "bind":
        mounts.append({"Type": "bind", "Source": str(path / "reports")})
    elif kind == "config":
        labels["com.docker.compose.project.config_files"] = "/other," + str(path / "compose.override.yaml")
    elif kind == "project":
        labels["com.docker.compose.project"] = jobspace.compose_project(job.uid)
    elif kind == "configured":
        host["Binds"] = [f"/host_mnt{path}:/data"]
    else:
        labels["com.docker.compose.project.config_files"] = "/other/compose.yml"
    docker.peers[docker.peer_id] = {"Id": docker.peer_id, "State": {"Running": False},
                                    "Config": {"Labels": labels}, "HostConfig": host, "Mounts": mounts}
    result = run(closed, token)
    assert result["blocked"] == path.exists() == (kind != "other")


def test_recheck_after_lsof_and_block_new_preview_of_post_close_edits(closed, monkeypatch):
    store, _, _, path, _ = closed
    token = run(closed)["preview_token"]

    def racing(*args, **kwargs):
        assert not store.conn.in_transaction
        (path / "run.sh").write_text("new")
        return 1, b"", b""

    with monkeypatch.context() as patch:
        patch.setattr(bounded_process, "run", racing)
        assert run(closed, token)["blocked"]
    assert (path / "compose.override.yaml").exists()
    assert not run(closed)["can_apply"]


def test_interrupted_removal(closed, monkeypatch):
    store, job, _, path, _ = closed
    token = run(closed)["preview_token"]
    real = os.unlink

    def interrupted(name, **kwargs):
        if name == "test.log":
            raise PermissionError("busy")
        real(name, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupted)
        result = run(closed, token)
    assert result["blocked"] and result["kept"][0]["state"] == "uncertain"
    assert result["kept"][0]["deleted"] == ["compose.override.yaml"]
    assert not result["needs_reconcile"] and result["remaining"] == [str(path)]
    assert store.job_resources(job.id) and (path / "reports/test.log").exists()


def test_new_registry_claim_during_probe(closed, monkeypatch):
    store, _, _, path, _ = closed
    token = run(closed)["preview_token"]
    with Store(store.path, store.workspace_id) as peer:
        job = peer.create_job("conflict")

        def racing(*args, **kwargs):
            assert not store.conn.in_transaction
            peer.add_job_resource(job.id, "path", str(path / "reports"))
            return 1, b"", b""

        monkeypatch.setattr(bounded_process, "run", racing)
        assert run(closed, token)["blocked"]
    assert (path / "reports/test.log").is_file()


def test_expired_preview_and_wrong_session(closed):
    store, job, _, path, _ = closed
    token = run(closed)["preview_token"]
    with job_access.actor("other", store.get_job(job.id).lifecycle_token), pytest.raises(jobspace.JobSpaceError):
        run(closed, token)
    with store.job_write():
        assert store.conn.execute("UPDATE job_cleanup_previews SET expires_at=0").rowcount == 1
    with pytest.raises(jobspace.JobSpaceError):
        run(closed, token)
    assert path.is_dir()


def test_interrupted_tree_does_not_follow_replaced_root(closed, monkeypatch):
    _, _, _, path, _ = closed
    token = run(closed)["preview_token"]
    moved = path.parent / "moved"
    unlink = os.unlink

    def racing(name, **kwargs):
        unlink(name, **kwargs)
        if name == "compose.override.yaml":
            path.rename(moved)
            path.symlink_to(moved)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", racing)
        result = run(closed, token)
    assert result["blocked"] and result["kept"][0]["deleted"] == ["compose.override.yaml"]
    assert path.is_symlink() and (moved / "reports/test.log").exists() and (moved / "run.sh").exists()


def test_compose_override_needs_positive_evidence(closed, monkeypatch):
    store, job, rid, path, _ = closed
    monkeypatch.setattr(jobcleanup, "_docker_unconfigured", lambda: True)
    result = path_purge.purge(store, job.id, rid)
    assert result["blocked"] and "Compose" in result["reason"] and path.exists()
