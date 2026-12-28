"""Single-file scratch reports allocated by Jwu, never adopted from a caller's path."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from . import bounded_process, resource_paths
from .jobremoval import Keep, Uncertain, _canonical

# A resource owns exactly one of these names, not a directory tree.
KINDS = {
    "test": ("test.log", {"test-pass", "test-fail"}),
    "migration": ("migration.log", {"test-pass", "test-fail", "summary"}),
    "review": ("review.diff", {"review"}),
    "stand": ("stand.toml", {"decision", "summary"}),
}
_EVIDENCE_KINDS = {"test-pass", "test-fail", "review", "decision", "summary", "warning", "remark"}


def _owner(store, job_id: int, session: str):
    from .jobcleanup import _job, _owner as cleanup_owner
    from .job_access import require_write

    job = _job(store, job_id)
    try:
        require_write(store, job_id)
    except ValueError as exc:
        raise Keep(str(exc)) from exc
    claim = cleanup_owner(job, session)
    if job.status != "active" or claim is None:
        raise Keep("Нужен подтверждённый владелец активной работы")
    return job, claim


def _temp_root() -> Path:
    # Do not let a different TMPDIR in each local client choose a deletion root.
    return Path("/tmp").resolve(strict=True)


def _inode(info: os.stat_result) -> list[int | float]:
    # Birth time, where provided, distinguishes a reused inode before sealing.
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime", 0)]


def _stamp(info: os.stat_result) -> list:
    return [*_inode(info), info.st_mode, info.st_uid, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0)]


def _location(job, res: dict) -> tuple[Path, str]:
    path = resource_paths.canonical(res["ref"])
    purpose = res["meta"].get("purpose")
    if (path.parent != _temp_root() or not re.fullmatch(rf"jwu-report-{job.uid}-[a-z0-9_]+", path.name)
            or purpose not in KINDS):
        raise Keep("не подтверждён временный отчёт, созданный Jwu")
    _canonical(path)
    return path, KINDS[purpose][0]


def check_registry(store, res: dict) -> None:
    try:
        resource_paths.check_job_removal(store.conn, res["id"], res["ref"])
        path = Path(res["ref"])
        if (any(os.path.lexists(parent / ".git") for parent in (path, *path.parents))
                or any(resource_paths.overlaps(path, Path(row["path"]).resolve())
                       for row in store.conn.execute("SELECT path FROM workspace_paths"))):
            raise Keep("каталог отчёта пересекается с репозиторием или путём воркспейса")
    except (ValueError, OSError, RuntimeError) as exc:
        raise Keep("не удалось доказать исключительное владение каталогом отчёта") from exc


def _evidence(job, res: dict, ids: list[int], path: Path, name: str) -> None:
    records = [r for r in job.records if r.id in ids and r.ts >= res["created_at"]]
    required = KINDS[res["meta"]["purpose"]][1]
    if (not ids or len(records) != len(ids) or not required.intersection(r.kind for r in records)
            or any(r.kind not in _EVIDENCE_KINDS or not r.text.strip()
                   or any(ref in r.text for ref in ("jwu-report-", name, str(path.parent) + "/", "/tmp/", "file://"))
                   or re.fullmatch(r"s*(?:[.*?](.*?)|(?:S+://|/|./|../)S+)s*", r.text)
                   for r in records)):
        raise Keep("Нужны записи с результатом и доказательствами в журнале этой работы, а не ссылки на файлы")


def _idle(path: Path, name: str) -> None:
    # Check the directory itself (e.g. cwd) and the one managed file. No recursive scan.
    try:
        scan = bounded_process.run(["lsof", "-nP", "-Fpcfan", "--", str(path), str(path / name)], cwd="/")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Keep("не удалось проверить занятость отчёта через lsof") from exc
    if scan[1]:
        raise Keep("отчёт или его каталог ещё используется")
    if scan != (1, b"", b""):
        raise Keep("lsof не подтвердил, что отчёт свободен")


@contextmanager
def _open_dir(path: Path):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(path.parent, flags)
    try:
        directory = os.open(path.name, flags, dir_fd=parent)
        try:
            yield parent, directory
        finally:
            os.close(directory)
    finally:
        os.close(parent)


def _state(path: Path, name: str, res: dict, parent: int, directory: int) -> dict:
    meta = res["meta"]
    root = os.fstat(directory)
    if (_inode(root) != meta.get("directory") or root.st_uid != os.geteuid()
            or stat.S_IMODE(root.st_mode) != 0o700 or root.st_dev != os.fstat(parent).st_dev
            or _stamp(root) != _stamp(os.stat(path.name, dir_fd=parent, follow_symlinks=False))):
        raise Keep("каталог отчёта изменён или перестал быть приватным")
    with os.scandir(directory) as entries:
        first = next(entries, None)
        if first is None or first.name != name or next(entries, None) is not None:
            raise Keep("неизвестные или отсутствующие файлы; каталог сохранён целиком")
    if _stamp(os.fstat(directory)) != meta.get("allocated_directory"):
        raise Keep("содержимое каталога менялось; исходный временный файл не подтверждён")
    info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if (_inode(info) != meta.get("file") or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid() or info.st_dev != root.st_dev or stat.S_IMODE(info.st_mode) != 0o600):
        raise Keep("файл отчёта заменён, не приватный или имеет другую ссылку")
    return {"directory": _stamp(root), "file": _stamp(info)}


def _read_state(job, res: dict, *, check_idle: bool) -> dict:
    try:
        path, name = _location(job, res)
        with _open_dir(path) as (parent, directory):
            state = _state(path, name, res, parent, directory)
        if check_idle:
            _idle(path, name)
        return state
    except (OSError, ValueError, RuntimeError) as exc:
        raise Keep("не удалось сверить временный отчёт или его каталог") from exc


def start(store, job_id: int, session: str, purpose: str) -> dict:
    if purpose not in KINDS:
        raise Keep("неизвестный тип временного отчёта")
    name = KINDS[purpose][0]
    with store.job_write():
        job, claim = _owner(store, job_id, session)
        store._require_job_not_removing(job.id, job.uid)
        root = _temp_root()
        # A system temporary directory itself may have been registered for another use.
        probe = root / f"jwu-report-{job.uid}-probe"
        _canonical(probe)
        check_registry(store, {"id": 0, "ref": str(probe)})
        path = Path(tempfile.mkdtemp(prefix=f"jwu-report-{job.uid}-", dir=root))
        fd = os.open(path / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            info = path.lstat()
            meta = {"relation": "owned", "purpose": purpose, "claim": claim,
                    "generation": hashlib.sha256(job.lifecycle_token.encode()).hexdigest(),
                    "directory": _inode(info), "allocated_directory": _stamp(info),
                    "file": _inode(os.fstat(fd))}
        finally:
            os.close(fd)
        rid = store._insert_job_resource(job.uid, "report", str(path), meta)
    return {"resource_id": rid, "purpose": purpose, "file": str(path / name), "directory": str(path)}


def ready(store, job_id: int, session: str, resource_id: int, ids: list[int]) -> dict:
    job, claim = _owner(store, job_id, session)
    res = next((r for r in store.job_resources(job_id) if r["id"] == resource_id and r["kind"] == "report"), None)
    generation = hashlib.sha256(job.lifecycle_token.encode()).hexdigest()
    if (res is None or res["meta"].get("claim") != claim
            or res["meta"].get("generation", generation) != generation
            or ("generation" not in res["meta"] and store.conn.execute(
                "SELECT 1 FROM jobs WHERE id=? AND previous_lifecycle_token!=''", (job.uid,)
            ).fetchone())):
        raise Keep("Нужен временный отчёт, выделенный этому владельцу работы")
    check_evidence(job, res, ids)
    state = _read_state(job, res, check_idle=True)
    with store.job_write():
        current, owner = _owner(store, job_id, session)
        if (current.uid != job.uid or current.lifecycle_token != job.lifecycle_token or owner != claim
                or res not in store.job_resources(job_id)):
            raise Keep("работа или отчёт изменились при проверке")
        store._require_job_not_removing(job.id, job.uid)
        check_ready(store, current, res, ids)
        if _read_state(job, res, check_idle=False) != state:
            raise Keep("отчёт изменился при проверке")
        sealed = {"state": state, "records": sorted(ids)}
        previous = res["meta"].get("ready")
        if previous is not None and previous != sealed:
            raise Keep("отчёт уже зафиксирован; изменившийся отчёт не перезаписывается")
        if previous is None:
            from . import cleanup_proof
            metadata = {**res["meta"], "ready": sealed}
            store.conn.execute("UPDATE job_resources SET meta = ? WHERE id = ?", (json.dumps(metadata), resource_id))
            cleanup_proof.remember(store, current, resource_id)
    return {"resource_id": resource_id, "records": sealed["records"]}


def check_evidence(job, res: dict, ids: list[int]) -> None:
    try:
        path, name = _location(job, res)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Keep("не подтверждён исходный каталог отчёта") from exc
    _evidence(job, res, ids, path, name)


def check_ready(store, job, res: dict, ids: list[int]) -> None:
    check_registry(store, res)
    check_evidence(job, res, ids)
    if res["meta"]["purpose"] == "stand" and store.conn.execute(
        "SELECT 1 FROM job_resources WHERE job_id = ? AND removed_at = '' "
        "AND kind IN ('compose', 'container') LIMIT 1", (job.uid,),
    ).fetchone():
        raise Keep("у работы ещё зарегистрирован стенд; его временный конфиг сохранён")


def snapshot(store, job, res: dict, claim: int) -> dict:
    sealed = res["meta"].get("ready")
    # Cleanup already authenticated the current executor. A sealed report can
    # outlive its author; validate its original claim within this job only.
    original = res["meta"].get("claim")
    if (not claim or not sealed or type(original) is not int or
            (original != -job.uid and not any(
                r.id == original and r.kind == "note" and re.fullmatch(r"Взято сессией\s*«[^»]+»(?::[^\n]*)?", r.text)
                for r in job.records))):
        raise Keep("отчёт ещё используется или владелец не зафиксировал готовность и записи журнала")
    check_ready(store, job, res, sealed["records"])
    state = _read_state(job, res, check_idle=True)
    if state != sealed["state"]:
        raise Keep("зафиксированный отчёт или его каталог изменился; удаление запрещено")
    return sealed


def remove(store, job, res: dict, expected: dict) -> None:
    unlinked = False
    try:
        path, name = _location(job, res)
        _idle(path, name)
        # The durable reservation already excludes lifecycle/owner writes.
        # Serialize the final two filesystem calls with workspace bindings and
        # journal removal as well, without holding the lock across lsof.
        with store.job_write(), _open_dir(path) as (parent, directory):
            current = store.get_job(job.id)
            if current is None or current.uid != job.uid or res not in store.job_resources(job.id):
                raise Keep("регистрация отчёта или работа исчезла")
            check_ready(store, current, res, expected["records"])
            if _state(path, name, res, parent, directory) != expected["state"]:
                raise Keep("отчёт изменился после превью")
            os.unlink(name, dir_fd=directory)
            unlinked = True
            if _inode(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) != res["meta"]["directory"]:
                raise Uncertain("файл удалён, исходный каталог заменён; нужна ручная сверка")
            os.rmdir(path.name, dir_fd=parent)  # never remove any other entry
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        if unlinked:
            raise Uncertain("файл удалён, удаление каталога не подтверждено; нужна ручная сверка") from exc
        raise Keep("не удалось повторно сверить или удалить временный файл") from exc


def details(res: dict, expected: dict) -> dict:
    # Read the registered name, not the content or a hash of secrets in a config.
    name = KINDS[res["meta"]["purpose"]][0]
    return {"file": str(Path(res["ref"]) / name), "records": expected["records"]}


def record_removal(store, job, res: dict, expected: dict) -> dict:
    check_registry(store, res)
    check_evidence(job, res, expected["records"])
    try:
        os.lstat(res["ref"])
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Keep("не удалось проверить отсутствие каталога отчёта") from exc
    else:
        raise Keep("каталог отчёта остался или появился снова; нужна сверка")
    if store.conn.execute(
        "UPDATE job_resources SET removed_at = datetime('now') WHERE id = ? AND job_id = ? AND workspace_id = ? "
        "AND kind = 'report' AND removed_at = ''", (res["id"], job.uid, store.workspace_id),
    ).rowcount != 1:
        raise Keep("не удалось сверить реестр удалённого отчёта")
    refs = ", ".join(f"#{record_id}" for record_id in expected["records"])
    store._insert_job_record(job.id, f"Убраны временный отчёт и его каталог, ресурс #{res['id']}. Результат в журнале: {refs}.")
    return details(res, expected)
