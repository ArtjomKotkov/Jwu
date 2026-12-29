"""Политика git воркспейса: какие пишущие операции можно, где и с чьего разрешения.

Решает код, а не инструкция в скилле: ``jwu_git_*`` спрашивает :func:`decide` перед каждой
пишущей операцией и при отказе git не запускает вовсе, а хук ``jwu hook git-guard`` не даёт
обойти это голым ``git`` из Bash.

Уровни:

- ``allow`` — сразу;
- ``ask``   — нужно «да» пользователя в меню (``user_approved=True``);
- ``grant`` — «да» в чате мало: нужен допуск владельца (терминал, Dashboard или
  подключённый Telegram-бот), одноразовый, с TTL и
  привязкой к HEAD;
- ``deny``  — никогда.

Два уровня настройки. Воркспейс (``git_policy`` + правила с ``repo_id IS NULL``) задаёт общее,
репозиторий (``git_repos`` + свои правила) уточняет. Репозиторий узнаётся по ``origin``
(``project/repo``), а не по папке: основная папка, рабочие копии работ и любой клон живут
по одной политике. Порядок решения: правила репозитория → правила воркспейса → уровень
операции у репозитория → у воркспейса. Первое совпадение выигрывает.

Пусто в базе — работают встроенные значения (:data:`DEFAULT_OPS`, :data:`DEFAULT_RULES`);
:func:`ensure` записывает их при первом обращении, перенося старый ``push.protected``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional

if TYPE_CHECKING:
    from .store import Store

LEVELS = ("allow", "ask", "grant", "deny")
OPS = ("add", "commit", "switch", "sync", "local_merge", "stash", "discard", "history",
       "push", "force_push", "remote_delete", "delete_branch", "tag", "worktree", "worktree_create")
OP_TITLES = {
    "add": "подготовить изменения в индексе",
    "commit": "коммит", "switch": "переключить/создать ветку", "sync": "подтянуть целевую ветку",
    "local_merge": "слить локальные ветки",
    "stash": "stash", "discard": "выкинуть несохранённое", "history": "переписать незапушенную историю",
    "push": "пуш", "force_push": "force-пуш", "delete_branch": "удалить ветку", "tag": "тег",
    "remote_delete": "удалить удалённую ссылку",
    "worktree": "убрать рабочую копию (worktree)",
    "worktree_create": "создать рабочую копию (worktree_create)",
}
WHERE = ("any", "job", "main")
SYNC_MODES = ("merge", "rebase")
DEFAULT_GRANT_VIA = ("cli", "dashboard")
GRANT_VIA = (*DEFAULT_GRANT_VIA, "telegram")

DEFAULT_OPS = {
    "commit": "allow", "switch": "allow", "sync": "allow", "stash": "allow",
    "discard": "ask", "history": "ask", "push": "ask", "force_push": "ask",
    "delete_branch": "ask", "tag": "grant", "worktree": "ask", "worktree_create": "ask",
}
DEFAULT_SETTINGS = {"guard": True, "sync": "merge", "backup_days": 14,
                    "grant_ttl": 600, "grant_via": list(DEFAULT_GRANT_VIA), "grant_bind": "head",
                    "request_ttl": 900}
PROD_BRANCHES = ["master", "main"]
SHARED_BRANCHES = ["develop", "release*", "stable*"]
DEFAULT_RULES = [
    {"name": "прод-ветки", "branch": PROD_BRANCHES,
     "ops": {"push": "deny", "force_push": "deny", "commit": "deny", "history": "deny", "sync": "deny"}},
    {"name": "общие ветки", "branch": SHARED_BRANCHES,
     "ops": {"push": "grant", "force_push": "deny", "commit": "ask", "history": "deny", "delete_branch": "deny"}},
    {"name": "основная папка", "where": "main",
     "ops": {"commit": "ask", "sync": "ask", "history": "deny"}},
]
LEGACY_PROTECTED_SETTING = "push.protected"
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+)-\d+")

GIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS git_policy (
    workspace_id INTEGER PRIMARY KEY,
    guard        INTEGER NOT NULL DEFAULT 1,
    sync         TEXT NOT NULL DEFAULT 'merge',
    backup_days  INTEGER NOT NULL DEFAULT 14,
    grant_ttl    INTEGER NOT NULL DEFAULT 600,
    grant_via    TEXT NOT NULL DEFAULT 'cli,dashboard',
    grant_bind   TEXT NOT NULL DEFAULT 'head',
    request_ttl  INTEGER NOT NULL DEFAULT 900,
    ops          TEXT NOT NULL DEFAULT '{}',
    updated_at   TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS git_repos (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    remote       TEXT NOT NULL,
    name         TEXT NOT NULL DEFAULT '',
    tag          TEXT NOT NULL DEFAULT '',
    target       TEXT NOT NULL DEFAULT '',
    guard        INTEGER,
    sync         TEXT NOT NULL DEFAULT '',
    ops          TEXT NOT NULL DEFAULT '{}',
    UNIQUE (workspace_id, remote)
);
CREATE TABLE IF NOT EXISTS git_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    repo_id      INTEGER,
    position     INTEGER NOT NULL DEFAULT 0,
    name         TEXT NOT NULL DEFAULT '',
    match_branch TEXT NOT NULL DEFAULT '',
    match_key    TEXT NOT NULL DEFAULT '',
    match_where  TEXT NOT NULL DEFAULT 'any',
    ops          TEXT NOT NULL DEFAULT '{}',
    enabled      INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_git_rules_ws ON git_rules(workspace_id, repo_id, position);
CREATE TABLE IF NOT EXISTS git_grants (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    remote       TEXT NOT NULL,
    branch       TEXT NOT NULL,
    op           TEXT NOT NULL,
    head_sha     TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'requested',
    via          TEXT NOT NULL DEFAULT '',
    job_id       INTEGER,
    created_at   TEXT NOT NULL,
    expires_at   TEXT NOT NULL DEFAULT '',
    used_at      TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_git_grants_ws ON git_grants(workspace_id, remote, branch, op, status);
CREATE TABLE IF NOT EXISTS git_audit (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    workspace_id INTEGER NOT NULL,
    job_id       INTEGER,
    remote       TEXT NOT NULL DEFAULT '',
    branch       TEXT NOT NULL DEFAULT '',
    op           TEXT NOT NULL,
    decision     TEXT NOT NULL,
    rule         TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_git_audit_ws ON git_audit(workspace_id, ts);
"""


