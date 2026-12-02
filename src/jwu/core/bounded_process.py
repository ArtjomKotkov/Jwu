"""Small synchronous subprocess reader for fail-closed local probes on POSIX."""
from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time

OUTPUT_LIMIT = 8_000_000


class OutputLimitExceeded(OSError):
    """The child exceeded the combined stdout and stderr budget."""


def run(cmd: list[str], *, cwd=None, env=None, timeout: float = 5,
        max_output: int = OUTPUT_LIMIT) -> tuple[int, bytes, bytes]:
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        left = deadline - time.monotonic()
        if left <= 0:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return left

    with subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, start_new_session=True) as proc, selectors.DefaultSelector() as sel:
        out, err = bytearray(), bytearray()
        try:
            sel.register(proc.stdout, selectors.EVENT_READ, out)
            sel.register(proc.stderr, selectors.EVENT_READ, err)
            while sel.get_map():
                for key, _ in sel.select(remaining()):
                    chunk = os.read(key.fd, min(65536, max_output - len(out) - len(err) + 1))
                    if not chunk:
                        sel.unregister(key.fileobj)
                    elif len(out) + len(err) + len(chunk) > max_output:
                        raise OutputLimitExceeded("subprocess output limit exceeded")
                    else:
                        key.data.extend(chunk)
            return proc.wait(timeout=remaining()), bytes(out), bytes(err)
        except BaseException:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
            raise
