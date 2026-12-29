"""Private fixtures only. A checkpoint is not permission to adopt an extra file."""
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from jwu import opencode_log
from jwu.core import closed_cleanup, job_access, jobgit, scratch, verified_files
from tests.test_scratch import allocate, apply, close, env, seal


def record(store, job, kind="test-pass"):
    with job_access.actor("owner", job.lifecycle_token):
        jobgit.add_record(store, job.id, "result", kind=kind, status=None)


def test_one_private_run_directory(env):
    store, job, path = env
    def create(name):
        return scratch.manage(store, job.id, "owner", "path", "owned", str(path.parent), "allocate", [name], None)
    with job_access.actor("owner", job.lifecycle_token):
        result = create("one.log")
        root = Path(result["ref"])
        assert root.parent == path.parent and root.stat().st_mode & 0o777 == 0o700
        (root / "one.log").write_text("first")
        with pytest.raises(ValueError):
            create("one.log")
        if hasattr(root.stat(), "st_birthtime"):
            with TemporaryDirectory(dir=root) as d:
                (Path(d) / "transient").write_bytes(b"scratch")
                with pytest.raises(ValueError):
                    create("two.log")
        assert create("two.log") == result and (root / "one.log").read_text() == "first"
    record(store, job)
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        assert apply(store, job, closed_cleanup.cleanup(store, job.id, "owner"))["complete"]
        assert not root.exists()


def test_retention_only_after_verified_partial_removal(env):
    from jwu.core import resource_inventory
    store, job, path = env
    rid = allocate(env)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    unknown = path / "keep"
    unknown.write_text("untouched")
    record(store, job)
    job = close(env)
    args = store, job.id, "owner", rid
    with job_access.actor("owner", job.lifecycle_token):
        def retain(**kw):
            return verified_files.retain(*args, "", check_paths=lambda p: None, **kw)
        with pytest.raises(ValueError):
            retain()
        opts = dict(evidence=lambda p: {}, check_paths=lambda p: None)
        plan = verified_files.cleanup(*args, **opts)
        verified_files.cleanup(*args, **opts, dry_run=False, preview_token=plan["preview_token"])
        preview = retain()
        assert preview["files"] == ["keep"] and not preview["removed"]
        assert not retain(dry_run=False, preview_token=preview["preview_token"])["removed"]
        assert closed_cleanup.cleanup(store, job.id, "owner")["complete"]
        state = resource_inventory.inventory(store, job)
        assert not state["items"] and not state["orphans"]
        assert state["retained"] == [preview["retained"]] and unknown.read_text() == "untouched"
        with pytest.raises(RuntimeError):
            retain(dry_run=False, preview_token=preview["preview_token"])


def test_extra_file_after_clean_run_preserves_original_evidence(env):
    from jwu.core import cleanup_recovery
    store, job, path = env
    rid = allocate(env)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    record(store, job)
    (path / "external").write_text("keep")
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        plan = verified_files.cleanup(store, job.id, "owner", rid, check_paths=lambda p: None,
                                      evidence=lambda p: {})
        assert plan["files"] == ["one.raw", "two.данные"] and plan["held_count"] == 1
        outcome = cleanup_recovery.auto(store, job.id, "owner", cleanup_recovery.scope(store, job), dry_run=False)
        assert outcome["review"] == plan and (path / "external").exists()


def test_empty_verified_set_can_be_preserved_without_deletion(env):
    from jwu.core import cleanup_recovery
    store, job, path = env
    rid = allocate(env)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    (path / "external").write_text("keep")
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        args = store, job.id, "owner", rid
        plan = verified_files.cleanup(*args, check_paths=lambda p: None, evidence=lambda p: {})
        assert plan["can_retain"] and not plan["can_apply"]
        preview = verified_files.retain(*args, "", check_paths=lambda p: None)
        outcome = cleanup_recovery.auto(store, job.id, "owner", cleanup_recovery.scope(store, job), dry_run=False)
        assert outcome["preserve"] == preview and not outcome["complete"]
        result = verified_files.retain(*args, "", check_paths=lambda p: None, dry_run=False,
                                       preview_token=preview["preview_token"])
        assert not result["removed"] and result["retained"]["count"] == 3
        assert closed_cleanup.cleanup(store, job.id, "owner")["complete"]
        assert (path / "external").read_text() == "keep" and len(list(path.iterdir())) == 3


