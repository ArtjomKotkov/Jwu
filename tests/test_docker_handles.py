import os
from pathlib import Path
import pytest
from jwu.core import docker_handles as handles


ROOT = Path("/Users/owner/work")
INFO = b"p17266\0ccom.apple.Virtualization.Virtua\0\n"
FILE = b"f*766\0ar\0tREG\0G0x5;0x0\0n/Users/owner/work/infra/config.xml\0\n"


@pytest.mark.parametrize("bad", [
    FILE.replace(b"ar", b"au"), FILE.replace(b"ar", b"aw"), FILE.replace(b"f*766", b"fcwd"),
    FILE.replace(b"tREG", b"tFIFO"), FILE.replace(b"G0x5", b"G0x6"), FILE[:-1],
    FILE.replace(b"work/", b"work-other/"), FILE.replace(b"work/", b"work/../"),
    FILE + b"p222\0cEditor\0\n" + FILE, FILE + b"ftxt\0a \0tREG\0n/foo\0\n",
])
def test_other_process_or_unverified_handle_is_busy(bad):
    assert handles._reader(INFO + bad, ROOT) is None


@pytest.mark.parametrize("scenario", ["transient", "persistent", "writer"])
def test_concurrent_reader_must_actually_leave(monkeypatch, scenario):
    from jwu.core import jobremoval
    admin = ROOT.parent / "repo/.git/worktrees/test"
    scans = []
    def lsof(cmd, **kwargs):
        if cmd[-1] == str(admin):
            return 1, b"", b""
        scans.append(cmd)
        raw = INFO + FILE
        if len(scans) == 1 or scenario == "persistent":
            raw += b"p123\0cPython\0\n" + FILE.replace(b"ar", b"aw" if scenario == "writer" else b"ar")
        return 1, raw, b""
    monkeypatch.setattr(jobremoval.sys, "platform", "darwin")
    monkeypatch.setattr(jobremoval, "check_mounts", lambda *args: None)
    monkeypatch.setattr(jobremoval.bounded_process, "run", lsof)
    monkeypatch.setattr(handles, "stale_readers", lambda p, scan, host: handles._reader(scan[1], p) == "17266")
    if scenario == "transient":
        jobremoval._assert_idle(ROOT, admin, retired_host="verified")
    else:
        with pytest.raises(jobremoval.Keep):
            jobremoval._assert_idle(ROOT, admin, retired_host="verified")
    assert len(scans) == (1 if scenario == "writer" else 2)


def test_only_exact_docker_desktop_vm_with_local_host(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr(handles.sys, "platform", "darwin")
    monkeypatch.setattr(handles.pwd, "getpwuid", lambda uid: SimpleNamespace(pw_dir="/Users/owner"))
    name = handles._VM.encode()
    kernel = handles._KERNEL.encode()
    disk = b"/Users/owner/Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
    raw = INFO + FILE + FILE.replace(b"tREG", b"tDIR").replace(b"f*766", b"f13")
    host = "unix:///Users/owner/.docker/run/docker.sock"
    process = str(os.geteuid()).encode() + b" " + name
    files = b"p17266\0\nftxt\0n" + name + b"\0\nf3\0n" + kernel + b"\0\nf6\0n" + disk + b"\0\n"
    def run(cmd, **kwargs):
        assert "17266" in cmd
        return 0, process if cmd[0] == "/bin/ps" else files, b""
    monkeypatch.setattr(handles.bounded_process, "run", run)
    assert handles.stale_readers(ROOT, (1, raw, b""), host)
    assert not handles.stale_readers(ROOT, (1, raw, b"warning"), host)
    assert not handles.stale_readers(ROOT, (1, raw, b""), host + ".other")
    process += b"-fake"
    assert not handles.stale_readers(ROOT, (1, raw, b""), host)
    process = process[:-5]
    files = files.replace(b"Docker.raw", b"other.raw")
    assert not handles.stale_readers(ROOT, (1, raw, b""), host)


@pytest.mark.parametrize("scenario", ["retired", "no-proof", "admin", "writer", "new-mount"])
def test_idle_rechecks_mounts_and_never_exempts_git_admin(monkeypatch, scenario):
    from jwu.core import jobremoval
    admin = ROOT.parent / "repo/.git/worktrees/test"
    checks = []
    def mounted(path, git_admin):
        assert path == ROOT and git_admin == admin
        checks.append(path)
        if scenario == "new-mount" and len(checks) > 1:
            raise jobremoval.Keep("mounted")
    def lsof(cmd, **kwargs):
        raw = INFO + FILE
        if scenario == "writer":
            raw += b"p400\0cEditor\0\n" + FILE.replace(b"ar", b"aw")
        if cmd[-1] == str(admin) and scenario != "admin":
            return 1, b"", b""
        return 1, raw, b""
    monkeypatch.setattr(jobremoval.sys, "platform", "darwin")
    monkeypatch.setattr(jobremoval, "check_mounts", mounted)
    monkeypatch.setattr(jobremoval.bounded_process, "run", lsof)
    monkeypatch.setattr(handles, "stale_readers", lambda p, scan, host: handles._reader(scan[1], p) == "17266")
    if scenario == "retired":
        jobremoval._assert_idle(ROOT, admin, retired_host="verified")
        assert len(checks) == 2
    else:
        with pytest.raises(jobremoval.Keep):
            jobremoval._assert_idle(ROOT, admin, retired_host="" if scenario == "no-proof" else "verified")
