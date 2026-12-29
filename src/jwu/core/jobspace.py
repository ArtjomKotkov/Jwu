"""Рабочее место работы: свои git-копии, свой стенд, уборка и контроль свободного места.

Работа, которая правит код, получает не более одной **рабочей копии** (git worktree)
суммарно — в общей папке воркспейса (настройка ``jobs.dir``), с номером работы в имени:
``<папка>/backend-job7-DEMO-1``. Чистый анализ копию не заводит.

Всё, что работа создаёт, запоминается в ``job_resources``: копии, docker-ресурсы, каталоги
кеша. Docker-ресурсы стенда дополнительно помечаются jwu.job=<id>. Метка помогает инвентаризации,
но не даёт права на удаление. Закрытие сохраняет ресурсы; точная уборка — в jobcleanup.

Место на диске проверяется перед созданием копии и подъёмом стенда (``check_space``):
docker и агент виснут на полном диске. Два порога: мягкий ``disk.min_free_gb`` (20 ГБ) —
ниже него копия создаётся только с разрешения пользователя (``low_disk_ok``), и жёсткий
``disk.hard_min_free_gb`` (14 ГБ) — ниже него отказ всегда.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from . import linked_worktree, resource_paths
from .gitpolicy import audited_operation
from .store import JobWorktreeConflict

if TYPE_CHECKING:
    from .models import Job
    from .store import Store

JOBS_DIR_SETTING = "jobs.dir"
DISK_MIN_SETTING = "disk.min_free_gb"
DEFAULT_MIN_FREE_GB = 20.0
DISK_HARD_SETTING = "disk.hard_min_free_gb"
DEFAULT_HARD_MIN_FREE_GB = 14.0
LABEL = "jwu.job"
RESOURCE_KINDS = ("worktree", "container", "volume", "network", "image", "compose", "path", "port")
PORTS_BASE_SETTING = "ports.base"
DEFAULT_PORTS_BASE = 20000
PORTS_SPAN = 10000

Runner = Callable[[list[str]], tuple[int, str]]


class JobSpaceError(RuntimeError):
    pass


def _run(cmd: list[str], cwd: Optional[str] = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: не найден"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(cmd)}: таймаут"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


# Метка docker, compose-проект и папка копии держатся за ВНУТРЕННИЙ id работы (``Job.uid``):
# номер работы свой в каждом воркспейсе, а уборка (sweep) разбирает эти имена по всем сразу.


def label(uid: int) -> str:
    return f"{LABEL}={uid}"


def compose_project(uid: int) -> str:
    return f"jwu-job{uid}"


def docker_names(job: "Job") -> dict:
    """Готовые имена для стенда работы — агент берёт их как есть, а не собирает из номера."""
    return {"label": label(job.uid), "compose_project": compose_project(job.uid)}


# --------------------------------------------------------------------------- #
# Настройки
# --------------------------------------------------------------------------- #


def jobs_dir(store: "Store", workspace_id: int) -> Optional[Path]:
    raw = (store.workspace_settings(workspace_id).get(JOBS_DIR_SETTING) or "").strip()
    return Path(raw).expanduser() if raw else None


def set_jobs_dir(store: "Store", workspace_id: int, path: str) -> Path:
    from .job_history import depends_on_anchor

    target = Path(path).expanduser().resolve()
    with store.worktree_write():
        previous = jobs_dir(store, workspace_id)
        if previous != target and depends_on_anchor(store, workspace_id):
            raise JobSpaceError("Сначала сверьте зарегистрированные рабочие копии и брони. Папка не изменена.")
        target.mkdir(parents=True, exist_ok=True)
        store.set_workspace_settings(workspace_id, {JOBS_DIR_SETTING: str(target)})
    return target


def _gb_setting(store: "Store", workspace_id: int, key: str, default: float) -> float:
    raw = (store.workspace_settings(workspace_id).get(key) or "").strip()
    try:
        return max(0.0, float(raw.replace(",", "."))) if raw else default
    except ValueError:
        return default


def min_free_gb(store: "Store", workspace_id: int) -> float:
    """Мягкий порог: ниже — копия только с разрешения пользователя."""
    return _gb_setting(store, workspace_id, DISK_MIN_SETTING, DEFAULT_MIN_FREE_GB)


def hard_min_free_gb(store: "Store", workspace_id: int) -> float:
    """Жёсткий порог: ниже — отказ всегда. Не выше мягкого."""
    return min(_gb_setting(store, workspace_id, DISK_HARD_SETTING, DEFAULT_HARD_MIN_FREE_GB),
               min_free_gb(store, workspace_id))


def set_min_free_gb(store: "Store", workspace_id: int, value: float) -> float:
    store.set_workspace_settings(workspace_id, {DISK_MIN_SETTING: str(max(0.0, float(value)))})
    return min_free_gb(store, workspace_id)


def set_hard_min_free_gb(store: "Store", workspace_id: int, value: float) -> float:
    store.set_workspace_settings(workspace_id, {DISK_HARD_SETTING: str(max(0.0, float(value)))})
    return hard_min_free_gb(store, workspace_id)


# --------------------------------------------------------------------------- #
# Место на диске
# --------------------------------------------------------------------------- #


@dataclass
class DiskReport:
    path: str
    free_gb: float
    total_gb: float
    min_free_gb: float
    hard_min_free_gb: float = 0.0
    docker: dict = field(default_factory=dict)    # {"images": "12GB (5GB reclaimable)", …}
    leftovers: list[dict] = field(default_factory=list)   # неубранное у закрытых работ

    @property
    def ok(self) -> bool:
        return self.free_gb >= self.min_free_gb

    @property
    def hard_ok(self) -> bool:
        """Выше жёсткого порога: ниже мягкого копию можно создать с разрешения."""
        return self.free_gb >= self.hard_min_free_gb

    def to_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok, "hard_ok": self.hard_ok}

    def summary(self) -> str:
        mark = "ок" if self.ok else ("МАЛО" if self.hard_ok else "КРИТИЧНО МАЛО")
        hard = f", жёсткий {self.hard_min_free_gb:.0f}" if self.hard_min_free_gb else ""
        return (f"свободно {self.free_gb:.1f} из {self.total_gb:.0f} ГБ "
                f"(порог {self.min_free_gb:.0f}{hard}) — {mark}")


def _existing(path: Path) -> Path:
    while not path.exists() and path != path.parent:
        path = path.parent
    return path


def docker_usage(runner: Runner = _run) -> dict:
    """``docker system df``: сколько занимают образы, контейнеры, вольюмы, кеш сборки."""
    from . import jobcleanup
    try:
        docker = jobcleanup._Docker(jobcleanup._run if runner is _run else runner)
        out = jobcleanup._read(docker.runner, docker.cmd("system", "df", "--format", "{{json .}}"),
                               "Нет данных об использовании Docker")
        docker.check_daemon()
    except (jobcleanup._Keep, OSError, ValueError):
        return {}
    usage: dict[str, str] = {}
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            usage[str(row.get("Type", "?"))] = f"{row.get('Size', '?')} (можно освободить {row.get('Reclaimable', '?')})"
    return usage


def check_space(store: "Store", workspace_id: int, path: Optional[str] = None, *,
                with_docker: bool = True, runner: Runner = _run) -> DiskReport:
    """Свободное место там, где будут копии (или ``path``), плюс docker и неубранное."""
    target = Path(path).expanduser() if path else (jobs_dir(store, workspace_id) or Path.home())
    usage = shutil.disk_usage(_existing(target))
    leftovers = [r for r in store.all_open_job_resources() if r["job_status"] in ("done", "cancelled")]
    return DiskReport(path=str(target), free_gb=usage.free / 1024 ** 3, total_gb=usage.total / 1024 ** 3,
                      min_free_gb=min_free_gb(store, workspace_id),
                      hard_min_free_gb=hard_min_free_gb(store, workspace_id),
                      docker=docker_usage(runner) if with_docker else {}, leftovers=leftovers)


def require_space(store: "Store", workspace_id: int, path: Optional[str] = None, *,
                  low_disk_ok: bool = False, runner: Runner = _run) -> DiskReport:
    """Хватает ли места. Ниже мягкого порога — только с ``low_disk_ok`` (разрешение
    пользователя), ниже жёсткого — отказ всегда."""
    report = check_space(store, workspace_id, path, runner=runner)
    if report.ok or (low_disk_ok and report.hard_ok):
        return report
    hint = ""
    if report.leftovers:
        jobs = sorted({r["job_id"] for r in report.leftovers})
        hint = f" Не убрано у закрытых работ: {', '.join(f'#{j}' for j in jobs)} — jwu job resources ID."
    if not report.hard_ok:
        raise JobSpaceError(f"Мало места: {report.summary()} — ниже жёсткого порога, обойти нельзя.{hint} "
                            "Освободи место, потом продолжай.")
    raise JobSpaceError(f"Мало места: {report.summary()}.{hint} Освободи место — или обойди порог с "
                        "разрешения пользователя: спроси его и после «да» повтори с low_disk_ok=True "
                        "(в CLI --low-disk-ok).")


# --------------------------------------------------------------------------- #
# Рабочие копии
# --------------------------------------------------------------------------- #


def _slug(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-")


def tree_uid(uid: int, meta: dict) -> int:
    origin = meta.get("origin_uid", uid)
    if type(origin) is not int or origin <= 0:
        raise ValueError("Не подтверждён исходный номер рабочей копии")
    return origin


def worktree_name(repo: Path, job: "Job", meta: dict | None = None) -> str:
    anchor = job.task_key or job.feature_key
    uid = tree_uid(job.uid, meta or {})
    return _slug(f"{repo.name}-job{uid}" + (f"-{anchor}" if anchor else ""))


def _repo_root(path: str, runner: Runner) -> Path:
    code, out = runner(["git", "-C", str(Path(path).expanduser()), "rev-parse", "--show-toplevel"])
    if code != 0:
        raise JobSpaceError(f"не git-репозиторий: {path}")
    return Path(out).resolve()


def _checked_worktree(path: Path, source: Path, branch: str, runner: Runner) -> linked_worktree.Identity:
    try:
        identity = linked_worktree.identify(runner, path, source=source)
    except linked_worktree.WorktreeIdentityError as exc:
        raise JobSpaceError(str(exc)) from exc
    if identity.branch != branch:
        raise JobSpaceError(f"Рабочая копия {path} не совпадает с зарегистрированными репозиторием и веткой")
    return identity


def _registered_copy(store: "Store", job_id: int) -> dict | None:
    try:
        return store.job_worktree(job_id)
    except JobWorktreeConflict as exc:
        raise JobSpaceError(str(exc)) from exc


def _reuse_worktree(store: "Store", job: "Job", res: dict, path: Path, repo_root: Path,
                    branch: str, runner: Runner) -> dict:
    source, bound_branch = res["meta"]["repo"], res["meta"]["branch"]
    if Path(res["ref"]).resolve() != path.resolve() or Path(source).resolve() != repo_root or bound_branch != branch:
        raise JobSpaceError(f"У работы #{res['job_id']} уже есть другая рабочая копия: {res['ref']} ({source}, {bound_branch})")

    def validate(current: dict | None) -> dict:
        if current != res:
            raise JobSpaceError("Регистрация рабочей копии изменилась; повтори проверку")
        identity = _checked_worktree(Path(res["ref"]), repo_root, branch, runner)
        if (identity.root != path or identity.main != repo_root
                or any(res["meta"].get(k) != v for k, v in identity.registration_meta().items())):
            raise JobSpaceError("Git-идентификаторы рабочей копии изменились. Нужна сверка.")
        return res["meta"]

    try:
        store.register_job_worktree(job.id, res["ref"], validate=validate, expected=(job.uid, job.lifecycle_token))
    except (JobWorktreeConflict, sqlite3.Error) as exc:
        raise JobSpaceError(f"Не удалось подтвердить регистрацию рабочей копии: {exc}") from exc
    return {**res, "created": False}


def _require_workspace_repo(store: "Store", repo: Path) -> None:
    for entry in store.workspace_paths(store.workspace_id):
        try:
            if resource_paths.canonical(entry.path) == repo:
                return
        except resource_paths.PathConflict:
            continue
    raise JobSpaceError("Исходный репозиторий рабочей копии не зарегистрирован в текущем воркспейсе")


def register_resource(store: "Store", job_id: int, kind: str, ref: str, *, shared_mcp: bool = False,
                      runner: Runner = _run, relation: str | None = None, session: str = "") -> int:
    from . import job_access, resource_inventory

    try:
        job_access.require_write(store, job_id)
        if kind == 'port' and not _valid_port(ref):
            raise JobSpaceError('Укажите номер порта от 1 до 65535')
        expected = store.resource_generation(job_id)
        if not any(r["kind"] == kind and (kind == "worktree" or r["ref"] == ref)
                   for r in store.job_resources(job_id)):
            store.require_resource_executor(expected[0], session)
        extra = resource_inventory.registration_meta(
            kind, relation, runner=None if runner is _run else runner, ref=ref,
        ) if relation is not None else {}
        if kind != "worktree":
            rid = store.add_job_resource(job_id, kind, ref, extra or None, expected=expected, session=session)
            if extra:
                row = next(r for r in store.job_resources(job_id) if r['id'] == rid)
                if any(row['meta'].get(k) != value for k, value in extra.items()):
                    raise JobSpaceError('Ресурс уже зарегистрирован с другой принадлежностью или на другом хосте')
            return rid
        # A shared MCP process cannot interpret a client's cwd or home directory.
        path = resource_paths.canonical(ref) if shared_mcp else Path(ref).expanduser().absolute()
        canonical_ref = str(path.resolve())
    except (resource_paths.PathConflict, ValueError, sqlite3.Error, OSError, RuntimeError) as exc:
        raise JobSpaceError(str(exc)) from exc

    def validate(current: dict | None) -> dict:
        if current is None:
            identity = linked_worktree.identify(runner, path)
            if str(identity.root) != canonical_ref:
                raise JobSpaceError("Путь рабочей копии изменился; повтори проверку")
            if shared_mcp:
                _require_workspace_repo(store, identity.main)
            meta = {"repo": str(identity.main), "branch": identity.branch, **extra}
            if relation == "owned":
                meta.update(identity.registration_meta())
            return meta
        registered, meta = current["ref"], current["meta"]
        if any(meta.get(k) != value for k, value in extra.items()):
            raise JobSpaceError('Копия уже зарегистрирована с другой принадлежностью')
        if path.is_symlink() or Path(registered).resolve() != path.resolve():
            raise JobSpaceError(f"У работы #{job_id} уже есть рабочая копия {registered}")
        identity = _checked_worktree(Path(registered), Path(meta["repo"]), meta["branch"], runner)
        if shared_mcp:
            _require_workspace_repo(store, identity.main)
            if Path(meta["repo"]) != identity.main:
                raise JobSpaceError("Реестр не подтверждает точный исходный репозиторий рабочей копии")
        return meta

    try:
        return store.register_job_worktree(job_id, canonical_ref, validate=validate, expected=expected, session=session)
    except (JobWorktreeConflict, linked_worktree.WorktreeIdentityError, sqlite3.Error) as exc:
        raise JobSpaceError(str(exc)) from exc


def _check_stand(resources, root, runner, admin=None):
    from . import jobcleanup, jobremoval

    if any(r["kind"] not in {"worktree", "container", "network", "port", "report"} for r in resources):
        raise JobSpaceError("Не подтверждена независимость ресурсов прежней работы.")
    try:
        jobremoval.check_mounts(root, admin, runner=None if runner is _run else runner,
                                containers_meta=[r["meta"] for r in resources if r["kind"] == "container"])
    except (jobremoval.Keep, jobcleanup._Keep) as exc:
        raise JobSpaceError(str(exc)) from exc


def _origin(runner, root):
    urls = []
    for extra in ([], ["--push"]):
        code, url = runner(["git", "-C", str(root), "remote", "get-url", "--all", *extra, "origin"])
        if code or len(url.splitlines()) != 1:
            raise JobSpaceError("Не подтверждён единственный адрес origin.")
        urls.append(url.strip())
    if urls[0] != urls[1]:
        raise JobSpaceError("Адреса чтения и записи origin различаются.")
    return urls[0]


def _inherit_tree(store, job, repo, branch, path, pending, runner, session, *, inspect_only=False):
    from . import jobcleanup, jobremoval, recovery_inspect
    try:
        entries = linked_worktree.entries(runner, repo)
        occupied = [e for e in entries if f"branch refs/heads/{branch}" in e.fields]
        if pending and (pending != (str(path), str(repo), branch) or not occupied
                        or any(e.path.resolve() == path for e in entries)):
            raise JobSpaceError("Незавершённая резервация рабочей копии; нужна сверка.")
        if not occupied:
            return None
        if len(occupied) != 1 or occupied[0].path.parent != path.parent:
            raise JobSpaceError(f"Ветка {branch} уже открыта вне доступных копий работы.")
        root = occupied[0].path
        old, tree = store.previous_pr_tree(job, str(root))
        meta = tree["meta"]
        identity = _checked_worktree(root, repo, branch, runner)
        if (root != identity.root or meta["repo"] != str(repo) or meta["branch"] != branch
                or root.name != worktree_name(repo, old, meta) or identity.entry.lock is not None
                or identity.entry.prunable or any(meta.get(k) != v for k, v in identity.registration_meta().items())):
            raise JobSpaceError("Не подтверждена исходная копия завершённой работы.")
        remote = _origin(runner, root)
        store.require_pr_head(job, old, remote, branch, identity.head)
        if inspect_only:
            return True
        resources = store.job_resources(old.id)
        try:
            content = recovery_inspect.require_clean_tree(tree)
            _check_stand(resources, root, runner, identity.admin)
            if content != recovery_inspect.require_clean_tree(tree):
                raise JobSpaceError("Содержимое копии изменилось во время проверки.")
        except JobWorktreeConflict as exc:
            raise JobSpaceError(f"Ветку занимает копия закрытой работы №{old.id}. {exc} "
                                "Перед уборкой проверьте оставшиеся файлы.") from exc
        locks = jobremoval._ref_locks(runner, root, identity.common, branch, identity.head)
        with jobremoval._hold_locks((*locks, identity.admin / "index.lock", identity.admin / "HEAD.lock")):
            if (remote != _origin(runner, root) or any(os.path.lexists(identity.admin / f) for f in
                    ("MERGE_HEAD", "REVERT_HEAD", "CHERRY_PICK_HEAD", "rebase-merge", "rebase-apply",
                     "sequencer", "BISECT_START")) or identity != _checked_worktree(root, repo, branch, runner)):
                raise JobSpaceError(f"В копии работы №{old.id} есть изменения или операция Git. Копия сохранена.")
            return store.inherit_pr_tree(job, old, tree, pending, session, identity.head, remote, resources)
    except (JobWorktreeConflict, linked_worktree.WorktreeIdentityError, OSError, sqlite3.Error,
            jobremoval.Keep, jobcleanup._Keep, KeyError, TypeError, ValueError) as exc:
        raise JobSpaceError(str(exc)) from exc


def _checkout_nodes(repo, path):
    try:
        return [[node.st_dev, node.st_ino] for node in
                (repo.lstat(), (repo / ".git").lstat(), path.parent.lstat())]
    except OSError as exc:
        raise JobSpaceError("Не подтверждены исходный репозиторий и каталог копий.") from exc


def _receipt(job, identity, attempt=None):
    generation = (attempt or {}).get("receipt_generation", job.lifecycle_token)
    raw = json.dumps([generation, str(identity.root), str(identity.main), identity.branch,
                      identity.head, str(identity.admin), identity.nodes])
    return hashlib.sha256(raw.encode()).hexdigest()


def _finish_verified_tree(store, job, pending, session, identity, receipt, result):
    result["id"] = store.finish_job_worktree(
        job.id, job.uid, *pending, identity_meta=identity.registration_meta(), note=worktree_note(result),
        lifecycle_token=job.lifecycle_token, session=session, receipt=receipt)
    return result


@audited_operation
def add_worktree(store: "Store", job: "Job", repo: str, *, branch: str = "", base: str = "",
                 session: str = "",
                 low_disk_ok: bool = False, user_approved: bool = False, shared_mcp: bool = False,
                 runner: Runner = _run, notify: Callable[["Store", dict], bool] | None = None) -> dict:
    """Единственная рабочая копия работы. Точное совпадение — вернуть её.

    ``branch`` — ветка копии: есть — берётся она, нет — создаётся от ``base``
    (по умолчанию HEAD основного репозитория). Пусто — ``job<id>-<якорь>``.
    ``low_disk_ok`` — пользователь разрешил создать копию ниже мягкого порога места;
    тогда в ответе ``low_disk`` — сколько было свободно.
    """
    from . import gitops, gitpolicy, job_access

    try:
        job_access.require_write(store, job.id)
    except ValueError as exc:
        raise JobSpaceError(str(exc)) from exc

    pending = store.worktree_reservation(job.uid)
    receipt = store.get_meta(store.checkout_receipt_key(job.uid)) if pending else None
    if pending and not receipt and store.checkout_attempt(job.uid):
        raise JobSpaceError("Копия зарезервирована. Владельцу нужно проверить job recover-registration.")
    current = None if pending and (receipt or (branch and job.prs)) else _registered_copy(store, job.id)
    if current is None:
        try:
            store.require_resource_executor(job.uid, session)
        except JobWorktreeConflict as exc:
            raise JobSpaceError(str(exc)) from exc
    root_dir = jobs_dir(store, store.workspace_id)
    if root_dir is None:
        raise JobSpaceError("Папка для рабочих копий не задана: jwu workspace jobs-dir <путь>")
    if shared_mcp:
        try:
            _require_workspace_repo(store, resource_paths.canonical(repo))
        except resource_paths.PathConflict as exc:
            raise JobSpaceError(str(exc)) from exc
    repo_root = _repo_root(repo, runner)
    if shared_mcp and repo_root != Path(repo):
        raise JobSpaceError("Укажите канонический абсолютный корень исходного репозитория")
    path = root_dir.resolve() / worktree_name(repo_root, job, current and current["meta"])
    branch = branch or _slug(f"job{job.id}" + (f"-{job.task_key or job.feature_key}" if (job.task_key or job.feature_key) else ""))
    if current is not None:
        return _reuse_worktree(store, job, current, path, repo_root, branch, runner)
    target = (str(path), str(repo_root), branch)
    if receipt:
        if target != pending:
            raise JobSpaceError("За работой зарезервирована другая копия.")
        identity = _checked_worktree(path, repo_root, branch, runner)
        if (identity.entry.lock is not None or identity.root != path or identity.main != repo_root
                or _receipt(job, identity, store.checkout_attempt(job.uid)) != receipt):
            raise JobSpaceError("Копия изменилась после создания. Регистрация приостановлена.")
        result = {"kind": "worktree", "ref": str(path), "created": False,
                  "meta": {"repo": str(repo_root), "branch": branch}}
        try:
            return _finish_verified_tree(store, job, pending, session, identity, receipt, result)
        except (JobWorktreeConflict, sqlite3.Error) as exc:
            raise JobSpaceError(f"Не удалось завершить регистрацию: {exc}") from exc
    if path.exists() or path.is_symlink():
        current = _registered_copy(store, job.id)
        if current is not None:
            return _reuse_worktree(store, job, current, path, repo_root, branch, runner)
        try:
            store.check_worktree_path(path)
        except JobWorktreeConflict as exc:
            raise JobSpaceError(str(exc)) from exc
        raise JobSpaceError(f"Путь {path} уже занят, но рабочая копия не зарегистрирована; нужна ручная сверка.")
    code, out = runner(["git", "-C", str(repo_root), "check-ref-format", "--branch", branch])
    if code or out != branch:
        raise JobSpaceError(f"Некорректная ветка рабочей копии: {branch}")
    git = ["git", "-C", str(repo_root)]
    local_ref, remote_ref = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    code, start_head = runner([*git, "rev-parse", "--verify", "--quiet", local_ref])
    if code == 0 or pending:
        reused = _inherit_tree(store, job, repo_root, branch, path, pending, runner, session)
        if reused:
            return reused
    space = require_space(store, store.workspace_id, str(root_dir), low_disk_ok=low_disk_ok, runner=runner)
    if code == 0:
        source_ref = local_ref
        cmd = [*git, "worktree", "add", "--", str(path), branch]
    else:
        code, start_head = runner([*git, "rev-parse", "--verify", "--quiet", remote_ref])
        if code == 0:
            source_ref = remote_ref
            cmd = [*git, "worktree", "add", "--track", "-b", branch, "--", str(path), remote_ref]
        else:
            source_ref = base or "HEAD"
            code, start_head = runner([*git, "rev-parse", "--verify", "--end-of-options", f"{source_ref}^{{commit}}"])
            if code:
                raise JobSpaceError(f"Не найдена база рабочей копии: {source_ref}")
            cmd = [*git, "worktree", "add", "-b", branch, "--", str(path), start_head]
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", start_head):
        raise JobSpaceError(f"Не удалось однозначно прочитать исходный коммит рабочей копии: {source_ref}")
    try:
        ctx = gitops.context(store, str(repo_root), runner=runner, notify=notify, register_policy=False)
        ctx.head = start_head
        ctx.job_id = job.id
        detail = (f"работа #{job.id}: создать {str(path)!r} из {str(repo_root)!r}, "
                  f"ветка {branch!r}, исходный ref {source_ref!r} ({start_head})")
        reserved = False

        def reserve(grant_id=None):
            nonlocal reserved
            existing = store.reserve_job_worktree(job.id, job.uid, *target, job.lifecycle_token,
                                                  session=session, head=start_head, grant_id=grant_id,
                                                  nodes=checkout_nodes)
            reserved = True
            return existing

        checkout_nodes = _checkout_nodes(repo_root, path)
        gitpolicy.checkout_gate(gitops.gate, ctx, reserve, branch=branch, user_approved=user_approved, detail=detail)
        if not reserved:
            current = reserve()
    except (gitops.GitOpError, JobWorktreeConflict, sqlite3.Error) as exc:
        raise JobSpaceError(str(exc)) from exc
    if current is not None:
        return _reuse_worktree(store, job, current, path, repo_root, branch, runner)

    # Only the creator can release an empty slot, after a definitive Git failure.
    if os.path.lexists(path):
        raise JobSpaceError(f"После резервации путь {path} оказался занят; резервация сохранена до ручной сверки.")
    code, out = runner(cmd)
    if code != 0:
        if code in (1, 128, 129):
            try:
                rows = linked_worktree.entries(runner, repo_root)
                if rows[0].path == repo_root and not any(row.path.resolve() == path for row in rows):
                    store.record_checkout_result(job, target, session, None)
                else:
                    raise JobWorktreeConflict("Git уже зарегистрировал путь.")
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                pass
            else:
                raise JobSpaceError(f"git worktree add не вышел: {out[-400:]}. Копия не создана, бронь снята.")
        raise JobSpaceError(f"git worktree add не вышел: {out[-400:]}. Резервация {path} сохранена до ручной сверки.")
    res = {"kind": "worktree", "ref": str(path),
           "meta": {"repo": str(repo_root), "branch": branch}, "created": True}
    if space is not None and not space.ok:
        res["low_disk"] = space.summary()
    try:
        identity = _checked_worktree(path, repo_root, branch, runner)
        if identity.head != start_head:
            raise JobSpaceError("Исходная ветка сдвинулась во время создания; нужна ручная сверка.")
        receipt = _receipt(job, identity)
        store.record_checkout_result(job, target, session, receipt)
        _finish_verified_tree(store, job, target, session, identity, receipt, res)
    except (JobSpaceError, JobWorktreeConflict, sqlite3.Error) as exc:
        raise JobSpaceError(f"Не удалось подтвердить или записать копию {path}; резервация сохранена: {exc}") from exc
    return res


def worktree_note(res: dict) -> str:
    """Запись в журнал работы о новой копии; при малом месте — с отметкой о разрешении."""
    text = f"Рабочая копия: {res['ref']} (ветка {res['meta']['branch']})"
    if res.get("low_disk"):
        text += f" — при малом месте, с разрешения пользователя: {res['low_disk']}"
    return text


def worktree_state(path: str, runner: Runner = _run) -> dict:
    """Что потеряется при удалении копии: незакоммиченное и незапушенные коммиты."""
    if not Path(path).exists():
        return {"exists": False, "dirty": [], "unpushed": 0}
    code, out = runner(["git", "-C", path, "status", "--porcelain", "--untracked-files=all", "--ignored"])
    dirty = [line for line in out.splitlines() if line.strip()] if code == 0 else None
    code, out = runner(["git", "-C", path, "rev-list", "--count", "HEAD", "--not", "--remotes"])
    unpushed = int(out.strip()) if code == 0 and out.strip().isdecimal() else None
    return {"exists": True, "dirty": dirty, "unpushed": unpushed}


# --------------------------------------------------------------------------- #
# Пуш работы: только своя ветка, без force
# --------------------------------------------------------------------------- #

def _job_worktree(store: "Store", job: "Job", repo: str = "") -> dict:
    tree = _registered_copy(store, job.id)
    source = (tree["meta"].get("repo") or "") if tree else ""
    if tree is None or (repo and repo.rstrip("/") not in (tree["ref"].rstrip("/"), source.rstrip("/"),
                                                        Path(source).name, Path(tree["ref"]).name)):
        raise JobSpaceError(f"У работы #{job.id} нет рабочей копии" + (f" репозитория {repo}" if repo else "")
                            + " — пушит jwu только из копии работы (jwu_job_worktree)")
    return tree


def push_worktree(store: "Store", job: "Job", repo: str = "", *, dry_run: bool = False,
                  user_approved: bool = False, force: bool = False, notify=None, runner: Runner = _run,
                  expected_head: str = "", expected_remote_sha: str = "", expected_destination: str = "") -> dict:
    """Запушить ветку рабочей копии работы — под политикой git воркспейса (:mod:`gitpolicy`).

    Пушит только текущую ветку копии этой работы в одноимённую ветку origin, без force.
    Отказ git — :class:`JobSpaceError` (detached HEAD, не своя ветка, незакоммиченное,
    origin ушёл вперёд); отказ политики — :class:`gitops.Blocked` (что и у кого спросить).
    """
    from . import gitops

    res = _job_worktree(store, job, repo)
    path = res["ref"]
    if not Path(path).exists():
        raise JobSpaceError(f"Копии {path} уже нет")
    try:
        ctx = gitops.context(store, path, notify=notify)
        if ctx.job_id is None:
            ctx.job_id, ctx.where = job.id, "job"
        out = gitops.push(ctx, dry_run=dry_run, user_approved=user_approved, force=force,
                          expected_head=expected_head, expected_remote_sha=expected_remote_sha,
                          expected_destination=expected_destination,
                          expected_branch=(res["meta"].get("branch") or "").strip())
    except gitops.GitOpError as exc:
        raise JobSpaceError(str(exc)) from exc
    return {**out, "repo": res["meta"].get("repo", "")}


def push_linked_pr(store: "Store", job: "Job", repo: str, *, pr_id: int, pr_project: str, pr_repo: str,
                   read_pr, read_clone_urls, notify, dry_run: bool, user_approved: bool, expected_head: str,
                   expected_remote_sha: str, expected_destination: str) -> dict:
    """Only trust the live source of a fully identified link on this active job."""
    from . import gitops

    links = [p for p in job.prs if p.pr_id == pr_id and (not pr_project or p.project == pr_project)
             and (not pr_repo or p.repo == pr_repo)]
    if job.status != "active" or len(links) != 1 or not links[0].project or not links[0].repo:
        raise JobSpaceError("Нужен однозначно связанный PR активной работы (pr_id, pr_project, pr_repo)")
    link = links[0]
    raw = read_pr(link.project, link.repo, pr_id)
    source = raw.get("fromRef") or {}
    ref = source.get("id") or ""
    repository = source.get("repository") or {}
    project, slug = (repository.get("project") or {}).get("key"), repository.get("slug")
    if raw.get("id") != pr_id or raw.get("state") != "OPEN" or not ref.startswith("refs/heads/") or not project or not slug:
        raise JobSpaceError("Нужен открытый Bitbucket PR с исходным репозиторием и веткой")
    clone_urls = [u["href"] for u in (repository.get("links") or {}).get("clone", []) if u.get("href")]
    if not clone_urls:
        clone_urls = read_clone_urls(project, slug)
    tree = _job_worktree(store, job, repo)
    try:
        ctx = gitops.context(store, tree["ref"], notify=notify)
        result = gitops.push_pr_source(ctx, job_id=job.id, source_repo=f"{project}/{slug}", branch=ref.removeprefix("refs/heads/"),
                                       clone_urls=clone_urls, dry_run=dry_run,
                                       user_approved=user_approved, expected_head=expected_head,
                                       expected_remote_sha=expected_remote_sha, expected_destination=expected_destination,
                                       live_sha=source.get("latestCommit") or "")
    except gitops.GitOpError as exc:
        raise JobSpaceError(str(exc)) from exc
    return {**result, "pr_id": pr_id, "pr_project": link.project, "pr_repo": link.repo}


# --------------------------------------------------------------------------- #
# Порты стенда
# --------------------------------------------------------------------------- #


def _port_free(port: int) -> bool:
    from . import jobcleanup
    try:
        with jobcleanup._hold_free_port(str(port)):
            return True
    except jobcleanup._Keep:
        return False


def _valid_port(ref: str) -> bool:
    return bool(re.fullmatch(r'[1-9][0-9]{0,4}', ref) and int(ref) <= 65535)


def allocate_ports(store: "Store", job_id: int, names: list[str], *, runner=None, session: str = "") -> dict[str, int]:
    """Свободные порты для стенда работы: по имени («db», «redis», «web») — порт.

    Уже выданные этой работе — те же. Новые берутся из диапазона ``ports.base`` (20000) …
    +10000: не выданы другим работам и не заняты на машине прямо сейчас. Записываются за
    работой (kind ``port``) и сохраняются при закрытии, чтобы стенды не столкнулись.
    """
    from . import job_access
    try:
        job_access.require_write(store, job_id)
        return _allocate_ports(store, job_id, names, runner=runner, session=session)
    except ValueError as exc:
        raise JobSpaceError(str(exc)) from exc


def _job_ports(store: "Store", job_id: int) -> dict[str, int]:
    return {r["meta"]["name"]: int(r["ref"]) for r in store.job_resources(job_id)
            if r["kind"] == "port" and "stand_id" not in r["meta"] and "name" in r["meta"] and _valid_port(r["ref"])}


def _allocate_ports(store: "Store", job_id: int, names: list[str], *, runner, session: str) -> dict[str, int]:
    from . import jobcleanup

    names = [n.strip() for n in names if n.strip()]
    expected = store.resource_generation(job_id)
    if set(names).difference(_job_ports(store, job_id)):
        store.require_resource_executor(expected[0], session)
    # Only a confirmed unconfigured environment may skip Docker entirely.
    try:
        docker_ports = (set() if runner is None and jobcleanup._docker_unconfigured()
                        else jobcleanup._Docker(runner or jobcleanup._run).bound_ports())
    except jobcleanup._Keep as exc:
        raise JobSpaceError(str(exc)) from exc
    with store.job_write():
        uid = store._resource_uid(job_id, expected)
        store._require_job_not_removing(job_id, uid)
        mine = _job_ports(store, job_id)
        if set(names).difference(mine):
            store.require_resource_executor(uid, session)
        busy = docker_ports | {int(r[0]) for r in store.conn.execute(
            "SELECT ref FROM job_resources WHERE kind = 'port' AND removed_at = ''") if _valid_port(r[0])}
        raw = (store.workspace_settings(store.workspace_id).get(PORTS_BASE_SETTING) or "").strip()
        base = int(raw) if _valid_port(raw) else DEFAULT_PORTS_BASE
        end = min(base + PORTS_SPAN, 65536)
        out: dict[str, int] = {}
        port = base
        for name in names:
            if name not in mine:
                while port < end and (port in busy or not _port_free(port)):
                    port += 1
                if port >= end:
                    raise JobSpaceError(f"Нет свободных портов в {base}–{end}")
                store._insert_job_resource(uid, "port", str(port), {"name": name, "relation": "owned"})
                mine[name] = port
                busy.add(port)
                port += 1
            out[name] = mine[name]
        return out


# --------------------------------------------------------------------------- #
# Уборка
# --------------------------------------------------------------------------- #


@dataclass
class CleanupReport:
    removed: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)      # не тронуто и почему
    errors: list[str] = field(default_factory=list)
    dry_run: bool = False

    @property
    def blocked(self) -> bool:
        return bool(self.kept)

    def to_dict(self) -> dict:
        return {**asdict(self), "blocked": self.blocked}


def _docker_ids(kind: str, job_id: int, runner: Runner) -> list[str]:
    filters = [label(job_id)]
    if kind in ("container", "volume", "network", "image"):
        filters.append(f"com.docker.compose.project={compose_project(job_id)}")
    ids: list[str] = []
    for flt in filters:
        cmd = {"container": ["docker", "ps", "-aq"], "volume": ["docker", "volume", "ls", "-q"],
               "network": ["docker", "network", "ls", "-q"], "image": ["docker", "images", "-q"]}[kind]
        code, out = runner(cmd + ["--filter", f"label={flt}"])
        if code == 0:
            ids += [x.strip() for x in out.splitlines() if x.strip()]
    return list(dict.fromkeys(ids))


def cleanup(store: "Store", job_id: int, *, dry_run: bool = True, force: bool = False,
            runner: Runner = _run, uid: Optional[int] = None) -> CleanupReport:
    """Legacy inventory for sweep; cannot apply implicit job- or label-wide cleanup."""
    if not dry_run or force:
        raise JobSpaceError("Массовая уборка ресурсов отключена; сверяйте точные записи через job reconcile")
    report = CleanupReport(dry_run=True)
    for res in store.job_resources(job_id) if job_id else []:
        report.kept.append(f"{res['kind']} {res['ref']}: запись #{res['id']}; sweep только показывает")
    uid = uid if uid is not None else store.job_uid(job_id)
    if not job_id and uid:
        for kind in ("container", "network", "volume", "image"):
            for ref in _docker_ids(kind, uid, runner):
                report.kept.append(f"{kind} {ref}: метка работы не доказывает принадлежность; сохранён")
    return report