class PolicyError(ValueError):
    """Неверная политика (уровень, операция, маска) или неизвестный репозиторий/правило."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: Optional[datetime] = None) -> str:
    return (dt or _now()).isoformat(timespec="seconds")


def _csv(values: Iterable[str]) -> str:
    return ",".join(v.strip() for v in values if v and v.strip())


def _list(raw: str) -> list[str]:
    return [v.strip() for v in (raw or "").split(",") if v.strip()]


def _check_ops(ops: dict) -> dict:
    out = {}
    for op, level in (ops or {}).items():
        if op not in OPS and not re.fullmatch(r"git:[a-zA-Z0-9][\w.-]*", op):
            raise PolicyError(f"Нет такой операции «{op}». Есть: {', '.join(OPS)}")
        if level not in LEVELS:
            raise PolicyError(f"Нет такого уровня «{level}» у {op}. Есть: {', '.join(LEVELS)}")
        out[op] = level
    return out


def _check_masks(masks: Iterable[str], what: str) -> list[str]:
    out = []
    for m in masks or []:
        m = str(m).strip()
        if not m:
            continue
        if any(c in m for c in " \t,"):
            raise PolicyError(f"Маска {what} «{m}» с пробелом или запятой — по одной маске на элемент")
        out.append(m)
    return out


# --------------------------------------------------------------------------- #
# Модель
# --------------------------------------------------------------------------- #


@dataclass
class Rule:
    name: str = ""
    branch: list[str] = field(default_factory=list)
    key: list[str] = field(default_factory=list)
    where: str = "any"
    ops: dict = field(default_factory=dict)
    enabled: bool = True
    id: int = 0
    position: int = 0

    def validate(self) -> "Rule":
        self.branch = _check_masks(self.branch, "ветки")
        self.key = _check_masks(self.key, "ключа")
        if self.where not in WHERE:
            raise PolicyError(f"where = «{self.where}»: бывает {', '.join(WHERE)}")
        self.ops = _check_ops(self.ops)
        if not self.ops:
            raise PolicyError(f"Правило «{self.name or 'без имени'}» ничего не решает: пустой ops")
        return self

    def matches(self, *, branch: str, key: str, where: str) -> bool:
        if not self.enabled:
            return False
        if self.branch and not any(fnmatch.fnmatchcase(branch, m) for m in self.branch):
            return False
        if self.key:
            if not key:
                return False
            if not any(m == "*" or fnmatch.fnmatchcase(key, m) for m in self.key):
                return False
        return self.where == "any" or self.where == where

    def label(self) -> str:
        if self.name:
            return self.name
        parts = ([f"ветки {', '.join(self.branch)}"] if self.branch else []) \
            + ([f"ключ {', '.join(self.key)}"] if self.key else []) \
            + ([f"где {self.where}"] if self.where != "any" else [])
        return " · ".join(parts) or f"правило #{self.id}"

    def to_toml(self) -> dict:
        out: dict = {}
        if self.name:
            out["name"] = self.name
        match = {k: v for k, v in (("branch", self.branch), ("key", self.key)) if v}
        if self.where != "any":
            match["where"] = self.where
        if match:
            out["match"] = match
        out["ops"] = dict(self.ops)
        if not self.enabled:
            out["enabled"] = False
        return out

    @classmethod
    def from_toml(cls, raw: dict) -> "Rule":
        if "match" not in raw and "ops" not in raw:
            raw = {"name": raw.get("name", ""), "enabled": raw.get("enabled", True),
                   "match": {k: raw[k] for k in ("branch", "key", "where") if k in raw},
                   "ops": {k: v for k, v in raw.items() if k not in ("branch", "key", "where", "name", "enabled")}}
        match = raw.get("match") or {}
        unknown = set(raw) - {"name", "match", "ops", "enabled"}
        if unknown:
            raise PolicyError(f"Неизвестные поля правила: {', '.join(sorted(unknown))}")
        unknown = set(match) - {"branch", "key", "where"}
        if unknown:
            raise PolicyError(f"Неизвестные поля match: {', '.join(sorted(unknown))}")

        def as_list(v):
            return [v] if isinstance(v, str) else list(v or [])

        return cls(name=str(raw.get("name", "")), branch=as_list(match.get("branch")),
                   key=as_list(match.get("key")), where=str(match.get("where", "any")),
                   ops=dict(raw.get("ops") or {}), enabled=bool(raw.get("enabled", True))).validate()


@dataclass
class Repo:
    remote: str
    name: str = ""
    tag: str = ""
    target: str = ""
    guard: Optional[bool] = None
    sync: str = ""
    ops: dict = field(default_factory=dict)
    rules: list[Rule] = field(default_factory=list)
    id: int = 0

    def validate(self) -> "Repo":
        if not self.remote or " " in self.remote:
            raise PolicyError(f"remote «{self.remote}»: нужен вид project/repo")
        if self.sync and self.sync not in SYNC_MODES:
            raise PolicyError(f"sync = «{self.sync}»: бывает {', '.join(SYNC_MODES)}")
        self.ops = _check_ops(self.ops)
        for r in self.rules:
            r.validate()
        return self


@dataclass
class Policy:
    guard: bool = True
    sync: str = "merge"
    backup_days: int = 14
    grant_ttl: int = 600
    grant_via: list[str] = field(default_factory=lambda: list(DEFAULT_GRANT_VIA))
    grant_bind: str = "head"
    request_ttl: int = 900          # сколько ждёт ответа запрос допуска; дальше — expired
    ops: dict = field(default_factory=lambda: dict(DEFAULT_OPS))
    rules: list[Rule] = field(default_factory=list)
    repos: list[Repo] = field(default_factory=list)

    def validate(self) -> "Policy":
        if self.sync not in SYNC_MODES:
            raise PolicyError(f"sync = «{self.sync}»: бывает {', '.join(SYNC_MODES)}")
        if self.grant_ttl < 30 or self.grant_ttl > 24 * 3600:
            raise PolicyError("grant_ttl — от 30 секунд до суток")
        if self.request_ttl < 60 or self.request_ttl > 7 * 24 * 3600:
            raise PolicyError("request_ttl — от минуты до недели")
        bad = [v for v in self.grant_via if v not in GRANT_VIA]
        if bad or not self.grant_via:
            raise PolicyError(f"grant_via: {', '.join(GRANT_VIA)} (хотя бы одно)")
        if self.grant_bind not in ("head", "none"):
            raise PolicyError("grant_bind: head | none")
        self.ops = {**DEFAULT_OPS, **_check_ops(self.ops)}
        for r in self.rules:
            r.validate()
        seen = set()
        for repo in self.repos:
            repo.validate()
            if repo.remote in seen:
                raise PolicyError(f"Репозиторий {repo.remote} описан дважды")
            seen.add(repo.remote)
        return self

    def repo(self, remote: str) -> Optional[Repo]:
        return next((r for r in self.repos if r.remote == remote), None)


@dataclass
class Decision:
    op: str
    level: str
    rule: str          # что решило: «репозиторий X · правило Y» / «воркспейс · ops»
    remote: str = ""
    branch: str = ""
    where: str = "any"
    key: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Хранение
# --------------------------------------------------------------------------- #


def ensure_schema(conn) -> None:
    from .schema_sql import execute_schema

    execute_schema(conn, GIT_SCHEMA)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(git_policy)")}
    if "request_ttl" not in cols:
        conn.execute("ALTER TABLE git_policy ADD COLUMN request_ttl INTEGER NOT NULL DEFAULT 900")


def _legacy_shared(store: "Store", workspace_id: int) -> list[str]:
    """Старый ``push.protected`` → маски «общих» веток (прод-ветки и так под deny)."""
    raw = store.workspace_settings(workspace_id).get(LEGACY_PROTECTED_SETTING)
    if raw is None:
        return list(SHARED_BRANCHES)
    masks = [m for m in _list(raw) if m not in PROD_BRANCHES]
    return masks


def default_policy(store: Optional["Store"] = None, workspace_id: int = 0) -> Policy:
    rules = [Rule(name=r["name"], branch=list(r.get("branch", [])), where=r.get("where", "any"),
                  ops=dict(r["ops"])) for r in DEFAULT_RULES]
    if store is not None:
        shared = _legacy_shared(store, workspace_id)
        rules = [r for r in rules if r.name != "общие ветки" or shared]
        for r in rules:
            if r.name == "общие ветки":
                r.branch = shared
    return Policy(rules=rules).validate()


def has_policy(store: "Store", workspace_id: int) -> bool:
    return store.conn.execute("SELECT 1 FROM git_policy WHERE workspace_id = ?",
                              (workspace_id,)).fetchone() is not None


def ensure(store: "Store", workspace_id: Optional[int] = None) -> Policy:
    """Политика воркспейса; нет в базе — записать встроенную (с переносом push.protected)."""
    ws = workspace_id or store.workspace_id
    if not has_policy(store, ws):
        save(store, default_policy(store, ws), ws)
    return load(store, ws)


def _rule_from_row(r) -> Rule:
    return Rule(id=r["id"], position=r["position"], name=r["name"], branch=_list(r["match_branch"]),
                key=_list(r["match_key"]), where=r["match_where"] or "any",
                ops=json.loads(r["ops"] or "{}"), enabled=bool(r["enabled"]))


def load(store: "Store", workspace_id: Optional[int] = None) -> Policy:
    return load_existing(store, workspace_id)


def load_existing(store: "Store", workspace_id: Optional[int] = None) -> Policy:
    """Read migrated policy tables without DDL or an implicit transaction commit."""
    ws = workspace_id or store.workspace_id
    row = store.conn.execute("SELECT * FROM git_policy WHERE workspace_id = ?", (ws,)).fetchone()
    if row is None:
        return default_policy(store, ws)
    rules = store.conn.execute(
        "SELECT * FROM git_rules WHERE workspace_id = ? ORDER BY position, id", (ws,)).fetchall()
    repos = []
    for r in store.conn.execute("SELECT * FROM git_repos WHERE workspace_id = ? ORDER BY id", (ws,)):
        repos.append(Repo(id=r["id"], remote=r["remote"], name=r["name"], tag=r["tag"], target=r["target"],
                          guard=None if r["guard"] is None else bool(r["guard"]), sync=r["sync"],
                          ops=json.loads(r["ops"] or "{}"),
                          rules=[_rule_from_row(x) for x in rules if x["repo_id"] == r["id"]]))
    return Policy(guard=bool(row["guard"]), sync=row["sync"], backup_days=row["backup_days"],
                  grant_ttl=row["grant_ttl"], grant_via=_list(row["grant_via"]), grant_bind=row["grant_bind"],
                  request_ttl=row["request_ttl"],
                  ops={**DEFAULT_OPS, **json.loads(row["ops"] or "{}")},
                  rules=[_rule_from_row(x) for x in rules if x["repo_id"] is None], repos=repos)


def save(store: "Store", policy: Policy, workspace_id: Optional[int] = None, *, commit: bool = True) -> Policy:
    """Записать политику целиком (воркспейс, репозитории, правила) — одной транзакцией."""
    ws = workspace_id or store.workspace_id
    policy.validate()
    conn = store.conn
    try:
        conn.execute("DELETE FROM git_rules WHERE workspace_id = ?", (ws,))
        conn.execute("DELETE FROM git_repos WHERE workspace_id = ?", (ws,))
        conn.execute(
            "INSERT OR REPLACE INTO git_policy (workspace_id, guard, sync, backup_days, grant_ttl, grant_via,"
            " grant_bind, request_ttl, ops, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ws, int(policy.guard), policy.sync, policy.backup_days, policy.grant_ttl, _csv(policy.grant_via),
             policy.grant_bind, policy.request_ttl, json.dumps({k: v for k, v in policy.ops.items() if DEFAULT_OPS.get(k) != v}),
             _iso()))

        def put_rules(rules: list[Rule], repo_id: Optional[int]) -> None:
            for pos, r in enumerate(rules):
                conn.execute(
                    "INSERT INTO git_rules (workspace_id, repo_id, position, name, match_branch, match_key,"
                    " match_where, ops, enabled) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (ws, repo_id, pos, r.name, _csv(r.branch), _csv(r.key), r.where, json.dumps(r.ops),
                     int(r.enabled)))

        put_rules(policy.rules, None)
        for repo in policy.repos:
            cur = conn.execute(
                "INSERT INTO git_repos (workspace_id, remote, name, tag, target, guard, sync, ops)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (ws, repo.remote, repo.name, repo.tag, repo.target,
                 None if repo.guard is None else int(repo.guard), repo.sync, json.dumps(repo.ops)))
            put_rules(repo.rules, int(cur.lastrowid))
        if commit:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    return load(store, ws)


# --------------------------------------------------------------------------- #
# Репозитории: origin → project/repo
# --------------------------------------------------------------------------- #

_REMOTE_RE = re.compile(r"(?:[:/])(?:scm/)?([^/:]+)/([^/]+?)(?:\.git)?/?$")

Runner = Callable[[list[str]], tuple[int, str]]


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def remote_server(url: str) -> str:
    """Hostname from a URL or Git's scp-like remote, never its credentials."""
    from urllib.parse import urlsplit

    if "://" not in url and re.match(r"(?:[^/@:]+@)?[^/:]+:", url):
        url = "ssh://" + url.replace(":", "/", 1)
    return urlsplit(url).hostname or ""


