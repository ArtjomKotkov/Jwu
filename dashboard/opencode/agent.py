"""Local RPC for an owner-provisioned LaunchAgent. Extra capabilities require opt-in."""
import argparse
import os
import signal
import socket
import stat
import sys
import threading
from pathlib import Path

from jwu.core.config import db_path
from jwu.core.daemon_control import SingleInstance
from jwu.web.server import Dashboard, local_rpc
from jwu.web import indexing, resources


def _parse_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--all-active", action="store_true",
                        help="Include all current and future active workspaces")
    parser.add_argument("slugs", nargs="*")
    args = parser.parse_args(argv)
    if args.all_active == bool(args.slugs):
        parser.error("Specify workspace slugs or --all-active, exclusively")
    return args


def main(argv):
    args = _parse_args(argv)
    os.umask(0o077)
    directory = Path.home() / ".jwu-opencode"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise PermissionError("Unsafe RPC directory")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with SingleInstance(directory / "agent.lock"), Dashboard(
        db_path(), args.slugs, all_active=args.all_active, rpc_only=True,
        admin=os.environ.get("JWU_DASHBOARD_ADMIN") == "1",
        manual_jobs=True,
        plan_management=os.environ.get("JWU_DASHBOARD_PLANS") == "1",
        policy_editor=os.environ.get("JWU_DASHBOARD_POLICY_EDITOR") == "1",
        profile_photos=os.environ.get("JWU_DASHBOARD_PHOTOS") == "1",
    ) as app:
        path = directory / "dashboard.sock"
        if path.exists():
            old = path.lstat()
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.getuid():
                raise PermissionError("Unexpected RPC endpoint")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(1)
                try:
                    probe.connect(str(path))
                except ConnectionRefusedError:
                    if os.path.samestat(old, path.lstat()):
                        path.unlink()
                else:
                    raise RuntimeError("Dashboard already running")
        with local_rpc(app) as server:
            stop = threading.Event()
            threading.Thread(target=resources.warm, args=(app, stop), daemon=True).start()
            if app.admin:
                threading.Thread(target=indexing.warm, args=(app, stop), daemon=True).start()
            try:
                server.serve_forever()
            finally:
                stop.set()


if __name__ == "__main__":
    main(sys.argv[1:])
