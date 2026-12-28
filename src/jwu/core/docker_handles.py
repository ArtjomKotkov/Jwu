"""Recognize stale read-only VirtioFS handles after removing a Docker Desktop stand."""
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys

from . import bounded_process

_VM = ("/System/Library/Frameworks/Virtualization.framework/Versions/A/XPCServices/"
       "com.apple.Virtualization.VirtualMachine.xpc/Contents/MacOS/com.apple.Virtualization.VirtualMachine")
_KERNEL = "/Applications/Docker.app/Contents/Resources/linuxkit/kernel"


def _reader(raw, root):
    """Parse NUL fields, never line-split filenames. Only one process and numeric read FDs."""
    if not raw.endswith(b"\0\n"):
        return None
    proc, *entries = raw[:-2].split(b"\0\n")
    match = re.fullmatch(rb"p([1-9][0-9]*)\x00ccom\.apple\.Virtualization\.Virtua(?:lMachine)?", proc)
    if not match or not entries:
        return None
    for entry in entries:
        fields = entry.split(b"\0")
        if (len(fields) != 5 or not re.fullmatch(rb"f\*?[0-9]+", fields[0]) or fields[1] != b"ar"
                or fields[2] not in (b"tREG", b"tDIR") or not re.fullmatch(rb"G0x5;0x[0-9a-f]+", fields[3])
                or not fields[4].startswith(b"n/")):
            return None
        path = Path(os.fsdecode(fields[4][1:]))
        if ".." in path.parts or not path.is_relative_to(root):
            return None
    return match[1].decode()


def stale_readers(root, scan, host):
    """Only called for a closed checkout with a verified retired Compose registration."""
    if sys.platform != "darwin" or scan[0] not in (0, 1) or scan[2]:
        return False
    pid = _reader(scan[1], root)
    if not pid:
        return False
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    if host != "unix://" + str(home / ".docker/run/docker.sock"):
        return False
    try:
        code, out, err = bounded_process.run(["/bin/ps", "-p", pid, "-o", "uid=,comm="], cwd="/")
        if code or err or out.strip().split(None, 1) != [str(os.geteuid()).encode(), _VM.encode()]:
            return False
        code, out, err = bounded_process.run(["/usr/sbin/lsof", "-nP", "-a", "-p", pid,
                                               "-d", "txt,0-24", "-F0pfn"], cwd="/")
        if code or err or not out.startswith(b"p" + pid.encode() + b"\0\n"):
            return False
        names = {field[1:] for field in out.split(b"\0") if field.startswith(b"n/")}
        disk = home / "Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw"
        return {os.fsencode(disk), _VM.encode(), _KERNEL.encode()} <= names
    except (OSError, subprocess.TimeoutExpired):
        return False