def remote_slug(url: str) -> str:
    """URL origin → ``project/repo`` (ssh, https, Bitbucket ``/scm/``, GitHub)."""
    m = _REMOTE_RE.search((url or "").strip())
    return f"{m.group(1)}/{m.group(2)}".lower() if m else ""


def repo_of(path: str, runner: Runner = _run) -> dict:
    """Что за репозиторий в папке: remote, корень, ветка, HEAD, ветка по умолчанию origin."""
    code, top = runner(["git", "-C", path, "rev-parse", "--show-toplevel"])
    if code != 0:
        return {}
    root = top.strip()

    def one(*args: str) -> str:
        code, out = runner(["git", "-C", root, *args])
        return out.strip().splitlines()[0].strip() if code == 0 and out.strip() else ""

    target = one("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    return {"root": root, "remote": remote_slug(one("remote", "get-url", "origin")),
            "branch": one("rev-parse", "--abbrev-ref", "HEAD"), "head": one("rev-parse", "HEAD"),
            "target": target.split("/", 1)[-1] if target else ""}


def where_of(store: "Store", root: str) -> str:
    """``job`` — рабочая копия работы jwu, иначе ``main``."""
    try:
        rows = store.conn.execute(
            "SELECT ref FROM job_resources WHERE kind = 'worktree' AND removed_at = ''").fetchall()
    except Exception:  # noqa: BLE001 — старая БД без таблицы
        return "main"
    real = str(Path(root).resolve())
    return "job" if any(str(Path(r["ref"]).resolve()) == real for r in rows) else "main"


def discover(store: "Store", workspace_id: Optional[int] = None, runner: Runner = _run) -> list[Repo]:
    """Найти репозитории по папкам воркспейса и завести недостающие (всё наследуют)."""
    ws_id = workspace_id or store.workspace_id
    policy = ensure(store, ws_id)
    ws = store.get_workspace(ws_id)
    added = []
    for p in (ws.paths if ws else []):
        info = repo_of(p.path, runner)
        if not info.get("remote") or policy.repo(info["remote"]):
            continue
        repo = Repo(remote=info["remote"], name=info["remote"].split("/")[-1],
                    tag=",".join(sorted(p.tags)), target=info.get("target", ""))
        policy.repos.append(repo)
        added.append(repo)
    if added:
        save(store, policy, ws_id)
    return added


# --------------------------------------------------------------------------- #
# Решение
# --------------------------------------------------------------------------- #


def branch_key(branch: str) -> str:
    """Префикс задачи из имени ветки: ``feature/PROJ-12-x`` → ``PROJ``."""
    m = KEY_RE.search(branch or "")
    return m.group(1) if m else ""


def decide(policy: Policy, op: str, *, remote: str = "", branch: str = "", where: str = "any",
           server: str = "") -> Decision:
    if op not in OPS and not op.startswith("git:"):
        raise PolicyError(f"Нет такой операции «{op}». Есть: {', '.join(OPS)}")
    key = branch_key(branch)
    base = dict(op=op, remote=remote, branch=branch, where=where, key=key)
    repos = [r for r in policy.repos if remote and not r.remote.startswith("@")
             and fnmatch.fnmatchcase(remote, r.remote)]
    repos.sort(key=lambda r: r.remote != remote)
    if server:
        repos = [r for r in policy.repos if r.remote.startswith("@")
                 and fnmatch.fnmatchcase(f"@{server.lower()}/{remote}", r.remote)] + repos
    for repo in repos:
        for r in repo.rules:
            if op in r.ops and r.matches(branch=branch, key=key, where=where):
                return Decision(level=r.ops[op], rule=f"репозиторий {repo.remote} · {r.label()}", **base)
    for r in policy.rules:
        if op in r.ops and r.matches(branch=branch, key=key, where=where):
            return Decision(level=r.ops[op], rule=f"воркспейс · {r.label()}", **base)
    for repo in repos:
        if op in repo.ops:
            return Decision(level=repo.ops[op], rule=f"репозиторий {repo.remote} · операции", **base)
    if op in policy.ops:
        return Decision(level=policy.ops[op], rule="воркспейс · операции", **base)
    parent = {"local_merge": "sync", "add": "commit", "remote_delete": "delete_branch",
              "git:merge": "local_merge", "git:pull": "sync", "git:rebase": "sync",
              "git:reset": "history"}.get(op)
    if parent:
        # Inherit the effective decision, including repository and branch rules.
        inherited = decide(policy, parent, remote=remote, branch=branch, where=where, server=server)
        return replace(inherited, op=op, rule=f"наследует {parent}: {inherited.rule}")
    return Decision(level=DEFAULT_OPS.get(op, "allow"), rule="воркспейс · операции", **base)


