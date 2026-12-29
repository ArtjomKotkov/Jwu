"""Exact, expiring cleanup previews and a scoped handoff through job close."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from . import bounded_process, jobremoval, jobreports, jobspace, todo

if TYPE_CHECKING:
    from .models import Job
    from .store import Store

_TTL = 600
_FULL_ID = re.compile(r"[0-9a-f]{64}")


_Keep = jobremoval.Keep


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _hash(value) -> str:
    return hashlib.sha256(_json(value).encode()).hexdigest()


def _run(cmd: list[str]) -> tuple[int, str]:
    env = os.environ.copy()
    if cmd[0] == "docker" and cmd[1:2] == ["--host"]:
        for key in ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_TLS", "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH"):
            env.pop(key, None)
    elif cmd[0] == "git":
        env = {k: v for k, v in env.items() if not k.startswith("GIT_")}
        env.update(GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_TERMINAL_PROMPT="0")
    try:
        if cmd[0] == "docker" and cmd[3:5] == ["container", "stop"]:
            code, stdout, stderr = bounded_process.run(cmd, env=env, timeout=60)
        else:
            code, stdout, stderr = bounded_process.run(cmd, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return 2, ""
    return (2 if stderr else code), os.fsdecode(stdout)


def _job(store: Store, job_id: int) -> Job:
    job = store.get_job(job_id)
    if job is None:
        raise jobspace.JobSpaceError(f"Работа #{job_id} не найдена в текущем воркспейсе")
    return job


def _owner(job: Job, session: str, *, after_close: bool = False) -> int | None:
    # Only a previously previewed close can use the assignment immediately before done.
    assigned = job.closing_session if after_close and job.status == "done" else job.assigned_session
    if not session or session == "без имени" or assigned != session:
        return None
    # Store returns the assignment only for the matching lifecycle generation.
    # One assignment per job UID. Negative IDs cannot collide with legacy
    # journal IDs or the unclaimed CLI sentinel. Never recover authority from text.
    legacy = [r for r in job.records if todo.looks_like_claim(r.text)]
    if not job.assigned_key or job.uid <= 0:
        return None
    # Retain the original report claim for pre-transfer registrations. Historical
    # notes cannot veto the current assignment or grant access to a former actor.
    if len(legacy) == 1 and legacy[0].kind == "note":
        match = re.fullmatch(r"Взято сессией\s*«([^»]+)»(?::[^\n]*)?", legacy[0].text)
        if match and match[1] == session:
            return legacy[0].id
    return -job.uid


def _claim_history(job):
    return _hash([(r.id, r.kind, r.text) for r in job.records if todo.looks_like_claim(r.text)])


class LocalCliSession(str):
    """In-process marker from the scoped CLI. A role string from the wire is not this context."""


# Zero in the non-null reservation column denotes absence, not a journal claim.
_UNCLAIMED = 0


def _direct_job(job: Job, session: str) -> bool:
    return (isinstance(session, LocalCliSession) and not job.assigned_key
            and not any(todo.looks_like_claim(r.text) for r in job.records))


def _check_owner(job: Job, plan: dict, session: str) -> None:
    if plan["claim"] == _UNCLAIMED:
        entries = plan["entries"]
        if (_direct_job(job, session) and plan["after_close"] and len(entries) == 1
                and entries[0]["resource"]["kind"] == "worktree"
                and entries[0]["snapshot"].get("main_ref") == "refs/heads/main"
                and entries[0]["snapshot"].get("local_losses") == []):
            return
    elif (plan["claim"] is not None and session == plan["session"]
          and ("claim_history" not in plan or plan["claim_history"] == _claim_history(job))
          and _owner(job, session, after_close=plan["after_close"]) == plan["claim"]):
        return
    if job.status == "active" and job.lifecycle_token != plan.get("job_generation"):
        raise jobspace.JobSpaceError("Работа изменилась после превью: запросите новое превью")
    raise jobspace.JobSpaceError("Нужен тот же подтверждённый владелец работы или локальный CLI без назначения")


def _check_direct_selection(store: Store, job: Job, plan: dict) -> None:
    entry, = plan["entries"]
    res = entry["resource"]
    try:
        _resource_stamp(store, job, res)
        jobremoval.check_dependencies(store, job, res)
        jobremoval.check_registry(store, res)
    except _Keep as exc:
        raise jobspace.JobSpaceError(str(exc)) from exc


def _identity(res: dict) -> dict:
    return {"resource_id": res["id"], "kind": res["kind"], "ref": res["ref"]}


def _kept(res: dict, reason: str) -> dict:
    return {**_identity(res), "reason": reason}


def _report(job: Job, *, dry_run: bool, planned=(), kept=(), removed=(), token=None,
            after_close=False) -> dict:
    return {"job_id": job.id, "dry_run": dry_run, "planned": list(planned), "kept": list(kept),
            "removed": list(removed), "blocked": bool(kept), "preview_token": token,
            "requires_status": "done" if after_close else "active"}


def _docker_socket_paths() -> tuple[Path, ...]:
    return (Path("/var/run/docker.sock"), Path("/run/docker.sock"),
            Path(f"/run/user/{os.getuid()}/docker.sock"),
            Path.home() / ".docker/run/docker.sock", Path.home() / ".docker/desktop/docker.sock")


def _docker_unconfigured() -> bool:
    """A probe failure is not proof that Docker is absent."""
    overrides = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_TLS",
                 "DOCKER_TLS_VERIFY", "DOCKER_CERT_PATH")
    if any(os.environ.get(key) for key in overrides) or shutil.which("docker") is not None:
        return False
    for path in (Path.home() / ".docker", *_docker_socket_paths()):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            return False
        return False
    return True


def _socket_identity(endpoint: str) -> list[int]:
    if not endpoint.startswith("unix:///"):
        raise _Keep("Docker endpoint не локальный Unix socket")
    try:
        path = Path(endpoint.removeprefix("unix://"))
        canonical = path.resolve(strict=True)
        data = canonical.stat()
        # Permit /var/run and the standard Docker Desktop symlink, but do
        # not turn a symlink to an arbitrary Unix forwarding socket into trust.
        local_paths = {p.parent.resolve() / p.name for p in _docker_socket_paths()}
        if not stat.S_ISSOCK(data.st_mode) or canonical not in local_paths:
            raise _Keep("неподтверждённый локальный сокет Docker")
        return [data.st_dev, data.st_ino, data.st_ctime_ns]
    except (OSError, RuntimeError, ValueError) as exc:
        raise _Keep("локальный сокет Docker недоступен") from exc


def _read(runner, cmd: list[str], reason: str) -> str:
    code, out = runner(cmd)
    if code or len(out) > 8_000_000:
        raise _Keep(reason)
    return out


def _decode(out: str, reason: str):
    try:
        return json.loads(out)
    except (ValueError, RecursionError) as exc:
        raise _Keep(reason) from exc


class _Docker:
    def __init__(self, runner):
        self.runner = runner
        if os.environ.get("DOCKER_HOST") or os.environ.get("DOCKER_CONTEXT"):
            raise _Keep("Docker endpoint переопределён окружением")
        reason = "не удалось подтвердить локальный контекст Docker"
        data = _decode(_read(runner, ["docker", "context", "inspect"], reason), reason)
        try:
            self.endpoint = data[0]["Endpoints"]["docker"]["Host"]
        except (KeyError, IndexError, TypeError) as exc:
            raise _Keep(reason) from exc
        if not isinstance(data, list) or len(data) != 1 or not isinstance(self.endpoint, str):
            raise _Keep(reason)
        self.socket = _socket_identity(self.endpoint)
        self.daemon = self.check_daemon()

    def cmd(self, *args: str) -> list[str]:
        return ["docker", "--host", self.endpoint, *args]

    def check_daemon(self) -> str:
        reason = "локальный daemon Docker изменился или недоступен"
        if _socket_identity(self.endpoint) != self.socket:
            raise _Keep(reason)
        daemon = _read(self.runner, self.cmd("info", "--format", "{{.ID}}"), reason).strip()
        if not re.fullmatch(r"[A-Za-z0-9:._-]{8,120}", daemon):
            raise _Keep(reason)
        if hasattr(self, "daemon") and self.daemon != daemon:
            raise _Keep(reason)
        return daemon

    def inspect(self, kind: str, *refs: str) -> list[dict]:
        reason = f"не удалось проверить состояние Docker {kind}"
        items = _decode(_read(self.runner, self.cmd("inspect", "--type", kind, *refs), reason), reason)
        if (not isinstance(items, list) or len(items) != len(refs) or not all(isinstance(x, dict) for x in items)
                or {x.get("Id") for x in items if isinstance(x.get("Id"), str)} != set(refs)):
            raise _Keep(reason)
        return items

    def bound_ports(self) -> set[int]:
        ports: set[int] = set()
        reason = "не удалось проверить привязки всех, включая остановленные, контейнеров"
        peers = _read(self.runner, self.cmd("container", "ls", "-aq", "--no-trunc"), reason).split()
        if len(peers) > 128 or len(set(peers)) != len(peers) or not all(_FULL_ID.fullmatch(p) for p in peers):
            raise _Keep(reason)
        for container in (self.inspect("container", *peers) if peers else ()):
            for field, key in (("HostConfig", "PortBindings"), ("NetworkSettings", "Ports")):
                config = container.get(field)
                if not isinstance(config, dict) or key not in config:
                    raise _Keep(reason)
                bindings = config[key]
                if bindings is None:
                    continue  # Docker encodes empty maps as null in some states.
                if not isinstance(bindings, dict):
                    raise _Keep(reason)
                for group in bindings.values():
                    if group is None:
                        continue  # Exposed but not published.
                    if not isinstance(group, list):
                        raise _Keep(reason)
                    for binding in group:
                        host_port = binding.get("HostPort") if isinstance(binding, dict) else None
                        if not isinstance(host_port, str):
                            raise _Keep(reason)
                        if host_port and not re.fullmatch(r"[0-9]{1,5}", host_port):
                            raise _Keep(reason)
                        if host_port:
                            ports.add(int(host_port))
        self.check_daemon()
        return ports

    def port(self, port: str) -> dict:
        if int(port) in self.bound_ports():
            raise _Keep("порт указан в привязке Docker-контейнера, в том числе остановленного")
        return {"port": port, "endpoint": self.endpoint, "daemon": self.daemon, "socket": self.socket}


def _port(store: Store, job: Job, res: dict) -> str:
    ref, name = res["ref"], res["meta"].get("name")
    if not re.fullmatch(r"[1-9][0-9]{0,4}", ref) or not isinstance(name, str) or not name.strip():
        raise _Keep("не подтверждена выдача порта штатным распределителем")
    raw = store.workspace_settings(store.workspace_id).get(jobspace.PORTS_BASE_SETTING, "")
    base = int(raw) if re.fullmatch(r"[0-9]{1,5}", raw) else jobspace.DEFAULT_PORTS_BASE
    if not base <= int(ref) < min(65536, base + jobspace.PORTS_SPAN):
        raise _Keep("порт вне текущего диапазона резервирования работы")
    dependent = store.conn.execute(
        "SELECT 1 FROM job_resources WHERE removed_at = '' AND id != ? AND "
        "((job_id = ? AND kind != 'port') OR (kind = 'port' AND CAST(ref AS INTEGER) = ?)) LIMIT 1",
        (res["id"], job.uid, int(ref)),
    ).fetchone()
    if dependent:
        raise _Keep("есть другой резерв порта или ресурсы работы с неподтверждёнными привязками")
    return ref


@contextmanager
def _hold_free_port(ref: str):
    # Hold the verified port through SQLite commit, then release just the Jwu
    # reservation. Never stop or remove any listener, container, or network.
    with ExitStack() as sockets:
        try:
            for family, host in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
                for kind in (socket.SOCK_STREAM, socket.SOCK_DGRAM):
                    sock = sockets.enter_context(socket.socket(family, kind))
                    if family == socket.AF_INET6:
                        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    sock.bind((host, int(ref)))
        except OSError as exc:
            raise _Keep("порт занят или нельзя проверить IPv4/IPv6 TCP и UDP") from exc
        yield




def preview(store: Store, job_id: int, *, session: str, resource_ids: list[int] | None = None,
            after_close: bool = False, runner: jobspace.Runner | None = None) -> dict:
    from .job_decision import cleanup_revision
    runner = runner or _run
    job = _job(store, job_id)
    revision = cleanup_revision(store, job)
    claim = _owner(job, session) if job.status == "active" else None
    epoch = claim
    rows = store.job_resources(job_id)
    if resource_ids is not None:
        ids = set(resource_ids)
        if not ids or len(ids) != len(resource_ids) or not ids <= {r["id"] for r in rows}:
            raise jobspace.JobSpaceError("Укажите непустой список уникальных ID ресурсов именно этой работы")
        rows = [r for r in rows if r["id"] in ids]
    kept, planned, entries = [], [], []
    docker = None
    for res in rows:
        if res['meta'].get('relation') == 'attached':
            kept.append(_kept(res, 'Подключённый ресурс не удаляется'))
            continue
        busy = _reservation(store, res["id"])
        if busy:
            kept.append(_reservation_kept(res, busy))
            continue
        if res["kind"] == "worktree":
            direct = (claim is None and job.status == "active" and after_close
                      and resource_ids == [res["id"]] and _direct_job(job, session))
            if (claim is None and not direct) or not after_close:
                kept.append(_kept(res, "Нужно превью владельца или локальное превью прямой работы по ID копии с after_close"))
                continue
            try:
                snapshot = jobremoval.snapshot(store, job, res, runner, direct)
                if direct:
                    epoch = _UNCLAIMED
                entries.append({"resource": res, "snapshot": snapshot})
                planned.append({**_identity(res), "action": "remove",
                                "identity": {k: snapshot[k] for k in ("repo", "branch", "head", "remote",
                                             "remote_ref", "remote_head", "main_ref", "main_head") if k in snapshot},
                                "local_losses": snapshot["local_losses"], "loss_digest": snapshot["loss_digest"],
                                "requires_approval": bool(snapshot["local_losses"]) or snapshot["policy"][0] == "ask"})
            except _Keep as exc:
                kept.append(_kept(res, str(exc)))
        elif res["kind"] == "report":
            if claim is None or resource_ids is None:
                kept.append(_kept(res, "Нужно локальное превью владельца с точным ID отчёта"))
                continue
            try:
                snapshot = jobreports.snapshot(store, job, res, claim)
                entries.append({"resource": res, "snapshot": snapshot})
                planned.append({**_identity(res), **jobreports.details(res, snapshot), "action": "remove-report"})
            except _Keep as exc:
                kept.append(_kept(res, str(exc)))
        elif res["kind"] == "network":
            kept.append(_kept(res, "Docker разрешает подстановку имени вместо ID; нельзя удалить с условием identity"))
        elif res["kind"] != "port":
            kept.append(_kept(res, "безопасное удаление этого типа не поддерживается; ресурс и привязки сохранены"))
        elif claim is None:
            kept.append(_kept(res, "не подтверждена роль текущей сессии как владельца активной работы"))
        elif len(entries) >= 8:
            kept.append(_kept(res, "лимит одного превью: 8 портов; запросите отдельное превью по ID"))
        else:
            try:
                port = _port(store, job, res)
                docker = docker or _Docker(runner)
                snapshot = docker.port(port)
                with _hold_free_port(port):
                    pass
                entries.append({"resource": res, "snapshot": snapshot})
                planned.append({**_identity(res), "identity": {k: snapshot[k] for k in ("port", "daemon")}})
            except _Keep as exc:
                kept.append(_kept(res, str(exc)))
    token = None
    if entries:
        token = secrets.token_hex(32)
        now = time.time()
        plan = {"entries": entries, "kept": kept, "claim": epoch, "session": session if claim is not None else "",
                "job_generation": job.lifecycle_token, "after_close": after_close, "closed_generation": None,
                "claim_history": _claim_history(job), "cleanup_revision": revision}
        with _write(store):
            current = _job(store, job_id)
            _check_owner(current, plan, session)
            if current.uid != job.uid or current.lifecycle_token != job.lifecycle_token or current.status != "active":
                raise jobspace.JobSpaceError("Работа изменилась во время превью")
            if plan["claim"] == _UNCLAIMED:
                _check_direct_selection(store, current, plan)
            store.conn.execute("DELETE FROM job_cleanup_previews WHERE expires_at <= ?", (now,))
            store.conn.execute(
                "INSERT INTO job_cleanup_previews (token, workspace_id, job_uid, expires_at, plan) VALUES (?, ?, ?, ?, ?)",
                (_hash(token), store.workspace_id, job.uid, now + _TTL, _json(plan)))
    return _report(job, dry_run=True, planned=planned, kept=kept, token=token, after_close=after_close)


def _check_decision(store, job, plan):
    from .job_decision import require_cleanup
    try:
        require_cleanup(store, job, plan.get("cleanup_revision", ""))
    except ValueError as exc:
        raise jobspace.JobSpaceError(str(exc)) from exc


def _load_plan(store: Store, job: Job, token: str, session: str) -> dict:
    row = store.conn.execute(
        "SELECT plan FROM job_cleanup_previews WHERE token = ? AND workspace_id = ? AND job_uid = ? AND expires_at > ?",
        (_hash(token), store.workspace_id, job.uid, time.time()),
    ).fetchone()
    if row is None:
        raise jobspace.JobSpaceError("Превью не найдено для этой работы, истекло или уже применялось")
    plan = json.loads(row["plan"])
    _check_decision(store, job, plan)
    if not plan["after_close"] and job.status != "active":
        raise jobspace.JobSpaceError("Этот токен выдан для активной работы, без after_close")
    _check_owner(job, plan, session)
    return plan


def plan_to_close(store: Store, job: Job, token: str, session: str) -> dict | None:
    """Validate under the write lock; None means a retry of this exact closure."""
    if not _FULL_ID.fullmatch(token):
        raise jobspace.JobSpaceError("Нужен исходный preview_token для закрытия")
    plan = _load_plan(store, job, token, session)
    if plan["claim"] == _UNCLAIMED:
        _check_direct_selection(store, job, plan)
    closed_generation = plan.get("closed_generation")
    if plan.get("after_close") and closed_generation:
        if job.status == "done" and closed_generation == job.lifecycle_token:
            return None
        raise jobspace.JobSpaceError("Работа изменилась после закрытия по этому превью")
    if not plan.get("after_close") or job.status != "active":
        raise jobspace.JobSpaceError("Нужно закрыть активную работу по её исходному превью after_close")
    if plan.get("job_generation") != job.lifecycle_token:
        raise jobspace.JobSpaceError("Работа изменилась после превью: запросите новое превью до закрытия")
    return plan


def seal_close(store: Store, job: Job, token: str, plan: dict, session: str) -> None:
    """Bind the original selection to this exact transition, not to any done status."""
    closed = _job(store, job.id)
    _check_owner(closed, plan, session)
    plan["closed_generation"] = closed.lifecycle_token
    result = store.conn.execute("UPDATE job_cleanup_previews SET plan = ? WHERE token = ?",
                                (_json(plan), _hash(token)))
    if result.rowcount != 1:
        raise jobspace.JobSpaceError("Не удалось привязать превью к закрытию; статус не изменён")


def _reservation(store: Store, resource_id: int):
    return store.conn.execute(
        "SELECT * FROM job_cleanup_reservations WHERE resource_id = ? AND (phase = 'removing' OR expires_at > ?)",
        (resource_id, time.time()),
    ).fetchone()


def _uncertain(res: dict, reason: str) -> dict:
    return {**_kept(res, reason), "state": "uncertain"}


def _reservation_kept(res: dict, row) -> dict:
    if row["phase"] == "removing":
        return _uncertain(res, "удаление начато или прервалось; сверьте исходный путь и реестр, не повторяйте")
    return _kept(res, "для ресурса уже идёт проверка уборки; ресурс сохранён")


def _resource_stamp(store: Store, job: Job, res: dict) -> str:
    if res['meta'].get('relation') == 'attached':
        raise _Keep('Подключённый ресурс не удаляется')
    current = store.conn.execute(
        "SELECT kind, ref, meta, created_at FROM job_resources WHERE id = ? AND job_id = ? "
        "AND workspace_id = ? AND removed_at = ''", (res["id"], job.uid, store.workspace_id),
    ).fetchone()
    if (current is None or current["kind"] != res["kind"] or current["ref"] != res["ref"]
            or _json(json.loads(current["meta"])) != _json(res["meta"]) or current["created_at"] != res["created_at"]):
        raise _Keep("регистрация изменилась после превью")
    return current["meta"]


def _check_job(job: Job, plan: dict, session: str) -> None:
    _check_owner(job, plan, session)
    if plan["after_close"] and (job.status != "done" or not plan.get("closed_generation")):
        raise jobspace.JobSpaceError("Сначала закройте работу с исходным preview_token; статус должен быть done")
    if not plan["after_close"] and job.status != "active":
        raise jobspace.JobSpaceError("Этот токен выдан для активной работы, без after_close")
    # Journal notes touch updated_at without changing this lifecycle generation.
    generation = plan.get("closed_generation" if plan["after_close"] else "job_generation")
    if not generation or generation != job.lifecycle_token:
        raise jobspace.JobSpaceError("Работа изменилась после превью: запросите новое превью")


@contextmanager
def _write(store: Store):
    with store.conn:
        store.conn.execute("BEGIN IMMEDIATE")
        yield


def _reserve(store: Store, job_id: int, preview_token: str, session: str, *, user_approved: bool,
             discard_local_changes: bool) -> tuple[Job, dict, list[dict]]:
    attempt = _hash(preview_token)
    with _write(store):
        job = _job(store, job_id)
        plan = _load_plan(store, job, preview_token, session)
        _check_job(job, plan, session)
        lossy = any(entry["snapshot"].get("local_losses") for entry in plan["entries"])
        if lossy and not (user_approved and discard_local_changes):
            raise jobspace.JobSpaceError("Нужно явное согласие на показанный перечень локальных потерь")
        if discard_local_changes and not lossy:
            raise jobspace.JobSpaceError("В этом превью нет перечня локальных потерь для подтверждения")
        if not user_approved and any(entry["resource"]["kind"] != "worktree"
                                     or entry["snapshot"].get("policy", [None])[0] != "allow"
                                     for entry in plan["entries"]):
            raise jobspace.JobSpaceError("Нужно явное согласие на показанные ресурсы или допуск Git-политики")
        entries = []
        for entry in plan["entries"]:
            res = entry["resource"]
            try:
                _resource_stamp(store, job, res)
                now = time.time()
                store.conn.execute(
                    "DELETE FROM job_cleanup_reservations WHERE resource_id = ? AND phase = 'checking' AND expires_at <= ?",
                    (res["id"], now),
                )
                busy = _reservation(store, res["id"])
                if busy:
                    plan["kept"].append(_reservation_kept(res, busy))
                    continue
                if res["kind"] == "port":
                    _port(store, job, res)
                elif res["kind"] != "report" and (res["kind"] != "worktree" or not plan["after_close"]):
                    raise _Keep("тип ресурса не поддерживается для этого превью")
                store.conn.execute(
                    "INSERT INTO job_cleanup_reservations VALUES (?, ?, ?, ?, ?, ?, 'checking', ?)",
                    (res["id"], store.workspace_id, job.uid, attempt, plan["claim"], now + _TTL, _json(entry)),
                )
                entries.append(entry)
            except _Keep as exc:
                plan["kept"].append(_kept(res, str(exc)))
        used = store.conn.execute("DELETE FROM job_cleanup_previews WHERE token = ?", (attempt,))
        if used.rowcount != 1:
            raise jobspace.JobSpaceError("Токен не удалось расходовать; уборка не началась")
    return job, plan, entries


def _arm_remove(store: Store, job: Job, plan: dict, session: str, res: dict, expected: dict, attempt: str) -> None:
    # Status/claim writes take the same lock and refuse the durable removal marker.
    # Commit it before Git; checking alone does not block those writes.
    with store.job_write():
        current = _job(store, job.id)
        if current.uid != job.uid:
            raise _Keep("работа заменилась после превью")
        try:
            _check_job(current, plan, session)
            _check_decision(store, current, plan)
        except jobspace.JobSpaceError as exc:
            raise _Keep(str(exc)) from exc
        _resource_stamp(store, job, res)
        # Check the whole job and reserve the original path under the resource writers' lock.
        if res["kind"] == "report":
            jobreports.check_ready(store, current, res, expected["records"])
        else:
            jobremoval.check_dependencies(store, job, res)
            jobremoval.check_registry(store, res)
            jobremoval.check_policy(store, expected)
        saved = store.conn.execute(
            "UPDATE job_cleanup_reservations SET phase = 'removing' WHERE resource_id = ? AND attempt = ? "
            "AND workspace_id = ? AND job_uid = ? AND claim = ? AND phase = 'checking' AND expires_at > ? AND entry = ?",
            (res["id"], attempt, store.workspace_id, job.uid, plan["claim"], time.time(),
             _json({"resource": res, "snapshot": expected})),
        )
        if saved.rowcount != 1:
            raise _Keep("резерв уборки изменился или истёк; удаление не начиналось")


def _drop_checking(store: Store, attempt: str) -> None:
    with _write(store):
        store.conn.execute("DELETE FROM job_cleanup_reservations WHERE attempt = ? AND phase = 'checking'", (attempt,))


def _record_removal(store: Store, job: Job, res: dict, expected: dict, stamp: str) -> dict:
    jobremoval.confirm_paths_absent(res, expected)
    jobremoval.check_dependencies(store, job, res)
    jobremoval.check_registry(store, res)
    result = store.conn.execute(
        "UPDATE job_resources SET removed_at = datetime('now') WHERE id = ? AND job_id = ? AND workspace_id = ? "
        "AND kind = 'worktree' AND ref = ? AND meta = ? AND created_at = ? AND removed_at = ''",
        (res["id"], job.uid, store.workspace_id, res["ref"], stamp, res["created_at"]),
    )
    if result.rowcount != 1:
        raise _Keep("не удалось сверить реестр после удаления")
    losses = len(expected["local_losses"])
    detail = f"; согласовано локальных путей с потерями: {losses}" if losses else ""
    store._insert_job_record(job.id, f"Удалена рабочая копия #{res['id']}: {res['ref']}; ветка не удалялась"
                             f"; снимок SHA-256 {expected['loss_digest']}{detail}",
                             branch=expected["branch"], commit=expected["head"])
    return {**_identity(res), "head": expected["head"],
            **{k: expected[k] for k in ("remote_head", "main_ref", "main_head") if k in expected}}


def _finish(store: Store, job: Job, plan: dict, session: str, attempt: str,
            verified: list[dict], kept: list[dict]) -> list[dict]:
    removed, released_ports = [], []
    with _write(store):
        current_job = _job(store, job.id)
        if current_job.uid != job.uid:
            raise jobspace.JobSpaceError("Работа заменилась после превью")
        _check_job(current_job, plan, session)
        for entry in verified:
            res, expected = entry["resource"], entry["snapshot"]
            is_worktree = res["kind"] == "worktree"
            is_report = res["kind"] == "report"
            destructive = is_worktree or is_report
            try:
                row = _reservation(store, res["id"])
                if (row is None or row["attempt"] != attempt or row["phase"] != ("removing" if destructive else "checking")
                        or row["workspace_id"] != store.workspace_id or row["job_uid"] != job.uid
                        or row["claim"] != plan["claim"] or row["entry"] != _json(entry)):
                    raise _Keep("резерв уборки изменился или истёк")
                stamp = _resource_stamp(store, job, res)
                if is_worktree:
                    removed.append(_record_removal(store, job, res, expected, stamp))
                elif is_report:
                    removed.append({**_identity(res), **jobreports.record_removal(store, current_job, res, expected)})
                else:
                    try:
                        _check_decision(store, current_job, plan)
                    except jobspace.JobSpaceError as exc:
                        raise _Keep(str(exc)) from exc
                    port = _port(store, job, res)
                    result = store.conn.execute(
                        "UPDATE job_resources SET removed_at = datetime('now') WHERE id = ? AND job_id = ? "
                        "AND workspace_id = ? AND kind = 'port' AND ref = ? AND meta = ? AND created_at = ? AND removed_at = ''",
                        (res["id"], job.uid, store.workspace_id, res["ref"], stamp, res["created_at"]),
                    )
                    if result.rowcount != 1:
                        raise _Keep("не удалось атомарно освободить резерв порта")
                    removed.append({**_identity(res), "identity": port})
                    released_ports.append(str(res["id"]))
                store.conn.execute("DELETE FROM job_cleanup_reservations WHERE resource_id = ? AND attempt = ?",
                                   (res["id"], attempt))
            except _Keep as exc:
                kept.append(_uncertain(res, str(exc)) if destructive else _kept(res, str(exc)))
        if released_ports:
            store._insert_job_record(job.id, "Освобождены резервы портов: " + ", ".join(released_ports))
        store.conn.execute("DELETE FROM job_cleanup_reservations WHERE attempt = ? AND phase = 'checking'", (attempt,))
    return removed


def apply(store: Store, job_id: int, *, session: str, preview_token: str, user_approved: bool,
          discard_local_changes: bool = False, runner: jobspace.Runner | None = None) -> dict:
    if not _FULL_ID.fullmatch(preview_token):
        raise jobspace.JobSpaceError("Нужен исходный preview_token")
    if store.conn.in_transaction:
        raise jobspace.JobSpaceError("Уборка требует отдельной транзакции")
    runner = runner or _run
    attempt = _hash(preview_token)
    job, plan, entries = _reserve(store, job_id, preview_token, session, user_approved=user_approved,
                                  discard_local_changes=discard_local_changes)
    kept, verified, docker = plan["kept"], [], None
    if not entries:
        return _report(job, dry_run=False, kept=kept, after_close=plan["after_close"])
    finished = False
    try:
        with ExitStack() as bindings:
            for entry in entries:
                res, expected = entry["resource"], entry["snapshot"]
                armed = False
                try:
                    if res["kind"] == "worktree":
                        jobremoval.require_current_snapshot(expected)
                        if jobremoval.snapshot(store, job, res, runner, plan["claim"] == _UNCLAIMED) != expected:
                            raise _Keep("состояние рабочей копии изменилось после превью")
                        _arm_remove(store, job, plan, session, res, expected, attempt)
                        armed = True
                        jobremoval.remove(store, job, runner, res, expected, user_approved=user_approved,
                                          discard_local_changes=discard_local_changes)
                    elif res["kind"] == "report":
                        if jobreports.snapshot(store, job, res, plan["claim"]) != expected:
                            raise _Keep("готовность отчёта изменилась после превью")
                        _arm_remove(store, job, plan, session, res, expected, attempt)
                        armed = True
                        jobreports.remove(store, job, res, expected)
                    else:
                        port = _port(store, job, res)
                        docker = docker or _Docker(runner)
                        if docker.port(port) != expected:
                            raise _Keep("состояние Docker или порта изменилось после превью")
                        bindings.enter_context(_hold_free_port(port))
                    verified.append(entry)
                except _Keep as exc:
                    # A preflight failure proves removal never ran. A possible
                    # effect instead retains its durable marker for reconciliation.
                    if armed:
                        with _write(store):
                            store.conn.execute("DELETE FROM job_cleanup_reservations WHERE resource_id = ? AND attempt = ?",
                                               (res["id"], attempt))
                    kept.append(_kept(res, str(exc)))
                except jobremoval.Uncertain as exc:
                    kept.append(_uncertain(res, str(exc)))
            removed = _finish(store, job, plan, session, attempt, verified, kept)
            finished = True
    except (sqlite3.Error, jobspace.JobSpaceError) as exc:
        # Never replay a deletion if the final write or its commit did not succeed.
        for entry in verified:
            if entry["resource"]["kind"] in {"worktree", "report"} and not any(
                    item["resource_id"] == entry["resource"]["id"] for item in kept):
                kept.append(_uncertain(entry["resource"], f"Эффект удаления выполнен; запись реестра не подтверждена: {exc}"))
        if not any(item.get("state") == "uncertain" for item in kept):
            raise
        for entry in entries:
            res = entry["resource"]
            if not any(item["resource_id"] == res["id"] for item in kept):
                kept.append(_kept(res, "атомарная запись уборки не подтверждена"))
        removed = []
    finally:
        # After a crash checks can expire; an armed deletion never expires.
        if not finished:
            try:
                _drop_checking(store, attempt)
            except sqlite3.Error:
                pass
    return _report(job, dry_run=False, kept=kept, removed=removed, after_close=plan["after_close"])
