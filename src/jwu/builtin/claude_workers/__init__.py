"""Совместимость с внешним запуском Claude Code. Чатами OpenCode управляет сам клиент.

Оркестратор — обычная сессия, где запустили ``/jwu-orchestrator``. По команде пользователя
(и только по ней) он поднимает воркер: фоновый процесс ``claude --remote-control <имя>`` в
папке репозитория, со стартовым заданием. Воркер виден в приложении Claude и на claude.ai/code
под этим именем, получает сообщения от оркестратора и ведёт задачи обычными скиллами jwu.
Своё «да» пользователь даёт в самом воркере — сообщение оркестратора разрешением не считается.

Здесь — учёт: кто воркер, чей, где, какие работы, в каком он состоянии. Состояние воркер
пишет сам (``jwu worker report``), строка статуса оркестратора и ``jwu worker list`` его
читают. Запуск относится к одному воркспейсу. Запись не даёт права на рабочую копию.

Очистки контекста нет и не нужно: новая пачка задач — новый воркер с чистым контекстом,
готовый воркер останавливается.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import signal
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from ...core.dates import fmt_ago

if TYPE_CHECKING:
    from ...core.store import Store

JWU_API = 4
WORKER_META = "worker:"
NAME_MAX = 60
SILENT_MIN = 30                      # работает, но не отчитывался дольше — «молчит»

# Состояния, которые пишет сам воркер. Производные (dead, silent) считает list_workers.
STATES = {
    "starting": "запускается",
    "working": "работает",
    "waiting": "ждёт тебя",
    "stuck": "застрял",
    "done": "готов",
}
ICONS = {"starting": "…", "working": "⚙", "waiting": "⏳", "stuck": "⚠", "done": "✓",
         "silent": "💤", "dead": "✗"}
# Порядок в списках: сначала то, что требует пользователя.
ORDER = {"waiting": 0, "dead": 1, "stuck": 2, "silent": 3, "working": 4, "starting": 5, "done": 6}

# Окружение сессии-родителя, которое воркеру мешает: метка дочернего процесса отключает
# сохранение истории, а id/сокеты родителя путают маршрутизацию сообщений.
_PARENT_ENV = re.compile(r"^(CLAUDE_CODE_|CLAUDECODE$|CLAUDE_PID$|OPENCODE_SESSION_ID$|JWU_LIFECYCLE_TOKEN$|JWU_GIT_APPROVAL$)")
_URL = re.compile(r"https://claude\.ai/code/session_[A-Za-z0-9]+")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")


class WorkerError(RuntimeError):
    pass


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _minutes_since(ts: str) -> float:
    try:
        then = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return 1e9
    return (datetime.now(timezone.utc) - then).total_seconds() / 60


def logs_dir() -> Path:
    from ...core.config import data_dir

    return data_dir() / "workers"


def _slug(store: "Store") -> str:
    ws = store.get_workspace(store.workspace_id)
    if ws is None:
        raise WorkerError("Неизвестный воркспейс запуска")
    return ws.slug


# --------------------------------------------------------------------------- #
# Учёт
# --------------------------------------------------------------------------- #


def _legacy_may_belong(raw, slug):
    try:
        info = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return True
    owner = info.get("workspace") if isinstance(info, dict) else None
    return not isinstance(owner, str) or not owner.strip() or owner.strip() == slug


def requires_review(store: "Store", ws) -> bool:
    """Read-only deletion guard. An unscoped legacy record has no proven owner."""
    if store.meta_items(f"w{ws.id}:{WORKER_META}"):
        return True
    return any(_legacy_may_belong(raw, ws.slug) for raw in store.meta_items(WORKER_META).values())


def pending_launch(store: "Store", job, session: str) -> bool:
    """Only inspect exact bindings; never probe a process while recovering a job."""
    prior = store.conn.execute("SELECT session FROM job_assignments WHERE job_id=?", (job.uid,)).fetchone()
    for name in {job.assigned_session, session, prior[0] if prior else ""} - {"", None}:
        key = WORKER_META + name
        raw = store.get_workspace_meta(key)
        if raw is not None:
            # Even a completed report does not establish that the writer stopped.
            return True
        raw = store.get_meta(key)
        if raw is not None and _legacy_may_belong(raw, _slug(store)):
            return True
    # A manual job has no assignment row. Its launch still names the job
    # even after a pause has rotated the lifecycle token.
    for prefix in (store.workspace_meta_key(WORKER_META), WORKER_META):
        for raw in store.meta_items(prefix).values():
            if prefix == WORKER_META and not _legacy_may_belong(raw, _slug(store)):
                continue
            try:
                info = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if isinstance(info, dict) and (
                    (isinstance(info.get("job_tokens"), dict) and str(job.id) in info["job_tokens"])
                    or (isinstance(info.get("jobs"), list) and job.id in info["jobs"])):
                return True
    return False


def _read(store: "Store", name: str) -> Optional[dict]:
    raw = store.get_workspace_meta(WORKER_META + name)
    legacy = raw is None
    if legacy:
        raw = store.get_meta(WORKER_META + name)
    if not raw:
        return None
    try:
        info = json.loads(raw)
        if isinstance(info, dict) and info.get("workspace") == _slug(store) and info.get("name") == name:
            if legacy:
                info["legacy"] = True
            return info
        return None
    except (ValueError, TypeError, RecursionError):
        return None


def _write(store: "Store", info: dict) -> None:
    store.write_workspace_meta_locked(WORKER_META + info["name"], json.dumps(info, ensure_ascii=False))


def _identity(pid: int) -> str:
    """Не отправлять сигнал по одному повторно используемому PID."""
    if pid <= 1:
        raise WorkerError("Неизвестный процесс воркера")
    try:
        p = subprocess.run(["ps", "-p", str(pid), "-o", "lstart=,pgid="], env={**os.environ, "LC_ALL": "C"},
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkerError("Не удалось проверить процесс") from exc
    if p.returncode or not p.stdout.strip():
        raise WorkerError("Не удалось подтвердить запуск процесса")
    return p.stdout.strip()


def _tree(root: int) -> list[int]:
    """Процессы воркера: корень и все потомки. ``script`` уводит claude в свою сессию —
    сигнал группе до него не доходит, поэтому идём по дереву родителей."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid="], capture_output=True, text=True, timeout=5,
                             check=True).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    children: dict[int, list[int]] = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    if not any(root in group for group in children.values()):
        return []
    seen, todo = [], [int(root)]
    while todo:
        pid = todo.pop()
        if pid in seen:
            continue
        seen.append(pid)
        todo.extend(children.get(pid, []))
    return seen


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except (OSError, ValueError, TypeError):
        return True  # при недостатке прав не считать процесс завершённым
    return True


