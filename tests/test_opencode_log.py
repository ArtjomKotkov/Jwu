"""Only synthetic OpenCode messages and private test directories."""
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace
from pathlib import Path

import pytest

from jwu import opencode_log as logs
from jwu.core import cleanup_recovery, job_access, path_purge, redirected_log
from jwu.opencode_cleanup import check_sessions
from jwu.core.store import Store


def test_review_witness_must_be_an_independent_export():
    def source(cmd, text):
        state = dict(status="completed", metadata=dict(status="completed", exit=0, truncated=False),
                     input=dict(command=cmd), content=[dict(type="text", text=text)])
        return dict(type="assistant", agent="build",
                    content=[dict(type="tool", name="shell", time=dict(ran=10, completed=11), state=state)])
    file = "/tmp/review.abc123/full.diff"
    cmd = 's=$(mktemp -d /tmp/review.XXXXXX) && jwu_git diff --full-index main > "$s/full.diff" && wc -lc "$s/full.diff"'
    original = source(cmd, " 4 88 "+file+"\n")
    witness = source('umask 077\ns=$(mktemp -d /tmp/jwu-job7-XXXXXXXX) || exit 1\n'
                     'jwu_git diff --full-index main > "$s/full.diff" || exit 1\n'
                     'wc -lc "$s/full.diff" && shasum -a 256 "$s/full.diff"',
                     "a"*64+"  /tmp/jwu-job7-ABCD1234/full.diff\n")
    assert logs._corroborated(original, file, witness)[3]["size"] == 88
    with pytest.raises(ValueError):
        logs._corroborated(source(cmd,"4 88 /tmp/elsewhere/full.diff"), file, witness)
    with pytest.raises(ValueError):
        logs._corroborated(source(cmd+" && false", "4 88 "+file), file, witness)
    assert not logs._export_command('if false; then\n'+cmd+'\nfi', Path(file), count_only=True)


def test_unrelated_file_is_kept_outside_the_job():
    inventory = dict(job_id=1, items=[], orphans=[])
    history = []
    store = SimpleNamespace(job_resources=lambda *args, **kw: history)
    match = cleanup_recovery.lookup(inventory, "/tmp/other", store=store)
    assert match["action"] == "hold" and match["blocks_cleanup"] is False
    history.append({"ref":"/tmp/other"})
    old = cleanup_recovery.lookup(inventory, "/tmp/other", store=store)
    assert old["action"] == "hold" and "blocks_cleanup" not in old
    inventory["orphans"] = [dict(resource_id=31, ref="/tmp/other")]
    assert cleanup_recovery.lookup(inventory, "/tmp/other")["action"] == "inspect"


@pytest.mark.parametrize("case", ["ok", "wrong-chat", "wrong-run", "append", "directory", "born-before",
                                  "diff", "diff-loop", "diff-hash", "diff-pr", "diff-extra", "diff-other", "diff-late",
                                  "diff-branch", "diff-write", "diff-content", "diff-swap",
                                  "changed", "busy", "shared", "symlink", "failed", "no-preview"])