def validate_channels(channels):
    if (not isinstance(channels, list) or any(not isinstance(c, str) or c not in GRANT_VIA for c in channels)
            or len(channels) != len(set(channels)) or not {"cli", "dashboard"}.intersection(channels)):
        raise PolicyError("Выберите cli или dashboard, при необходимости добавьте telegram. Без повторов.")


def channel_preview(store, *, all_active, add=None, replace=None, telegram=None):
    from . import gitgrant

    spaces = store.list_workspaces() if all_active else [store.get_workspace(store.workspace_id)]
    choices = gitgrant.telegram_destinations(store)
    result = []
    original = store.workspace_id
    try:
        for ws in spaces:
            if not ws or ws.archived:
                raise PolicyError("Нет активного воркспейса")
            store.use_workspace(ws.id)
            before = load_existing(store, ws.id).grant_via
            after = replace if replace is not None else before + [c for c in add or [] if c not in before]
            if telegram is not None:
                after = [c for c in after if c != "telegram"]
                if telegram:
                    after.append("telegram")
            if add is not None or replace is not None or telegram is not None:
                validate_channels(after)
            selection, raw = gitgrant.telegram_selection(store, ws, before, choices)
            target = telegram if "telegram" in after else ""
            if "telegram" in (replace or add or []) and not selection["target"]:
                if len(choices) != 1:
                    raise PolicyError("Укажите --telegram SLUG. Посмотреть получателей: jwu -W <проект> git channels")
                target = next(iter(choices))
            if target and target not in choices:
                raise PolicyError("Нужен воркспейс с основным ботом и личным чатом Telegram.")
            result.append((ws.id, ws.created_at, ws.slug, before, after, (selection, raw, target)))
    finally:
        store.use_workspace(original)
    return result, choices


def apply_channel_preview(store, preview, *, renew=False, **options):
    from . import gitgrant

    with store.job_write():
        if channel_preview(store, **options) != preview:
            raise PolicyError("Проекты, каналы или получатель изменились. Повторите просмотр.")
        rows, choices = preview
        for wid, _, _, before, after, (selection, _, target) in rows:
            if not renew and set(before) == set(after) and target in (None, selection["target"]):
                continue
            store.use_workspace(wid)
            gitgrant.set_channels_locked(store, store.get_workspace(wid), load_existing(store),
                                         after, target, choices, source="cli", renew=renew)


def edit_channels_locked(store, config: Policy, channels: list[str], *, source: str) -> None:
    """Update only the delivery channels after the caller revalidates its preview."""
    if not store.conn.in_transaction or source not in ("cli", "dashboard"):
        raise PolicyError("Нужна транзакция владельца")
    validate_channels(channels)
    if set(config.grant_via) == set(channels):
        return
    before = _csv(config.grant_via)
    config.grant_via = channels
    config.validate()
    ws = store.workspace_id
    _audit_locked(store, op="grant", decision="policy:channels",
                  detail=f"{source}: {before} → {_csv(channels)}")
    if not has_policy(store, ws):
        save(store, config, ws, commit=False)
    else:
        store.conn.execute("UPDATE git_policy SET grant_via=?, updated_at=? WHERE workspace_id=?",
                           (_csv(channels), _iso(), ws))


def deny_fallback_locked(store, config: Policy, op: str) -> None:
    """Change only a top-level fallback, preserving repository and rule identities."""
    if op not in DEFAULT_OPS:
        raise PolicyError("Требуется действующая транзакция и базовая операция Git")
    edit_level_locked(store, config, config, op, "deny")


def edit_level_locked(store, config: Policy, target, op: str, level: str) -> None:
    """Update an existing decision without recreating rules or changing precedence."""
    if not store.conn.in_transaction or level not in LEVELS or op not in target.ops:
        raise PolicyError("Недопустимое изменение уровня Git")
    if target is config:
        table, label = "git_policy", "воркспейс · операции"
    elif any(target is repo for repo in config.repos):
        table, label = "git_repos", f"репозиторий {target.remote}"
    elif (any(target is r for r in config.rules)
          or any(target is r for repo in config.repos for r in repo.rules)):
        table, label = "git_rules", f"правило #{target.id} · {target.label()}"
    else:
        raise PolicyError("Правило не принадлежит политике")
    before = target.ops[op]
    if before == level:
        raise PolicyError("Уровень не изменился")
    target.ops[op] = level
    config.validate()
    _audit_locked(store, op=op, decision=f"policy:{level}", rule=label, detail=f"Dashboard: {before} → {level}")
    if not has_policy(store, store.workspace_id):
        save(store, config, store.workspace_id)
        return
    if target is config:
        result = store.conn.execute("UPDATE git_policy SET ops=?, updated_at=? WHERE workspace_id=?",
                                    (json.dumps(target.ops), _iso(), store.workspace_id))
    else:
        result = store.conn.execute(f"UPDATE {table} SET ops=? WHERE workspace_id=? AND id=?",
                                    (json.dumps(target.ops), store.workspace_id, target.id))
    if result.rowcount != 1:
        raise PolicyError("Правило изменилось")


def guard_on(policy: Policy, remote: str = "") -> bool:
    repo = policy.repo(remote) if remote else None
    return policy.guard if repo is None or repo.guard is None else repo.guard


def sync_mode(policy: Policy, remote: str = "") -> str:
    repo = policy.repo(remote) if remote else None
    return (repo.sync if repo and repo.sync else policy.sync)


def target_branch(policy: Policy, remote: str = "", fallback: str = "") -> str:
    repo = policy.repo(remote) if remote else None
    return (repo.target if repo and repo.target else fallback)


# --------------------------------------------------------------------------- #
# Допуски (grant)
# --------------------------------------------------------------------------- #


def expire_requests(store: "Store", policy: Optional[Policy] = None) -> int:
    """Запросы без ответа дольше ``request_ttl`` → ``expired``: кнопка и ``jwu git grant`` по ним
    уже не сработают, агент спросит заново. Сколько истекло."""
    with store.job_write():
        return _expire_locked(store, policy or load(store))


def _expire_locked(store: "Store", policy: Policy) -> int:
    cutoff = _iso(_now() - timedelta(seconds=policy.request_ttl))
    rows = store.conn.execute(
        "SELECT * FROM git_grants WHERE workspace_id = ? AND status = 'requested' AND created_at <= ?",
        (store.workspace_id, cutoff)).fetchall()
    for row in rows:
        store.conn.execute("UPDATE git_grants SET status = 'expired' WHERE id = ? AND status = 'requested'",
                           (row["id"],))
        _audit_locked(store, op=row["op"], decision="grant:expired", remote=row["remote"], branch=row["branch"],
              detail=f"запрос #{row['id']}: без ответа дольше {policy.request_ttl // 60} мин", job_id=row["job_id"])
    return len(rows)


# Snapshot-bound approvals are not interchangeable with ordinary branch-wide ones.
LOCAL_MERGE_GRANT_PREFIX = "local_merge: "
JOB_WORKTREE_REMOVE_GRANT_PREFIX = "job_worktree_remove: "
PROXY_GRANT_PREFIX = "jwu_git: "
PUSH_GRANT_PREFIX = "push_origin: "
_BOUND_PREFIX = PROXY_GRANT_PREFIX + "[grant-"