def _alive(pgid: int) -> bool:
    """Жив ли воркер: корень или кто-то из потомков (claude может пережить обёртку)."""
    if not pgid:
        return False
    return any(_pid_alive(pid) for pid in (_tree(pgid) or [pgid]))



def session_url(log: str) -> str:
    """Ссылка на сессию воркера из его вывода (Remote Control печатает её при подключении)."""
    try:
        text = Path(log).read_text(errors="ignore")
    except OSError:
        return ""
    found = _URL.findall(_ANSI.sub("", text))
    return found[-1] if found else ""


def _requires_manual_check(info):
    return (info.get("legacy") or not info.get("launch_id") or type(info.get("pgid")) is not int or info["pgid"] <= 1
            or info.get("stopping") or info.get("host") != platform.node()
            or not isinstance(info.get("identity"), str) or not isinstance(info.get("job_tokens"), dict))


def _view(info: dict, alive: Callable[[int], bool]) -> dict:
    state = info.get("state", "starting")
    manual = bool(_requires_manual_check(info))
    is_alive = None if manual else alive(info["pgid"])
    if manual:
        state = "stuck"
    elif not is_alive and state != "done":
        state = "dead"
    elif state in ("working", "starting") and _minutes_since(info.get("updated", "")) >= SILENT_MIN:
        state = "silent"
    url = info.get("url") or session_url(info.get("log", ""))
    return {**info, "state": state, "alive": is_alive, "url": url,
            "manual_review": manual,
            "state_text": "требуется ручная сверка процесса и назначений" if manual
            else "упал — процесс завершился, работа не закрыта" if state == "dead"
            else "молчит" if state == "silent" else STATES.get(state, state),
            "icon": ICONS.get(state, "·"), "ago": fmt_ago(info.get("updated", "")) if info.get("updated") else ""}


