"""Общая уборка за всеми сессиями: что осталось, когда что-то пошло не так.

Работа закрылась, а стенд остался; сессия упала посреди работы; копию положили руками и
забыли; вложения скачались и не удалились. ``scan`` находит это по всем воркспейсам и ничего
не трогает; ``apply`` отказывает в удалении.

Группы:

* ``closed_jobs`` — неубранное у закрытых (done/cancelled) работ: стенд, контейнеры,
  вольюмы, сети, образы, каталоги, рабочие копии (``jobspace.cleanup``);
* ``orphan_docker`` — docker-ресурсы с меткой работы или compose-проектом ``jwu-job<N>``,
  а работы N нет или она закрыта;
* ``orphan_worktrees`` — папки в каталоге работ с ``-job<N>`` в имени, у которых работы нет
  или она закрыта и копия за ней не записана; и копии субагентов Claude Code
  (``<репо>/.claude/worktrees/agent-*``), не менявшиеся дольше ``AGENT_TREE_IDLE_HOURS`` —
  только отчёт, файлы и Git-метаданные сохраняются;
* ``temp`` — скачанные вложения во временной папке jwu старше суток, только отчёт;
* ``dead_workers`` — только отчёт: остановка конкретного запуска согласуется отдельно.

Открытые (активные, на паузе) работы и их ресурсы не трогаются никогда. Закрытые ресурсы,
найденный Docker, рабочие копии и временные каталоги — только отчёт.
"""

from __future__ import annotations

import json
import re
import stat
import subprocess
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

from . import jobcleanup, jobspace

if TYPE_CHECKING:
    from .store import Store

GROUPS = ("closed_jobs", "orphan_docker", "orphan_worktrees", "temp", "dead_workers")
CLOSED = ("done", "cancelled")
REPORT_ONLY = GROUPS
TEMP_MAX_AGE_HOURS = 24
_JOB_IN_NAME = re.compile(r"-job(\d+)(?:-|$)")
_COMPOSE_JOB = re.compile(r"^jwu-job(\d+)$")


def temp_root() -> Path:
    return Path(tempfile.gettempdir()) / "jwu"


def _job_status(store: "Store") -> dict[int, str]:
    """Статусы всех работ во всех воркспейсах — по внутреннему id: им помечены docker и папки копий."""
    return {int(r["id"]): r["status"] for r in store.conn.execute("SELECT id, status FROM jobs").fetchall()}


def _job_nums(store: "Store") -> dict[int, int]:
    """Внутренний id → номер работы в её воркспейсе (для показа)."""
    return {int(r["id"]): int(r["num"]) for r in store.conn.execute("SELECT id, num FROM jobs").fetchall()
            if r["num"] is not None}


_DOCKER_KINDS = ("container", "volume", "network", "image")
_PROJECT = "com.docker.compose.project"
_PROBE_ERRORS = (jobcleanup._Keep, OSError, subprocess.TimeoutExpired, ValueError, RecursionError)


def _docker_rows(docker, kind, errors):
    """Read only the two relevant labels. Image list has no .Label formatter."""
    def read(*args):
        return jobcleanup._read(docker.runner, docker.cmd(kind, *args), "Ошибка чтения Docker")

    if kind != "image":
        ref = ".Name" if kind == "volume" else ".ID"
        fmt = ('[{{json ' + ref + '}},{{json (.Label "' + jobspace.LABEL +
               '")}},{{json (.Label "' + _PROJECT + '")}}]')
        flags = {"container": ["--all", "--no-trunc"], "network": ["--no-trunc"], "volume": []}
        yield from read("ls", *flags[kind], "--format", fmt).splitlines()
        return

    images = set()
    for key in (jobspace.LABEL, _PROJECT):
        try:
            images.update(read("ls", "--all", "--no-trunc", "--quiet", "--filter", f"label={key}").splitlines())
        except _PROBE_ERRORS:
            errors[kind] = "Не удалось получить список образов"
    fmt = ('[{{json .Id}},{{json (index .Config.Labels "' + jobspace.LABEL +
           '")}},{{json (index .Config.Labels "' + _PROJECT + '")}}]')
    for image in sorted(images):
        try:
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
                raise ValueError
            yield read("inspect", "--format", fmt, image).strip()
        except _PROBE_ERRORS:
            errors[kind] = "Не удалось проверить метки образа"


