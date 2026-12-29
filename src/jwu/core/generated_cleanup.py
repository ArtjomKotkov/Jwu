"""Selective cleanup of outputs witnessed before and after an active job's build."""
from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import sqlite3
import stat
import subprocess
import time

from . import (checkout_generated, cleanup_proof, job_transfer, jobcleanup, jobremoval, jobreports,
               path_purge, recovery_inspect, resource_paths, scratch)


def _target(store, number, session, path, run):
    job = scratch._owner(store, number, session)
    row = store.job_worktree(number)
    if (not row or row["meta"].get("relation") != "owned" or not cleanup_proof.matches(store, job, row)
            or job_transfer.pending_operations(store, job, session)):
        raise ValueError("Нужна собственная подтверждённая копия без незавершённых операций.")
    cleanup_proof.verify_checkout(store, job, row)
    root = resource_paths.canonical(row["ref"])
    if root not in path.parents or path.name not in (".venv", "node_modules", "dist", "build"):
        raise ValueError("Нужен каталог зависимостей или сборки в копии работы.")
    relative = path.relative_to(root)
    if any(part.startswith(".") or part.casefold() in ("node_modules", "dist", "build", "storage", "minio")
           for part in relative.parts[:-1]):
        raise ValueError("Вложенный или служебный каталог не подходит для выборочной уборки.")
    resource_paths.check_job_removal(store.conn, row["id"], str(path))
    jobremoval._canonical(path.parent)
    meta = row["meta"]
    repo = Path(meta["repo"])
    recovery_inspect._operations(root, repo, meta["branch"])
    git = jobremoval._identity(run, root, repo, meta["branch"])
    if git["admin"] != meta["git_admin"]:
        raise ValueError("Изменился Git admin копии.")
    return job, row, git["head"], relative.as_posix()


def _ignored(run, root, rel, head):
    def git(*args):
        return jobremoval._read(run, root, "--literal-pathspecs", *args)

    if (git("ls-tree", "-rz", head, "--", rel) or git("ls-files", "--cached", "-z", "--", rel)
            or run(jobremoval._git(root, "check-ignore", "--quiet", "--", rel + "/")) != (0, "")):
        raise ValueError("Каталог должен целиком игнорироваться Git и не иметь файлов в HEAD и индексе.")
    # Require a reproducible project next to the output, including monorepo lockfiles.
    directory = Path(rel).parent
    python = Path(rel).name == ".venv"
    manifests = ("pyproject.toml", "requirements.txt") if python else ("package.json",)
    locks = ("uv.lock", "poetry.lock", "requirements.txt") if python else (
        "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lock")
    tracked = set(git("ls-files", "--cached", "-z").split("\0"))
    def present(folder, name):
        file = folder / name
        return file.as_posix() in tracked and (root / file).is_file() and not (root / file).is_symlink()
    if not (any(present(directory, n) for n in manifests)
            and any(present(d, n) for d in (directory, *directory.parents) for n in locks)):
        raise ValueError("Не найдены отслеживаемые описание проекта и файл зависимостей.")


def remove_staged(path, anchor, tree, native):
    # Detach the exact directory into private staging. A rebuild at the original
    # name must never become part of this removal.
    stage = path.with_name(".jwu-clean-" + secrets.token_hex(12))
    with path_purge._parent(path) as parent:
        root = os.fstat(parent)
        if (root.st_dev, root.st_ino, native.mount(parent)) != anchor:
            raise ValueError("Изменился родительский каталог.")
        os.mkdir(stage.name, 0o700, dir_fd=parent)
        fd = os.open(stage.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        holder = os.fstat(fd)
        try:
            if (holder.st_uid != os.geteuid() or stat.S_IMODE(holder.st_mode) != 0o700
                    or native.mount(fd) != anchor[2] or os.listdir(fd)
                    or jobremoval._stamp(path.lstat()) != tree[""][0]):
                raise ValueError("Изменилась привязка каталога.")
            native.move_exclusive(parent, path.name, fd, "output")
            stamp, meta, digest = tree[""]
            moved = jobremoval._stamp(os.stat("output", dir_fd=fd, follow_symlinks=False))
            if moved[:-1] != stamp[:-1]:
                raise ValueError("Каталог подменён.")
            tree[""] = moved, meta, digest
            # Renaming doesn't revoke open descriptors held by an earlier build.
            path_purge._idle(stage / "output")
            path_purge._checked_tree(stage / "output", (holder.st_dev, holder.st_ino, anchor[2]), tree, deleted=[])
            if os.path.lexists(path):
                raise ValueError("Во время уборки создан новый каталог. Он сохранён.")
        finally:
            os.close(fd)
            if os.path.samestat(holder, stage.lstat()):
                try:
                    os.rmdir(stage.name, dir_fd=parent)
                except OSError as exc:
                    raise ValueError(f"Уборка прервана. Проверьте сохранённый остаток: {stage}") from exc


def preserve_legacy_origin(store, job):
    """4.4 hashed the relative path with its creator. The path is only known on the next use."""
    prefix = store.workspace_meta_key(f"generated.{job.uid}.")
    for key, raw in store.meta_items(prefix).items():
        proof = json.loads(raw)
        if "version" not in proof and "origin" not in proof:
            proof["origin"] = [job.lifecycle_token, job.assigned_session]
            store.conn.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(proof), key))


