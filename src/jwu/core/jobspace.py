"""Рабочее место работы: свои git-копии, свой стенд, уборка и контроль свободного места.

Работа, которая правит код, получает не более одной **рабочей копии** (git worktree)
суммарно — в общей папке воркспейса (настройка ``jobs.dir``), с номером работы в имени:
``<папка>/backend-job442-PROJ-1160``. Чистый анализ копию не заводит.

Всё, что работа создаёт, запоминается в ``job_resources``: копии, docker-ресурсы, каталоги
кеша. Docker-ресурсы стенда дополнительно помечаются jwu.job=<id>. Метка помогает инвентаризации,
но не даёт права на удаление. Закрытие сохраняет ресурсы; точная уборка — в jobcleanup.

Место на диске проверяется перед созданием копии и подъёмом стенда (``check_space``):
docker и агент виснут на полном диске. Два порога: мягкий ``disk.min_free_gb`` (20 ГБ) —
ниже него копия создаётся только с разрешения пользователя (``low_disk_ok``), и жёсткий
``disk.hard_min_free_gb`` (14 ГБ) — ниже него отказ всегда.
"""

from __future__ import annotations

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
    target = Path(path).expanduser().resolve()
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
    code, out = runner(["docker", "system", "df", "--format", "{{json .}}"])
    if code != 0:
        return {}
    usage: dict[str, str] = {}
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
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


def worktree_name(repo: Path, job: "Job") -> str:
    anchor = job.task_key or job.feature_key
    return _slug(f"{repo.name}-job{job.uid}" + (f"-{anchor}" if anchor else ""))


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


def _reuse_worktree(store: "Store", res: dict, path: Path, repo_root: Path, branch: str, runner: Runner) -> dict:
    source, bound_branch = res["meta"]["repo"], res["meta"]["branch"]
    if Path(res["ref"]).resolve() != path.resolve() or Path(source).resolve() != repo_root or bound_branch != branch:
        raise JobSpaceError(f"У работы #{res['job_id']} уже есть другая рабочая копия: {res['ref']} ({source}, {bound_branch})")

    def validate(current: dict | None) -> dict:
        if current != res:
            raise JobSpaceError("Регистрация рабочей копии изменилась; повтори проверку")
        _checked_worktree(Path(res["ref"]), repo_root, branch, runner)
        return res["meta"]

    try:
        store.register_job_worktree(res["job_id"], res["ref"], validate=validate)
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
                      runner: Runner = _run, relation: str | None = None) -> int:
    from . import resource_inventory

    try:
        if kind == 'port' and not _valid_port(ref):
            raise JobSpaceError('Укажите номер порта от 1 до 65535')
        extra = resource_inventory.registration_meta(kind, relation, runner=runner) if relation is not None else {}
        if kind != "worktree":
            rid = store.add_job_resource(job_id, kind, ref, extra or None)
            if extra:
                row = next(r for r in store.job_resources(job_id) if r['id'] == rid)
                if any(row['meta'].get(k) != value for k, value in extra.items()):
                    raise JobSpaceError('Ресурс уже зарегистрирован с другой принадлежностью или на другом хосте')
            return rid
        # A shared MCP process cannot interpret a client's cwd or home directory.
        path = resource_paths.canonical(ref) if shared_mcp else Path(ref).expanduser().absolute()
        canonical_ref = str(path.resolve())
    except (resource_paths.PathConflict, JobWorktreeConflict, sqlite3.Error, OSError, RuntimeError) as exc:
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
        return store.register_job_worktree(job_id, canonical_ref, validate=validate)
    except (JobWorktreeConflict, linked_worktree.WorktreeIdentityError, sqlite3.Error) as exc:
        raise JobSpaceError(str(exc)) from exc