def _exact_grant(op: str, detail: str) -> bool:
    return op in ("worktree_create", "local_merge") or detail.startswith(PROXY_GRANT_PREFIX) or (
        op in ("push", "force_push") and detail.startswith(PUSH_GRANT_PREFIX)) or (
        op in ("sync", "commit") and detail.startswith(LOCAL_MERGE_GRANT_PREFIX)) or (
        op == "worktree" and detail.startswith(JOB_WORKTREE_REMOVE_GRANT_PREFIX))


def _grant_fields(row):
    fields = [row[k] for k in ("workspace_id", "id", "created_at", "op", "remote", "branch",
                                "head_sha", "detail", "job_id")]
    if "where" in row.keys():
        fields.extend([row["where"], row["server"]])
    return fields


def _context_record(row):
    digest = hashlib.sha256(json.dumps(_grant_fields(row)).encode()).hexdigest()
    return json.dumps({"v": 1, "where": row["where"], "server": row["server"], "request": digest})


def _stored_detail(where, server, detail):
    # 4.4.2 already requires exact HEAD+detail for jwu_git. No legacy producer
    # generates "[grant-" as its command name. Keep the original preview legible.
    digest = hashlib.sha256(json.dumps([where, server, detail]).encode()).hexdigest()
    return f"{_BOUND_PREFIX}v1:{digest}]\n{detail}"


def _valid_context(row):
    where, server = row["where"], row["server"]
    return (where in ("job", "main") and isinstance(server, str)
            and re.fullmatch(r"[\w.:-]{0,253}", server)
            and (row["job_id"] is not None if where == "job" else
                 row["job_id"] is None or row["op"] == "worktree_create"))


def grant_record(store, row):
    """Hydrate a DB row. Only metadata written by the gate can supply policy coordinates."""
    result = dict(row)
    if result["workspace_id"] != store.workspace_id:
        raise PolicyError("Запрос из другого воркспейса")
    if "where" in result or "server" in result:
        return _grant_row(store, row["id"])
    stored = row["detail"]
    raw = store.get_workspace_meta(f"grant.context.{row['id']}")
    if raw is None and not stored.startswith(_BOUND_PREFIX):
        if store.get_workspace_meta(f"grant.snapshot.{row['id']}") is not None:
            return dict(result, where="", server="", detail="")
        return result
    try:
        data = json.loads(raw)
        result.update(where=data["where"], server=data["server"], detail=stored.partition("\n")[2])
        if (_valid_context(result) and raw == _context_record(result)
                and stored == _stored_detail(result["where"], result["server"], result["detail"])):
            return result
    except (ValueError, TypeError, KeyError, RecursionError):
        pass
    # Corrupt or transplanted context must never fall back to a legacy grant.
    return dict(result, where="", server="", detail="")


def request_grant(store: "Store", *, remote: str, branch: str, op: str, head: str = "",
                  detail: str = "", job_id: Optional[int] = None, where: str | None = None,
                  server: str | None = None) -> dict:
    """Запрос допуска (агент упёрся в ``grant``). Тот же открытый запрос не плодится."""
    if not isinstance(op, str):
        raise PolicyError("Требуется имя операции Git")
    _check_ops({op: "grant"})
    if detail.startswith(_BOUND_PREFIX):
        raise PolicyError("Зарезервированный формат допуска Git")
    exact = _exact_grant(op, detail)
    if op == "worktree_create" and (not head or not detail or job_id is None):
        raise PolicyError("Допуск на создание копии требует точную работу, путь и исходный коммит")
    if op == "local_merge" and not detail.startswith(LOCAL_MERGE_GRANT_PREFIX):
        raise PolicyError("Допуск на локальное слияние требует запроса на точный план")
    if exact and not head:
        raise PolicyError("Точный допуск Git требует исходный SHA")
    with store.job_write():
        policy = load(store)
        if where is not None or server is not None:
            if not _valid_context(dict(where=where, server=server, job_id=job_id, op=op)):
                raise PolicyError("Не подтверждены тип копии и сервер Git")
            if decide(policy, op, remote=remote, branch=branch, where=where, server=server).level != "grant":
                raise PolicyError("Политика Git изменилась, повторите проверку")
        _expire_locked(store, policy)
        return _request_locked(store, remote, branch, op, head, detail, job_id, exact, where, server)


def _binding(store, job_id):
    return json.dumps(store.resource_generation(job_id)) if job_id is not None else None


def _bound(store, row, job_id):
    return (row["job_id"] == job_id and (job_id is None or
            store.get_workspace_meta(f"grant.generation.{row['id']}") == _binding(store, job_id)))


def _request_locked(store, remote, branch, op, head, detail, job_id, exact, where, server):
    stored = _stored_detail(where, server, detail) if where else detail
    prefix = JOB_WORKTREE_REMOVE_GRANT_PREFIX if op == "worktree" else LOCAL_MERGE_GRANT_PREFIX
    if op in ("push", "force_push"):
        prefix = PUSH_GRANT_PREFIX
    rows = store.conn.execute(
        "SELECT * FROM git_grants WHERE workspace_id = ? AND remote = ? AND branch = ? AND op = ?"
        " AND head_sha = ? AND status = 'requested' AND job_id IS ?"
        + (" AND detail = ?" if exact or where else
           " AND substr(detail, 1, ?) != ? AND substr(detail, 1, ?) != ?")
        + " ORDER BY id DESC",
        (store.workspace_id, remote, branch, op, head, job_id,
         *((stored,) if exact or where else (len(prefix), prefix, len(PROXY_GRANT_PREFIX), PROXY_GRANT_PREFIX))))
    for record in rows:
        row = grant_record(store, record)
        if (row.get("where") == where and row.get("server") == server
                and _bound(store, row, job_id)):
            return dict(row, new=False)
    cur = store.conn.execute(
        "INSERT INTO git_grants (workspace_id, remote, branch, op, head_sha, detail, status, job_id, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 'requested', ?, ?)",
        (store.workspace_id, remote, branch, op, head, stored, job_id, _iso()))
    if job_id is not None:
        store.conn.execute("INSERT INTO meta(key,value) VALUES (?,?)",
                           (store.workspace_meta_key(f"grant.generation.{cur.lastrowid}"), _binding(store, job_id)))
    from . import gitgrant

    gitgrant.pin_route_locked(store, cur.lastrowid)
    if where:
        row = dict(store.conn.execute("SELECT * FROM git_grants WHERE id=?", (cur.lastrowid,)).fetchone(),
                   where=where, server=server, detail=detail)
        store.write_workspace_meta_locked(f"grant.context.{cur.lastrowid}", _context_record(row))
    return dict(_grant_row(store, cur.lastrowid), new=True)


NOTIFY_ATTEMPTS = 3   # лимит подтверждённых отказов доставки в Telegram на один запрос
NOTIFIED = "grant:notified"
NOTIFY_UNKNOWN = "grant:notify_unknown"