def _docker_inventory(runner):
    errors: dict[str, str] = {}
    found: dict[int, list[str]] = {}
    try:
        docker = jobcleanup._Docker(jobcleanup._run if runner is jobspace._run else runner)
        for kind in _DOCKER_KINDS:
            try:
                for line in _docker_rows(docker, kind, errors):
                    try:
                        row = json.loads(line)
                        if not isinstance(row, list) or not all(isinstance(v, str) for v in row):
                            raise ValueError
                        ref, mark, project = row
                        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]*", ref):
                            raise ValueError
                        match = _COMPOSE_JOB.fullmatch(project)
                        uid = mark or (match[1] if match else "")
                        if not uid and not project.startswith("jwu-job"):
                            continue
                        if not re.fullmatch(r"[1-9][0-9]{0,18}", uid) or (
                                project.startswith("jwu-job") and project != f"jwu-job{uid}"):
                            raise ValueError
                        found.setdefault(int(uid), []).append(
                            f"{kind} {ref}: метка работы не доказывает принадлежность; сохранён")
                    except (ValueError, RecursionError):
                        errors[kind] = "Неоднозначные данные или метки Docker"
            except _PROBE_ERRORS:
                errors[kind] = "Не удалось получить список ресурсов Docker"
        docker.check_daemon()
    except _PROBE_ERRORS:
        found.clear()
        errors = dict.fromkeys(_DOCKER_KINDS, "Локальный daemon Docker недоступен или изменился")
    return found, {"complete": not errors, "errors": errors}


AGENT_TREE_IDLE_HOURS = 2


def _agent_tree_idle_hours(path: Path, now: float) -> float:
    """Сколько копия субагента не менялась: папка, её индекс и HEAD в общем .git."""
    stamps = [path.stat().st_mtime]
    marker = path / ".git"
    if marker.is_file():
        raw = marker.read_text(encoding="utf-8", errors="replace").strip()
        if raw.startswith("gitdir:"):
            gitdir = Path(raw[7:].strip())
            for name in ("index", "HEAD", "logs/HEAD"):
                try:
                    stamps.append((gitdir / name).stat().st_mtime)
                except OSError:
                    pass
    return (now - max(stamps)) / 3600


def _agent_trees(store: "Store", ws, now: float) -> list[dict]:
    """Копии субагентов Claude Code (``<репо>/.claude/worktrees/agent-*``), давно без изменений."""
    from .gitops import AGENT_TREES

    out = []
    for p in ws.paths:
        root = Path(p.path) / AGENT_TREES
        for path in sorted(root.glob("agent-*")) if root.is_dir() else []:
            if not path.is_dir():
                continue
            idle = _agent_tree_idle_hours(path, now)
            if idle >= AGENT_TREE_IDLE_HOURS:
                out.append({"path": str(path), "kind": "agent", "workspace": ws.slug, "idle_hours": int(idle),
                            "note": "только отчёт, копия сохранена"})
    return out


def _registered_trees(store: "Store") -> set[str]:
    rows = store.conn.execute("SELECT ref FROM job_resources WHERE kind = 'worktree' AND removed_at = ''").fetchall()
    return {str(Path(r["ref"]).resolve()) for r in rows}


def _dir_mtime(path: Path) -> float | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    return info.st_mtime if stat.S_ISDIR(info.st_mode) else None


def _attachment_dirs(root, workspace_dir=None):
    if _dir_mtime(root) is None:
        return
    for path in sorted(root.iterdir()):
        if workspace_dir and path.name != "attachments":
            continue
        if _dir_mtime(path) is None:
            continue
        if path.name == "pr":
            yield from sorted(path.iterdir())
        elif path.name == "attachments":
            for ws in ([path / workspace_dir] if workspace_dir else sorted(path.iterdir())):
                if _dir_mtime(ws) is None:
                    continue
                for source in sorted(ws.iterdir()):
                    targets = [source]
                    for _ in range(3 if source.name == "bitbucket" else 1):
                        targets = [p for d in targets if _dir_mtime(d) is not None for p in sorted(d.iterdir())]
                    yield from targets
        else:
            yield path