@pytest.mark.parametrize("case", ["interrupted", "oversize", "empty", "changed", "mkdir", "peer", "pause"])
def test_verify_preflights_remainder_and_resumes_saved_files(env, monkeypatch, case):
    from jwu.core import cleanup_recovery, path_purge
    store, job, path = env
    rid = allocate(env)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    record(store, job)
    if case == "empty":
        for item in path.iterdir():
            item.unlink()
    else:
        for i in range(1025 if case == "oversize" else 1):
            (path / f"keep{i}").touch()
    if case == "peer":
        peer = store.add_job_resource(job.id,"path",str(path.parent / "gone"),{"relation":"owned"},session="owner")
    job = close(env)
    args = store, job.id, "owner"
    def run(**kw):
        return verified_files.cleanup(*args, rid, evidence=lambda p: {}, check_paths=lambda p: None, **kw)
    with job_access.actor("owner",job.lifecycle_token):
        if case == "oversize":
            with pytest.raises(ValueError):
                run()
            assert (path / "one.raw").is_file() and not closed_cleanup.interruptions(store, job)
            return
        preview = run()
        if case == "empty":
            assert preview["remove_directory"] and not preview["files"]
            assert run(dry_run=False, preview_token=preview["preview_token"])["needs_reconcile"]
            assert not path.exists()
            return
        def fail(*a, **kw):
            assert not store.conn.in_transaction
            raise OSError("interrupted")
        with monkeypatch.context() as patch:
            if case == "pause":
                from jwu.core import job_decision
                from jwu.core.store import Store
                def decide(request):
                    with Store(store.path, store.workspace_id) as other:
                        job_decision.update(other, job.id, job.lifecycle_token, "owner",
                                            job_decision.completion(other, job)["revision"],
                                            request, None, dry_run=False)
                def pause(folder):
                    if folder.name.startswith(".jwu-clean-"):
                        decide(False)
                patch.setattr(path_purge, "_idle", pause)
            elif case == "mkdir":
                mkdir = os.mkdir
                def interrupted(*args, **kw):
                    mkdir(*args, **kw)
                    raise OSError("lost response")
                patch.setattr(os, "mkdir", interrupted)
            else:
                patch.setattr(path_purge, "_checked_tree", fail)
            with pytest.raises(ValueError):
                run(dry_run=False, preview_token=preview["preview_token"])
        if case == "pause":
            assert next(path.glob(".jwu-clean-*/one.raw")).is_file()
            decide(True)
        assert cleanup_recovery.auto(*args,cleanup_recovery.scope(store,job),dry_run=False)["uncertain"]
        if case == "peer":
            apply(store,job,closed_cleanup.cleanup(*args,resource_id=peer))
        stage, = path.glob(".jwu-clean-*")
        if case == "changed":
            (stage / "one.raw").write_text("foreign")
            with pytest.raises(ValueError):
                run()
            assert (stage / "one.raw").read_text() == "foreign"
            return
        preview = run()
        assert preview["resuming"]
        run(dry_run=False, preview_token=preview["preview_token"])
        assert not stage.exists() and (path / "keep0").is_file()
        assert not closed_cleanup.interruptions(store, job)


@pytest.mark.parametrize("legacy", [True, False])
def test_verified_resume_by_another_chat(env, monkeypatch, legacy):
    import json
    from jwu.core import jobcleanup, path_purge
    store, job, path = env
    rid = allocate(env)
    (path / "other").write_text("foreign")
    record(store, job)
    job = close(env)
    def run(who, **kw):
        with job_access.actor(who, job.lifecycle_token):
            return verified_files.cleanup(store, job.id, who, rid, evidence=lambda p: {}, check_paths=lambda p: None, **kw)
    plan = run("owner")
    with monkeypatch.context() as patch:
        def fail(*a, **kw):
            raise OSError("interrupted")
        patch.setattr(path_purge, "_checked_tree", fail)
        with pytest.raises(ValueError):
            run("owner", dry_run=False, preview_token=plan["preview_token"])
    if legacy:
        key = f"cleanup.attempt.{job.uid}.{rid}"
        saved = json.loads(store.get_workspace_meta(key))
        saved["binding"] = jobcleanup._hash([store.workspace_id, job.uid, job.lifecycle_token,
                                              "owner", store.job_resources(job.id)[0]])
        store.set_workspace_meta(key, json.dumps(saved))
    store.reopen_job(job.id, session="new", lifecycle_token=job.lifecycle_token, assign_current=True)
    preview = run("new")
    assert preview["resuming"]
    run("new", dry_run=False, preview_token=preview["preview_token"])
    assert [p.name for p in path.iterdir()] == ["other"] and (path / "other").read_text() == "foreign"