def notify_grant(store: "Store", req: dict, send: Optional[Callable], *, rule: str = "") -> str:
    """Общая отправка для сессии и демона. Только новая успешная отправка возвращает sent."""
    detail = f"запрос #{req['id']}"
    key = f"git:grant:sending:{req['id']}"
    with store.job_write():
        if req["workspace_id"] != store.workspace_id or "telegram" not in load(store).grant_via:
            return "skipped"
        if _grant_row(store, req["id"])["status"] != "requested":
            return "skipped"
        row = store.conn.execute(
            "SELECT decision FROM git_audit WHERE workspace_id = ? AND decision IN (?, ?) AND detail = ?",
            (store.workspace_id, NOTIFIED, NOTIFY_UNKNOWN, detail)).fetchone()
        if row:
            return "already_sent" if row[0] == NOTIFIED else "unknown"
        # Конкурентная отправка или процесс оборвался до фиксации результата.
        if store.get_workspace_meta(key):
            return "unknown"
        if notify_failures(store, req["id"]) >= NOTIFY_ATTEMPTS:
            return "exhausted"
        if send is None:
            return "skipped"
        store.write_workspace_meta_locked(key, "1")

    try:
        sent = send(store, req)
    except Exception as exc:  # noqa: BLE001
        if getattr(exc, "delivery_unknown", None) is False:
            if notify_failed(store, req, exc):
                result = "dropped"
            else:
                result = "exhausted" if notify_failures(store, req["id"]) >= NOTIFY_ATTEMPTS else "failed"
        else:
            result = "unknown"
    else:
        result = "sent" if sent else "skipped"

    with store.job_write():
        if result in ("sent", "unknown"):
            _audit_locked(store, op=req["op"], decision=NOTIFIED if result == "sent" else NOTIFY_UNKNOWN,
                          remote=req["remote"], branch=req["branch"], rule=rule, detail=detail,
                          job_id=req.get("job_id"))
        store.conn.execute("DELETE FROM meta WHERE key = ?", (store.workspace_meta_key(key),))
    return result


def notify_failures(store: "Store", grant_id: int) -> int:
    """Сколько раз запрос не ушёл в бот (отметки grant:notify_failed)."""
    return int(store.conn.execute(
        "SELECT COUNT(*) FROM git_audit WHERE workspace_id = ? AND decision = 'grant:notify_failed' AND detail LIKE ?",
        (store.workspace_id, f"запрос #{grant_id}:%")).fetchone()[0])


def notify_failed(store: "Store", req: dict, exc: Exception) -> bool:
    """Record a confirmed failure. Return True only if no fallback remained and the request was dropped."""
    with store.job_write():
        _audit_locked(store, op=req["op"], decision="grant:notify_failed", remote=req["remote"], branch=req["branch"],
                      detail=f"запрос #{req['id']}: {type(exc).__name__}", job_id=req.get("job_id"))
        if notify_failures(store, req["id"]) < NOTIFY_ATTEMPTS:
            return False
        policy = load(store)
        row = _grant_row(store, req["id"])
        if "cli" in policy.grant_via or not dashboard_block(row, policy):
            return False
        changed = store.conn.execute("UPDATE git_grants SET status = 'dropped' WHERE id = ? "
                                     "AND workspace_id = ? AND status = 'requested'",
                                     (req["id"], store.workspace_id))
        if not changed.rowcount:
            return False
        _audit_locked(store, op=req["op"], decision="grant:dropped", remote=req["remote"], branch=req["branch"],
                      detail=f"запрос #{req['id']}: бот не ответил {NOTIFY_ATTEMPTS} раза", job_id=req.get("job_id"))
    return True


def pending_for_context(ctx):
    return pending_grants(ctx.store)


def pending_grants(store: "Store") -> list[dict]:
    expire_requests(store)
    return [grant_record(store, r) for r in store.conn.execute(
        "SELECT * FROM git_grants WHERE workspace_id = ? AND status = 'requested' ORDER BY id",
        (store.workspace_id,))]