def list_workers(store: "Store", *, alive: Optional[Callable[[int], bool]] = None) -> list[dict]:
    """Внешние запуски текущего контура, включая старые записи с известным workspace."""
    alive = alive or _alive
    out = []
    names = {key[len(prefix):] for prefix in (store.workspace_meta_key(WORKER_META), WORKER_META)
             for key in store.meta_items(prefix)}
    for name in sorted(names):
        info = _read(store, name)
        if info:
            out.append(_view(info, alive))
    return sorted(out, key=lambda w: (ORDER.get(w["state"], 9), w.get("started", "")))


def get(store: "Store", name: str, *, alive: Optional[Callable[[int], bool]] = None) -> dict:
    info = _read(store, name)
    if info is None:
        raise WorkerError(f"Воркера «{name}» нет. Список: jwu worker list")
    return _view(info, alive or _alive)


def summary(workers: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for w in workers:
        out[w["state"]] = out.get(w["state"], 0) + 1
    return out


def report(store: "Store", name: str, state: str, note: str = "", *,
           jobs: Iterable[int] = ()) -> dict:
    """Отчёт воркера о себе: состояние и что сейчас (одна строка). Работы — добавить к своим."""
    if state not in STATES:
        raise WorkerError(f"Состояние {state!r} не бывает. Можно: {', '.join(STATES)}")
    with store.job_write():
        info = _read(store, name)
        if info is None:
            raise WorkerError(f"Воркера «{name}» нет — отчёт некуда записать.")
        if info.get("legacy") or not info.get("launch_id") or info.get("stopping") or (
                os.getenv("JWU_WORKER_LAUNCH") != info["launch_id"]):
            raise WorkerError("Запуск сменился или останавливается")
        info.update(state=state, note=note.strip().splitlines()[0][:200] if note.strip() else "",
                    updated=_now())
        for job_id in jobs:
            job = store.get_job(int(job_id))
            if not job or job.status != "active" or job.assigned_session != name:
                raise WorkerError(f"Работа №{job_id} не назначена этому воркеру")
            if job.id not in info["jobs"]:
                info["jobs"].append(job.id)
            info["job_tokens"][str(job.id)] = job.lifecycle_token
        _write(store, info)
    return info


# --------------------------------------------------------------------------- #
# Запуск и остановка
# --------------------------------------------------------------------------- #


def check_name(store: "Store", name: str) -> str:
    name = " ".join((name or "").split())
    if not name:
        raise WorkerError("Нужно имя воркера — по делу: «PROJ-1 · выгрузка», «Сборки · PR 12–14».")
    if len(name) > NAME_MAX:
        raise WorkerError(f"Имя длиннее {NAME_MAX} символов — сократи.")
    old = _read(store, name)
    if old is not None or store.get_workspace_meta(WORKER_META + name) is not None:
        raise WorkerError(f"Воркер «{name}» уже работает или требует сверки — выбери другое имя.")
    return name


_DATED = re.compile(r"^\d{2}\.\d{2} · ")


def dated(name: str, today: Optional[datetime] = None) -> str:
    """Дата запуска в начале имени — «29.10 · Ревью · PR 12»: в списке сессий сразу видно
    сегодняшних, и при сортировке по имени воркеры одного дня стоят рядом."""
    name = " ".join((name or "").split())
    if not name or _DATED.match(name):
        return name
    return f"{(today or datetime.now()).strftime('%d.%m')} · {name}"


Spawner = Callable[[list[str], str, dict], int]


def _spawn(cmd: list[str], cwd: str, env: dict) -> int:
    proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, start_new_session=True)
    return proc.pid   # новая группа процессов: pgid = pid — по нему и проверяем, и гасим


