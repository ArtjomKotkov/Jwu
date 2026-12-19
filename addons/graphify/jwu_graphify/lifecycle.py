"""Version-pinned, offline-at-runtime optional components. Never edit OpenCode settings."""

import fcntl
import json
import os
import shutil
import subprocess
import time
from pathlib import Path

from . import index


def directory(name):
    if name not in ("graphify", "ponytail"):
        raise ValueError("expected graphify or ponytail")
    return index.home() / (index.VERSION if name == "graphify" else "opencode")


def status(name):
    dest = directory(name)
    wanted = index.VERSION if name == "graphify" else "5.4.0"
    try:
        if name == "graphify":
            got = subprocess.check_output(
                [
                    str(index.python()),
                    "-IB",
                    "-c",
                    "import importlib.metadata as m;print(m.version('graphifyy'))",
                ],
                timeout=5,
                text=True,
            ).strip()
        else:
            manifest = dest / "node_modules/@dietrichgebert/ponytail/package.json"
            pkg = json.loads(manifest.read_text())
            got = (
                pkg["version"]
                if pkg["name"] == "@dietrichgebert/ponytail"
                and (dest / "index.js").is_file()
                else "invalid"
            )
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        got = "missing"
    return {
        "component": name,
        "version": got,
        "expected": wanted,
        "compatible": got == wanted,
        "enabled": not (index.home() / f"{name}.disabled").exists(),
    }


def install(name, dest):
    if name == "graphify":
        subprocess.run(
            [
                "uv",
                "venv",
                "--relocatable",
                "--python",
                "3.13",
                "--no-python-downloads",
                dest,
            ],
            check=True,
        )
        py = dest / "bin/python"
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                py,
                "--only-binary",
                ":all:",
                f"graphifyy=={index.VERSION}",
            ],
            check=True,
        )
        subprocess.run(["uv", "pip", "check", "--python", py], check=True)
    else:
        src = Path(__file__).parent / "opencode"
        if not src.exists():
            src = src.parent.parent / "opencode"
        dest.mkdir(parents=True)
        for f in ("index.js", "check.mjs", "package.json", "package-lock.json"):
            shutil.copyfile(src / f, dest / f)
        subprocess.run(
            ["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"],
            cwd=dest,
            check=True,
        )
        subprocess.run(["node", "check.mjs"], cwd=dest, check=True)


def manage(name, action):
    dest = directory(name)
    root = dest.parent
    if action == "status":
        return status(name)
    if root.is_symlink() or dest.is_symlink() or not root.is_absolute():
        raise ValueError("unsafe component path")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o022:
        raise ValueError("component directory must be privately owned")
    with (root / ".components.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = root / f"{name}.disabled"
        if marker.is_symlink():
            raise ValueError("unsafe component marker")
        if action == "disable":
            marker.touch(mode=0o600, exist_ok=True)
        elif action == "enable":
            if not status(name)["compatible"]:
                raise ValueError("install compatible component first")
            marker.unlink(missing_ok=True)
        elif action in ("install", "update", "rollback", "remove"):
            adapter_only = name == "ponytail" and (dest / ".adapter-only").is_file()
            if action == "install" and dest.exists() and not adapter_only:
                raise ValueError("already installed")
            if action == "remove" and (not dest.exists() or adapter_only):
                raise ValueError("not installed")
            stamp = time.time_ns()
            stage = root / f".{name}.stage-{stamp}"
            staged = stage / dest.name
            archive = root / f".{name}.backup-{stamp}"
            keep_adapter = (
                action == "remove"
                and name == "ponytail"
                and (dest / "index.js").is_file()
            )
            if keep_adapter:
                staged.mkdir(mode=0o700, parents=True)
                for file in ("index.js", "package.json"):
                    shutil.copyfile(dest / file, staged / file)
                (staged / ".adapter-only").touch()
            elif action == "rollback":
                backups = sorted(root.glob(f".{name}.backup-*"))
                if not backups or backups[-1].is_symlink():
                    raise ValueError("no backup")
                staged = backups[-1]
            elif action != "remove":
                stage.mkdir(mode=0o700)
                install(name, staged)
            if dest.exists():
                dest.rename(archive)
            if action != "remove" or keep_adapter:
                try:
                    staged.rename(dest)
                except OSError:
                    if archive.exists():
                        archive.rename(dest)
                    raise
                if action != "rollback":
                    stage.rmdir()
        else:
            raise ValueError("invalid component action")
        return status(name)