def test_atomic_stage_never_replaces_an_existing_file(tmp_path):
    from jwu.core import jobremoval
    a, b = tmp_path/"original", tmp_path/"foreign"
    a.write_text("ours")
    b.write_text("keep")
    with jobremoval._anchor(tmp_path) as fd, pytest.raises(FileExistsError):
        jobremoval._Native.move_exclusive(fd,a.name,fd,b.name)
    assert a.read_text()=="ours" and b.read_text()=="keep"


def test_external_retain_cannot_hide_a_worktree_or_remove_a_file(env):
    from jwu.core import resource_inventory
    store, _, path = env
    path.mkdir(mode=0o700)
    diff = path / "work.diff"
    diff.write_text("unconfirmed")
    diff.chmod(0o600)
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        def retain(**kw):
            return verified_files.retain(store, job.id, "owner", None, str(diff), check_paths=lambda p: None, **kw)
        plan = retain()
        (path / ".git").mkdir()
        with pytest.raises(ValueError):
            retain(dry_run=False, preview_token=plan["preview_token"])
        (path / ".git").rmdir()
        plan = retain()
        retain(dry_run=False, preview_token=plan["preview_token"])
        state = resource_inventory.inventory(store, job)
        assert diff.read_text() == "unconfirmed" and state["retained"][0]["ref"] == str(diff)


@pytest.mark.parametrize("kind", ["test-pass", "test-fail", "review"])
def test_extend_and_checkpoint(env, kind):
    store, job, path = env
    rid = allocate(env)
    with job_access.actor("owner", job.lifecycle_token):
        assert scratch.manage(store, job.id, "owner", "path", "owned", str(path), "extend", ["new.log"], None) == rid
    (path / "new.log").write_text("more")
    record(store, job, kind)
    assert "sealed" not in store.job_resources(job.id)[0]["meta"]
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        plan = closed_cleanup.cleanup(store, job.id, "owner")
        assert apply(store, job, plan)["complete"]
    assert not path.exists()


@pytest.mark.parametrize("case", ["extra", "replaced", "sealed", "duplicate", "other"])
def test_cannot_adopt(env, case):
    store, job, path = env
    allocate(env)
    if case == "extra":
        (path / "foreign").write_text("keep")
    if case == "replaced":
        path.rename(path.with_name("original"))
        path.mkdir(mode=0o700)
    if case == "sealed":
        seal(env)
    session = "other" if case == "other" else "owner"
    with job_access.actor(session, job.lifecycle_token), pytest.raises(ValueError):
        scratch.manage(store, job.id, session, "path", "owned", str(path), "extend",
                       ["one.raw" if case == "duplicate" else "new.log"], None)
    assert not (path / "new.log").exists()


def test_changed_after_run_not_sealed(env):
    store, job, path = env
    allocate(env)
    record(store, job)
    (path / "one.raw").write_text("new")
    close(env)
    assert "sealed" not in store.job_resources(job.id)[0]["meta"]


def test_ambient_hash_only_for_preallocated_file(env):
    store, job, path = env
    rid = allocate(env, ["run.log"])
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    (path / "extra.log").write_bytes((path / "run.log").read_bytes())
    digest = sha256((path / "run.log").read_bytes()).hexdigest()
    when = (path / "run.log").stat().st_ctime * 1000
    mark = int(when)+1
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        def plan(at):
            proofs = {name: [(at, at, digest, False)] for name in ("run.log", "extra.log")}
            return verified_files.cleanup(store, job.id, "owner", rid, evidence=lambda path: proofs,
                                          check_paths=lambda paths: None)
        assert plan(mark)["files"] == ["run.log"]
        assert not plan(mark+100000)["can_apply"]


def test_reject_conditional_or_synthetic_checksum(tmp_path):
    dest = tmp_path / "review"
    cmd = f'set -e\nr="{dest}"\njwu_git diff --binary HEAD > "$r/run.diff"\nshasum -a 256 "$r/run.diff"'
    assert opencode_log._writes_diff(cmd, dest, "run.diff")
    for value in (cmd.replace('r="', 'if false; then\nr="') + "\nfi",
                  cmd.replace("shasum", 'echo other > "$r/run.diff"\nshasum'),
                  cmd + "\nprintf fake", cmd.replace("set -e", "cat <<'SKIP'")):
        assert not opencode_log._writes_diff(value, dest, "run.diff")