def start(store: "Store", name: str, task: str, *, cwd: str, jobs: Iterable[int] = (),
          workspace: str = "", permission_mode: str = "", spawn: Spawner = _spawn,
          claude: Optional[str] = None) -> dict:
    """Поднять воркер. Только по команде пользователя — решает скилл оркестратора.
    К имени спереди добавляется дата запуска (``dated``)."""
    name = check_name(store, dated(name))
    if not task.strip():
        raise WorkerError("Пустое задание — воркеру нечего делать.")
    if not Path(cwd).is_dir():
        raise WorkerError(f"Папки {cwd} нет.")
    from ...core.git_command import workspace_id_for_path
    from ...core import gitinfo, workspaces
    from ...core.workspaces import ENV_VAR

    try:
        cwd = str(Path(cwd).resolve(strict=True))
        if gitinfo.find_repo_root(Path(cwd)):
            owner = workspace_id_for_path(store, Path(cwd))
        else:
            # A registered non-Git project is a valid launch directory, jobs.dir alone isn't.
            match = workspaces.workspace_for_path(store, cwd, strict=True)
            if (not match or match[0].archived
                    or not any(p.path == match[1] for p in store.workspace_paths(match[0].id))):
                raise ValueError("Нет привязки каталога запуска.")
            store.check_worktree_path(cwd)
            owner = match[0].id
    except (ValueError, RuntimeError, OSError) as exc:
        raise WorkerError("Не подтверждён workspace каталога запуска") from exc
    if owner != store.workspace_id:
        raise WorkerError("Каталог запуска относится к другому workspace")
    if workspace and workspace != _slug(store):
        raise WorkerError("Воркспейс запуска не совпадает с текущим")
    workspace = _slug(store)
    launch = uuid.uuid4().hex
    from .launcher import command
    logs_dir().mkdir(parents=True, exist_ok=True)
    log = logs_dir() / (launch + ".log")
    env = {k: v for k, v in os.environ.items() if not _PARENT_ENV.match(k)}
    env[ENV_VAR] = workspace
    env["JWU_SESSION_NAME"] = name      # имя на доске jwu = имя для сообщений
    env["JWU_WORKER"] = name
    env["JWU_WORKER_LAUNCH"] = launch
    jobs = list(dict.fromkeys(int(j) for j in jobs))
    cmd = command(claude, name, task.strip(), log, permission_mode)
    info = {"name": name, "pgid": 0, "launch_id": launch, "host": platform.node(),
            "cwd": cwd, "workspace": workspace, "log": str(log),
            "orchestrator": os.environ.get("CLAUDE_CODE_SESSION_ID", ""),
            "jobs": jobs, "job_tokens": {}, "task": task.strip(), "state": "starting",
            "note": "запускается", "url": "", "started": _now(), "updated": _now()}
    with store.job_write():
        check_name(store, name)
        for num in jobs:
            job = store.get_job(num)
            if not job or job.status != "active" or (job.assigned_key and job.assigned_session != name):
                raise WorkerError(f"Работа №{num} недоступна для запуска")
            info["job_tokens"][str(num)] = job.lifecycle_token
        _write(store, info)
    try:
        log.touch(mode=0o600, exist_ok=False)
        pgid = spawn(cmd, cwd, env)
    except Exception:
        with store.job_write():
            if _read(store, name) == info:
                store.conn.execute("DELETE FROM meta WHERE key=?", (store.workspace_meta_key(WORKER_META + name),))
        raise
    try:
        identity = _identity(pgid) if spawn is _spawn else ""
    except WorkerError:
        identity = None
    with store.job_write():
        current = _read(store, name)
        if not current or current["launch_id"] != launch:
            raise WorkerError("Запуск состоялся, но запись изменилась — не повторяйте запуск")
        info = {**current, "pgid": pgid, "identity": identity}
        _write(store, info)
    if identity is None:
        raise WorkerError("Процесс запущен, но его идентичность не подтверждена. Не повторяйте запуск.")
    return info


def launch(store, name, task, **options):
    info = start(store, name, task, **options)
    for job_id in dict.fromkeys(options.get("jobs") or []):
        store.add_job_record(job_id, f"Задание воркеру «{info['name']}»:\n{task.strip()}", kind="brief")
    info["url"] = wait_url(store, info["name"])
    return info


def wait_url(store: "Store", name: str, timeout: float = 30.0, *, sleep=time.sleep) -> str:
    """Подождать, пока Remote Control отдаст ссылку на сессию, и запомнить её."""
    info = _read(store, name) or {}
    deadline = time.monotonic() + timeout
    while True:
        url = session_url(info.get("log", ""))
        if url or time.monotonic() >= deadline:
            break
        sleep(1)
    if url:
        with store.job_write():
            current = _read(store, name)
            if not current or current.get("launch_id") != info.get("launch_id") or current.get("stopping"):
                raise WorkerError("Запуск изменился во время ожидания ссылки")
            current["url"] = url
            _write(store, current)
    return url


def stop_preview(store: "Store", name: str, *, force: bool = False) -> dict:
    info = _read(store, name)
    if info is None:
        raise WorkerError(f"Воркера «{name}» нет.")
    if _requires_manual_check(info):
        raise WorkerError("Запуск не подтверждён или уже останавливается — требуется сверка")
    jobs = _bound_jobs(store, info)
    snapshot = [store.workspace_id, info, force, jobs]
    token = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
    return {"name": name, "workspace": info["workspace"], "launch_id": info["launch_id"],
            "force": force, "jobs": jobs, "preview_token": token}


