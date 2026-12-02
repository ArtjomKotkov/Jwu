"""Общая уборка за всеми сессиями: что осталось, когда что-то пошло не так.

Работа закрылась, а стенд остался; сессия упала посреди работы; копию положили руками и
забыли; вложения скачались и не удалились. ``scan`` находит это по всем воркспейсам и ничего
не трогает; ``apply`` убирает выбранные группы.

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
* ``dead_sessions`` — замолчавшие сессии: их активные работы уходят в паузу (снова свободны
  на доске), запись о сессии удаляется;
* ``dead_workers`` — воркеры оркестратора, чей процесс завершился без «готово»: запись
  убирается, их открытые работы — в паузу (продолжит новый воркер или сессия).

Открытые (активные, на паузе) работы и их ресурсы не трогаются никогда. Закрытые ресурсы,
найденный Docker, рабочие копии и временные каталоги — только отчёт.
"""

from __future__ import annotations

import re
import stat
import tempfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional

from . import jobspace, todo

if TYPE_CHECKING:
    from .store import Store

GROUPS = ("closed_jobs", "orphan_docker", "orphan_worktrees", "temp", "dead_sessions", "dead_workers")
CLOSED = ("done", "cancelled")
REPORT_ONLY = ("closed_jobs", "orphan_docker", "orphan_worktrees", "temp")
TEMP_MAX_AGE_HOURS = 24
_JOB_IN_NAME = re.compile(r"-job(\d+)(?:-|$)")
_COMPOSE_JOB = re.compile(r"^jwu-job(\d+)$")


DEAD_SESSION_HOURS = 2


def _silent_hours(info: dict) -> float:
    seen = info.get("seen", "")
    return todo._days_since(seen) * 24 if seen else 1e9


def temp_root() -> Path:
    return Path(tempfile.gettempdir()) / "jwu"


def _job_status(store: "Store") -> dict[int, str]:
    """Статусы всех работ во всех воркспейсах — по внутреннему id: им помечены docker и папки копий."""
    return {int(r["id"]): r["status"] for r in store.conn.execute("SELECT id, status FROM jobs").fetchall()}


def _job_nums(store: "Store") -> dict[int, int]:
    """Внутренний id → номер работы в её воркспейсе (для показа)."""
    return {int(r["id"]): int(r["num"]) for r in store.conn.execute("SELECT id, num FROM jobs").fetchall()
            if r["num"] is not None}


def _docker_job_ids(runner: jobspace.Runner) -> set[int]:
    """Номера работ, у которых в docker что-то есть: по метке и по compose-проекту."""
    ids: set[int] = set()
    lists = (["docker", "ps", "-a", "--format", '{{.Label "' + jobspace.LABEL + '"}}|{{.Label "com.docker.compose.project"}}'],
             ["docker", "volume", "ls", "--format", '{{.Label "' + jobspace.LABEL + '"}}|{{.Label "com.docker.compose.project"}}'],
             ["docker", "network", "ls", "--format", '{{.Label "' + jobspace.LABEL + '"}}|{{.Label "com.docker.compose.project"}}'])
    for cmd in lists:
        code, out = runner(cmd)
        if code != 0:
            continue
        for line in out.splitlines():
            mark, _, project = line.partition("|")
            if mark.strip().isdigit():
                ids.add(int(mark.strip()))
            m = _COMPOSE_JOB.match(project.strip())
            if m:
                ids.add(int(m.group(1)))
    code, out = runner(["docker", "images", "-q", "--filter", f"label={jobspace.LABEL}"])
    for image in (out.split() if code == 0 else []):
        c, label = runner(["docker", "image", "inspect", "--format",
                           '{{index .Config.Labels "' + jobspace.LABEL + '"}}', image])
        if c == 0 and label.strip().isdigit():
            ids.add(int(label.strip()))
    return ids


AGENT_TREE_IDLE_HOURS = DEAD_SESSION_HOURS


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