def manage(store, number, session, ref, action, *, preview_token="", check_paths=None):
    from . import job_decision
    if action not in ("prepare", "seal", "preview", "remove") or bool(preview_token) != (action == "remove"):
        raise ValueError("Нужны prepare, seal, preview или remove с точным preview_token.")
    path = resource_paths.canonical(ref)
    deadline = time.monotonic() + 75
    run = recovery_inspect._runner(deadline)
    try:
        job, row, head, rel = _target(store, number, session, path, run)
        root = Path(row["ref"])
        _ignored(run, root, rel, head)
        key = f"generated.{job.uid}.{jobcleanup._hash(rel)}"
        binding = jobcleanup._hash([store.workspace_id, job.uid, row, rel])
        saved = store.get_workspace_meta(key)
        result = dict(job_id=number, ref=ref, generated=action)
        native = jobremoval._Native()
        if action == "prepare":
            with store.job_write():
                scratch._owner(store, number, session)
                if os.path.lexists(path) or store.job_worktree(number) != row:
                    raise ValueError("Каталог уже существует или копия изменилась. Присваивать файлы нельзя.")
                with path_purge._parent(path) as parent, jobremoval._anchor(root) as base:
                    if native.mount(parent) != native.mount(base):
                        raise ValueError("Путь выходит за границы монтирования копии.")
                    os.mkdir(path.name, 0o700, dir_fd=parent)
                    with jobremoval._open_node(parent, path.name, native, native.mount(base), directory=True) as (fd, node, _):
                        if os.listdir(fd) or stat.S_IMODE(node.st_mode) != 0o700:
                            raise ValueError("Не удалось создать приватный каталог.")
                        proof = dict(version=2, binding=binding, nonce=secrets.token_hex(16), directory=jobreports._inode(node),
                                     parent=jobreports._inode(os.fstat(parent)))
                        store.write_workspace_meta_locked(key, json.dumps(proof))
            return result
        proof = json.loads(saved or "{}")
        if "version" not in proof:
            origin = proof.get("origin", [job.lifecycle_token, session])
            binding = jobcleanup._hash([*origin, row, rel])
        if proof.get("binding") != binding:
            raise ValueError("Нет подтверждения отсутствия каталога перед сборкой этой работы.")
        tree = {}
        with path_purge._parent(path) as parent, jobremoval._anchor(root) as base:
            node = os.fstat(parent)
            anchor = node.st_dev, node.st_ino, native.mount(parent)
            if (native.mount(base) != anchor[2] or jobreports._inode(node) != proof["parent"]
                    or jobreports._inode(path.lstat()) != proof["directory"]
                    or stat.S_IMODE(path.lstat().st_mode) != 0o700):
                raise ValueError("Каталог заменён или перестал быть приватным.")
            digest, count, size = checkout_generated.snapshot(parent, path.name, native, anchor[2], deadline, receipt=tree)
        result.update(entries=count, bytes=size)
        if not count or ("digest" in proof and proof["digest"] != digest):
            raise ValueError("Каталог пуст или изменился после сборки.")
        if action == "seal":
            path_purge._idle(path)
            with store.job_write():
                scratch._owner(store, number, session)
                if store.get_workspace_meta(key) != saved or store.job_worktree(number) != row:
                    raise ValueError("Регистрация изменилась.")
                store.write_workspace_meta_locked(key, json.dumps(dict(proof, digest=digest)))
            return result
        if proof.get("digest") != digest:
            raise ValueError("Нет зафиксированного результата сборки.")
        if check_paths:
            check_paths([ref])
        jobremoval.check_mounts(path, None, containers_meta=[
            r["meta"] for r in store.job_resources(number) if r["kind"] in ("compose", "container")])
        path_purge._idle(path)
        revision = job_decision.cleanup_revision(store, job)
        token = jobcleanup._hash([proof, head, repr(anchor), revision, job.lifecycle_token, session])
        if action == "preview":
            return dict(result, preview_token=token)
        if preview_token != token or _target(store, number, session, path, run)[1:] != (row, head, rel):
            raise ValueError("Снимок изменился. Нужно новое превью.")
        admin = Path(row["meta"]["git_admin"])
        locks = jobremoval._ref_locks(run, root, Path(row["meta"]["repo"]) / ".git", row["meta"]["branch"], head)
        with jobremoval._hold_locks((*locks, admin / "index.lock", admin / "HEAD.lock")):
            _ignored(run, root, rel, head)
            with store.job_write():
                scratch._owner(store, number, session)
                job_decision.require_cleanup(store, job, revision)
                if (store.get_workspace_meta(key) != saved or store.job_worktree(number) != row
                        or job_transfer.pending_operations(store, job, session)):
                    raise ValueError("Работа или регистрация изменилась.")
                resource_paths.check_job_removal(store.conn, row["id"], ref)
                remove_staged(path, anchor, tree, native)
                store.conn.execute("DELETE FROM meta WHERE key=?", (store.workspace_meta_key(key),))
                store._insert_job_record(number, f"Удалён результат сборки {rel}: {count} объектов, {size} байт.")
        return dict(result, removed=True)
    except (jobremoval.Keep, recovery_inspect._Blocked, OSError, RuntimeError,
            sqlite3.Error, subprocess.SubprocessError) as exc:
        raise ValueError(f"Выборочная уборка недоступна: {exc}") from exc