def test_closed_log_requires_original_run(tmp_path, monkeypatch, case):
    root = tmp_path.resolve() / "private"
    root.mkdir(mode=0o700)
    sid = "ses_fixture"
    caller = job_access.session_key("opencode", sid)
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/isolated/opencode")
    monkeypatch.setattr(path_purge, "_roots", lambda: (root,))
    monkeypatch.setattr(redirected_log.jobremoval, "check_mounts", lambda *args: None)
    with Store(tmp_path / "demo.db") as db:
        with db.job_write():
            job = db.create_assigned_job("task", caller, "test")
        cwd = str(tmp_path / "checkout")
        review = case.startswith("diff")
        if review:
            db.link_job_pr(job.id, 13 if case == "diff-pr" else 12, "P", "app")
            folder = root / "PR12-review.abc123"
            folder.mkdir(mode=0o700)
            path = folder / "full.diff"
        else:
            path = root / f"test-job{job.uid}-install.log"
        path.write_text("diff --git a/x b/x\nsynthetic" if review and case != "diff-content" else "synthetic")
        path.chmod(0o600)
        st = path.stat()
        if not hasattr(st, "st_birthtime"):
            pytest.skip("No file birth time available")
        start = int(st.st_birthtime * 1000) - 10
        end = int(st.st_ctime * 1000) + 10
        stamp = lambda ms: datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat()
        with db.job_write():
            db.conn.execute("INSERT INTO job_resources(workspace_id,job_id,kind,ref,meta,created_at,removed_at) "
                            "VALUES(?,?,?,?,?,?,?)", (db.workspace_id, job.uid, "worktree", cwd,
                                                     '{"relation":"owned"}', stamp(start-10), stamp(end+10)))
        db.close_job(job.id, session=caller, lifecycle_token=job.lifecycle_token)
        closed = db.get_job(job.id)
        args = dict(workdir=cwd, command=f"tool build > {path} 2>&1", background=True)
        event = dict(type="tool", name="shell", time=dict(ran=start),
                     state=dict(status="completed", input=args, metadata=dict(shellID="sh_test")))
        source = dict(id="msg_source", type="assistant", agent="build", content=[event])
        result = dict(id="msg_result", type="synthetic", time=dict(created=end),
                      metadata=dict(source="shell", shellID="sh_test", jobID="sh_test", state="completed", exit=0))
        if review:
            import hashlib
            checksum = hashlib.sha256(path.read_bytes()).hexdigest()
            if case == "diff-hash":
                checksum = "0" * 64
            if case == "diff-extra":
                (folder / "second").write_text("keep")
            event["time"].update(completed=end)
            event["state"].update(metadata=dict(status="completed", exit=0, truncated=False),
                                  content=[dict(type="text", text=f"{checksum}  {path}\n")])
            args.clear()
            args["command"] = (f"tmp=$(mktemp -d {root}/PR12-review.XXXXXX)\n"
                               'jwu_git diff --full-index main > "$tmp/full.diff"\nshasum -a 256 "$tmp/full.diff"')
            if case == "diff-other":
                args["command"] = args["command"].replace("PR12", "PR21")
            if case == "diff-late":
                event["time"]["ran"] = end
            if case == "diff-branch":
                args["command"] = "if false; then\n" + args["command"] + "\nfi"
            if case == "diff-write":
                args["command"] = args["command"].replace("shasum", 'echo data > "$tmp/full.diff"\nshasum')
            if case == "diff-loop":
                args["command"] = "set -e\n" + args["command"].replace(
                    "shasum", 'for f in a b; do\n  jwu_git diff --no-index -- /dev/null "$f" >> "$tmp/full.diff"'
                    ' || [[ $? == 1 ]]\ndone\nshasum')
        def run(cmd, **kw):
            if cmd[0] == "lsof":
                return (0, b"open", b"") if case == "busy" else (1, b"", b"")
            if cmd[-1].startswith("/api/session?"):
                data = [dict(id=sid, location=dict(directory=cwd))]
            else:
                assert cmd[-1].startswith("/api/session/ses_fixture/message/")
                data = source if cmd[-1].endswith("msg_source") else result
            return 0, json.dumps({"data":data}).encode(), b""
        monkeypatch.setattr(logs.bounded_process, "run", run)
        if case == "wrong-run":
            event["state"]["metadata"]["shellID"] = "sh_different"
        if case == "append":
            args["command"] = args["command"].replace(" > ", " >> ")
        if case == "directory":
            args["workdir"] = "/other"
        if case == "born-before":
            event["time"]["ran"] = end
        if case == "failed":
            result["metadata"]["exit"] = 1
        if case == "shared":
            os.link(path, root / "peer")
        if case == "symlink":
            path.rename(root / "peer")
            path.symlink_to(root / "peer")
        def call(**kw):
            session = "ses_wrong" if case == "wrong-chat" else sid
            args = str(path), "msg_source", "" if review else "msg_result"
            return redirected_log.cleanup(db, job.id, caller, *args,
                                          execution=lambda: logs.execution(session, caller, *args),
                                          check_paths=lambda paths: check_sessions(caller, paths), **kw)
        with job_access.actor(caller, closed.lifecycle_token):
            if case in ("ok", "changed", "diff", "diff-loop", "diff-swap"):
                plan = call()
                assert plan["can_apply"] and path.is_file() and "synthetic" not in str(plan)
                if case == "diff-swap":
                    def swap(target):
                        if target != folder:
                            (target / path.name).write_text("keep")
                    monkeypatch.setattr(path_purge, "_idle", swap)
                    with pytest.raises(ValueError, match="сохранённый остаток"):
                        call(dry_run=False, preview_token=plan["preview_token"])
                    saved, = root.glob(".jwu-clean-*/output/full.diff")
                    assert saved.read_text() == "keep"
                    return
                if case in ("ok", "diff", "diff-loop"):
                    assert call(dry_run=False, preview_token=plan["preview_token"])["removed"]
                    assert not path.exists() and root.is_dir()
                    if review:
                        assert not folder.exists()
                    return
                path.write_text("changed file")
                with pytest.raises(ValueError):
                    call(dry_run=False, preview_token=plan["preview_token"])
            else:
                with pytest.raises(ValueError):
                    call(dry_run=case != "no-preview")
        assert path.exists()