def scan(store: "Store", *, runner: jobspace.Runner = jobspace._run, now: Optional[float] = None) -> dict:
    """Что можно убрать — по группам, ничего не трогая."""
    now = now or time.time()
    status = _job_status(store)
    nums = _job_nums(store)
    original_ws = store.workspace_id
    out: dict = {g: [] for g in GROUPS}
    out["kept"] = []

    try:
        # 1. закрытые работы с неубранным — по каждому воркспейсу
        for ws in store.list_workspaces(include_archived=True):
            store.use_workspace(ws.id)
            for job_id in sorted({r["job_id"] for r in store.all_open_job_resources() if r["job_status"] in CLOSED}):
                rep = jobspace.cleanup(store, job_id, dry_run=True, runner=runner)
                out["closed_jobs"].append({"job_id": job_id, "uid": store.job_uid(job_id), "workspace": ws.slug,
                                           "items": rep.removed, "kept": rep.kept})
                out["kept"] += [{"group": "closed_jobs", "job_id": job_id, "why": k} for k in rep.kept]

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
    if runner(["docker", "info", "--format", "{{.ServerVersion}}"])[0] == 0:
        in_closed = {j["uid"] for j in out["closed_jobs"]}
        for jid in sorted(_docker_job_ids(runner)):
            if status.get(jid) in (None, *CLOSED) and jid not in in_closed:
                rep = jobspace.cleanup(store, 0, dry_run=True, runner=runner, uid=jid)
                if rep.kept:
                    out["orphan_docker"].append({"job_id": nums.get(jid), "uid": jid,
                                                 "job": status.get(jid, "нет такой работы"),
                                                 "items": rep.kept})

    # 4. старые скачанные вложения
    root = temp_root()
    for path in sorted(root.iterdir()) if _dir_mtime(root) is not None else []:
        targets = sorted(path.iterdir()) if path.name == "pr" and _dir_mtime(path) is not None else [path]
        for target in targets:
            mtime = _dir_mtime(target)
            if mtime is None:
                continue
            age_h = (now - mtime) / 3600
            if age_h >= TEMP_MAX_AGE_HOURS:
                out["temp"].append({"path": str(target), "age_hours": int(age_h),
                                    "note": "только отчёт, удаление отключено"})

    # 5. замолчавшие сессии и их активные работы во всех воркспейсах
    # «Мёртвая» по процессу ещё не значит замолчавшая: процесс, записавший отметку, мог смениться.
    # Освобождаем работы только у сессий, которые молчат дольше DEAD_SESSION_HOURS.
    dead = {name: info for name, info in todo.sessions(store).items()
            if not info.get("alive") and _silent_hours(info) >= DEAD_SESSION_HOURS}
    held: dict[str, list[int]] = {name: [] for name in dead}
    try:
        for ws in store.list_workspaces(include_archived=True):
            store.use_workspace(ws.id)
            for job in store.list_jobs(status="active"):
                session = (todo._taken(job) or {}).get("session")
                if session in held:
                    held[session].append(job.id)
    finally:
        store.use_workspace(original_ws)
    for name, info in dead.items():
        out["dead_sessions"].append({"session": name, "seen_ago": info.get("seen_ago", ""), "jobs": held[name]})

    # 6. упавшие воркеры оркестратора
    from . import workers

    for w in workers.dead(store):
        out["dead_workers"].append({"session": w["name"], "jobs": w.get("jobs", []), "seen_ago": w.get("ago", "")})
    return out


def apply(store: "Store", groups: Iterable[str], *, force: bool = False,
          runner: jobspace.Runner = jobspace._run, plan: Optional[dict] = None) -> dict:
    """Apply session/worker maintenance; no filesystem cleanup from a sweep plan."""
    groups = [g for g in groups if g in GROUPS]
    plan = plan or scan(store, runner=runner)
    done: dict = {g: [] for g in groups}
    errors: list[str] = []
    original_ws = store.workspace_id
    for group in REPORT_ONLY:
        if group in groups and (plan.get(group) or any(k.get("group") == group for k in plan.get("kept", []))):
            errors.append(f"{group}: только отчёт, ресурсы сохранены")

    try:
        for item in plan["dead_sessions"] if "dead_sessions" in groups else []:
            released: list[int] = []
            for ws in store.list_workspaces(include_archived=True):
                store.use_workspace(ws.id)
                released += todo.release(store, item["session"])
            done["dead_sessions"].append({"session": item["session"], "released_jobs": released})
    finally:
        store.use_workspace(original_ws)

    if "dead_workers" in groups:
        from . import workers

        for item in plan["dead_workers"]:
            try:
                res = workers.stop(store, item["session"], force=True)
                done["dead_workers"].append({"session": item["session"], "released_jobs": res["paused_jobs"]})
            except workers.WorkerError as exc:
                errors.append(f"{item['session']}: {exc}")

    return {"done": done, "errors": errors}
