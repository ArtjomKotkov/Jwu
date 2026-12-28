"""Forward native Git argv to the same policy and audit implementation."""
import os
import sqlite3
import subprocess
import sys

from ..core import gitops, job_access
from ..core.git_command import run


def main() -> int:
    try:
        with job_access.actor(os.environ.get("JWU_SESSION_NAME", ""), os.environ.get("JWU_LIFECYCLE_TOKEN", "")):
            return run(sys.argv[1:])
    except (gitops.Blocked, ValueError, RuntimeError, OSError, sqlite3.Error, subprocess.SubprocessError) as exc:
        print(f"jwu_git: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