def _bound_jobs(store, info):
    return sorted(job.id for job in store.list_jobs(status="active")
                  if info["job_tokens"].get(str(job.id)) == job.lifecycle_token
                  and (not job.assigned_key or job.assigned_session == info["name"]))


def _signals(info):
    root = info["pgid"]
    if not info.get("identity") or _identity(root) != info["identity"]:
        raise WorkerError("Не удалось подтвердить исходный процесс — назначения сохранены")
    pids = _tree(root)
    if not pids or root not in pids:
        raise WorkerError("Не удалось проверить дерево процессов")
    identities = {pid: _identity(pid) for pid in pids}
    if identities[root] != info["identity"]:
        raise WorkerError("Процесс сменился во время проверки")

    def send(_pid, sig):
        if _pid_alive(root) and set(_tree(root)) != {pid for pid in pids if _pid_alive(pid)}:
            raise WorkerError("Дерево процессов изменилось, требуется сверка")
        for pid in reversed(pids):
            if _pid_alive(pid):
                if _identity(pid) != identities[pid]:
                    raise WorkerError("Процесс сменился — остановка прервана")
                try:
                    os.kill(pid, sig)
                except ProcessLookupError:
                    continue

    return send, lambda _: any(_pid_alive(pid) for pid in pids)


def stop(store: "Store", name: str, *, preview_token: str, force: bool = False,
         kill: Optional[Callable[[int, int], None]] = None,
         alive: Optional[Callable[[int], bool]] = None, sleep=time.sleep) -> dict:
    """Закрепить запуск до сигналов. Занятость меняется только после проверки результата."""
    key = WORKER_META + name
    with store.job_write():
        plan = stop_preview(store, name, force=force)
        if preview_token != plan["preview_token"]:
            raise WorkerError("Запуск или назначения изменились — повторите превью")
        if plan["jobs"] and not force:
            raise WorkerError("У воркера открыты работы " + ", ".join(f"#{j}" for j in plan["jobs"]))
        info = _read(store, name)
        info["stopping"] = preview_token
        _write(store, info)
    try:
        if kill is None and alive is None:
            kill, alive = _signals(info)
        pid = info["pgid"]
        if alive is None:
            raise WorkerError("Нет проверки состояния процесса")
        for sig in (signal.SIGTERM, signal.SIGKILL):
            if not alive(pid):
                break
            if kill is None:
                raise WorkerError("Нет способа подтвердить остановку")
            kill(pid, sig)
            for _ in range(20):
                if not alive(pid):
                    break
                sleep(0.3)
        if alive(pid):
            raise WorkerError("Остановка не подтверждена — назначения сохранены")
        with store.job_write():
            if _read(store, name) != info or _bound_jobs(store, info) != plan["jobs"]:
                raise WorkerError("Назначения изменились при остановке — сверьте состояние")
            for num in plan["jobs"]:
                job = store.get_job(num)
                store._require_job_not_removing(num, job.uid)
                store._update_job_status(num, "paused")
                store._insert_job_record(num, f"После подтверждённой остановки воркера «{name}»")
            store.conn.execute("DELETE FROM meta WHERE key=?", (store.workspace_meta_key(key),))
        return {"name": name, "stopped": True, "paused_jobs": plan["jobs"]}
    except Exception as exc:
        with store.job_write():
            if _read(store, name) == info:
                info.pop("stopping")
                info.update(state="stuck", note="Требуется сверка остановки", updated=_now())
                _write(store, info)
        raise WorkerError(f"Проверьте процесс и назначения: {exc}") from exc


def dead(store: "Store", *, alive: Optional[Callable[[int], bool]] = None) -> list[dict]:
    """Упавшие воркеры — для уборки: процесса нет, а «готово» он не сказал."""
    return [w for w in list_workers(store, alive=alive) if w["state"] == "dead"]


def sweep_entries(store):
    return [{"session": w["name"], "jobs": w.get("jobs", []), "seen_ago": w.get("ago", "")}
            for w in dead(store)]


def status_entries(store, session_id):
    if not session_id:
        return []
    return [w for w in list_workers(store) if w.get("orchestrator") == session_id]


def register_cli(app):
    from .cli import worker_app

    app.add_typer(worker_app, name="worker")


def register_mcp(mcp, *, snapshot, write):
    from .tools import register

    return register(mcp, snapshot, write)
