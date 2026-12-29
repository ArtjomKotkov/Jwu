"""Shared checks for Git context attached to a job."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from . import bounded_process, gitinfo, linked_worktree


def _journal_git(cmd: list[str]) -> tuple[int, str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1",
               GIT_TERMINAL_PROMPT="0")
    try:
        code, stdout, stderr = bounded_process.run(cmd, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return 2, ""
    return (2 if stderr else code), os.fsdecode(stdout)


def _journal_rebase_branch(admin: Path, branch: str) -> bool:
    states = [p for p in (admin / "rebase-merge", admin / "rebase-apply") if p.exists() or p.is_symlink()]
    if len(states) != 1:
        return False
    state = states[0]
    files = [state / name for name in ("head-name", "onto", "orig-head")]
    if (state.is_symlink() or not state.is_dir()
            or any(p.is_symlink() or not p.is_file() for p in files)
            or (state.name == "rebase-apply" and not (state / "rebasing").is_file())):
        return False
    expected = os.fsencode(f"refs/heads/{branch}\n")
    try:
        with files[0].open("rb") as fd:
            return fd.read(len(expected) + 1) == expected
    except OSError:
        return False


def checkout_state(path: Path, copy: dict) -> tuple[str, str]:
    registered = Path(copy["ref"])
    if path.is_symlink() or path.resolve() != registered.resolve():
        raise ValueError("cwd не является корнем зарегистрированной рабочей копии этой работы")
    source, expected_branch = Path(copy["meta"]["repo"]), copy["meta"]["branch"]
    identity = linked_worktree.identify(_journal_git, registered, source=source, detached=True)
    if identity.main != source.resolve():
        raise ValueError("cwd не связан с основным репозиторием этой работы")
    if identity.branch != expected_branch and (
        identity.branch or not _journal_rebase_branch(identity.admin, expected_branch)
    ):
        raise ValueError("cwd не подтверждает зарегистрированную ветку этой работы")
    return identity.branch, identity.head[:12]


def add_record(store, job_id: int, text: str, *, kind: str, status: str | None,
               cwd: str | None = None, suite_id: str = "", resolves_id: int | None = None,
               supersedes_id: int | None = None):
    from .job_access import require_write

    job = store._job_transition_row(job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    require_write(store, job_id, external=True)
    branch, commit = "", ""
    copy = None
    if cwd is not None:
        path = Path(cwd)
        if not path.is_absolute() or not path.is_dir():
            raise ValueError("cwd должен быть существующим абсолютным путём")
        copy = store.job_worktree(job_id)
        if copy is not None:
            branch, commit = checkout_state(path, copy)
        else:
            root = path.resolve()
            allowed = store.workspace_paths(store.workspace_id)
            if root not in {Path(p.path).resolve() for p in allowed} or gitinfo.find_repo_root(root) != root:
                raise ValueError("cwd не является подтверждённым корнем репозитория этой работы")
            branch, commit = gitinfo.head_state(root)
    from . import scratch
    observations = []
    if kind in ("test-pass", "test-fail", "review"):
        owner = store.get_job(job_id)
        observations = scratch.checkpoints(store, owner)
    with store.job_write():
        require_write(store, job_id, external=True)
        current = store._job_transition_row(job_id)
        if (current != job
                or (cwd is not None and store.job_worktree(job_id) != copy)):
            raise ValueError(f"Работа #{job_id} или её рабочая копия изменилась; повторите проверку")
        if kind == "bug-resolved":
            from .handoff import _open_bugs, bug_ref

            pending = _open_bugs(store.get_job(job_id).records)
            if status or len(pending) > 1:
                bug = next((b for b in pending if status == f"bug:{b.id}"), None)
                if bug is None or sum(bug_ref(b) == bug_ref(bug) for b in pending) != 1:
                    raise ValueError("Укажите однозначный открытый баг этой работы: status=bug:<ID записи>")
                status = bug_ref(bug)
            elif pending:
                status = bug_ref(pending[0])
        if observations:
            scratch.save_checkpoints(store, owner, observations)
        return store._insert_job_record(job_id, text, kind=kind, status=status, branch=branch,
                                        commit=commit, suite_id=suite_id, resolves_id=resolves_id,
                                        supersedes_id=supersedes_id)