def grant_snapshot(row, policy: Policy) -> str:
    """Привязка подтверждения к показанному запросу и условиям политики."""
    data = json.dumps([_grant_fields(row), to_toml(policy)], ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()[:24]


def grant_decision(row, policy: Policy) -> Decision:
    row = dict(row)
    _check_ops({row["op"]: "grant"})
    return decide(policy, row["op"], remote=row["remote"], branch=row["branch"],
                  where=row.get("where") or "any", server=row.get("server", ""))


def _context_block(row, policy):
    if "where" not in row:
        return ""
    if not _valid_context(row):
        return "Контекст запроса Git изменился. Нужен новый запрос."
    decision = grant_decision(row, policy)
    if decision.level != "grant":
        return f"Для этой копии и сервера действует {decision.level}. Нужен новый запрос."
    return ""


def grant_preview_safe(row):
    """Never advertise a remote approval for a clipped or sensitive Git preview."""
    from .job_summary import safe_text

    for key in ("op", "remote", "branch", "head_sha", "detail", "server"):
        value = row.get(key, "")
        if (len(value) > (4096 if key == "detail" else 500) or safe_text(value) != value
                or re.search(r"[\x00-\x08\x0b-\x1f\x7f\u202a-\u202e\u2066-\u2069]", value)):
            return False
    return True


def dashboard_block(row, policy: Policy) -> str:
    """Legacy requests are actionable only when missing coordinates cannot mask a restriction."""
    if "dashboard" not in policy.grant_via:
        return "Канал Dashboard выключен политикой Git."
    if row["detail"] == "выдан заранее":
        return "Предварительный допуск доступен только в терминале."
    decision = grant_decision(row, policy)
    if not grant_preview_safe(dict(row)) or len(f"{decision.rule}: {decision.level}") > 500:
        return "Нельзя подтвердить запрос с неполным превью."
    if "where" in row:
        return _context_block(row, policy)
    op, remote, branch = row["op"], row["remote"], row["branch"]
    for where in WHERE:
        decision = decide(policy, op, remote=remote, branch=branch, where=where)
        if decision.level != "grant":
            return f"Для расположения {where} действует {decision.level}. Сверьте запрос в терминале."
    # Server patterns can contain wildcards. The request does not identify
    # the server, so do not guess which server-specific overrides apply.
    if any(repo.remote.startswith("@") and (repo.ops or repo.rules) for repo in policy.repos):
        return "В политике есть правила сервера, а запрос не содержит сервер Git."
    return ""


def answer_grant(store: "Store", grant_id: int, *, allow: bool, via: str,
                 policy: Optional[Policy] = None, expected_snapshot: Optional[str] = None,
                 check_route: Optional[Callable] = None) -> dict:
    """Ответ пользователя на запрос: допуск на ``grant_ttl`` или отказ."""
    if via not in GRANT_VIA:
        raise PolicyError(f"via: {', '.join(GRANT_VIA)}")
    if via == "dashboard" and (not expected_snapshot or type(allow) is not bool):
        raise PolicyError("Dashboard: нужны точное решение и снимок запроса")
    with store.job_write():
        if check_route:
            check_route()
        current = load(store)
        if via not in current.grant_via or (policy and via not in policy.grant_via):
            raise PolicyError(f"Допуск через {via} выключен политикой")
        _expire_locked(store, current)
        row = _grant_row(store, grant_id)
        if row["status"] == "requested":
            if allow and not _bound(store, row, row["job_id"]):
                raise PolicyError("Поколение работы изменилось. Нужен новый запрос.")
            ws = store.get_workspace(store.workspace_id)
            if not ws or ws.archived:
                raise PolicyError("Воркспейс запроса недоступен")
            if expected_snapshot is not None and grant_snapshot(row, current) != expected_snapshot:
                raise PolicyError("Запрос или политика изменились — сверьте запрос заново")
            if via == "dashboard":
                reason = dashboard_block(row, current)
                if reason:
                    raise PolicyError(reason)
            elif allow and (reason := _context_block(row, current)):
                raise PolicyError(reason)
            status = "granted" if allow else "denied"
            expires = _iso(_now() + timedelta(seconds=current.grant_ttl)) if allow else ""
            changed = store.conn.execute(
                "UPDATE git_grants SET status=?, via=?, expires_at=? "
                "WHERE id=? AND workspace_id=? AND status='requested'",
                (status, via, expires, grant_id, store.workspace_id))
            if changed.rowcount != 1:
                raise PolicyError(f"Запрос #{grant_id} изменился")
            if allow and "where" in row:
                store.write_workspace_meta_locked(f"grant.snapshot.{grant_id}", grant_snapshot(row, current))
            _audit_locked(store, op=row["op"], decision=f"grant:{status}", remote=row["remote"], branch=row["branch"],
                          job_id=row["job_id"], detail=f"запрос #{grant_id} через {via}")
            return dict(_grant_row(store, grant_id))
    if row["status"] == "expired":
        raise PolicyError(f"Запрос #{grant_id} истёк — нужен новый запрос.")
    raise PolicyError(f"Запрос #{grant_id} уже {row['status']}")


def _grant_row(store, grant_id):
    row = store.conn.execute("SELECT * FROM git_grants WHERE id=? AND workspace_id=?",
                             (grant_id, store.workspace_id)).fetchone()
    if row is None:
        raise PolicyError(f"Запроса допуска #{grant_id} нет")
    return grant_record(store, row)


GRANT_WAIT_MAX = 240     # с — одним вызовом ждать не дольше (вызов инструмента не должен упереться в таймаут)
GRANT_WAIT_STEP = 3      # с — как часто смотреть


def grant_status(store: "Store", grant_id: int) -> dict:
    """Read the effective state without authorizing execution or modifying the request."""
    policy = load(store)
    row = _grant_row(store, grant_id)
    status = "pending" if row["status"] == "requested" else row["status"]
    now = _now()
    decision = "granted" if status in ("granted", "used") else "denied" if status == "denied" else None
    if status == "granted" and row["expires_at"] <= _iso(now):
        status = "expired"
    if status == "granted" and not _live_grant(store, row, policy, row["job_id"]):
        status = "revoked"
    out = {"grant_id": grant_id, "status": status, "decision": decision, "op": row["op"], "branch": row["branch"]}
    if status == "pending":
        deadline = datetime.fromisoformat(row["created_at"]) + timedelta(seconds=policy.request_ttl)
        out["expires_in"] = max(0, int((deadline - now).total_seconds()))
        if deadline <= now:
            out["status"] = "expired"
    if status == "used":
        result = store.conn.execute(
            "SELECT decision FROM git_audit WHERE workspace_id=? AND detail=? AND decision LIKE 'result:%' "
            "ORDER BY id DESC LIMIT 1", (store.workspace_id, f"допуск #{grant_id}")).fetchone()
        out["result"] = result[0].split(":", 1)[1] if result else "unknown"
    return out


async def wait_grant(store: "Store", grant_id: int, timeout: int = GRANT_WAIT_MAX, *,
                     step: float = GRANT_WAIT_STEP, sleep=None) -> dict:
    """Ждать ответа пользователя на запрос допуска до ``timeout`` с (не больше GRANT_WAIT_MAX).

    Возвращается сразу, как только ответ есть; ``pending`` — время вышло, а запрос ещё жив."""
    import asyncio

    sleep = sleep or asyncio.sleep
    timeout = max(0, min(int(timeout), GRANT_WAIT_MAX))
    waited = 0.0
    while True:
        state = grant_status(store, grant_id)
        if state["status"] != "pending" or waited >= timeout:
            state["waited"] = int(waited)
            return state
        interval = min(step, timeout - waited)
        await sleep(interval)
        waited += interval


def grant_direct(store: "Store", *, remote: str, branch: str, op: str, head: str = "", via: str = "cli",
                 policy: Optional[Policy] = None) -> dict:
    """Допуск без запроса агента — пользователь выдал заранее (``jwu git grant``)."""
    if via not in ("cli", "telegram"):
        raise PolicyError("Этот канал не поддерживает предварительные допуски")
    if op == "worktree_create":
        raise PolicyError("Нужен номер запроса на создание конкретной рабочей копии, а не допуск по ветке")
    req = request_grant(store, remote=remote, branch=branch, op=op, head=head, detail="выдан заранее")
    if req["detail"] != "выдан заранее" or req["job_id"] is not None:
        raise PolicyError("Уже есть другой запрос — сверьте его по номеру")
    return answer_grant(store, int(req["id"]), allow=True, via=via, policy=policy)


def _live_grant(store, row, policy, job_id):
    if row["via"] not in policy.grant_via or not _bound(store, row, job_id):
        return False
    if "where" not in row:
        return True
    approved = store.get_workspace_meta(f"grant.snapshot.{row['id']}")
    return not _context_block(row, policy) and approved == grant_snapshot(row, policy)


def available_grant(store: "Store", *, remote: str, branch: str, op: str, head: str = "",
                    policy: Optional[Policy] = None, detail: str = "", job_id: Optional[int] = None,
                    where: str = "", server: str = "") -> Optional[dict]:
    """Найти живой допуск, не расходуя его до проверки остальных веток операции."""
    policy = policy or load(store)
    now = _iso()
    rows = store.conn.execute(
        "SELECT * FROM git_grants WHERE workspace_id = ? AND remote = ? AND branch = ? AND op = ?"
        " AND status = 'granted' AND expires_at > ? ORDER BY id DESC",
        (store.workspace_id, remote, branch, op, now)).fetchall()
    exact = _exact_grant(op, detail)
    if op == "worktree_create" and job_id is None:
        return None
    for record in rows:
        row = grant_record(store, record)
        if "where" in row and (row["where"], row["server"], row["detail"]) != (where, server, detail):
            continue
        if not _live_grant(store, row, policy, job_id):
            continue
        if exact or _exact_grant(op, row["detail"]):
            if exact and head and detail and (row["head_sha"], row["detail"], row["job_id"]) == (head, detail, job_id):
                return dict(row)
            continue
        if policy.grant_bind == "head" and row["head_sha"] and head and row["head_sha"] != head:
            continue
        if policy.grant_bind == "head" and row["head_sha"] and not head:
            continue
        return dict(row)
    return None


_operation_grants: ContextVar[Optional[list]] = ContextVar("operation_grants", default=None)
_checkout_reserver = ContextVar("checkout_reserver", default=None)


def checkout_gate(gate, ctx, reserve, **kwargs):
    """Publish the slot and the consumption of a one-shot grant in the same commit."""
    marker = _checkout_reserver.set((ctx.store, ctx.job_id, reserve))
    try:
        gate(ctx, "worktree_create", **kwargs)
    finally:
        _checkout_reserver.reset(marker)


def checkout_outcome_locked(store, job_id, grant_id, outcome, *, receipt_generation=None):
    if grant_id is None:
        return
    row = _grant_row(store, grant_id)
    # Record the result of the already consumed grant against the generation that ran Git.
    original = (json.dumps((store.job_uid(job_id), receipt_generation))
                if receipt_generation else _binding(store, job_id))
    if (row["status"] != "used" or row["op"] != "worktree_create" or row["job_id"] != job_id
            or store.get_workspace_meta(f"grant.generation.{grant_id}") != original):
        raise PolicyError("Изменилась привязка допуска к созданию копии.")
    _audit_locked(store, op=row["op"], remote=row["remote"], branch=row["branch"], job_id=job_id,
                  decision=f"result:{outcome}", detail=f"допуск #{grant_id}")


def audited_operation(fn):
    """Correlate consumed grants with the enclosing synchronous operation, including nested calls."""
    @wraps(fn)
    def run(*args, **kwargs):
        grants = []
        token = _operation_grants.set(grants)
        outcome = "unknown"
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict) and result.get("ok") is False:
                outcome = "failed"
            elif isinstance(result, dict) and result.get("created") is False:
                outcome = "unchanged"
            else:
                outcome = "success"
            return result
        finally:
            _operation_grants.reset(token)
            for store, workspace, row, job_id in grants:
                try:
                    if store.workspace_id != workspace:
                        raise PolicyError("workspace изменился")
                    if row["op"] == "worktree_create" and store.conn.execute(
                            "SELECT 1 FROM git_audit WHERE workspace_id=? AND detail=? AND decision IN "
                            "('result:success','result:failed','result:unchanged')",
                            (workspace, f"допуск #{row['id']}")).fetchone():
                        continue
                    audit(store, op=row["op"], remote=row["remote"], branch=row["branch"], job_id=job_id,
                          decision=f"result:{outcome}", detail=f"допуск #{row['id']}")
                except (sqlite3.Error, RuntimeError, ValueError, OSError):
                    # A missing result stays unknown. Never turn a successful Git write into a retry.
                    print(f"Не удалось записать итог допуска #{row['id']}. Сверьте состояние Git.", file=sys.stderr)

    return run