def scan(store: "Store", *, runner: jobspace.Runner = jobspace._run, now: Optional[float] = None,
         scoped: bool = False) -> dict:
    """Что можно убрать — по группам, ничего не трогая."""
    now = now or time.time()
    original_ws = store.workspace_id
    current = store.get_workspace(original_ws)
    status = {} if scoped else _job_status(store)
    nums = {} if scoped else _job_nums(store)
    out: dict = {g: [] for g in GROUPS}
    out["kept"] = []
    out["scope"] = "workspace" if scoped else "installation"
    out["omitted"] = []
    out["read_only"] = True
    out["limits"] = [
        "Реестр не доказывает исключительное владение или отсутствие потребителей.",
        "Общие объекты, процессы, монтирования и другие Docker-хосты требуют отдельной проверки.",
    ]

    try:
        # 1. закрытые работы с неубранным — по каждому воркспейсу
        for ws in ([current] if scoped else store.list_workspaces(include_archived=True)):
            store.use_workspace(ws.id)
            for job_id in sorted({r["job_id"] for r in store.all_open_job_resources() if r["job_status"] in CLOSED}):
                rep = jobspace.cleanup(store, job_id, dry_run=True, runner=runner)
                out["closed_jobs"].append({"job_id": job_id, "uid": store.job_uid(job_id), "workspace": ws.slug,
                                           "items": rep.removed, "kept": rep.kept})
                out["kept"] += [{"group": "closed_jobs", "job_id": job_id, "why": k} for k in rep.kept]

            if scoped:
                continue  # Общие папки и незарегистрированные копии — только в локальном отчёте.
            # 3. рабочие копии без живой работы
            root = jobspace.jobs_dir(store, ws.id)
            registered = _registered_trees(store)
            for path in sorted(root.iterdir()) if root and root.is_dir() else []:
                m = _JOB_IN_NAME.search(path.name)
                if not path.is_dir() or not m or str(path.resolve()) in registered:
                    continue
                jid = int(m.group(1))
                if status.get(jid) not in (None, *CLOSED):
                    continue  # работа открыта — не трогаем
                state = jobspace.worktree_state(str(path), runner)
                if not state["exists"] or state["dirty"] is None or state["unpushed"] is None:
                    out["kept"].append({"group": "orphan_worktrees", "path": str(path),
                                        "job_id": nums.get(jid), "uid": jid, "workspace": ws.slug,
                                        "why": "Состояние Git неизвестно, требуется ручная сверка"})
                    continue
                item = {"path": str(path), "job_id": nums.get(jid), "uid": jid, "workspace": ws.slug,
                        "job": status.get(jid, "нет такой работы"),
                        "dirty": len(state["dirty"]), "unpushed": state["unpushed"]}
                if state["dirty"] or state["unpushed"]:
                    out["kept"].append({"group": "orphan_worktrees", **item,
                                        "why": f"незакоммиченного {item['dirty']}, незапушенных коммитов {item['unpushed']}"})
                else:
                    out["orphan_worktrees"].append(item)
            # 3б. копии субагентов (isolation: worktree), брошенные без живого агента
            out["orphan_worktrees"] += _agent_trees(store, ws, now)
    finally:
        store.use_workspace(original_ws)

    # 2. docker без живой работы (закрытые с записанными ресурсами уже в группе 1)
    if scoped:
        from . import compose_inventory

        out["compose_data"] = compose_inventory.inspect_closed(
            store, [row["job_id"] for row in out["closed_jobs"]], None if runner is jobspace._run else runner,
        )
        out["omitted"] = ["orphan_docker", "orphan_worktrees", "legacy_temp"]
        out["docker_inventory"] = {"complete": False, "errors": {"scope": "Общий обзор доступен в локальном CLI"}}
        found = {}
    else:
        found, out["docker_inventory"] = _docker_inventory(runner)
    in_closed = {j["uid"]: j for j in out["closed_jobs"]}
    for jid, items in sorted(found.items()):
        if jid in in_closed:
            in_closed[jid]["items"].extend(items)
        elif status.get(jid) in (None, *CLOSED):
            out["orphan_docker"].append({"job_id": nums.get(jid), "uid": jid,
                                         "job": status.get(jid, "нет такой работы"), "items": items})

    # 4. старые скачанные вложения
    for target in _attachment_dirs(temp_root(), f"{current.id}-{current.slug}" if scoped else None):
        mtime = _dir_mtime(target)
        if mtime is None:
            continue
        age_h = (now - mtime) / 3600
        if age_h >= TEMP_MAX_AGE_HOURS:
            out["temp"].append({"path": str(target), "age_hours": int(age_h),
                                "note": "только отчёт, удаление отключено"})

    # 5. Внешние процессы, запущенные самим Jwu.
    from ..builtin.claude_workers import sweep_entries

    out["dead_workers"] = sweep_entries(store)
    return out


def apply(store: "Store", groups: Iterable[str], *, force: bool = False,
          runner: jobspace.Runner = jobspace._run, plan: Optional[dict] = None) -> dict:
    """Старый интерфейс применения сохраняется только для безопасного отказа."""
    groups = [g for g in groups if g in GROUPS]
    plan = plan or scan(store, runner=runner)
    done: dict = {g: [] for g in groups}
    errors: list[str] = []
    for group in REPORT_ONLY:
        if group in groups and (plan.get(group) or any(k.get("group") == group for k in plan.get("kept", []))):
            errors.append(f"{group}: только отчёт, ресурсы сохранены")

    return {"done": done, "errors": errors}