def add_worktree(store: "Store", job: "Job", repo: str, *, branch: str = "", base: str = "",
                 low_disk_ok: bool = False, user_approved: bool = False, shared_mcp: bool = False,
                 runner: Runner = _run, notify: Callable[["Store", dict], bool] | None = None) -> dict:
    """Единственная рабочая копия работы. Точное совпадение — вернуть её.

    ``branch`` — ветка копии: есть — берётся она, нет — создаётся от ``base``
    (по умолчанию HEAD основного репозитория). Пусто — ``job<id>-<якорь>``.
    ``low_disk_ok`` — пользователь разрешил создать копию ниже мягкого порога места;
    тогда в ответе ``low_disk`` — сколько было свободно.
    """
    from . import gitops

    current = _registered_copy(store, job.id)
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
    path = root_dir.resolve() / worktree_name(repo_root, job)
    branch = branch or _slug(f"job{job.id}" + (f"-{job.task_key or job.feature_key}" if (job.task_key or job.feature_key) else ""))
    if current is not None:
        return _reuse_worktree(store, current, path, repo_root, branch, runner)
    if path.exists() or path.is_symlink():
        current = _registered_copy(store, job.id)
        if current is not None:
            return _reuse_worktree(store, current, path, repo_root, branch, runner)
        try:
            store.check_worktree_path(path)
        except JobWorktreeConflict as exc:
            raise JobSpaceError(str(exc)) from exc
        raise JobSpaceError(f"Путь {path} уже занят, но рабочая копия не зарегистрирована; нужна ручная сверка.")
    code, out = runner(["git", "-C", str(repo_root), "check-ref-format", "--branch", branch])
    if code or out != branch:
        raise JobSpaceError(f"Некорректная ветка рабочей копии: {branch}")
    space = require_space(store, store.workspace_id, str(root_dir), low_disk_ok=low_disk_ok, runner=runner)
    git = ["git", "-C", str(repo_root)]
    local_ref, remote_ref = f"refs/heads/{branch}", f"refs/remotes/origin/{branch}"
    code, start_head = runner([*git, "rev-parse", "--verify", "--quiet", local_ref])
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
        gitops.gate(ctx, "worktree_create", branch=branch, user_approved=user_approved, detail=detail)
    except (gitops.GitOpError, sqlite3.Error) as exc:
        raise JobSpaceError(str(exc)) from exc
    try:
        current = store.reserve_job_worktree(job.id, job.uid, str(path), str(repo_root), branch)
    except (JobWorktreeConflict, sqlite3.Error) as exc:
        raise JobSpaceError(str(exc)) from exc
    if current is not None:
        return _reuse_worktree(store, current, path, repo_root, branch, runner)

    # Once Git may have run, only a successful finalization releases the reservation.
    # A failing hook, timeout or process/DB failure can leave a real checkout behind.
    if os.path.lexists(path):
        raise JobSpaceError(f"После резервации путь {path} оказался занят; резервация сохранена до ручной сверки.")
    code, out = runner(cmd)
    if code != 0:
        raise JobSpaceError(f"git worktree add не вышел: {out[-400:]}. Резервация {path} сохранена до ручной сверки.")
    res = {"kind": "worktree", "ref": str(path),
           "meta": {"repo": str(repo_root), "branch": branch}, "created": True}
    if space is not None and not space.ok:
        res["low_disk"] = space.summary()
    try:
        identity = _checked_worktree(path, repo_root, branch, runner)
        if identity.head != start_head:
            raise JobSpaceError("Исходная ветка сдвинулась во время создания; нужна ручная сверка.")
        res["id"] = store.finish_job_worktree(job.id, job.uid, str(path), str(repo_root), branch,
                                              identity_meta=identity.registration_meta(), note=worktree_note(res))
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
    code, out = runner(["git", "-C", path, "status", "--porcelain"])
    dirty = [line for line in out.splitlines() if line.strip()] if code == 0 else []
    code, out = runner(["git", "-C", path, "rev-list", "--count", "HEAD", "--not", "--remotes"])
    unpushed = int(out.strip() or 0) if code == 0 and out.strip().isdigit() else 0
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
                  user_approved: bool = False, force: bool = False, notify=None, runner: Runner = _run) -> dict:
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
    import socket

    for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET, "0.0.0.0")):
        with socket.socket(family, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
            except OSError:
                return False
    return True


def _valid_port(ref: str) -> bool:
    return bool(re.fullmatch(r'[1-9][0-9]{0,4}', ref) and int(ref) <= 65535)


def allocate_ports(store: "Store", job_id: int, names: list[str], *, runner=None) -> dict[str, int]:
    """Свободные порты для стенда работы: по имени («db», «redis», «web») — порт.

    Уже выданные этой работе — те же. Новые берутся из диапазона ``ports.base`` (20000) …
    +10000: не выданы другим работам и не заняты на машине прямо сейчас. Записываются за
    работой (kind ``port``) и сохраняются при закрытии, чтобы стенды не столкнулись.
    """
    from . import jobcleanup

    names = [n.strip() for n in names if n.strip()]
    # Only a confirmed unconfigured environment may skip Docker entirely.
    try:
        docker_ports = (set() if runner is None and jobcleanup._docker_unconfigured()
                        else jobcleanup._Docker(runner or jobcleanup._run).bound_ports())
    except jobcleanup._Keep as exc:
        raise JobSpaceError(str(exc)) from exc
    with store.job_write():
        uid = store._require_own_job(job_id)
        store._require_job_not_removing(job_id, uid)
        mine = {r["meta"].get("name"): int(r["ref"]) for r in store.job_resources(job_id)
                if r["kind"] == "port" and "stand_id" not in r["meta"] and _valid_port(r['ref'])}
        busy = docker_ports | {int(r[0]) for r in store.conn.execute(
            "SELECT ref FROM job_resources WHERE kind = 'port' AND removed_at = ''") if _valid_port(r[0])}
        raw = (store.workspace_settings(store.workspace_id).get(PORTS_BASE_SETTING) or "").strip()
        base = int(raw) if raw.isdigit() else DEFAULT_PORTS_BASE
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