def consume_grant(store: "Store", *, remote: str, branch: str, op: str, head: str = "",
                  policy: Optional[Policy] = None, detail: str = "", job_id: Optional[int] = None,
                  where: str = "", server: str = "") -> Optional[dict]:
    row = available_grant(store, remote=remote, branch=branch, op=op, head=head, policy=policy,
                          detail=detail, job_id=job_id, where=where, server=server)
    if row is None:
        return None
    with store.job_write():
        current = load(store)
        if policy is not None and current != policy:
            raise PolicyError("Политика Git изменилась, повторите проверку")
        live = available_grant(store, remote=remote, branch=branch, op=op, head=head, policy=current,
                               detail=detail, job_id=job_id, where=where, server=server)
        if not live or live["id"] != row["id"]:
            return None
        now = _iso()
        used = store.conn.execute("UPDATE git_grants SET status = 'used', used_at = ? WHERE id = ?"
                                  " AND workspace_id=? AND status = 'granted' AND expires_at > ?",
                                  (now, row["id"], store.workspace_id, now))
        if not used.rowcount:
            return None
        reserver = _checkout_reserver.get()
        if op == "worktree_create" and reserver and reserver[:2] == (store, job_id):
            reserver[2](row["id"])
        _audit_locked(store, op=op, decision="grant:used", remote=remote, branch=branch,
                      job_id=job_id, detail=f"допуск #{row['id']}")
    grants = _operation_grants.get()
    if grants is not None:
        grants.append((store, store.workspace_id, row, job_id))
    return row


# --------------------------------------------------------------------------- #
# Журнал
# --------------------------------------------------------------------------- #


def audit(store: "Store", *, op: str, decision: str, remote: str = "", branch: str = "", rule: str = "",
          detail: str = "", job_id: Optional[int] = None) -> None:
    with store.job_write():
        _audit_locked(store, op=op, decision=decision, remote=remote, branch=branch, rule=rule,
                      detail=detail, job_id=job_id)


def _audit_locked(store: "Store", *, op: str, decision: str, remote: str = "", branch: str = "",
                  rule: str = "", detail: str = "", job_id: Optional[int] = None) -> None:
    store.conn.execute(
        "INSERT INTO git_audit (ts, workspace_id, job_id, remote, branch, op, decision, rule, detail)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (_iso(), store.workspace_id, job_id, remote, branch, op, decision, rule, detail[:500]))


def audit_log(store: "Store", limit: int = 50) -> list[dict]:
    return [dict(r) for r in store.conn.execute(
        "SELECT * FROM git_audit WHERE workspace_id = ? ORDER BY id DESC LIMIT ?",
        (store.workspace_id, limit))]


# --------------------------------------------------------------------------- #
# TOML: формат правки и переноса
# --------------------------------------------------------------------------- #


def to_toml(policy: Policy) -> str:
    import tomli_w

    git: dict = {"guard": policy.guard, "sync": policy.sync, "backup_days": policy.backup_days,
                 "grant": {"ttl": policy.grant_ttl, "via": list(policy.grant_via), "bind": policy.grant_bind,
                           "request_ttl": policy.request_ttl},
                 "ops": dict(policy.ops)}
    if all(policy.ops.get(k) == "allow" for k in DEFAULT_OPS):
        git["default"] = "allow"
        git["ops"] = {k: v for k, v in policy.ops.items() if k not in DEFAULT_OPS}
    if policy.rules:
        git["rule"] = [r.to_toml() for r in policy.rules]
    if policy.repos:
        repos = []
        for repo in policy.repos:
            item: dict = {"remote": repo.remote}
            for k in ("name", "tag", "target", "sync"):
                if getattr(repo, k):
                    item[k] = getattr(repo, k)
            if repo.guard is not None:
                item["guard"] = repo.guard
            if repo.ops:
                item["ops"] = dict(repo.ops)
            if repo.rules:
                item["rule"] = [r.to_toml() for r in repo.rules]
            repos.append(item)
        git["repo"] = repos
    head = ("# Политика git воркспейса (jwu). Уровни: allow | ask | grant | deny.\n"
            f"# Операции: {', '.join(OPS)}.\n"
            "# Без явного local_merge действует уровень sync для той же цели.\n"
            "# Без явного add действует уровень commit для той же ветки и копии.\n"
            "# Правила — по порядку, первое совпадение; репозиторий раньше воркспейса.\n"
            "# match: branch (маски), key (префикс задачи в ветке, «*» — любой), where = any | job | main.\n\n")
    return head + tomli_w.dumps({"git": git})


def from_toml(text: str) -> Policy:
    try:
        import tomllib  # Python 3.11+
    except ModuleNotFoundError:  # pragma: no cover
        import tomli as tomllib  # type: ignore[no-redef]

    try:
        data = tomllib.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise PolicyError(f"TOML не разобрать: {exc}") from exc
    git = data.get("git")
    if not isinstance(git, dict):
        raise PolicyError("Нет секции [git]")
    unknown = set(git) - {"default", "guard", "sync", "backup_days", "grant", "ops", "rule", "repo"}
    if unknown:
        raise PolicyError(f"Неизвестные поля [git]: {', '.join(sorted(unknown))}")
    grant = git.get("grant", {})
    if not isinstance(grant, dict) or ("via" in grant and not isinstance(grant["via"], list)):
        raise PolicyError("git.grant.via: нужен список каналов")
    ops = dict(git.get("ops") or {})
    if "default" in git:
        if git["default"] != "allow":
            raise PolicyError('Поддерживается только default = "allow"')
        # Materialise allow for old databases which store deviations from legacy defaults.
        ops = {**dict.fromkeys(DEFAULT_OPS, "allow"), **ops}
    repos = []
    for raw in git.get("repo") or []:
        unknown = set(raw) - {"remote", "name", "tag", "target", "guard", "sync", "ops", "rule"}
        if unknown:
            raise PolicyError(f"Неизвестные поля репозитория: {', '.join(sorted(unknown))}")
        repos.append(Repo(remote=str(raw.get("remote", "")).lower(), name=str(raw.get("name", "")),
                          tag=str(raw.get("tag", "")), target=str(raw.get("target", "")),
                          guard=raw.get("guard"), sync=str(raw.get("sync", "")), ops=dict(raw.get("ops") or {}),
                          rules=[Rule.from_toml(r) for r in raw.get("rule") or []]))
    rules = []
    for raw in git.get("rule") or []:
        raw = dict(raw)
        scope = raw.pop("repo", "")
        server = raw.pop("server", "")
        if not isinstance(scope, str) or not isinstance(server, str):
            raise PolicyError("repo и server — строковые маски")
        rule = Rule.from_toml(raw)
        if scope or server:
            target = (("@" + server + "/" if server else "") + (scope or "*")).lower()
            repo = next((r for r in repos if r.remote == target), None)
            if repo is None:
                repo = Repo(remote=target)
                repos.append(repo)
            repo.rules.append(rule)
        else:
            rules.append(rule)
    return Policy(guard=bool(git.get("guard", True)), sync=str(git.get("sync", "merge")),
                  backup_days=int(git.get("backup_days", 14)), grant_ttl=int(grant.get("ttl", 600)),
                  grant_via=list(grant.get("via", DEFAULT_GRANT_VIA)), grant_bind=str(grant.get("bind", "head")),
                  request_ttl=int(grant.get("request_ttl", 900)),
                  ops=ops, rules=rules,
                  repos=repos).validate()


# --------------------------------------------------------------------------- #
# Выгрузка в память (перенос на другую машину): политика и правила, без допусков и журнала
# --------------------------------------------------------------------------- #


def export_dict(store: "Store", workspace_id: int) -> Optional[str]:
    return to_toml(load(store, workspace_id)) if has_policy(store, workspace_id) else None