def test_partial_checkpoint_keeps_foreign_file_and_registration(env):
    store, job, path = env
    rid = allocate(env)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required for partial recovery")
    foreign = path / "secret.pem"
    foreign.write_text("keep")
    record(store, job)
    (path / "two.данные").write_text("changed after test")
    job = close(env)
    with job_access.actor("owner", job.lifecycle_token):
        def run(**kw):
            return verified_files.cleanup(store, job.id, "owner", rid, evidence=lambda p: {}, check_paths=lambda p: None, **kw)
        plan = run()
        assert plan["files"] == ["one.raw"] and plan["held_count"] == 2
        assert not run(dry_run=False, preview_token=plan["preview_token"])["needs_reconcile"]
    assert not (path / "one.raw").exists() and foreign.read_text() == "keep"
    assert (path / "two.данные").read_text() == "changed after test" and store.job_resources(job.id)


@pytest.mark.parametrize("case", ["ok", "direct", "stale", "extra", "later", "hash", "other", "hardlink", "proof"])
def test_review_export(env, monkeypatch, case):
    store, job, path = env
    path.mkdir(mode=0o700)
    if not hasattr(path.stat(), "st_birthtime"):
        pytest.skip("File birth time required")
    name = "review.diff"
    f = path / name
    start = int(datetime.now(timezone.utc).timestamp()*1000)
    f.write_text("diff --git a/x b/x\n")
    f.chmod(0o600)
    end = int(f.stat().st_ctime*1000)
    if case == "extra":
        (path / "keep").write_text("keep")
    if case == "hardlink":
        os.link(f, path.parent / "other")
    from jwu.core import resource_inventory
    rid = store.add_job_resource(job.id, "path", str(path),
                                 resource_inventory.registration_meta("path", "owned", ref=str(path)), session="owner")
    if case == "proof":
        from jwu.core import cleanup_proof
        store.set_meta(cleanup_proof._prefix(store, job)+str(rid), "")
    job = close(env)
    sid = "ses_test"
    caller = job_access.session_key("opencode", sid)
    cmd = f'set -e\nr="{path}"\njwu_git diff --binary HEAD > "$r/{name}"\nshasum -a 256 "$r/{name}"'
    if case == "direct":
        cmd = cmd.replace(f'r="{path}"\n', "").replace("$r/", f"{path}/")
    if case == "other":
        cmd = cmd.replace("review.diff", "other.diff")
    digest = "0"*64 if case == "hash" else sha256(f.read_bytes()).hexdigest()
    state = dict(input=dict(command=cmd), status="completed", metadata=dict(status="completed", exit=0, truncated=False),
                 content=[dict(type="text", text=f"{digest}  {f}\n")])
    event = dict(type="tool", name="shell", state=state, time=dict(ran=end+1 if case=="later" else start, completed=end))
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fixture/opencode")
    monkeypatch.setattr(opencode_log, "_message", lambda *a: dict(type="assistant", agent="build", content=[event]))
    def run(**kw):
        return verified_files.cleanup(store, job.id, "owner", rid, check_paths=lambda p: None,
                                      evidence=lambda p: opencode_log.recorded_outputs(sid, caller, p, ["msg_run"]), **kw)
    with job_access.actor("owner", job.lifecycle_token):
        if case == "proof":
            with pytest.raises(ValueError):
                run()
            return
        plan = run()
        if case in ("hash", "other", "later", "hardlink"):
            assert not plan["can_apply"] and f.exists()
            return
        assert plan["can_apply"] and f.exists()
        if case == "stale":
            f.write_text("keep")
            with pytest.raises(ValueError):
                run(dry_run=False, preview_token=plan["preview_token"])
            assert f.read_text() == "keep"
            return
        result = run(dry_run=False, preview_token=plan["preview_token"])
        assert not f.exists()
        if case == "extra":
            assert not result["needs_reconcile"] and (path / "keep").read_text() == "keep"
        else:
            assert result["needs_reconcile"] and not path.exists()
            assert apply(store, job, closed_cleanup.cleanup(store, job.id, "owner"))["complete"]
