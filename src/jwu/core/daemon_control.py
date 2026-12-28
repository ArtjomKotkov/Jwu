"""Лок и сигнал демона для цикла синхронизации и ручного опроса бота."""

import fcntl
import os
import signal
from pathlib import Path

from .config import data_dir


class DaemonError(RuntimeError):
    pass


def lock_path() -> Path:
    return data_dir() / "daemon.lock"


class SingleInstance:
    """Файловый лок на время жизни процесса. ``acquire()`` → False, если уже занят."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or lock_path()
        self._fh = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")  # noqa: SIM115 — держим открытым до release()
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(str(os.getpid()))
        fh.flush()
        self._fh = fh
        return True

    def holder_pid(self) -> int | None:
        """PID процесса, записанный в лок (если файл есть и лок кем-то удерживается)."""
        try:
            text = self.path.read_text().strip()
        except OSError:
            return None
        if not text.isdigit():
            return None
        probe = open(self.path, "a+")  # noqa: SIM115
        try:
            fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return int(text)  # занят — демон жив
        else:
            fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
            return None  # свободен — файл остался от умершего процесса
        finally:
            probe.close()

    def release(self) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
            finally:
                self._fh.close()
                self._fh = None

    def __enter__(self) -> "SingleInstance":
        if not self.acquire():
            raise DaemonError(
                f"Демон уже запущен (pid {self.holder_pid() or '?'}, лок {self.path})."
            )
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def wake(pid: int | None) -> int | None:
    if pid is None:
        return None
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError as exc:
        raise DaemonError(f"Не удалось послать сигнал демону (pid {pid}): {exc}") from exc
    return pid
