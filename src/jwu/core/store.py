"""SQLite-память: снапшоты задач/PR, дельты между синками, заметки Claude.

Один файл БД (по умолчанию ~/.local/share/jwu/state.db). Каждый ``sync``
создаёт запись в ``sync_runs`` и кладёт снапшот по каждой задаче/PR. Дельты считаются
сравнением последнего снапшота сущности с предыдущим (по предыдущему синку, где она встречалась).

Все локальные данные принадлежат воркспейсу (``workspace_id``): работы, заметки, упоминания,
снапшоты, накопленные изменения и прогоны синка. ``Store`` открывается в скоупе одного
воркспейса и сам подставляет фильтр во все запросы — снаружи API методов от этого не зависит.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable
from uuid import uuid4

from . import resource_paths
from .schema_sql import execute_schema
from .models import (
    JOB_STATUSES, NOTE_KINDS,
    WORKSPACE_PROVIDERS, WORKSPACE_RULE_BADGES, WORKSPACE_RULE_KINDS, Delta, Issue, Job,
    JobPRLink, JobRecord, LocalFeature, Mention, Note, PR, Workspace, WorkspacePath, validate_suite_id,
    WorkspaceRule, pr_note_key,
)

if TYPE_CHECKING:
    from .handoff import Handoff

# Префикс ключей локальных фич должен читаться как ключ Jira: HOMEJWU-1, FEAT-3.
_FEATURE_PREFIX_RE = re.compile(r"^[A-Z][A-Z0-9]{1,7}$")

# Чем PR опознаётся в памяти: (project/owner, repo, номер). Одного номера мало —
# в Bitbucket он сквозной по инстансу, а в GitHub нумерация СВОЯ в каждом репозитории,
# и PR #1 двух репозиториев одного контура иначе слиплись бы в один.
PRRef = tuple[str, str, int]


class JobWorktreeConflict(ValueError):
    """The job's sole worktree slot cannot safely be used for this request."""


@dataclass(frozen=True)
class JobWorktreeRemoval:
    """The exact active slot observed before a job worktree removal."""

    workspace_id: int
    job_id: int
    uid: int
    lifecycle_token: str
    resource: dict
    cleanup_scope: tuple[str, str]
    previous_stand: tuple[dict, ...]


# Воркспейс, в который уезжают данные, накопленные до появления воркспейсов.
DEFAULT_WORKSPACE_SLUG = "work"
DEFAULT_WORKSPACE_NAME = "Работа"
# Positive IDs belong to workspaces; 0 belongs to the legacy workspace migration.
GLOBAL_RULE_WORKSPACE_ID = -1

# Таблицы, скоупнутые по воркспейсу (у каждой есть колонка workspace_id).
WORKSPACE_SCOPED_TABLES = (
    "sync_runs", "issue_snapshots", "pr_snapshots",
    "notes", "mentions", "mention_scans", "workspace_rules", "jobs", "pending_changes",
    "ssh_grants",
)

# Реестр ресурсов работы (рабочие копии, Docker, каталоги). Закрытие его сохраняет.
JOB_RESOURCES_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_resources (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    job_id       INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    ref          TEXT NOT NULL,
    meta         TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL,
    removed_at   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_job_resources_job ON job_resources(job_id, removed_at);
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS ssh_grants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL,
    description TEXT NOT NULL,
    status TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS workspaces (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    slug              TEXT NOT NULL UNIQUE,
    name              TEXT NOT NULL DEFAULT '',
    -- откуда контур берёт задачи и PR: local | jira | github (см. WORKSPACE_PROVIDERS)
    provider          TEXT NOT NULL DEFAULT 'local',
    -- jira_enabled остаётся производной от provider и пишется синхронно: по ней читает
    -- предыдущая версия jwu, если пользователь откатится
    jira_enabled      INTEGER NOT NULL DEFAULT 0,
    bitbucket_enabled INTEGER NOT NULL DEFAULT 0,
    archived          INTEGER NOT NULL DEFAULT 0,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS workspace_paths (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    path         TEXT NOT NULL UNIQUE,
    label        TEXT NOT NULL DEFAULT '',
    added_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_paths_ws ON workspace_paths(workspace_id);
CREATE TABLE IF NOT EXISTS workspace_path_tags (
    path_id INTEGER NOT NULL,
    tag     TEXT NOT NULL,
    PRIMARY KEY (path_id, tag)
);
CREATE INDEX IF NOT EXISTS idx_path_tags_tag ON workspace_path_tags(tag);
CREATE TABLE IF NOT EXISTS workspace_settings (
    workspace_id INTEGER NOT NULL,
    key          TEXT NOT NULL,
    value        TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (workspace_id, key)
);
CREATE TABLE IF NOT EXISTS workspace_secrets (
    workspace_id INTEGER NOT NULL,
    slot         TEXT NOT NULL,
    value        TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    PRIMARY KEY (workspace_id, slot)
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at   TEXT NOT NULL,
    views        TEXT NOT NULL,
    counts       TEXT NOT NULL DEFAULT '{}',
    workspace_id INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS issue_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_run_id  INTEGER NOT NULL,
    key          TEXT NOT NULL,
    signature    TEXT NOT NULL,
    fields       TEXT NOT NULL,
    views        TEXT NOT NULL DEFAULT '[]',
    fetched_at   TEXT NOT NULL,
    workspace_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_issue_snap_key ON issue_snapshots(key, sync_run_id);
CREATE TABLE IF NOT EXISTS pr_snapshots (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    sync_run_id  INTEGER NOT NULL,
    pr_id        INTEGER NOT NULL,
    project      TEXT NOT NULL DEFAULT '',
    repo         TEXT NOT NULL DEFAULT '',
    conflicted   INTEGER,
    fields       TEXT NOT NULL,
    signature    TEXT NOT NULL DEFAULT '{}',
    views        TEXT NOT NULL DEFAULT '[]',
    fetched_at   TEXT NOT NULL,
    workspace_id INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_pr_snap_id ON pr_snapshots(pr_id, sync_run_id);
CREATE TABLE IF NOT EXISTS notes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    key          TEXT NOT NULL,
    author       TEXT NOT NULL DEFAULT 'claude',
    text         TEXT NOT NULL,
    ts           TEXT NOT NULL,
    workspace_id INTEGER NOT NULL DEFAULT 0,
    kind         TEXT NOT NULL DEFAULT 'context',
    pinned       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_notes_key ON notes(key);
CREATE TABLE IF NOT EXISTS workspace_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    kind         TEXT NOT NULL DEFAULT 'info',
    title        TEXT NOT NULL DEFAULT '',
    text         TEXT NOT NULL DEFAULT '',
    tag          TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_rules ON workspace_rules(workspace_id, kind, id);
CREATE TABLE IF NOT EXISTS mentions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    task_key     TEXT NOT NULL,
    comment_id   TEXT NOT NULL,
    author       TEXT NOT NULL DEFAULT '',
    text         TEXT NOT NULL DEFAULT '',
    created      TEXT NOT NULL DEFAULT '',
    summary      TEXT NOT NULL DEFAULT '',
    seen         INTEGER NOT NULL DEFAULT 0,
    added_at     TEXT NOT NULL,
    archived     INTEGER NOT NULL DEFAULT 0,
    source       TEXT NOT NULL DEFAULT 'tracker',
    url          TEXT NOT NULL DEFAULT '',
    place        TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_mentions_comment
    ON mentions(workspace_id, task_key, comment_id);
CREATE INDEX IF NOT EXISTS idx_mentions_ws ON mentions(workspace_id, id DESC);
-- До какой версии задачи мы уже разобрали её комментарии. Без этого каждый синк
-- пришлось бы заново тянуть карточку по всем кандидатам из JQL.
CREATE TABLE IF NOT EXISTS mention_scans (
    workspace_id  INTEGER NOT NULL,
    task_key      TEXT NOT NULL,
    issue_updated TEXT NOT NULL DEFAULT '',
    scanned_at    TEXT NOT NULL,
    PRIMARY KEY (workspace_id, task_key)
);
CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    task_key     TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'active',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    workspace_id INTEGER NOT NULL DEFAULT 0,
    num          INTEGER
);
CREATE INDEX IF NOT EXISTS idx_jobs_task ON jobs(task_key);
CREATE TABLE IF NOT EXISTS job_assignments (
    job_id INTEGER PRIMARY KEY,
    lifecycle_token TEXT NOT NULL,
    session TEXT NOT NULL,
    object_key TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_features (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    key          TEXT NOT NULL,
    title        TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'open',
    priority     TEXT NOT NULL DEFAULT '',
    description  TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_local_features_key ON local_features(workspace_id, key);
CREATE INDEX IF NOT EXISTS idx_local_features_status ON local_features(workspace_id, status);
CREATE TABLE IF NOT EXISTS job_records (
    id     INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    kind   TEXT NOT NULL DEFAULT 'note',
    text   TEXT NOT NULL,
    status TEXT,
    ts     TEXT NOT NULL,
    branch     TEXT NOT NULL DEFAULT '',
    commit_sha TEXT NOT NULL DEFAULT '',
    suite_id TEXT NOT NULL DEFAULT '',
    event_id TEXT NOT NULL DEFAULT '',
    resolves_id INTEGER,
    supersedes_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_job_records_job ON job_records(job_id);
CREATE TABLE IF NOT EXISTS job_prs (
    job_id  INTEGER NOT NULL,
    pr_id   INTEGER NOT NULL,
    project TEXT NOT NULL DEFAULT '',
    repo    TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (job_id, pr_id, project, repo)
);
CREATE TABLE IF NOT EXISTS pending_changes (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       INTEGER NOT NULL,
    key          TEXT NOT NULL,
    kind         TEXT NOT NULL,
    summary      TEXT NOT NULL DEFAULT '',
    detail       TEXT NOT NULL DEFAULT '',
    section      TEXT NOT NULL DEFAULT '',
    ts           TEXT NOT NULL,
    workspace_id INTEGER NOT NULL DEFAULT 0
);
""" + JOB_RESOURCES_SCHEMA + """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

QUEUE_SCHEMA = """
CREATE TABLE IF NOT EXISTS queue_items (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    text         TEXT NOT NULL,
    mode         TEXT NOT NULL DEFAULT 'main',
    status       TEXT NOT NULL DEFAULT 'queued',
    position     INTEGER NOT NULL DEFAULT 0,
    worker       TEXT NOT NULL DEFAULT '',
    result       TEXT NOT NULL DEFAULT '',
    job_id       INTEGER,
    created_at   TEXT NOT NULL,
    started_at   TEXT NOT NULL DEFAULT '',
    finished_at  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_queue_items_ws ON queue_items(workspace_id, status, position);
"""

# Индексы по workspace_id живут ОТДЕЛЬНО от SCHEMA: на старой БД колонки ещё нет в момент
# executescript(SCHEMA), и CREATE INDEX по ней упал бы. Создаются в шаге миграции, после ALTER.
WORKSPACE_INDEXES = """
CREATE INDEX IF NOT EXISTS idx_issue_snap_ws ON issue_snapshots(workspace_id, key, sync_run_id);
CREATE INDEX IF NOT EXISTS idx_pr_snap_ws    ON pr_snapshots(workspace_id, project, repo, pr_id, sync_run_id);
CREATE INDEX IF NOT EXISTS idx_sync_runs_ws  ON sync_runs(workspace_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_ws       ON jobs(workspace_id, task_key);
CREATE INDEX IF NOT EXISTS idx_notes_ws      ON notes(workspace_id, key);
CREATE INDEX IF NOT EXISTS idx_pending_ws    ON pending_changes(workspace_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _worktree_metadata(ref: str, meta: dict | None) -> bool:
    if not isinstance(meta, dict):
        return False
    repo, branch = meta.get("repo"), meta.get("branch")
    return ("\0" not in ref and Path(ref).is_absolute()
            and isinstance(repo, str) and "\0" not in repo and Path(repo).is_absolute()
            and isinstance(branch, str) and "\0" not in branch and bool(branch.strip()))


@dataclass
class PruneReport:
    """Что унесла (или унесла бы — при dry_run) чистка снапшотов."""

    issue_snapshots: int = 0
    pr_snapshots: int = 0
    sync_runs: int = 0
    protected_runs: int = 0
    days: int = 0
    dry_run: bool = True

    @property
    def total(self) -> int:
        return self.issue_snapshots + self.pr_snapshots + self.sync_runs


def _issue_signature(issue: Issue) -> dict:
    return {
        "status": issue.status,
        "resolution": issue.resolution,
        "comment_ids": [c.id for c in issue.comments],
        "pr_ids": [pr.id for pr in issue.pull_requests],
        "branches": [b.name for b in issue.branches],
        # достоверны ли pr_ids/branches (см. Issue.dev_ok)
        "dev_ok": issue.dev_ok,
    }


# Статусы «на тестах»: те же маркеры, что в эвристиках дневного анализа.
_TESTING_MARKERS = ("TEST", "ТЕСТ", "QA")


def is_testing_status(status: str) -> bool:
    up = (status or "").upper()
    return any(m in up for m in _TESTING_MARKERS)


def _pr_signature(pr: PR) -> dict:
    return {
        "comment_count": pr.comment_count,
        "latest_commit": pr.latest_commit,
        "conflicted": pr.conflicted,
        "reviewers": {r.name: r.approved for r in pr.reviewers},
        # Статус каждого ревьювера целиком (APPROVED | UNAPPROVED | NEEDS_WORK): по нему
        # считается дельта «попросили доработать», которой одного approved не хватало.
        "reviewer_status": {r.name: (r.status or "") for r in pr.reviewers},
        # Сводный статус CI по head-коммиту: переход в FAILED/из FAILED — отдельные дельты.
        "build_state": pr.build_state,
        "ci_unavailable": pr.ci_unavailable,
        "queue_unavailable": pr.queue_unavailable,
        # Задачи на комментах: рост общего числа — новая задача, рост закрытых — закрыли.
        "tasks_open": pr.tasks_open,
        "tasks_resolved": pr.tasks_resolved,
    }


def _merge_readiness(sig: dict) -> tuple[bool, bool]:
    """(все апрувы, готов к мержу) по сигнатуре PR.

    Все апрувы — ревьюеры есть, каждый APPROVED, никто не NEEDS_WORK. Готов к мержу —
    плюс сборка не красная и не идёт (зелёная либо сборок нет) и нет конфликта.
    Конфликт «неизвестно» (None — не запрашивался) мерж не блокирует.
    """
    revs = sig.get("reviewers") or {}
    statuses = (sig.get("reviewer_status") or {}).values()
    approved = bool(revs) and all(revs.values()) and "NEEDS_WORK" not in statuses
    ready = (approved and not sig.get("ci_unavailable") and not sig.get("queue_unavailable")
             and sig.get("conflicted") is not True
             and (sig.get("build_state") or "") in ("SUCCESSFUL", ""))
    return approved, ready


def _readiness_detail(sig: dict) -> str:
    n = len(sig.get("reviewers") or {})
    extra = []
    build = sig.get("build_state") or ""
    if build == "FAILED":
        extra.append("сборка красная")
    elif build == "INPROGRESS":
        extra.append("сборка ещё идёт")
    if sig.get("conflicted") is True:
        extra.append("есть конфликт")
    return f"апрувов {n}/{n}" + (" · " + ", ".join(extra) if extra else "")


# --------------------------------------------------------------------------- #
# Миграции схемы
# --------------------------------------------------------------------------- #

# Версия схемы, до которой доводится любая открываемая БД. Хранится в meta['schema_version'].
SCHEMA_VERSION = 25


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """ALTER TABLE … ADD COLUMN, если колонки ещё нет (шаг идемпотентен)."""
    if column not in _columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


def _insert_workspace(
    conn: sqlite3.Connection, slug: str, *, name: str = "",
    provider: str = "local", bitbucket: bool = False,
) -> int:
    """Создать воркспейс (или вернуть id существующего с таким slug)."""
    row = conn.execute("SELECT id FROM workspaces WHERE slug = ?", (slug,)).fetchone()
    if row:
        return int(row["id"])
    ts = _now()
    # Функцию зовут и из миграции v2, когда колонки provider в таблице ещё нет:
    # старую БД доводят до текущей схемы по шагам, и каждый шаг видит свою форму.
    if "provider" in _columns(conn, "workspaces"):
        cur = conn.execute(
            "INSERT INTO workspaces (slug, name, provider, jira_enabled, bitbucket_enabled,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (slug, name or slug, provider, int(provider == "jira"), int(bitbucket), ts, ts),
        )
    else:
        cur = conn.execute(
            "INSERT INTO workspaces (slug, name, jira_enabled, bitbucket_enabled,"
            " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            (slug, name or slug, int(provider == "jira"), int(bitbucket), ts, ts),
        )
    return int(cur.lastrowid)


def _m002_workspaces(conn: sqlite3.Connection) -> None:
    """v1 → v2: воркспейсы. Всё накопленное уезжает в воркспейс «Работа».

    Уже существующие данные заведомо рабочие (Jira + Bitbucket были единственным
    режимом jwu), поэтому мигрированному воркспейсу обе интеграции включаются.
    """
    for table in WORKSPACE_SCOPED_TABLES:
        _add_column(conn, table, "workspace_id", "INTEGER NOT NULL DEFAULT 0")
    execute_schema(conn, WORKSPACE_INDEXES)

    wid = _insert_workspace(
        conn, DEFAULT_WORKSPACE_SLUG, name=DEFAULT_WORKSPACE_NAME,
        provider="jira", bitbucket=True,
    )
    for table in WORKSPACE_SCOPED_TABLES:
        conn.execute(f"UPDATE {table} SET workspace_id = ? WHERE workspace_id = 0", (wid,))

    # Пер-воркспейсные ключи meta переезжают под префикс воркспейса; ui.theme — глобальный.
    for key in ("identity", "pr_task_aliases"):
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            continue
        conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (f"w{wid}:{key}", row["value"]),
        )
        conn.execute("DELETE FROM meta WHERE key = ?", (key,))


def _m003_features(conn: sqlite3.Connection) -> None:
    """v2 → v3: локальный трекер фич и работы без задачи Jira.

    ``jobs.task_key`` намеренно остаётся NOT NULL (пустая строка = «задачи нет») —
    так не нужно пересобирать таблицу; якорем может быть локальная фича.
    """
    _add_column(conn, "jobs", "feature_id", "INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_feature ON jobs(feature_id)")


def _m004_secrets(conn: sqlite3.Connection) -> None:
    """v3 → v4: секреты воркспейсов живут в БД (таблица создаётся в SCHEMA).

    Сам перенос из keyring делает ``workspaces.migrate_legacy_config`` — он требует
    конфига, а миграции схемы намеренно ничего о нём не знают.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS workspace_secrets ("
        " workspace_id INTEGER NOT NULL, slot TEXT NOT NULL, value TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, PRIMARY KEY (workspace_id, slot))"
    )


def _m005_path_tags(conn: sqlite3.Connection) -> None:
    """v4 → v5: теги папок воркспейса («legacy-бэкенд», «новая-версия» и т.п.).

    Отдельной таблицей, а не списком в колонке: по тегу ищут, а поиск по подстроке
    в JSON — это то, за что потом стыдно.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS workspace_path_tags ("
        " path_id INTEGER NOT NULL, tag TEXT NOT NULL, PRIMARY KEY (path_id, tag))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_path_tags_tag ON workspace_path_tags(tag)")


def _m006_drop_analyses(conn: sqlite3.Connection) -> None:
    """v5 → v6: «анализы» (сохранённые планы дня) убраны из продукта целиком.

    Их писал только `jwu analysis save`, читала одна вкладка дашборда — а ценность
    дублировалась работами (jobs). Таблицу сносим: половина функции хуже её отсутствия.
    Резервная копия БД снимается автоматически перед структурной миграцией.
    """
    conn.execute("DROP INDEX IF EXISTS idx_analyses_ws")
    conn.execute("DROP TABLE IF EXISTS analyses")


def _m007_provider(conn: sqlite3.Connection) -> None:
    """v6 → v7: у контура ОДИН провайдер задач и PR + PR опознаются вместе с репозиторием.

    Раньше интеграции были независимыми флажками (Jira да, Bitbucket нет), и это работало,
    пока источник был один. С появлением GitHub смешение перестало иметь смысл: задачи и
    PR приезжают из одного места, и «Jira + GitHub Issues разом» — это не режим, а каша.
    Существующие контуры с любой из интеграций становятся jira-контурами, остальные —
    локальными; ``bitbucket_enabled`` остаётся подфлагом Jira-контура.

    Заодно пересобираем индекс снапшотов PR: ключ PR теперь (project, repo, номер) —
    в GitHub нумерация своя в каждом репозитории (см. ``PRRef``).
    """
    _add_column(conn, "workspaces", "provider", "TEXT NOT NULL DEFAULT 'local'")
    conn.execute(
        "UPDATE workspaces SET provider = CASE"
        " WHEN jira_enabled = 1 OR bitbucket_enabled = 1 THEN 'jira' ELSE 'local' END"
    )
    conn.execute("DROP INDEX IF EXISTS idx_pr_snap_ws")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_pr_snap_ws"
        " ON pr_snapshots(workspace_id, project, repo, pr_id, sync_run_id)"
    )


def _m008_job_git_state(conn: sqlite3.Connection) -> None:
    """v7 → v8: у записи работы — ветка и коммит на момент записи.

    Подхват работы другой сессией упирался в вопрос «а где вообще стоять»: ветка
    угадывалась по ключу задачи, коммит — никак. Теперь оба читаются из ``.git`` при
    ``job add`` (без запуска git и без записи в репозиторий) и лежат рядом с текстом.
    """
    _add_column(conn, "job_records", "branch", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "job_records", "commit_sha", "TEXT NOT NULL DEFAULT ''")


def _m009_note_kinds(conn: sqlite3.Connection) -> None:
    """v8 → v9: заметки с видом и закреплением — контекст сущности без разбора работ."""
    _add_column(conn, "notes", "kind", "TEXT NOT NULL DEFAULT 'context'")
    _add_column(conn, "notes", "pinned", "INTEGER NOT NULL DEFAULT 0")


def _m010_mention_archive(conn: sqlite3.Connection) -> None:
    """v9 → v10: архив упоминаний прячет запись, а не удаляет.

    Удалённое упоминание следующий синк находил заново в том же комментарии и заводил
    как новое — с уведомлением. Теперь запись остаётся (уникальный индекс не даёт
    завести дубль), а из списков её убирает флаг.
    """
    _add_column(conn, "mentions", "archived", "INTEGER NOT NULL DEFAULT 0")


def _m012_job_resources(conn: sqlite3.Connection) -> None:
    """v11 → v12: ресурсы работы (``job_resources``) — рабочие копии, docker, кеш."""
    execute_schema(conn, JOB_RESOURCES_SCHEMA)


def _m011_queue(conn: sqlite3.Connection) -> None:
    """v10 → v11: очередь задач сессии (``queue_items``).

    Таблица уже описана в SCHEMA и создаётся при открытии; шаг нужен, чтобы версия
    схемы честно отражала её появление (старый jwu на новой БД предупредит, а не молча
    промолчит о неизвестной таблице).
    """
    execute_schema(conn, QUEUE_SCHEMA)


def _m013_git_policy(conn: sqlite3.Connection) -> None:
    """v12 → v13: политика git (``git_policy``, ``git_repos``, ``git_rules``), допуски и журнал."""
    from .gitpolicy import ensure_schema

    ensure_schema(conn)


def _m014_job_numbers(conn: sqlite3.Connection) -> None:
    """v13 → v14: номер работы внутри воркспейса (``jobs.num``) вместо сквозного id.

    Номер выдаёт триггер — так его получают и работы, созданные старым кодом (MCP-сервер
    сессии живёт днями на прежней версии), и вставки мимо ``create_job``. Существующим —
    по порядку создания в своём воркспейсе. Ссылки на работу вне её собственных таблиц
    (очередь, допуски и журнал git) хранят номер — переводим их; журнал, PR и ресурсы
    работы держатся за внутренний id и не меняются.
    """
    _add_column(conn, "jobs", "num", "INTEGER")
    conn.execute(
        "UPDATE jobs SET num = (SELECT COUNT(*) FROM jobs j2"
        " WHERE j2.workspace_id = jobs.workspace_id AND j2.id <= jobs.id) WHERE num IS NULL")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_num ON jobs(workspace_id, num)")
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS jobs_num AFTER INSERT ON jobs WHEN NEW.num IS NULL BEGIN"
        " UPDATE jobs SET num = (SELECT COALESCE(MAX(num), 0) + 1 FROM jobs"
        " WHERE workspace_id = NEW.workspace_id) WHERE id = NEW.id; END")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table in ("queue_items", "git_grants", "git_audit"):
        if table in tables and "job_id" in _columns(conn, table):
            conn.execute(f"UPDATE {table} SET job_id = (SELECT num FROM jobs WHERE jobs.id = {table}.job_id)"
                         " WHERE job_id IS NOT NULL")
    nums = {int(r[0]): int(r[1]) for r in conn.execute("SELECT id, num FROM jobs")}
    # вопросы дежурства (meta воркспейса) и воркеры оркестратора помнят работы по id
    for key, value in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'w%:duty:questions_v2'"
                                   " OR key LIKE 'worker:%'").fetchall():
        try:
            data = json.loads(value)
        except ValueError:
            continue
        if key.startswith("worker:") and isinstance(data, dict):
            data["jobs"] = [nums.get(int(j), int(j)) for j in data.get("jobs", []) if str(j).isdigit()]
        elif isinstance(data, dict):
            for q in data.get("items", []):
                if str(q.get("job_id", "")).isdigit():
                    q["job_id"] = nums.get(int(q["job_id"]), q["job_id"])
        conn.execute("UPDATE meta SET value = ? WHERE key = ?", (json.dumps(data, ensure_ascii=False), key))
    # показанные доски держат «#id» пунктов закрытия — пусть доску покажут заново
    conn.execute("DELETE FROM meta WHERE key LIKE 'w%:todo:board:%'")


def _m015_mention_sources(conn: sqlite3.Connection) -> None:
    """v14 → v15: упоминания не только из трекера, но и из чатов.

    ``source`` — откуда (``tracker`` — задачи Jira/GitHub, иначе имя источника чатов),
    ``place`` — где для человека (комната), ``url`` — ссылка на само сообщение. У чатов
    ``task_key`` — id комнаты, ``comment_id`` — id сообщения.
    """
    _add_column(conn, "mentions", "source", "TEXT NOT NULL DEFAULT 'tracker'")
    _add_column(conn, "mentions", "url", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "mentions", "place", "TEXT NOT NULL DEFAULT ''")


def _m016_drop_queue(conn: sqlite3.Connection) -> None:
    """v15 → v16: очередь задач сессии убрана (её заменили планы) — таблица больше не нужна."""
    conn.execute("DROP TABLE IF EXISTS queue_items")


def _m017_job_worktree_slot(conn: sqlite3.Connection) -> None:
    """Guard new writes without choosing or deleting any pre-existing worktrees."""
    execute_schema(conn, """
        CREATE TABLE IF NOT EXISTS job_worktree_reservations (
            job_id INTEGER PRIMARY KEY,
            ref    TEXT NOT NULL,
            repo   TEXT NOT NULL,
            branch TEXT NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS job_worktree_slot_insert BEFORE INSERT ON job_resources
        WHEN NEW.kind = 'worktree' AND NEW.removed_at = '' AND (
            EXISTS (SELECT 1 FROM job_resources WHERE job_id = NEW.job_id AND kind = 'worktree' AND removed_at = '')
            OR EXISTS (SELECT 1 FROM job_worktree_reservations WHERE job_id = NEW.job_id)
        ) BEGIN SELECT RAISE(ABORT, 'job worktree slot occupied'); END;
        CREATE TRIGGER IF NOT EXISTS job_worktree_slot_update
        BEFORE UPDATE OF job_id, kind, removed_at ON job_resources
        WHEN NEW.kind = 'worktree' AND NEW.removed_at = ''
            AND (OLD.job_id != NEW.job_id OR OLD.kind != 'worktree' OR OLD.removed_at != '') AND (
            EXISTS (SELECT 1 FROM job_resources WHERE job_id = NEW.job_id AND kind = 'worktree' AND removed_at = '')
            OR EXISTS (SELECT 1 FROM job_worktree_reservations WHERE job_id = NEW.job_id)
        ) BEGIN SELECT RAISE(ABORT, 'job worktree slot occupied'); END;
    """)


def _m018_job_cleanup_previews(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS job_cleanup_previews (
        token TEXT PRIMARY KEY, workspace_id INTEGER NOT NULL, job_uid INTEGER NOT NULL,
        expires_at REAL NOT NULL, plan TEXT NOT NULL
    )""")


def _m019_job_cleanup_reservations(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS job_cleanup_reservations (
        resource_id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL, job_uid INTEGER NOT NULL,
        attempt TEXT NOT NULL, claim INTEGER NOT NULL, expires_at REAL NOT NULL,
        phase TEXT NOT NULL CHECK (phase IN ('checking', 'removing')), entry TEXT NOT NULL
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS job_cleanup_reservations_attempt ON job_cleanup_reservations(attempt)")


def _m020_worktree_removals(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS worktree_removals (
        ref TEXT PRIMARY KEY NOT NULL, attempt TEXT NOT NULL UNIQUE, repo TEXT NOT NULL,
        admin TEXT NOT NULL, branch TEXT NOT NULL, head TEXT NOT NULL, created_at TEXT NOT NULL
    )""")


def _m021_job_lifecycle(conn: sqlite3.Connection) -> None:
    """Give every job an opaque state version, independent of clocks and reused job numbers."""
    if not conn.in_transaction:
        raise RuntimeError("Миграция требует транзакции Store")
    _add_column(conn, "jobs", "lifecycle_token", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "jobs", "previous_lifecycle_token", "TEXT NOT NULL DEFAULT ''")
    conn.execute("UPDATE jobs SET lifecycle_token = lower(hex(randomblob(16))) WHERE lifecycle_token = ''")
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS jobs_lifecycle_insert AFTER INSERT ON jobs
        WHEN NEW.lifecycle_token = '' BEGIN
            UPDATE jobs SET lifecycle_token = lower(hex(randomblob(16))) WHERE id = NEW.id;
        END
    """)
    # Rotate even for writes made by other status paths (including older clients).
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS jobs_lifecycle_status AFTER UPDATE OF status ON jobs
        WHEN OLD.status != NEW.status BEGIN
            UPDATE jobs SET previous_lifecycle_token = OLD.lifecycle_token,
                            lifecycle_token = lower(hex(randomblob(16))) WHERE id = NEW.id;
        END
    """)


_JOB_DONE_TERMINAL = "Работа уже завершена (done). Статус изменить нельзя; для новой доработки начните новую работу."


def _m022_job_done_terminal(conn: sqlite3.Connection) -> None:
    # Protect direct SQL and older writers without rewriting existing jobs.
    conn.execute("""
        CREATE TRIGGER IF NOT EXISTS jobs_done_terminal BEFORE UPDATE OF status ON jobs
        WHEN OLD.status = 'done' AND NEW.status IS NOT 'done' BEGIN
            SELECT RAISE(ABORT, 'Статус завершённой работы (done) изменить нельзя');
        END
    """)


def _issue_version(conn, wid, key, fields):
    previous = conn.execute(
        "SELECT id, fields = ? FROM issue_versions WHERE workspace_id=? AND key=? ORDER BY id DESC LIMIT 1",
        (fields, wid, key)).fetchone()
    if previous and previous[1]:
        return previous[0]
    return conn.execute("INSERT INTO issue_versions(workspace_id,key,fields) VALUES(?,?,?)",
                        (wid, key, fields)).lastrowid


def _m023_issue_versions(conn):
    if "version_id" in _columns(conn, "issue_snapshots"):
        return
    conn.execute("INSERT INTO meta(key,value) VALUES('storage:database_id',?)", (uuid4().hex,))
    conn.execute("CREATE TABLE issue_versions(id INTEGER PRIMARY KEY, workspace_id INTEGER NOT NULL,"
                 " key TEXT NOT NULL, fields TEXT NOT NULL)")
    conn.execute("CREATE INDEX idx_issue_versions ON issue_versions(workspace_id,key,id)")
    conn.execute("ALTER TABLE issue_snapshots RENAME TO previous_issues")
    conn.execute("CREATE TABLE issue_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,"
                 " sync_run_id INTEGER NOT NULL, key TEXT NOT NULL, signature TEXT NOT NULL,"
                 " version_id INTEGER NOT NULL REFERENCES issue_versions(id), views TEXT NOT NULL DEFAULT '[]',"
                 " fetched_at TEXT NOT NULL, workspace_id INTEGER NOT NULL)")
    for row in conn.execute("SELECT * FROM previous_issues ORDER BY id"):
        vid = _issue_version(conn, row["workspace_id"], row["key"], row["fields"])
        conn.execute("INSERT INTO issue_snapshots VALUES(?,?,?,?,?,?,?,?)",
                     (row["id"], row["sync_run_id"], row["key"], row["signature"], vid,
                      row["views"], row["fetched_at"], row["workspace_id"]))
    if conn.execute(
            "SELECT 1 FROM previous_issues p LEFT JOIN issue_snapshots o ON o.id=p.id"
            " LEFT JOIN issue_versions v ON v.id=o.version_id WHERE v.fields IS NOT p.fields"
            " OR v.workspace_id IS NOT p.workspace_id OR v.key IS NOT p.key"
            " OR o.workspace_id IS NOT p.workspace_id OR o.key IS NOT p.key OR o.views IS NOT p.views"
            " OR o.sync_run_id IS NOT p.sync_run_id OR o.fetched_at IS NOT p.fetched_at"
            " OR o.signature IS NOT p.signature LIMIT 1").fetchone():
        raise ValueError("Не совпали снимки задач после переноса")
    conn.execute("INSERT INTO sqlite_sequence(name,seq) SELECT 'issue_snapshots',seq FROM sqlite_sequence"
                 " WHERE name='previous_issues' AND NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name='issue_snapshots')")
    conn.execute("UPDATE sqlite_sequence SET seq=max(seq,coalesce((SELECT seq FROM sqlite_sequence"
                 " WHERE name='previous_issues'),0)) WHERE name='issue_snapshots'")
    conn.execute("DROP TABLE previous_issues")
    conn.execute("CREATE INDEX idx_issue_snap_key ON issue_snapshots(key,sync_run_id)")
    conn.execute("CREATE INDEX idx_issue_snap_ws ON issue_snapshots(workspace_id,key,sync_run_id)")
    conn.execute("CREATE INDEX idx_issue_snap_version ON issue_snapshots(version_id)")


def _m024_test_suites(conn):
    _add_column(conn, "job_records", "suite_id", "TEXT NOT NULL DEFAULT ''")


def _m025_job_events(conn: sqlite3.Connection) -> None:
    import hashlib

    _add_column(conn, "job_records", "event_id", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "job_records", "resolves_id", "INTEGER")
    _add_column(conn, "job_records", "supersedes_id", "INTEGER")
    # Two independently upgraded copies of the same journal must keep the same event IDs.
    rows = conn.execute("SELECT id, job_id, ts, kind, text, status, branch, commit_sha, suite_id "
                        "FROM job_records WHERE event_id='' ORDER BY id")
    conn.executemany("UPDATE job_records SET event_id=? WHERE id=?", (
        (hashlib.blake2b(json.dumps(tuple(row)).encode(), digest_size=16).hexdigest(), row[0])
        for row in rows
    ))
    for column in ("event_id", "resolves_id", "supersedes_id"):
        conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS idx_job_records_{column} ON job_records({column})")


_MIGRATIONS: list[tuple[int, object]] = [
    (2, _m002_workspaces),
    (3, _m003_features),
    (4, _m004_secrets),
    (5, _m005_path_tags),
    (6, _m006_drop_analyses),
    (7, _m007_provider),
    (8, _m008_job_git_state),
    (9, _m009_note_kinds),
    (10, _m010_mention_archive),
    (11, _m011_queue),
    (12, _m012_job_resources),
    (13, _m013_git_policy),
    (14, _m014_job_numbers),
    (15, _m015_mention_sources),
    (16, _m016_drop_queue),
    (17, _m017_job_worktree_slot),
    (18, _m018_job_cleanup_previews),
    (19, _m019_job_cleanup_reservations),
    (20, _m020_worktree_removals),
    (21, _m021_job_lifecycle),
    (22, _m022_job_done_terminal),
    (23, _m023_issue_versions),
    (24, _m024_test_suites),
    (25, _m025_job_events),
]


# Снимок точечного обновления (после действий jwu) — свежие поля для доски, но не база для
# дельт: иначе следующий синк не заметил бы чужой апрув, случившийся до обновления.
_NOT_POINT = " AND sync_run_id NOT IN (SELECT id FROM sync_runs WHERE views = '[\"point\"]')"


_operation = ContextVar("jwu_operation", default=None)


def _guard_workspace_writes(conn: sqlite3.Connection) -> None:
    """Check ownership in the write statement, even for a long-lived Store.

    TEMP triggers belong to this connection only. Install after migrations so
    legacy rows survive unchanged. Roll back the whole failed batch, releasing
    the writer lock even for callers using implicit SQLite transactions.
    """
    from .workspace_removal import _CHILDREN, _SCOPED

    tables = {r[0] for r in conn.execute("SELECT name FROM main.sqlite_master WHERE type='table'")}
    checks = {table: "NOT EXISTS (SELECT 1 FROM workspaces WHERE id=NEW.workspace_id)"
              for table in _SCOPED}
    checks["workspace_rules"] = (
        f"NEW.workspace_id != {GLOBAL_RULE_WORKSPACE_ID} AND " + checks["workspace_rules"]
    )
    for table, (column, parent) in _CHILDREN.items():
        checks[table] = (
            f"NOT EXISTS (SELECT 1 FROM {parent} p JOIN workspaces w ON w.id=p.workspace_id"
            f" WHERE p.id=NEW.{column})"
        )
    # Only the canonical w<id>: prefix is reserved for workspace state.
    prefix = "substr(NEW.key,1,instr(NEW.key,':'))"
    owner = "CAST(substr(NEW.key,2) AS INTEGER)"
    checks["meta"] = (
        f"NEW.key GLOB 'w[0-9]*:*' AND {prefix} = 'w' || {owner} || ':'"
        f" AND NOT EXISTS (SELECT 1 FROM workspaces WHERE id={owner})"
    )
    for table, missing in checks.items():
        if table not in tables:  # Older schemas may not have all auxiliary tables.
            continue
        old_missing = missing.replace("NEW.", "OLD.")
        for event, invalid in (("INSERT", missing), ("UPDATE", f"({old_missing}) OR ({missing})"),
                               ("DELETE", old_missing)):
            conn.execute(
                f"CREATE TEMP TRIGGER guard_{table}_{event} BEFORE {event} ON main.{table}"
                f" WHEN {invalid} BEGIN SELECT RAISE(ROLLBACK, 'Воркспейс или владелец записи удалён'); END"
            )


@contextmanager
def operation():
    """A suspended caller must never finish a peer's transaction."""
    with ExitStack() as stack:
        token = _operation.set((threading.get_ident(), stack))
        try:
            yield
        finally:
            _operation.reset(token)


class Store:
    _owner = None

    @property
    def conn(self):
        current = _operation.get()
        if current and current[0] == self._thread and not self._read_only:
            stack = current[1]
            if self._owner is not stack:
                if self._conn.in_transaction:
                    raise sqlite3.ProgrammingError("Соединение занято другой операцией")
                self._owner = stack

                def finish(*exc):
                    if self._owner is stack:
                        self._owner = None
                        self._conn.__exit__(*exc)

                stack.push(finish)
        return self._conn

    def __init__(self, path: str | Path, workspace_id: int | None = None, *, read_only: bool = False) -> None:
        self.path = str(path)
        self.migration_notes: list[str] = []
        # timeout: демон пишет из двух потоков (синк и бот) — ждём блокировку, а не падаем
        source = Path(path).absolute().as_uri() + "?mode=ro" if read_only else self.path
        self._read_only = read_only
        self._conn = sqlite3.connect(source, timeout=30, uri=read_only)
        self._conn.row_factory = sqlite3.Row
        self._thread = threading.get_ident()
        if read_only:
            self.workspace_id = workspace_id or 0
            return
        try:
            self._restrict_permissions()
            if self._needs_schema():
                with self.conn:
                    self.conn.execute("BEGIN IMMEDIATE")
                    # Another process may have migrated while we waited.
                    if self._needs_schema():
                        self._migrate()
            self._use_wal()
            _guard_workspace_writes(self.conn)
            self._restrict_permissions()
        except BaseException:
            self.close()
            raise
        self.workspace_id = workspace_id or self._default_workspace_id()

    def _use_wal(self) -> None:
        """Журнал WAL: чтение не ждёт запись, а запись — чтение.

        В режиме rollback запись, застрявшая на коммите, держит блокировку, при которой не
        читает никто — ни демон, ни другие сессии. Переключение разовое (режим хранится
        в файле); не вышло (БД занята, ФС без shared memory) — работаем как раньше.
        """
        if self.path == ":memory:":
            return
        try:
            self.conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.OperationalError:
            pass

    def _restrict_permissions(self) -> None:
        """0600 на файлы БД: в ней лежат секреты воркспейсов в открытом виде.

        Не критично, если не вышло (Windows, сетевая ФС, чужой владелец) — молча пропускаем.
        """
        for suffix in ("", "-wal", "-shm"):
            path = Path(f"{self.path}{suffix}")
            try:
                if path.exists():
                    path.chmod(0o600)
            except OSError:
                pass

    def use_workspace(self, workspace_id: int) -> None:
        """Переключить скоуп уже открытого соединения (смена воркспейса в TUI)."""
        self.workspace_id = workspace_id

    _importing_memory = False

    @contextmanager
    def memory_import(self):
        """Все контуры и история одного импорта фиксируются вместе."""
        with self.job_write():
            self._importing_memory = True
            try:
                yield
            finally:
                self._importing_memory = False

    def commit_unless_importing(self):
        if not self._importing_memory:
            self.conn.commit()

    # --- миграции ------------------------------------------------------- #

    def _needs_schema(self) -> bool:
        from . import gitpolicy, plans, reviewhist, toolstats

        names = {r[0] for r in self.conn.execute("SELECT name FROM sqlite_master")}
        if "meta" not in names:
            return True
        current = int(self.get_meta("schema_version") or 0)
        if current >= 23 and ("issue_versions" not in names or "version_id" not in _columns(self.conn, "issue_snapshots")):
            raise ValueError("Повреждена схема версий задач. Восстановите проверенную копию БД.")
        if current > SCHEMA_VERSION:
            print(
                f"⚠ БД версии схемы {current} новее, чем понимает эта версия jwu "
                f"({SCHEMA_VERSION}) — обнови jwu, иначе возможны странности.",
                file=sys.stderr,
            )
            return False
        schemas = (SCHEMA, gitpolicy.GIT_SCHEMA, plans.SCHEMA, reviewhist.SCHEMA, toolstats.SCHEMA)
        required = re.findall(r"CREATE (?:UNIQUE )?(?:TABLE|INDEX) IF NOT EXISTS (\w+)", "\n".join(schemas))
        return (current < SCHEMA_VERSION or not names.issuperset(required)
                or "request_ttl" not in _columns(self.conn, "git_policy")
                or "link_manual" not in _columns(self.conn, "review_findings")
                or "views" not in _columns(self.conn, "issue_snapshots")
                or not {"views", "signature"} <= _columns(self.conn, "pr_snapshots")
                or "section" not in _columns(self.conn, "pending_changes"))

    def _migrate(self) -> None:
        """All schema changes, including legacy tables, share the writer reservation."""
        from . import gitpolicy, plans, reviewhist, toolstats

        if self.path not in ("", ":memory:") and self.conn.execute(
            "SELECT 1 FROM sqlite_master LIMIT 1"
        ).fetchone():
            self._backup_before_migration(SCHEMA_VERSION)
        execute_schema(self.conn, SCHEMA)
        self._legacy_column_migrations()
        current = int(self.get_meta("schema_version") or 0) or 1
        pending = [(v, step) for v, step in _MIGRATIONS if v > current]
        for version, step in pending:
            step(self.conn)  # type: ignore[operator]
            self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
                              (str(version),))
        for module in (gitpolicy, plans, reviewhist, toolstats):
            module.ensure_schema(self.conn)

    def _legacy_column_migrations(self) -> None:
        """Доезд старых БД (до появления версионирования): недостающие колонки."""
        for table in ("issue_snapshots", "pr_snapshots"):
            if "views" not in _columns(self.conn, table):
                self.conn.execute(
                    f"ALTER TABLE {table} ADD COLUMN views TEXT NOT NULL DEFAULT '[]'"
                )
        if "signature" not in _columns(self.conn, "pr_snapshots"):
            self.conn.execute(
                "ALTER TABLE pr_snapshots ADD COLUMN signature TEXT NOT NULL DEFAULT '{}'"
            )
        if "section" not in _columns(self.conn, "pending_changes"):
            self.conn.execute(
                "ALTER TABLE pending_changes ADD COLUMN section TEXT NOT NULL DEFAULT ''"
            )

    def _backup_before_migration(self, to_version: int) -> None:
        from . import maintenance

        dest = maintenance.backup_before_migration(Path(self.path), to_version=to_version)
        if dest is None:
            raise RuntimeError("Миграция остановлена: нет проверенной копии БД")
        note = f"бэкап БД перед миграцией схемы: {dest.name}"
        self.migration_notes.append(note)
        print(note, file=sys.stderr)

    def close(self) -> None:
        self._owner = None
        self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- воркспейсы ----------------------------------------------------- #

    def _default_workspace_id(self) -> int:
        """Воркспейс по умолчанию для Store без явного скоупа: «Работа» либо первый."""
        row = self.conn.execute(
            "SELECT id FROM workspaces WHERE slug = ?", (DEFAULT_WORKSPACE_SLUG,)
        ).fetchone()
        if row:
            return int(row["id"])
        row = self.conn.execute("SELECT id FROM workspaces ORDER BY id LIMIT 1").fetchone()
        if row:
            return int(row["id"])
        wid = _insert_workspace(
            self.conn, DEFAULT_WORKSPACE_SLUG, name=DEFAULT_WORKSPACE_NAME,
            provider="jira", bitbucket=True,
        )
        self.conn.commit()
        return wid

    @staticmethod
    def _workspace_from_row(row) -> Workspace:
        keys = row.keys()
        # provider появился в схеме v7; на БД, открытой более старой версией jwu,
        # его может не быть — тогда выводим из исторических флажков.
        if "provider" in keys and row["provider"]:
            provider = row["provider"]
        else:
            provider = "jira" if (row["jira_enabled"] or row["bitbucket_enabled"]) else "local"
        return Workspace(
            id=row["id"], slug=row["slug"], name=row["name"],
            provider=provider,
            bitbucket_enabled=bool(row["bitbucket_enabled"]),
            archived=bool(row["archived"]),
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def _fill_paths(self, ws: Workspace) -> Workspace:
        ws.paths = self.workspace_paths(ws.id)
        return ws

    def create_workspace(
        self, slug: str, *, name: str = "", provider: str = "local",
        bitbucket_enabled: bool = False,
    ) -> Workspace:
        from .workspace_removal import profile_present

        if not self.get_workspace_by_slug(slug) and profile_present(slug):
            raise ValueError("Имя занято локальным профилем голоса — сначала сверьте его принадлежность")
        wid = _insert_workspace(
            self.conn, slug, name=name, provider=provider, bitbucket=bitbucket_enabled
        )
        self.commit_unless_importing()
        ws = self.get_workspace(wid)
        assert ws is not None
        return ws

    def get_workspace(self, workspace_id: int) -> Workspace | None:
        row = self.conn.execute(
            "SELECT * FROM workspaces WHERE id = ?", (workspace_id,)
        ).fetchone()
        return self._fill_paths(self._workspace_from_row(row)) if row else None

    def get_workspace_by_slug(self, slug: str) -> Workspace | None:
        row = self.conn.execute("SELECT * FROM workspaces WHERE slug = ?", (slug,)).fetchone()
        return self._fill_paths(self._workspace_from_row(row)) if row else None

    def list_workspaces(self, *, include_archived: bool = False) -> list[Workspace]:
        sql = "SELECT * FROM workspaces"
        if not include_archived:
            sql += " WHERE archived = 0"
        sql += " ORDER BY id"
        return [
            self._fill_paths(self._workspace_from_row(r)) for r in self.conn.execute(sql)
        ]

    def update_workspace(self, workspace_id: int, **fields) -> None:
        """Точечно обновить поля воркспейса (name/slug/provider/bitbucket_enabled/archived).

        Смена ``provider`` тянет за собой ``jira_enabled``: колонка осталась в схеме как
        совместимость со старыми версиями jwu и обязана оставаться согласованной.
        """
        allowed = {"slug", "name", "provider", "bitbucket_enabled", "archived"}
        fields = dict(fields)
        if "slug" in fields:
            from .workspace_removal import profile_present

            current = self.get_workspace(workspace_id)
            if current and fields["slug"] != current.slug and (profile_present(current.slug) or profile_present(fields["slug"])):
                raise ValueError("Перед сменой имени сверьте профили голоса")
        provider = fields.get("provider")
        if provider is not None:
            if provider not in WORKSPACE_PROVIDERS:
                raise ValueError(
                    f"Неизвестный провайдер: {provider!r}. Доступны: "
                    + ", ".join(WORKSPACE_PROVIDERS)
                )
            self.conn.execute(
                "UPDATE workspaces SET jira_enabled = ? WHERE id = ?",
                (int(provider == "jira"), workspace_id),
            )
            if provider != "jira":
                # Bitbucket — часть Jira-контура; в github/local контуре флажок только врёт
                fields.setdefault("bitbucket_enabled", False)
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Неизвестное поле воркспейса: {key}")
            sets.append(f"{key} = ?")
            params.append(int(value) if isinstance(value, bool) else value)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.extend([_now(), workspace_id])
        self.conn.execute(f"UPDATE workspaces SET {', '.join(sets)} WHERE id = ?", params)
        self.conn.commit()

    def delete_workspace(self, workspace_id: int, *, keep_data: bool = False, preview_token: str = "",
                         user_approved: bool = False) -> None:
        from .workspace_removal import remove

        if keep_data:
            raise ValueError("--keep-data оставляет записи без владельца и больше не поддерживается")
        remove(self, workspace_id, preview_token=preview_token, user_approved=user_approved)

    # --- папки воркспейса ------------------------------------------------ #

    def add_workspace_path(self, workspace_id: int, path: str, label: str = "",
                           tags: list[str] | None = None) -> WorkspacePath:
        ts = _now()
        cur = self.conn.execute(
            "INSERT INTO workspace_paths (workspace_id, path, label, added_at) VALUES (?, ?, ?, ?)",
            (workspace_id, path, label, ts),
        )
        path_id = int(cur.lastrowid)
        self.commit_unless_importing()
        applied = self.add_path_tags(path_id, tags or [])
        return WorkspacePath(id=path_id, workspace_id=workspace_id, path=path,
                             label=label, added_at=ts, tags=applied)

    def _path_tags(self, path_ids: list[int]) -> dict[int, list[str]]:
        """Теги пачкой: одна выборка на все папки, чтобы не дёргать БД в цикле."""
        if not path_ids:
            return {}
        marks = ",".join("?" * len(path_ids))
        rows = self.conn.execute(
            f"SELECT path_id, tag FROM workspace_path_tags WHERE path_id IN ({marks})"
            " ORDER BY tag",
            path_ids,
        ).fetchall()
        out: dict[int, list[str]] = {}
        for row in rows:
            out.setdefault(row["path_id"], []).append(row["tag"])
        return out

    def set_path_tags(self, path_id: int, tags: list[str]) -> list[str]:
        """Заменить набор тегов папки целиком."""
        self.conn.execute("DELETE FROM workspace_path_tags WHERE path_id = ?", (path_id,))
        clean = sorted({t for t in (t.strip() for t in tags) if t})
        self.conn.executemany(
            "INSERT OR IGNORE INTO workspace_path_tags (path_id, tag) VALUES (?, ?)",
            [(path_id, t) for t in clean],
        )
        self.commit_unless_importing()
        return clean

    def add_path_tags(self, path_id: int, tags: list[str]) -> list[str]:
        clean = {t for t in (t.strip() for t in tags) if t}
        self.conn.executemany(
            "INSERT OR IGNORE INTO workspace_path_tags (path_id, tag) VALUES (?, ?)",
            [(path_id, t) for t in sorted(clean)],
        )
        self.commit_unless_importing()
        return self._path_tags([path_id]).get(path_id, [])

    def remove_path_tags(self, path_id: int, tags: list[str]) -> list[str]:
        clean = {t for t in (t.strip() for t in tags) if t}
        self.conn.executemany(
            "DELETE FROM workspace_path_tags WHERE path_id = ? AND tag = ?",
            [(path_id, t) for t in sorted(clean)],
        )
        self.conn.commit()
        return self._path_tags([path_id]).get(path_id, [])

    def all_tags(self, workspace_id: int) -> dict[str, int]:
        """Теги воркспейса со счётчиком папок — чтобы было видно, что вообще заведено."""
        rows = self.conn.execute(
            "SELECT t.tag AS tag, COUNT(*) AS n FROM workspace_path_tags t"
            " JOIN workspace_paths p ON p.id = t.path_id"
            " WHERE p.workspace_id = ? GROUP BY t.tag ORDER BY t.tag",
            (workspace_id,),
        ).fetchall()
        return {r["tag"]: r["n"] for r in rows}

    def remove_workspace_path(self, path: str, workspace_id: int | None = None) -> bool:
        find, params = "SELECT id FROM workspace_paths WHERE path = ?", [path]
        if workspace_id is not None:
            find += " AND workspace_id = ?"
            params.append(workspace_id)
        row = self.conn.execute(find, params).fetchone()
        if row is None:
            return False
        self.conn.execute("DELETE FROM workspace_path_tags WHERE path_id = ?", (row["id"],))
        self.conn.execute("DELETE FROM workspace_paths WHERE id = ?", (row["id"],))
        self.conn.commit()
        return True

    def workspace_paths(self, workspace_id: int, *, tag: str | None = None) -> list[WorkspacePath]:
        """Папки воркспейса вместе с тегами; с ``tag`` — только помеченные им."""
        sql = ("SELECT p.id, p.workspace_id, p.path, p.label, p.added_at FROM workspace_paths p")
        params: list = []
        if tag:
            sql += " JOIN workspace_path_tags t ON t.path_id = p.id AND t.tag = ?"
            params.append(tag.strip())
        sql += " WHERE p.workspace_id = ? ORDER BY p.path"
        params.append(workspace_id)
        rows = self.conn.execute(sql, params).fetchall()
        tags = self._path_tags([r["id"] for r in rows])
        return [WorkspacePath(id=r["id"], workspace_id=r["workspace_id"], path=r["path"],
                              label=r["label"], added_at=r["added_at"],
                              tags=tags.get(r["id"], [])) for r in rows]

    def all_workspace_paths(self) -> list[WorkspacePath]:
        """Все зарегистрированные папки (для резолва воркспейса по текущей директории)."""
        rows = self.conn.execute(
            "SELECT id, workspace_id, path, label, added_at FROM workspace_paths"
        ).fetchall()
        tags = self._path_tags([r["id"] for r in rows])
        return [WorkspacePath(id=r["id"], workspace_id=r["workspace_id"], path=r["path"],
                              label=r["label"], added_at=r["added_at"],
                              tags=tags.get(r["id"], [])) for r in rows]

    # --- настройки воркспейса (плоский KV: 'jira.base_url' → значение) ---- #

    def workspace_settings(self, workspace_id: int) -> dict[str, str]:
        rows = self.conn.execute(
            "SELECT key, value FROM workspace_settings WHERE workspace_id = ?", (workspace_id,)
        ).fetchall()
        return {r["key"]: r["value"] for r in rows}

    def set_workspace_settings(self, workspace_id: int, values: dict[str, str]) -> None:
        self.conn.executemany(
            "INSERT INTO workspace_settings (workspace_id, key, value) VALUES (?, ?, ?)"
            " ON CONFLICT(workspace_id, key) DO UPDATE SET value = excluded.value",
            [(workspace_id, k, v) for k, v in values.items()],
        )
        self.commit_unless_importing()

    def delete_workspace_settings(self, workspace_id: int, keys: list[str]) -> None:
        self.conn.executemany(
            "DELETE FROM workspace_settings WHERE workspace_id = ? AND key = ?",
            [(workspace_id, k) for k in keys],
        )
        self.conn.commit()

    # --- секреты воркспейса (плайнтекст в БД; см. chmod 600 в __init__) --- #

    def get_workspace_secret(self, workspace_id: int, slot: str) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM workspace_secrets WHERE workspace_id = ? AND slot = ?",
            (workspace_id, slot),
        ).fetchone()
        return (row["value"] or None) if row else None

    def set_workspace_secret(self, workspace_id: int, slot: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO workspace_secrets (workspace_id, slot, value, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(workspace_id, slot) DO UPDATE SET"
            " value = excluded.value, updated_at = excluded.updated_at",
            (workspace_id, slot, value, _now()),
        )
        self.conn.commit()

    def delete_workspace_secret(self, workspace_id: int, slot: str) -> None:
        self.conn.execute(
            "DELETE FROM workspace_secrets WHERE workspace_id = ? AND slot = ?",
            (workspace_id, slot),
        )
        self.conn.commit()

    def workspace_secrets(self, workspace_id: int) -> dict[str, str]:
        """Все секреты воркспейса. Вызывающий обязан не печатать их без спроса."""
        rows = self.conn.execute(
            "SELECT slot, value FROM workspace_secrets WHERE workspace_id = ?", (workspace_id,)
        ).fetchall()
        return {r["slot"]: r["value"] for r in rows}

    # --- запись синка --------------------------------------------------- #

    POINT_VIEWS = '["point"]'   # точечное обновление после действий jwu: не синк, дельт не даёт

    def start_sync_run(self, views: list[str]) -> int:
        cur = self.conn.execute(
            "INSERT INTO sync_runs (started_at, views, workspace_id) VALUES (?, ?, ?)",
            (_now(), json.dumps(views), self.workspace_id),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_sync_run(self, run_id: int, counts: dict) -> None:
        self.conn.execute(
            "UPDATE sync_runs SET counts = ? WHERE id = ? AND workspace_id = ?",
            (json.dumps(counts), run_id, self.workspace_id),
        )
        self.conn.commit()

    def save_issue_snapshot(
        self, run_id: int, issue: Issue, views: list[str] | None = None
    ) -> None:
        fields = issue.model_dump_json()
        signature = json.dumps(_issue_signature(issue))
        with self.conn:
            if not self.conn.in_transaction:
                self.conn.execute("BEGIN IMMEDIATE")
            version = _issue_version(self.conn, self.workspace_id, issue.key, fields)
            self.conn.execute(
                "INSERT INTO issue_snapshots"
                " (sync_run_id,key,signature,version_id,views,fetched_at,workspace_id) VALUES(?,?,?,?,?,?,?)",
                (run_id, issue.key, signature, version, json.dumps(sorted(views or [])), _now(), self.workspace_id))

    def save_pr_snapshot(self, run_id: int, pr: PR, views: list[str] | None = None) -> None:
        self.conn.execute(
            "INSERT INTO pr_snapshots (sync_run_id, pr_id, project, repo, conflicted, fields,"
            " signature, views, fetched_at, workspace_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                pr.id,
                pr.project,
                pr.repository,
                None if pr.conflicted is None else int(pr.conflicted),
                pr.model_dump_json(exclude={"ci_history"}),
                json.dumps(_pr_signature(pr)),
                json.dumps(sorted(views or [])),
                _now(),
                self.workspace_id,
            ),
        )
        self.conn.commit()

    # --- чтение --------------------------------------------------------- #

    def latest_run_id(self) -> int | None:
        row = self.conn.execute(
            "SELECT MAX(id) AS m FROM sync_runs WHERE workspace_id = ? AND views != ?",
            (self.workspace_id, self.POINT_VIEWS),
        ).fetchone()
        return row["m"] if row and row["m"] is not None else None

    def pending_board_sync(self, since="") -> str:
        """A section or point read can finish while a full foreground sync is still running."""
        row = self.conn.execute(
            "SELECT started_at FROM sync_runs WHERE workspace_id=? AND started_at>=? AND counts='{}' "
            "AND json_array_length(views)>1 ORDER BY id DESC LIMIT 1",
            (self.workspace_id, since)).fetchone()
        return row["started_at"] if row else ""

    def last_sync_at(self, token: str | None = None) -> str | None:
        """Время последнего синка; с token — последнего синка секции (значение в views)."""
        from . import syncstate

        health = syncstate.read(self, self.workspace_id)
        section = "tasks:mine" if token == "mine" else token
        if section in health.get("sections", {}):
            return health["sections"][section].get("success")
        if token is None and health.get("attempt"):
            return health.get("success")
        if token is None:
            row = self.conn.execute(
                "SELECT started_at FROM sync_runs WHERE workspace_id = ? AND views != ?"
                " ORDER BY id DESC LIMIT 1",
                (self.workspace_id, self.POINT_VIEWS),
            ).fetchone()
            return row["started_at"] if row else None
        for row in self.conn.execute(
            "SELECT started_at, views FROM sync_runs WHERE workspace_id = ? ORDER BY id DESC",
            (self.workspace_id,),
        ):
            if token in json.loads(row["views"]):
                return row["started_at"]
        return None

    def _membership_run(
        self, token: str, count_key: str, before: int | None = None
    ) -> int | None:
        """Последний прогон, надёжно синкавший вкладку ``token``.

        Надёжный = ``token`` есть в ``views`` прогона И ``count_key`` есть в его
        ``counts`` (фетч не упал — при ошибке ключ в counts не пишется, см.
        ``_sync_tasks``/``_sync_prs``). Это отделяет «вкладка реально опустела»
        от «синк вкладки упал»: на сбое мы откатываемся к прошлому надёжному
        прогону и не затираем таб.

        Фолбэк: если ни одного прогона с заполненным counts нет (напр. в юнит-тестах
        без ``finish_sync_run``), берём последний прогон, где ``token`` есть в views.
        ``before`` — рассматривать только прогоны строго раньше указанного id.
        """
        fallback: int | None = None
        for row in self.conn.execute(
            "SELECT id, views, counts FROM sync_runs WHERE workspace_id = ? ORDER BY id DESC",
            (self.workspace_id,),
        ):
            if before is not None and row["id"] >= before:
                continue
            if token not in json.loads(row["views"]):
                continue
            if fallback is None:
                fallback = row["id"]
            if count_key in json.loads(row["counts"] or "{}"):
                return row["id"]
        return fallback

    def _issue_members_in_run(self, run_id: int, view: str) -> set[str]:
        """Ключи задач, попавшие во вкладку ``view`` в конкретном прогоне."""
        return {
            r["key"]
            for r in self.conn.execute(
                "SELECT key, views FROM issue_snapshots WHERE sync_run_id = ? AND workspace_id = ?",
                (run_id, self.workspace_id),
            )
            if view in json.loads(r["views"])
        }

    def _pr_members_in_run(self, run_id: int, view: str) -> set[PRRef]:
        """PR, попавшие во вкладку ``view`` в конкретном прогоне (см. ``PRRef``)."""
        return {
            (r["project"], r["repo"], r["pr_id"])
            for r in self.conn.execute(
                "SELECT pr_id, project, repo, views FROM pr_snapshots"
                " WHERE sync_run_id = ? AND workspace_id = ?",
                (run_id, self.workspace_id),
            )
            if view in json.loads(r["views"])
        }

    # Снапшоты копятся вечно (десятки тысяч строк на воркспейс), а актуальны единицы.
    # Поэтому «свежайший по ключу» берём В ДВА ШАГА: сначала (ключ → max прогона) по
    # ПОКРЫВАЮЩЕМУ индексу, потом точечные выборки строк. Одним запросом с GROUP BY
    # SQLite вынужден тащить тяжёлую колонку fields по всем снапшотам — на реальной базе
    # это 0.25с против 0.007с, и так на каждое обновление дашборда.

    def _latest_issue_rows(self) -> list:
        pairs = self.conn.execute(
            "SELECT key, MAX(sync_run_id) AS run FROM issue_snapshots"
            " WHERE workspace_id = ? GROUP BY key",
            (self.workspace_id,),
        ).fetchall()
        rows = []
        for pair in pairs:
            row = self.conn.execute(
                "SELECT o.key, v.fields, o.views FROM issue_snapshots o JOIN issue_versions v"
                " ON v.id=o.version_id AND v.workspace_id=o.workspace_id AND v.key=o.key"
                " WHERE o.workspace_id = ? AND o.key = ? AND o.sync_run_id = ? LIMIT 1",
                (self.workspace_id, pair["key"], pair["run"]),
            ).fetchone()
            if row is not None:
                rows.append(row)
        return rows

    def _latest_pr_rows(self) -> list:
        # В SQLite при единственном MAX остальные столбцы берутся из той же строки.
        return self.conn.execute(
            "SELECT pr_id, project, repo, fields, views, MAX(sync_run_id) FROM pr_snapshots"
            " WHERE workspace_id = ? GROUP BY project, repo, pr_id",
            (self.workspace_id,),
        ).fetchall()

    def attach_ci_history(self, prs: list[PR]) -> None:
        """Последние подтверждённые наблюдения для недоступных источников, только для вывода."""
        pending = {}
        for pr in prs:
            pr.ci_history = {}
            if (pr.ci_unavailable or pr.queue_unavailable) and pr.latest_commit.strip() and pr.project and pr.repository:
                key = (pr.project, pr.repository, pr.id, pr.latest_commit)
                pending.setdefault(key, []).append(pr)
        if not pending:
            return
        now = datetime.now(timezone.utc)
        rows = self.conn.execute(
            "SELECT s.project, s.repo, s.pr_id, s.fields, s.fetched_at FROM json_each(?) k"
            " CROSS JOIN pr_snapshots s WHERE s.workspace_id = ?"
            " AND s.project = json_extract(k.value, '$[0]') AND s.repo = json_extract(k.value, '$[1]')"
            " AND s.pr_id = json_extract(k.value, '$[2]')"
            " AND json_extract(s.fields, '$.latest_commit') = json_extract(k.value, '$[3]')"
            " ORDER BY s.sync_run_id DESC, s.id DESC", (json.dumps(list(pending)), self.workspace_id),
        )
        for row in rows:
            try:
                old = PR.model_validate_json(row["fields"])
                age = (now - datetime.fromisoformat(row["fetched_at"])).total_seconds()
            except (TypeError, ValueError):
                continue
            key = (row["project"], row["repo"], row["pr_id"], old.latest_commit)
            stamp = {"fetched_at": row["fetched_at"], "age_seconds": max(0, int(age))}
            for pr in pending.get(key, []):
                history = pr.ci_history
                if (pr.ci_unavailable and "ci" not in history and not old.ci_unavailable
                        and {"ci_unavailable", "builds"} <= old.model_fields_set):
                    state = old.build_state
                    summary = {"FAILED": "красная", "SUCCESSFUL": "зелёная", "INPROGRESS": "шла"}.get(state)
                    if summary or not any(b.kind != "other" for b in old.builds):
                        history["ci"] = {**stamp, "build_state": state, "summary": summary or "сборок тестов не было"}
                if (pr.queue_unavailable and "queue" not in history and pr.source_branch
                        and old.source_branch == pr.source_branch and not old.queue_unavailable
                        and (old.queue_checked or old.build_queued)):
                    history["queue"] = {**stamp, "build_queued": old.build_queued,
                                        "summary": "в очереди" if old.build_queued else "в очереди не было"}
            if all((not p.ci_unavailable or "ci" in p.ci_history)
                   and (not p.queue_unavailable or "queue" in p.ci_history) for p in pending.get(key, [])):
                pending.pop(key, None)
                if not pending:
                    break

    def latest_views(self, *, key: str = "", pr: tuple | None = None) -> list[str]:
        """Вкладки свежайшего снапшота задачи или PR — точечный снапшот наследует их."""
        if pr is not None:
            row = self.conn.execute(
                "SELECT views FROM pr_snapshots WHERE project = ? AND repo = ? AND pr_id = ? AND workspace_id = ?"
                " ORDER BY sync_run_id DESC LIMIT 1", (pr[0], pr[1], pr[2], self.workspace_id)).fetchone()
        else:
            row = self.conn.execute(
                "SELECT views FROM issue_snapshots WHERE key = ? AND workspace_id = ?"
                " ORDER BY sync_run_id DESC LIMIT 1", (key, self.workspace_id)).fetchone()
        return json.loads(row["views"]) if row else []

    def latest_issues(self, view: str | None = None) -> list[Issue]:
        """Свежайший снапшот по каждой задаче (опц. фильтр по вью), updated DESC.

        Поля берём из последнего снапшота *по ключу* (свежайшие данные), но для
        вкладок mine/mentions состав фильтруем по членству в последнем надёжном
        синке этой вкладки — иначе закрытые/переназначенные задачи, переставшие
        приходить из Jira, висели бы в списке вечно (их снапшот не обновляется).
        """
        live: set[str] | None = None
        if view in ("mine", "mentions"):
            run_id = self._membership_run(view, f"tasks:{view}")
            if run_id is not None:
                live = self._issue_members_in_run(run_id, view)
        rows = self._latest_issue_rows()
        issues: list[Issue] = []
        for row in rows:
            if live is not None:
                if row["key"] not in live:
                    continue
            elif view is not None and view not in json.loads(row["views"]):
                continue
            issues.append(Issue.model_validate_json(row["fields"]))
        issues.sort(key=lambda i: i.updated, reverse=True)
        return issues

    def latest_prs(self, view: str | None = None) -> list[PR]:
        """Свежайший снапшот по каждому PR (опц. фильтр по вью: mine|review).

        Состав mine/review фильтруется по членству в последнем надёжном синке
        вкладки — смерженные/отклонённые PR, переставшие приходить из Bitbucket,
        пропадают из списка (а не висят по устаревшему снапшоту).
        """
        live: set[PRRef] | None = None
        if view in ("mine", "review"):
            run_id = self._membership_run(f"prs:{view}", f"prs:{view}")
            if run_id is not None:
                live = self._pr_members_in_run(run_id, view)
        rows = self._latest_pr_rows()
        prs: list[PR] = []
        for row in rows:
            if live is not None:
                if (row["project"], row["repo"], row["pr_id"]) not in live:
                    continue
            elif view is not None and view not in json.loads(row["views"]):
                continue
            prs.append(PR.model_validate_json(row["fields"]))
        prs.sort(key=lambda p: p.updated, reverse=True)
        return prs

    def snapshotted_issue_keys(self, run_id: int) -> set[str]:
        """Ключи задач, уже снапшотнутые в этом прогоне (чтобы не плодить дубли)."""
        rows = self.conn.execute(
            "SELECT DISTINCT key FROM issue_snapshots WHERE sync_run_id = ? AND workspace_id = ?",
            (run_id, self.workspace_id),
        ).fetchall()
        return {r["key"] for r in rows}

    def _prev_issue_signature(self, key: str, before_run: int) -> dict | None:
        row = self.conn.execute(
            "SELECT signature FROM issue_snapshots WHERE key = ? AND sync_run_id < ?"
            " AND workspace_id = ?" + _NOT_POINT + " ORDER BY sync_run_id DESC LIMIT 1",
            (key, before_run, self.workspace_id),
        ).fetchone()
        return json.loads(row["signature"]) if row else None

    def _prev_reliable_pr_ids(self, key: str, before_run: int) -> list | None:
        """pr_ids из последнего снапшота с достоверной dev-панелью (dev_ok != False).

        Пустой pr-список из-за сбоя dev-status (dev_ok=False) как базу сравнения не
        берём — иначе вернувшиеся на следующем синке PR выглядят «новыми». Старые
        строки без поля dev_ok считаем достоверными (COALESCE → 1)."""
        row = self.conn.execute(
            "SELECT signature FROM issue_snapshots WHERE key = ? AND sync_run_id < ?"
            " AND workspace_id = ?"
            " AND COALESCE(json_extract(signature, '$.dev_ok'), 1) = 1" + _NOT_POINT +
            " ORDER BY sync_run_id DESC LIMIT 1",
            (key, before_run, self.workspace_id),
        ).fetchone()
        if not row:
            return None
        return json.loads(row["signature"]).get("pr_ids", [])

    def _prev_pr_signature(self, ref: PRRef, before_run: int, *, reliable_ci: bool = False,
                           require_queue: bool = False) -> dict | None:
        project, repo, pr_id = ref
        rows = self.conn.execute(
            "SELECT signature FROM pr_snapshots WHERE pr_id = ? AND project = ? AND repo = ?"
            " AND sync_run_id < ? AND workspace_id = ?" + _NOT_POINT + " ORDER BY sync_run_id DESC",
            (pr_id, project, repo, before_run, self.workspace_id),
        )
        for row in rows:
            sig = json.loads(row["signature"])
            if reliable_ci and (sig.get("ci_unavailable") or (require_queue and sig.get("queue_unavailable"))):
                continue
            return sig or None
        return None

    # --- дельты --------------------------------------------------------- #

    def compute_changes(self, run_id: int | None = None, *, me: tuple[str, ...] = ()) -> list[Delta]:
        """Сравнить снапшоты последнего синка с предыдущими и вернуть дельты.

        ``me`` — мои логин/имя: по ним комментарий в задаче на тестах отличается от
        комментария тестировщика (``qa_comment``), а возврат задачи с тестов — от
        обычной смены статуса (``returned_from_testing``).
        """
        run_id = run_id or self.latest_run_id()
        mine = {m.casefold() for m in me if m}
        if run_id is None:
            return []
        deltas: list[Delta] = []

        # задачи
        rows = self.conn.execute(
            "SELECT o.key, o.signature, v.fields FROM issue_snapshots o JOIN issue_versions v"
            " ON v.id=o.version_id AND v.workspace_id=o.workspace_id AND v.key=o.key"
            " WHERE o.sync_run_id = ? AND o.workspace_id = ?",
            (run_id, self.workspace_id),
        ).fetchall()
        for row in rows:
            key = row["key"]
            cur = json.loads(row["signature"])
            prev = self._prev_issue_signature(key, run_id)
            summary = json.loads(row["fields"]).get("summary", "")
            if prev is None:
                deltas.append(Delta(key=key, kind="new_issue", summary=summary))
                continue
            if cur.get("status") != prev.get("status"):
                # Возврат с тестов — отдельное событие: обычно это «доработать», а не
                # просто движение по процессу.
                returned = (is_testing_status(prev.get("status") or "")
                            and not is_testing_status(cur.get("status") or "")
                            and not cur.get("resolution"))
                deltas.append(Delta(
                    key=key, kind="returned_from_testing" if returned else "status_change",
                    summary=summary, detail=f"{prev.get('status')} → {cur.get('status')}",
                ))
            if not prev.get("resolution") and cur.get("resolution"):
                deltas.append(Delta(
                    key=key, kind="resolved", summary=summary,
                    detail=cur.get("resolution", ""),
                ))
            new_comments = set(cur.get("comment_ids", [])) - set(prev.get("comment_ids", []))
            if new_comments:
                # Комментарий не от меня в задаче, которая на тестах, — почти наверняка
                # тестировщик: это сигнал QA, а не просто «+1 комм.».
                fields = json.loads(row["fields"])
                authors = [
                    (c.get("author") or "", c.get("author_key") or "")
                    for c in fields.get("comments", []) or []
                    if str(c.get("id")) in {str(i) for i in new_comments}
                ]
                foreign = [a for a in authors if not ({a[0].casefold(), a[1].casefold()} & mine)]
                qa = is_testing_status(cur.get("status") or "") and bool(foreign)
                who = ", ".join(sorted({a[0] or a[1] for a in foreign})) if foreign else ""
                deltas.append(Delta(
                    key=key, kind="qa_comment" if qa else "new_comment", summary=summary,
                    detail=f"+{len(new_comments)} комм." + (f" от {who}" if qa and who else ""),
                ))
            # new_pr — только если dev-панель текущего снапшота достоверна, и
            # сравниваем с последним ДОСТОВЕРНЫМ снапшотом (сбойные пустые пропускаем),
            # иначе вернувшиеся после сбоя dev-status PR выглядели бы «новыми».
            if cur.get("dev_ok", True):
                base_pr_ids = self._prev_reliable_pr_ids(key, run_id)
                if base_pr_ids is not None:
                    new_prs = set(cur.get("pr_ids", [])) - set(base_pr_ids)
                    if new_prs:
                        deltas.append(Delta(
                            key=key, kind="new_pr", summary=summary,
                            detail=", ".join(map(str, sorted(new_prs))),
                        ))

        # PR: новые комменты/коммиты, апрувы, конфликт
        review_seen = self._membership_run("prs:review", "prs:review", before=run_id) is not None
        pr_rows = self.conn.execute(
            "SELECT pr_id, project, repo, signature, fields, views FROM pr_snapshots"
            " WHERE sync_run_id = ? AND workspace_id = ?",
            (run_id, self.workspace_id),
        ).fetchall()
        for row in pr_rows:
            cur = json.loads(row["signature"])
            prev = self._prev_pr_signature(
                (row["project"], row["repo"], row["pr_id"]), run_id
            )
            pr_key = f"{row['project']}/{row['repo']}#{row['pr_id']}"
            title = json.loads(row["fields"]).get("title", "")
            if prev is None:
                # Первый раз видим PR — шумим только о новом PR на ревью, и только если
                # вкладка ревью уже синкалась раньше: иначе первый синк завалил бы всем списком.
                if (review_seen and "review" in json.loads(row["views"] or "[]")):
                    author = json.loads(row["fields"]).get("author", "")
                    deltas.append(Delta(
                        key=pr_key, kind="new_review_pr", summary=title,
                        detail=f"автор {author}" if author else "",
                    ))
                continue

            added = (cur.get("comment_count") or 0) - (prev.get("comment_count") or 0)
            if added > 0:
                deltas.append(Delta(
                    key=pr_key, kind="new_pr_comment", summary=title,
                    detail=f"+{added} комм.",
                ))
            if cur.get("latest_commit") and cur.get("latest_commit") != prev.get("latest_commit"):
                deltas.append(Delta(
                    key=pr_key, kind="new_pr_commit", summary=title, detail="новый коммит",
                ))
            prev_rev = prev.get("reviewers", {}) or {}
            for name, approved in (cur.get("reviewers", {}) or {}).items():
                if approved and not prev_rev.get(name, False):
                    deltas.append(Delta(
                        key=pr_key, kind="reviewer_approved", summary=title,
                        detail=f"{name} проапрувил",
                    ))
            prev_status = prev.get("reviewer_status", {}) or {}
            for name, status in (cur.get("reviewer_status", {}) or {}).items():
                if status == "NEEDS_WORK" and prev_status.get(name) != "NEEDS_WORK":
                    deltas.append(Delta(
                        key=pr_key, kind="reviewer_needs_work", summary=title,
                        detail=f"{name}: needs work",
                    ))
            if cur.get("conflicted") and not prev.get("conflicted"):
                deltas.append(Delta(
                    key=pr_key, kind="new_conflict", summary=title,
                    detail="появился merge-конфликт",
                ))
            cur_total = (cur.get("tasks_open") or 0) + (cur.get("tasks_resolved") or 0)
            prev_total = (prev.get("tasks_open") or 0) + (prev.get("tasks_resolved") or 0)
            if cur_total > prev_total:
                deltas.append(Delta(
                    key=pr_key, kind="new_pr_task", summary=title,
                    detail=f"+{cur_total - prev_total} задач в PR, открыто {cur.get('tasks_open') or 0}",
                ))
            if (cur.get("tasks_resolved") or 0) > (prev.get("tasks_resolved") or 0):
                deltas.append(Delta(
                    key=pr_key, kind="pr_task_resolved", summary=title,
                    detail=f"закрыто {cur.get('tasks_resolved')}, открыто {cur.get('tasks_open') or 0}",
                ))
            # Сборки: сообщаем о ПЕРЕХОДЕ, а не о состоянии — красный билд, который
            # красный третий синк подряд, уже известен. Старые снапшоты без
            # build_state (до 1.10) сравниваются как «сборок не было».
            cur_build = cur.get("build_state") or ""
            baseline = prev
            if prev.get("ci_unavailable"):
                baseline = self._prev_pr_signature((row["project"], row["repo"], row["pr_id"]),
                                                   run_id, reliable_ci=True) or {}
            prev_build = baseline.get("build_state") or ""
            if cur_build == "FAILED" and prev_build != "FAILED" and not cur.get("ci_unavailable"):
                deltas.append(Delta(
                    key=pr_key, kind="build_failed", summary=title, detail="сборка упала",
                ))
            elif prev_build == "FAILED" and cur_build == "SUCCESSFUL" and not cur.get("ci_unavailable"):
                deltas.append(Delta(
                    key=pr_key, kind="build_fixed", summary=title, detail="сборка позеленела",
                ))
            # Мои PR: собрал все апрувы / готов к мержу — тоже по ПЕРЕХОДУ. Оба разом —
            # только «готов к мержу»: он включает апрувы, дубль в уведомлении не нужен.
            if "mine" in json.loads(row["views"] or "[]"):
                prev_ok, _ = _merge_readiness(prev)
                if baseline.get("queue_unavailable"):
                    baseline = self._prev_pr_signature((row["project"], row["repo"], row["pr_id"]),
                                                       run_id, reliable_ci=True, require_queue=True) or {}
                _, prev_ready = _merge_readiness(baseline)
                cur_ok, cur_ready = _merge_readiness(cur)
                if cur_ready and not prev_ready:
                    deltas.append(Delta(
                        key=pr_key, kind="pr_ready_to_merge", summary=title,
                        detail=f"апрувов {len(cur.get('reviewers') or {})}/{len(cur.get('reviewers') or {})}"
                               " · сборка ок · конфликтов нет",
                    ))
                elif cur_ok and not prev_ok:
                    deltas.append(Delta(
                        key=pr_key, kind="pr_all_approved", summary=title, detail=_readiness_detail(cur),
                    ))

        deltas.extend(self._gone_deltas(run_id))
        return deltas

    def _last_issue_summary(self, key: str) -> str:
        row = self.conn.execute(
            "SELECT v.fields FROM issue_snapshots o JOIN issue_versions v"
            " ON v.id=o.version_id AND v.workspace_id=o.workspace_id AND v.key=o.key"
            " WHERE o.key = ? AND o.workspace_id = ? ORDER BY o.sync_run_id DESC LIMIT 1",
            (key, self.workspace_id),
        ).fetchone()
        return json.loads(row["fields"]).get("summary", "") if row else ""

    def _last_pr_ref(self, ref: PRRef) -> tuple[str, str]:
        project, repo, pr_id = ref
        row = self.conn.execute(
            "SELECT project, repo, fields FROM pr_snapshots WHERE pr_id = ? AND project = ?"
            " AND repo = ? AND workspace_id = ? ORDER BY sync_run_id DESC LIMIT 1",
            (pr_id, project, repo, self.workspace_id),
        ).fetchone()
        if not row:
            return "", f"{project}/{repo}#{pr_id}" if repo else f"#{pr_id}"
        title = json.loads(row["fields"]).get("title", "")
        return title, f"{row['project']}/{row['repo']}#{pr_id}"

    def _gone_deltas(self, run_id: int) -> list[Delta]:
        """Дельты об исчезновении: задача ушла из выборки / PR смержен-отклонён.

        Сравниваем состав вкладки в текущем прогоне с прошлым надёжным прогоном
        той же вкладки. Шумим только по вкладкам, которые в этом синке надёжно
        обновились (есть в counts) — иначе сбой фетча выглядел бы как «всё ушло».
        Если сущность всё ещё видна в другой вкладке — не считаем её исчезнувшей.
        """
        run = self.conn.execute(
            "SELECT views, counts FROM sync_runs WHERE id = ? AND workspace_id = ?",
            (run_id, self.workspace_id),
        ).fetchone()
        if run is None:
            return []
        cur_views = set(json.loads(run["views"]))
        cur_counts = json.loads(run["counts"] or "{}")
        out: list[Delta] = []

        # Только «мои задачи»: упоминания больше не задачи в выборке, а самостоятельные
        # записи (таблица mentions) — «уйти из выборки» им попросту некуда.
        live_issues: set[str] = set()
        for v in ("mine",):
            r = self._membership_run(v, f"tasks:{v}")
            if r is not None:
                live_issues |= self._issue_members_in_run(r, v)
        for v in ("mine",):
            if v not in cur_views or f"tasks:{v}" not in cur_counts:
                continue
            prev_run = self._membership_run(v, f"tasks:{v}", before=run_id)
            if prev_run is None:
                continue
            gone = self._issue_members_in_run(prev_run, v) - self._issue_members_in_run(run_id, v)
            for key in sorted(gone - live_issues):
                out.append(Delta(
                    key=key, kind="gone", summary=self._last_issue_summary(key), section=v,
                    detail="ушла из выборки (закрыта / сменила статус / переназначена)",
                ))

        live_prs: set[PRRef] = set()
        for v in ("mine", "review"):
            r = self._membership_run(f"prs:{v}", f"prs:{v}")
            if r is not None:
                live_prs |= self._pr_members_in_run(r, v)
        for v, section in (("mine", "prs_mine"), ("review", "prs_review")):
            token = f"prs:{v}"
            if token not in cur_views or token not in cur_counts:
                continue
            prev_run = self._membership_run(token, token, before=run_id)
            if prev_run is None:
                continue
            gone = self._pr_members_in_run(prev_run, v) - self._pr_members_in_run(run_id, v)
            for ref in sorted(gone - live_prs):
                title, pr_key = self._last_pr_ref(ref)
                out.append(Delta(
                    key=pr_key, kind="pr_gone", summary=title, section=section,
                    detail="пропал из списка (вероятно смержен / отклонён)",
                ))
        return out

    # --- чистка снапшотов ------------------------------------------------ #

    def _protected_run_ids(self) -> set[int]:
        """Прогоны, которые удалять нельзя: на них держится расчёт дельт.

        Это последний прогон вообще плюс, по каждой вкладке, последний прогон с ней
        в ``views`` и последний НАДЁЖНЫЙ (см. ``_membership_run``). Без них
        ``_gone_deltas`` теряет базу сравнения и на следующем же синке объявляет
        «ушла из выборки» всё, что там было.
        """
        keep: set[int] = set()
        latest = self.latest_run_id()
        if latest is not None:
            keep.add(latest)
        last_by_token: dict[str, int] = {}
        for row in self.conn.execute(
            "SELECT id, views FROM sync_runs WHERE workspace_id = ? ORDER BY id DESC",
            (self.workspace_id,),
        ):
            for token in json.loads(row["views"]):
                last_by_token.setdefault(token, row["id"])
        keep |= set(last_by_token.values())
        for token in last_by_token:
            # ключ в counts у задач и PR назван по-разному (см. _sync_tasks/_sync_prs)
            count_key = token if token.startswith("prs:") else f"tasks:{token}"
            reliable = self._membership_run(token, count_key)
            if reliable is not None:
                keep.add(reliable)
        return keep

    def _snapshot_candidates(self, days):
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        protected = self._protected_run_ids() or {-1}
        holes = ",".join("?" * len(protected))
        wid = self.workspace_id
        common = f"workspace_id = ? AND fetched_at < ? AND sync_run_id NOT IN ({holes})"
        args = [wid, cutoff, *protected, wid]
        return cutoff, protected, {
            "issue_snapshots": (common +
                " AND id NOT IN (SELECT MAX(id) FROM issue_snapshots WHERE workspace_id = ? GROUP BY key)"
                " AND id NOT IN (SELECT MAX(id) FROM issue_snapshots WHERE workspace_id = ?"
                " AND COALESCE(json_extract(signature, '$.dev_ok'), 1) = 1 GROUP BY key)", [*args, wid]),
            "pr_snapshots": (common +
                " AND id NOT IN (SELECT MAX(id) FROM pr_snapshots WHERE workspace_id = ?"
                " GROUP BY project, repo, pr_id)", args),
        }

    def snapshot_usage(self, days: int) -> dict:
        """Размер полезных данных. Удаление строк не гарантирует уменьшения файла SQLite."""
        _, _, candidates = self._snapshot_candidates(days)
        result = {}
        for table, (where, args) in candidates.items():
            size = "length(CAST(signature AS BLOB))+length(CAST(views AS BLOB))"
            if table == "pr_snapshots":
                size += "+length(CAST(fields AS BLOB))"
            row = self.conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM({size}),0), COUNT(*) FILTER (WHERE {where}), "
                f"COALESCE(SUM({size}) FILTER (WHERE {where}),0) FROM {table} WHERE workspace_id=?",
                [*args, *args, self.workspace_id]).fetchone()
            result[table] = dict(zip(("rows", "payload_bytes", "eligible_rows", "eligible_payload_bytes"), row))
            if table == "issue_snapshots":
                versions, total, eligible = self.conn.execute(
                    "SELECT count(*),coalesce(sum(length(cast(fields AS BLOB))),0),"
                    " coalesce(sum(length(cast(fields AS BLOB))) FILTER (WHERE id NOT IN"
                    f" (SELECT version_id FROM issue_snapshots WHERE workspace_id=? AND NOT ({where}))),0)"
                    " FROM issue_versions WHERE workspace_id=?", [self.workspace_id, *args, self.workspace_id]).fetchone()
                result[table]["versions"] = versions
                result[table]["payload_bytes"] += total
                result[table]["eligible_payload_bytes"] += eligible
        return result

    def prune_snapshots(self, *, days: int = 30, dry_run: bool = True) -> PruneReport:
        """Удалить снапшоты текущего воркспейса старше ``days`` дней.

        Снапшоты нужны ровно для сравнения соседних синков, но копятся вечно — на
        рабочей базе это десятки тысяч строк и гигабайт файла. Удаляем по возрасту,
        сохраняя всё, без чего поедут дельты:

        - свежайший снапшот КАЖДОЙ сущности (иначе на следующем синке она «новая»);
        - свежайший снапшот задачи с достоверной dev-панелью — база для ``new_pr``
          (см. ``_prev_reliable_pr_ids``);
        - всё, что принадлежит защищённым прогонам (``_protected_run_ids``).

        ``dry_run`` считает строки и прогоны, которые останутся без снимков, без записи.
        """
        if dry_run:
            return self._prune_workspace(days, dry_run=True)
        with self.job_write():
            return self._prune_workspace(days, dry_run=False)

    def _prune_workspace(self, days, *, dry_run):
        cutoff, protected, candidates = self._snapshot_candidates(days)
        holes = ",".join("?" * len(protected))
        runs = list(protected)
        wid = self.workspace_id
        report = PruneReport(dry_run=dry_run, days=days, protected_runs=len(protected))

        if dry_run:
            sql = (f"SELECT count(*) FROM sync_runs WHERE workspace_id=? AND started_at<?"
                   f" AND id NOT IN ({holes})")
            params = [wid, cutoff, *runs]
            for table, (where, args) in candidates.items():
                count = self.conn.execute(f"SELECT count(*) FROM {table} WHERE {where}", args).fetchone()[0]
                setattr(report, table, count)
                sql += f" AND id NOT IN (SELECT sync_run_id FROM {table} WHERE workspace_id=? AND NOT ({where}))"
                params.extend([wid, *args])
            report.sync_runs = self.conn.execute(sql, params).fetchone()[0]
            return report

        for table, (where, args) in candidates.items():
            result = self.conn.execute(f"DELETE FROM {table} WHERE {where}", args)
            setattr(report, table, result.rowcount)
        self.conn.execute("DELETE FROM issue_versions WHERE workspace_id=? AND NOT EXISTS"
                          " (SELECT 1 FROM issue_snapshots WHERE version_id=issue_versions.id)", (wid,))

        # Прогоны сносим последними и только опустевшие: пустая запись прогона стоит
        # копейки, но каждый её обход — это скан в _membership_run на каждом чтении.
        empty = self.conn.execute(
            f"DELETE FROM sync_runs WHERE workspace_id = ? AND started_at < ?"
            f" AND id NOT IN ({holes})"
            "  AND id NOT IN (SELECT sync_run_id FROM issue_snapshots WHERE workspace_id = ?)"
            "  AND id NOT IN (SELECT sync_run_id FROM pr_snapshots WHERE workspace_id = ?)",
            [wid, cutoff, *runs, wid, wid],
        )
        report.sync_runs = empty.rowcount
        return report

    def prune_all_workspaces(
        self, *, days: int = 30, dry_run: bool = True
    ) -> dict[str, PruneReport]:
        """Чистка по всем контурам: файл БД общий, и растёт он от всех сразу."""
        current = self.workspace_id
        out: dict[str, PruneReport] = {}
        try:
            for ws in self.list_workspaces(include_archived=True):
                self.use_workspace(ws.id)
                out[ws.slug] = self.prune_snapshots(days=days, dry_run=dry_run)
        finally:
            self.use_workspace(current)
        return out

    def snapshot_counts(self) -> dict[str, int]:
        """Сколько снапшотов и прогонов лежит в текущем воркспейсе."""
        def count(sql: str) -> int:
            return self.conn.execute(sql, (self.workspace_id,)).fetchone()[0]

        return {
            "issue_snapshots": count(
                "SELECT COUNT(*) FROM issue_snapshots WHERE workspace_id = ?"),
            "issue_keys": count(
                "SELECT COUNT(DISTINCT key) FROM issue_snapshots WHERE workspace_id = ?"),
            "pr_snapshots": count(
                "SELECT COUNT(*) FROM pr_snapshots WHERE workspace_id = ?"),
            "pr_ids": count(
                "SELECT COUNT(*) FROM (SELECT 1 FROM pr_snapshots WHERE workspace_id = ?"
                " GROUP BY project, repo, pr_id)"),
            "sync_runs": count("SELECT COUNT(*) FROM sync_runs WHERE workspace_id = ?"),
        }

    # --- размер файла и VACUUM ------------------------------------------- #

    def db_size(self) -> int:
        """Размер файла БД в байтах (0 — если файла ещё нет)."""
        try:
            return Path(self.path).stat().st_size
        except OSError:
            return 0

    def free_ratio(self) -> float:
        """Доля страниц, освободившихся после удалений (их и вернёт VACUUM)."""
        free = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
        total = self.conn.execute("PRAGMA page_count").fetchone()[0]
        return (free / total) if total else 0.0

    def vacuum(self) -> int:
        """Пересобрать файл БД, вернув место ОС. Отдаёт, сколько байт освободилось.

        Дорого (для гигабайта — десятки секунд и двойной объём на диске), поэтому
        зовётся по порогу, а не после каждой чистки.
        """
        before = self.db_size()
        previous = self.conn.isolation_level
        self.conn.isolation_level = None  # VACUUM нельзя выполнить внутри транзакции
        try:
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")   # в WAL новое лежит в -wal — сбросить в файл
        finally:
            self.conn.isolation_level = previous
        return max(0, before - self.db_size())

    # --- накопленные изменения (копятся, пока не закрыты явно) ----------- #

    def add_pending_changes(self, run_id: int, deltas: list[Delta]) -> None:
        """Дописать дельты синка в накопитель (показываются, пока не очистят)."""
        ts = _now()
        self.conn.executemany(
            "INSERT INTO pending_changes"
            " (run_id, key, kind, summary, detail, section, ts, workspace_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [(run_id, d.key, d.kind, d.summary, d.detail, d.section, ts, self.workspace_id)
             for d in deltas],
        )
        self.conn.commit()

    def pending_changes(self, since: str | None = None) -> list[Delta]:
        """Накопленные дельты; ``since`` (ISO) — только записанные после этого момента."""
        rows = self.conn.execute(
            "SELECT key, kind, summary, detail, section FROM pending_changes"
            " WHERE workspace_id = ? AND (? IS NULL OR ts > ?) ORDER BY id",
            (self.workspace_id, since, since),
        ).fetchall()
        return [
            Delta(key=r["key"], kind=r["kind"], summary=r["summary"], detail=r["detail"],
                  section=r["section"])
            for r in rows
        ]

    def clear_pending_changes(self, pairs: list[tuple[str, str]] | None = None) -> None:
        """Очистить накопленные изменения: все (pairs=None) или только по (key, kind)."""
        if pairs is None:
            self.conn.execute(
                "DELETE FROM pending_changes WHERE workspace_id = ?", (self.workspace_id,)
            )
        elif pairs:
            self.conn.executemany(
                "DELETE FROM pending_changes WHERE key = ? AND kind = ? AND workspace_id = ?",
                [(key, kind, self.workspace_id) for key, kind in pairs],
            )
        self.conn.commit()

    # --- произвольные метаданные (key-value) ---------------------------- #

    def get_meta(self, key: str) -> str | None:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def meta_items(self, prefix: str) -> dict[str, str]:
        """Общие meta-ключи с префиксом (общие инструкции и т.п.)."""
        rows = self.conn.execute("SELECT key, value FROM meta WHERE key LIKE ?",
                                 (prefix.replace("%", "") + "%",)).fetchall()
        return {r["key"]: r["value"] for r in rows}

    def delete_meta(self, key: str) -> None:
        self.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        self.conn.commit()

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.commit_unless_importing()

    def workspace_meta_key(self, key: str) -> str:
        """Ключ meta в пространстве текущего воркспейса (``identity`` → ``w3:identity``)."""
        return f"w{self.workspace_id}:{key}"

    def get_workspace_meta(self, key: str) -> str | None:
        return self.get_meta(self.workspace_meta_key(key))

    def set_workspace_meta(self, key: str, value: str) -> None:
        self.set_meta(self.workspace_meta_key(key), value)

    def write_workspace_meta_locked(self, key: str, value: str) -> None:
        """Update addon state inside job_write without committing the claim early."""
        if not self.conn.in_transaction:
            raise ValueError("Нет транзакции для записи состояния")
        self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) "
                          "DO UPDATE SET value=excluded.value", (self.workspace_meta_key(key), value))

    # --- заметки -------------------------------------------------------- #

    @staticmethod
    def _note_from_row(r) -> Note:
        keys = r.keys()
        return Note(id=int(r["id"]) if "id" in keys else 0, key=r["key"], author=r["author"],
                    text=r["text"], ts=r["ts"],
                    kind=(r["kind"] if "kind" in keys else "context") or "context",
                    pinned=bool(r["pinned"]) if "pinned" in keys else False)

    def add_note(self, key: str, text: str, author: str = "claude", *,
                 kind: str = "context", pinned: bool = False) -> Note:
        """Заметка по ключу (задача, PR, ветка). ``status`` — одна актуальная: прежняя
        status-заметка того же ключа открепляется, новая закрепляется."""
        note = self._insert_note(key, text, author, kind=kind, pinned=pinned)
        self.conn.commit()
        return note

    def _insert_note(self, key: str, text: str, author: str, *,
                     kind: str = "context", pinned: bool = False) -> Note:
        """Записать заметку без коммита; транзакцией владеет вызывающий код."""
        if kind not in NOTE_KINDS:
            raise ValueError(f"Неизвестный вид заметки: {kind!r}. Допустимо: {', '.join(NOTE_KINDS)}")
        text = " ".join(text.split()) if kind == "status" else text.strip()
        if not text:
            raise ValueError("Пустая заметка")
        ts = _now()
        if kind == "status":
            pinned = True
            self.conn.execute(
                "UPDATE notes SET pinned = 0 WHERE key = ? AND workspace_id = ? AND kind = 'status'",
                (key, self.workspace_id),
            )
        cur = self.conn.execute(
            "INSERT INTO notes (key, author, text, ts, workspace_id, kind, pinned)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (key, author, text, ts, self.workspace_id, kind, int(pinned)),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("Заметка не добавлена")
        return Note(id=int(cur.lastrowid), key=key, author=author, text=text, ts=ts,
                    kind=kind, pinned=pinned)

    def get_notes(self, key: str) -> list[Note]:
        rows = self.conn.execute(
            "SELECT * FROM notes WHERE key = ? AND workspace_id = ? ORDER BY ts, id",
            (key, self.workspace_id),
        ).fetchall()
        return [self._note_from_row(r) for r in rows]

    def notes_for_keys(self, keys: list[str]) -> dict[str, list[Note]]:
        """Заметки по нескольким ключам одним запросом (таблицы, дневной анализ)."""
        keys = [k for k in keys if k]
        if not keys:
            return {}
        out: dict[str, list[Note]] = {}
        for i in range(0, len(keys), 500):
            chunk = keys[i:i + 500]
            rows = self.conn.execute(
                f"SELECT * FROM notes WHERE workspace_id = ? AND key IN ({','.join('?' * len(chunk))})"
                " ORDER BY ts, id",
                (self.workspace_id, *chunk),
            ).fetchall()
            for r in rows:
                out.setdefault(r["key"], []).append(self._note_from_row(r))
        return out

    def status_notes(self, keys: list[str]) -> dict[str, str]:
        """Закреплённая status-строка по ключам — то, что показывают в таблицах."""
        return {
            key: next((n.text for n in reversed(notes) if n.kind == "status" and n.pinned), "")
            for key, notes in self.notes_for_keys(keys).items()
        }

    def delete_note(self, note_id: int) -> bool:
        cur = self.conn.execute(
            "DELETE FROM notes WHERE id = ? AND workspace_id = ?", (note_id, self.workspace_id)
        )
        self.conn.commit()
        return cur.rowcount > 0

    # --- упоминания ------------------------------------------------------ #

    @staticmethod
    def _mention_from_row(row) -> Mention:
        return Mention(
            id=row["id"], task_key=row["task_key"], comment_id=row["comment_id"],
            author=row["author"], text=row["text"], created=row["created"],
            summary=row["summary"], seen=bool(row["seen"]), added_at=row["added_at"],
            source=row["source"], url=row["url"], place=row["place"],
        )

    def add_mentions(self, mentions: list[Mention], *, archived: bool = False) -> list[Mention]:
        """Дописать упоминания, пропуская уже известные. Возвращает только новые.

        Повтор определяется парой (задача, комментарий): один и тот же комментарий,
        увиденный в десяти синках подряд, остаётся одной записью. ``archived`` — записать
        сразу прочитанными и в архиве (старые комменты: помнить, но не всплывать).
        """
        added: list[Mention] = []
        ts = _now()
        flag = 1 if archived else 0
        for m in mentions:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO mentions"
                " (workspace_id, task_key, comment_id, author, text, created, summary,"
                "  seen, added_at, archived, source, url, place)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.workspace_id, m.task_key, m.comment_id, m.author, m.text,
                 m.created, m.summary, flag, ts, flag, m.source or "tracker", m.url, m.place),
            )
            if cur.rowcount:
                added.append(m.model_copy(update={"id": int(cur.lastrowid), "added_at": ts}))
        self.conn.commit()
        return added

    def list_mentions(self, limit: int = 200) -> list[Mention]:
        """Упоминания, свежие сверху (по дате комментария, затем по порядку появления)."""
        rows = self.conn.execute(
            "SELECT * FROM mentions WHERE workspace_id = ? AND archived = 0"
            " ORDER BY created DESC, id DESC LIMIT ?",
            (self.workspace_id, limit),
        ).fetchall()
        return [self._mention_from_row(r) for r in rows]

    def unseen_mentions(self) -> list[Mention]:
        rows = self.conn.execute(
            "SELECT * FROM mentions WHERE workspace_id = ? AND seen = 0 AND archived = 0"
            " ORDER BY created DESC, id DESC",
            (self.workspace_id,),
        ).fetchall()
        return [self._mention_from_row(r) for r in rows]

    def archive_mentions(self, *, older_than_days: int, seen_only: bool = True) -> int:
        """Убрать старые упоминания из списков (по дате комментария); по умолчанию — только
        прочитанные. Запись остаётся с флагом archived: иначе следующий синк нашёл бы тот же
        комментарий и завёл его заново как новое упоминание — с уведомлением.
        """
        from datetime import timedelta
        from .dates import _to_dt

        cutoff = datetime.now(timezone.utc) - timedelta(days=max(0, int(older_than_days)))
        rows = self.conn.execute(
            "SELECT id, created, seen FROM mentions WHERE workspace_id = ? AND archived = 0",
            (self.workspace_id,),
        ).fetchall()
        doomed: list[int] = []
        for r in rows:
            if seen_only and not r["seen"]:
                continue
            ts = _to_dt(r["created"])
            if ts is None:
                continue
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
            if ts < cutoff:
                doomed.append(int(r["id"]))
        if doomed:
            self.conn.executemany(
                "UPDATE mentions SET archived = 1, seen = 1 WHERE id = ? AND workspace_id = ?",
                [(mid, self.workspace_id) for mid in doomed],
            )
            self.conn.commit()
        return len(doomed)

    def mark_mentions_seen(self, mention_ids: list[int] | None = None) -> None:
        """Пометить упоминания прочитанными: все (None) или перечисленные."""
        if mention_ids is None:
            self.conn.execute(
                "UPDATE mentions SET seen = 1 WHERE workspace_id = ?", (self.workspace_id,)
            )
        elif mention_ids:
            self.conn.executemany(
                "UPDATE mentions SET seen = 1 WHERE id = ? AND workspace_id = ?",
                [(mid, self.workspace_id) for mid in mention_ids],
            )
        self.conn.commit()

    def mention_scan_state(self) -> dict[str, str]:
        """task_key → значение поля updated задачи на момент последнего разбора."""
        rows = self.conn.execute(
            "SELECT task_key, issue_updated FROM mention_scans WHERE workspace_id = ?",
            (self.workspace_id,),
        ).fetchall()
        return {r["task_key"]: r["issue_updated"] for r in rows}

    def set_mention_scans(self, scans: list[tuple[str, str]]) -> None:
        """Отметить разобранные задачи пачкой: (task_key, issue_updated).

        Одним коммитом, а не по строке: на первом синке кандидатов из JQL — сотня,
        и сотня коммитов подряд ничего не даёт, кроме нагрузки. Потеря пачки при
        падении безопасна — задачи просто разберутся заново на следующем синке.
        """
        if not scans:
            return
        ts = _now()
        self.conn.executemany(
            "INSERT INTO mention_scans (workspace_id, task_key, issue_updated, scanned_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(workspace_id, task_key) DO UPDATE SET"
            "   issue_updated = excluded.issue_updated, scanned_at = excluded.scanned_at",
            [(self.workspace_id, key, updated, ts) for key, updated in scans],
        )
        self.conn.commit()

    def set_mention_scan(self, task_key: str, issue_updated: str) -> None:
        self.set_mention_scans([(task_key, issue_updated)])

    # --- правила воркспейса ---------------------------------------------- #

    @staticmethod
    def _rule_from_row(row) -> WorkspaceRule:
        return WorkspaceRule(
            id=row["id"], workspace_id=row["workspace_id"], kind=row["kind"],
            scope="global" if row["workspace_id"] == GLOBAL_RULE_WORKSPACE_ID else "workspace",
            title=row["title"], text=row["text"], tag=row["tag"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    @staticmethod
    def _check_rule_kind(kind: str) -> str:
        if kind not in WORKSPACE_RULE_KINDS:
            raise ValueError(
                f"Неизвестный тип правила: {kind!r}. "
                f"Допустимо: {', '.join(WORKSPACE_RULE_KINDS)}"
            )
        return kind

    def add_rule(self, title: str, *, text: str = "", kind: str = "info",
                 tag: str = "", global_: bool = False) -> WorkspaceRule:
        """Завести правило контура или всей установки."""
        self._check_rule_kind(kind)
        ts = _now()
        tag = tag.strip()
        if global_ and tag:
            raise ValueError("Правило установки не может иметь тег")
        workspace_id = self._rule_workspace_id(global_)
        if global_:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO workspace_rules"
                    " (workspace_id, kind, title, text, tag, created_at, updated_at)"
                    " SELECT ?, ?, ?, ?, '', ?, ? WHERE NOT EXISTS ("
                    " SELECT 1 FROM workspace_rules WHERE workspace_id = ? AND kind = ?"
                    " AND title = ? AND text = ?)",
                    (workspace_id, kind, title, text, ts, ts, workspace_id, kind, title, text),
                )
                row = self.conn.execute(
                    "SELECT * FROM workspace_rules WHERE workspace_id = ? AND kind = ?"
                    " AND title = ? AND text = ? ORDER BY id LIMIT 1",
                    (workspace_id, kind, title, text),
                ).fetchone()
            return self._rule_from_row(row)
        cur = self.conn.execute(
            "INSERT INTO workspace_rules"
            " (workspace_id, kind, title, text, tag, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (workspace_id, kind, title, text, tag, ts, ts),
        )
        self.commit_unless_importing()
        return WorkspaceRule(
            id=int(cur.lastrowid), workspace_id=workspace_id, kind=kind,
            title=title, text=text, tag=tag, created_at=ts, updated_at=ts,
        )

    def _rule_workspace_id(self, global_: bool) -> int:
        return GLOBAL_RULE_WORKSPACE_ID if global_ else self.workspace_id

    def list_rules(self, *, kind: str | None = None,
                   tag: str | list[str] | None = None, include_global: bool = False,
                   global_only: bool = False) -> list[WorkspaceRule]:
        """Правила контура. ``tag=""`` — только общие, ``tag="x"`` — общие И правила тега.

        Правила тега без общих не отдаём намеренно: общие действуют везде, и выдача
        «только по тегу» подталкивала бы агента считать, что кроме них ничего нет.
        """
        if include_global and not global_only:
            conds, params = ["workspace_id IN (?, ?)"], [GLOBAL_RULE_WORKSPACE_ID, self.workspace_id]
        else:
            conds, params = ["workspace_id = ?"], [self._rule_workspace_id(global_only)]
        if kind is not None:
            conds.append("kind = ?")
            params.append(self._check_rule_kind(kind))
        if tag is not None:
            tags = sorted({"", *(t.strip() for t in ([tag] if isinstance(tag, str) else tag))})
            conds.append(f"tag IN ({', '.join('?' for _ in tags)})")
            params.extend(tags)
        rows = self.conn.execute(
            f"SELECT * FROM workspace_rules WHERE {' AND '.join(conds)}"
            " ORDER BY tag, kind, id",
            params,
        ).fetchall()
        return [self._rule_from_row(r) for r in rows]

    def get_rule(self, rule_id: int, *, global_: bool = False) -> WorkspaceRule | None:
        row = self.conn.execute(
            "SELECT * FROM workspace_rules WHERE id = ? AND workspace_id = ?",
            (rule_id, self._rule_workspace_id(global_)),
        ).fetchone()
        return self._rule_from_row(row) if row else None

    def update_rule(self, rule_id: int, *, global_: bool = False, **fields) -> None:
        allowed = {"kind", "title", "text", "tag"}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Неизвестное поле правила: {key}")
            if value is None:
                continue
            if key == "kind":
                self._check_rule_kind(value)
            if key == "tag" and global_ and value.strip():
                raise ValueError("Правило установки не может иметь тег")
            sets.append(f"{key} = ?")
            params.append(value.strip() if key == "tag" else value)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.extend([_now(), rule_id, self._rule_workspace_id(global_)])
        self.conn.execute(
            f"UPDATE workspace_rules SET {', '.join(sets)} WHERE id = ? AND workspace_id = ?",
            params,
        )
        self.commit_unless_importing()

    def delete_rule(self, rule_id: int, *, global_: bool = False) -> None:
        self.conn.execute(
            "DELETE FROM workspace_rules WHERE id = ? AND workspace_id = ?",
            (rule_id, self._rule_workspace_id(global_)),
        )
        self.conn.commit()

    def rules_markdown(self, *, tag: str | None = None) -> str:
        """Правила контура текстом — их не парсят, их читают и исполняют.

        JSON тут проигрывает по всем статьям: служебные поля (workspace_id, даты) агенту
        не нужны и просто занимают контекст, многострочная инструкция превращается в
        строку с \n-эскейпами, а «⛔ ЗАПРЕТ», поданный как ``"kind": "constraint"``,
        теряет весь нажим. Идентификаторы в тексте оставляем — по ним правят и удаляют.

        Общие правила выводятся целиком; правила с тегами — только заголовками, а с
        ``tag`` целиком выводится ещё и запрошенный тег (см. jwu_rules).
        """
        rules = self.list_rules(include_global=True)
        if not rules:
            return ""
        tag = (tag or "").strip()

        def block(rule: WorkspaceRule, *, full: bool) -> str:
            label = WORKSPACE_RULE_BADGES.get(rule.kind, (rule.kind, ""))[0]
            scope = f" [#{rule.tag}]" if rule.tag else ""
            head = f"- #{rule.id} {label}{scope} — {rule.title}"
            if full and rule.text:
                body = "\n".join(f"      {line}" for line in rule.text.splitlines())
                return f"{head}\n{body}"
            return head

        out = []
        installation = [r for r in rules if r.scope == "global"]
        if installation:
            out += ["### Правила установки", ""]
            out += [block(r, full=True) for r in installation]
            out.append("")
        local = [r for r in rules if r.scope == "workspace"]
        if local:
            out += ["### Правила воркспейса", ""]
        general = [r for r in local if not r.tag]
        if general:
            out.append("**Общие** — действуют во всех папках контура:")
            out += [block(r, full=True) for r in general]
            out.append("")
        scoped = [r for r in local if r.tag]
        if tag:
            here = [r for r in scoped if r.tag == tag]
            if here:
                out.append(f"**Только для #{tag}:**")
                out += [block(r, full=True) for r in here]
                out.append("")
            scoped = [r for r in scoped if r.tag != tag]
        if scoped:
            out.append("**У других тегов** (полный текст — `jwu_rules(tag=…)`):")
            out += [block(r, full=False) for r in scoped]
            out.append("")
        return "\n".join(out).strip()

    def workspace_context(self, *, tag: str | None = None) -> dict:
        """Общая инфа о контуре для агента: ГДЕ код и КАК тут принято работать.

        Один блок на оба вопроса — папки с тегами (по ним понятно, что где лежит) и
        правила. Собран здесь, а не в вызывающих, чтобы MCP, CLI и ответ на старт работы
        давали агенту ровно один и тот же контекст: расхождения тут — это когда агент
        через один путь видит теги, а через другой нет.
        """
        from . import ssh as ssh_mod  # локально: ssh знает о Store только для аннотаций

        paths = self.workspace_paths(self.workspace_id)
        ctx = {
            # структуру агент фильтрует («папка с тегом фронт») — тут JSON на месте
            "paths": [{"path": p.path, "label": p.label, "tags": p.tags} for p in paths],
            "known_tags": self.all_tags(self.workspace_id),
            # правила агент читает и исполняет — тут текст дешевле и доходчивее
            "rules_md": self.rules_markdown(tag=tag),
        }
        from . import guides as guides_mod

        guides = guides_mod.list_guides(self, self.workspace_id)
        if guides:
            ctx["guides"] = [g.brief() for g in guides]
            ctx["guides_md"] = guides_mod.index_md(guides)
        # Стенды — только кратко и только если есть: whitelist/blacklist длинные, а этот
        # контекст приезжает в каждый старт работы. Полностью — jwu_ssh_servers.
        servers = ssh_mod.list_servers(self, self.workspace_id)
        if servers:
            ctx["ssh_servers"] = [
                ssh_mod.brief(s, ssh_mod.has_password(self, self.workspace_id, s.name)) for s in servers
            ]
        return ctx

    # --- локальные фичи (мини-трекер воркспейса) ------------------------- #

    def feature_prefix(self) -> str:
        """Префикс ключей фич: настройка воркспейса либо производная от его slug.

        Формат обязан подходить под ту же регулярку, что и ключи Jira
        (``[A-Z][A-Z0-9]+-\\d+``) — иначе перестанет работать вытаскивание ключа из
        имени ветки в скиллах.
        """
        settings = self.workspace_settings(self.workspace_id)
        explicit = (settings.get("features.prefix") or "").strip().upper()
        if _FEATURE_PREFIX_RE.match(explicit):
            return explicit
        row = self.conn.execute(
            "SELECT slug FROM workspaces WHERE id = ?", (self.workspace_id,)
        ).fetchone()
        cleaned = re.sub(r"[^A-Z0-9]", "", (row["slug"] if row else "").upper())[:8]
        if _FEATURE_PREFIX_RE.match(cleaned):
            return cleaned
        cleaned = f"F{cleaned}"[:8]
        return cleaned if _FEATURE_PREFIX_RE.match(cleaned) else "FEAT"

    def _next_feature_key(self) -> str:
        """Следующий ключ фичи. Счётчик монотонный: номера удалённых фич не переиспользуются.

        Иначе ветка ``HOME-2`` от удалённой фичи начала бы указывать на другую фичу.
        Счётчик хранится в настройках воркспейса, но подстраховывается максимумом по
        существующим ключам — на случай, если настройку потеряли.
        """
        prefix = self.feature_prefix()
        settings = self.workspace_settings(self.workspace_id)
        seq = int(settings.get("features.seq") or 0)
        for row in self.conn.execute(
            "SELECT key FROM local_features WHERE workspace_id = ?", (self.workspace_id,)
        ):
            head, _, tail = (row["key"] or "").rpartition("-")
            if head == prefix and tail.isdigit():
                seq = max(seq, int(tail))
        seq += 1
        self.set_workspace_settings(self.workspace_id, {"features.seq": str(seq)})
        return f"{prefix}-{seq}"

    @staticmethod
    def _feature_from_row(row) -> LocalFeature:
        return LocalFeature(
            id=row["id"], workspace_id=row["workspace_id"], key=row["key"], title=row["title"],
            status=row["status"], priority=row["priority"], description=row["description"],
            created_at=row["created_at"], updated_at=row["updated_at"],
        )

    def create_feature(self, title: str, *, description: str = "",
                       priority: str = "") -> LocalFeature:
        ts = _now()
        key = self._next_feature_key()
        cur = self.conn.execute(
            "INSERT INTO local_features"
            " (workspace_id, key, title, status, priority, description, created_at, updated_at)"
            " VALUES (?, ?, ?, 'open', ?, ?, ?, ?)",
            (self.workspace_id, key, title, priority, description, ts, ts),
        )
        self.conn.commit()
        return LocalFeature(id=int(cur.lastrowid), workspace_id=self.workspace_id, key=key,
                            title=title, status="open", priority=priority,
                            description=description, created_at=ts, updated_at=ts)

    def get_feature(self, ref: int | str) -> LocalFeature | None:
        """Фича по id либо по ключу (регистр ключа не важен)."""
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
            row = self.conn.execute(
                "SELECT * FROM local_features WHERE id = ? AND workspace_id = ?",
                (int(ref), self.workspace_id),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM local_features WHERE UPPER(key) = ? AND workspace_id = ?",
                (str(ref).upper(), self.workspace_id),
            ).fetchone()
        return self._feature_from_row(row) if row else None

    def list_features(self, *, status: str | None = None) -> list[LocalFeature]:
        sql = "SELECT * FROM local_features WHERE workspace_id = ?"
        params: list = [self.workspace_id]
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id DESC"
        return [self._feature_from_row(r) for r in self.conn.execute(sql, params)]

    def update_feature(self, feature_id: int, **fields) -> None:
        allowed = {"title", "status", "priority", "description"}
        sets, params = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"Неизвестное поле фичи: {key}")
            if value is None:
                continue
            sets.append(f"{key} = ?")
            params.append(value)
        if not sets:
            return
        sets.append("updated_at = ?")
        params.extend([_now(), feature_id, self.workspace_id])
        self.conn.execute(
            f"UPDATE local_features SET {', '.join(sets)} WHERE id = ? AND workspace_id = ?",
            params,
        )
        self.commit_unless_importing()

    def delete_feature(self, feature_id: int) -> None:
        """Удалить фичу; привязанные работы остаются, но теряют якорь."""
        from .job_history import depends_on_anchor

        with self.worktree_write():
            if depends_on_anchor(self, self.workspace_id, feature_id=feature_id):
                raise ValueError("У работ по фиче остались ресурсы или брони. Сначала сверьте их.")
            self.conn.execute(
                "UPDATE jobs SET feature_id = NULL WHERE feature_id = ? AND workspace_id = ?",
                (feature_id, self.workspace_id),
            )
            self.conn.execute(
                "DELETE FROM local_features WHERE id = ? AND workspace_id = ?",
                (feature_id, self.workspace_id),
            )

    # --- работы (jobs) -------------------------------------------------- #

    def create_job(self, task_key: str, title: str = "",
                   feature_id: int | None = None) -> Job:
        job = self._insert_job(task_key, title, feature_id)
        self.conn.commit()
        return job

    def _insert_job(self, task_key: str, title: str, feature_id: int | None = None) -> Job:
        ts = _now()
        cur = self.conn.execute(
            "INSERT INTO jobs (task_key, title, status, created_at, updated_at, workspace_id,"
            " feature_id) VALUES (?, ?, 'active', ?, ?, ?, ?)",
            (task_key, title, ts, ts, self.workspace_id, feature_id),
        )
        uid = int(cur.lastrowid)
        row = self.conn.execute("SELECT num, lifecycle_token FROM jobs WHERE id = ?", (uid,)).fetchone()
        feature = self.get_feature(feature_id) if feature_id else None
        return Job(id=int(row["num"]), uid=uid, task_key=task_key, title=title,
                   status="active", created_at=ts, updated_at=ts,
                   lifecycle_token=row["lifecycle_token"],
                   feature_id=feature_id, feature_key=feature.key if feature else "")

    def create_assigned_job(self, object_key: str, session: str, title: str, *,
                            task_key: str = "", notes: tuple[str, ...] = ()) -> Job:
        """Create within job_write, after the caller has checked the current board or addon state."""
        if not self.conn.in_transaction or not object_key:
            raise ValueError("Назначение требует транзакции и ключа пункта")
        if self.conn.execute(
            "SELECT 1 FROM job_assignments a JOIN jobs j ON j.id=a.job_id "
            "WHERE j.workspace_id=? AND j.status='active' AND a.object_key=?",
            (self.workspace_id, object_key),
        ).fetchone():
            raise ValueError("Пункт уже взят")
        job = self._insert_job(task_key, title)
        self.assign_new_job(job, session, object_key)
        for note in notes:
            self._insert_job_record(job.id, note)
        return job

    def assign_new_job(self, job: Job, session: str, object_key: str) -> None:
        """Bind a newly inserted job before its creation transaction commits."""
        if (not self.conn.in_transaction or not object_key or job.status != "active"
                or self.resource_generation(job.id) != (job.uid, job.lifecycle_token)):
            raise ValueError("Назначение требует исходной работы в транзакции создания.")
        self.conn.execute("INSERT INTO job_assignments(job_id,lifecycle_token,session,object_key) VALUES(?,?,?,?)",
                          (job.uid, job.lifecycle_token, session, object_key))
        job.assigned_key = object_key
        job.assigned_session = session

    def _touch_job(self, job_id: int) -> None:
        """Обновить updated_at. БЕЗ commit — вызывающий коммитит сам."""
        self.conn.execute("UPDATE jobs SET updated_at = ? WHERE id = ?", (_now(), job_id))

    def job_uid(self, job_id: int) -> int | None:
        """Внутренний id работы по её номеру в текущем воркспейсе (None — такой нет).

        Наружу (инструменты, CLI, бот, доска) работа видна номером внутри воркспейса
        (``Job.id``); внутренний сквозной id (``Job.uid``) держит связи журнала, PR и
        ресурсов работы и имена её папок и контейнеров.
        """
        row = self.conn.execute(
            "SELECT id FROM jobs WHERE num = ? AND workspace_id = ?", (job_id, self.workspace_id)
        ).fetchone()
        return int(row[0]) if row else None

    def job_num(self, uid: int) -> int | None:
        """Номер работы в её воркспейсе по внутреннему id."""
        row = self.conn.execute("SELECT num FROM jobs WHERE id = ?", (uid,)).fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def _require_own_job(self, job_id: int) -> int:
        """Внутренний id работы с номером ``job_id`` в текущем воркспейсе — или отказ."""
        uid = self.job_uid(job_id)
        if uid is None:
            raise ValueError(f"Работа #{job_id} не найдена в текущем воркспейсе.")
        return uid

    def add_job_record(self, job_id: int, text: str, kind: str = "note",
                       status: str | None = None, *, branch: str = "",
                       commit: str = "", suite_id: str = "", resolves_id: int | None = None,
                       supersedes_id: int | None = None) -> JobRecord:
        with self.conn:
            return self._insert_job_record(job_id, text, kind, status, branch=branch, commit=commit,
                                           suite_id=suite_id, resolves_id=resolves_id, supersedes_id=supersedes_id)

    def _insert_job_record(self, job_id: int, text: str, kind: str = "note",
                           status: str | None = None, *, branch: str = "",
                           commit: str = "", suite_id: str = "", resolves_id: int | None = None,
                           supersedes_id: int | None = None, event_id: str | None = None,
                           ts: str | None = None) -> JobRecord:
        """Write and touch the job without committing the caller's transaction."""
        from .todo import looks_like_claim

        if validate_suite_id(suite_id) and kind not in ("test-pass", "test-fail"):
            raise ValueError("suite_id допустим только для test-pass и test-fail")

        # A claim changes the owner epoch. Check it in the writer transaction;
        # import may already have a pending write in this connection.
        claim = looks_like_claim(text)
        linked = resolves_id is not None or supersedes_id is not None
        if (claim or linked) and not self.conn.in_transaction:
            self.conn.execute("BEGIN IMMEDIATE")
        uid = self._require_own_job(job_id)
        if claim or linked:
            self._require_job_not_removing(job_id, uid)
        if linked:
            if resolves_id is not None and supersedes_id is not None:
                raise ValueError("Укажите только одну связь: resolves_id или supersedes_id")
            target_id = resolves_id if resolves_id is not None else supersedes_id
            if type(target_id) is not int or not 0 < target_id < 2**63:
                raise ValueError("Нужен положительный номер записи")
            target = self.conn.execute(
                "SELECT kind, status FROM job_records WHERE job_id=? AND id=?", (uid, target_id)
            ).fetchone()
            if target is None or target["kind"] != kind or (target["status"] or "").lower() == "done":
                raise ValueError("Нужна открытая запись того же типа этой работы")
            if resolves_id is not None:
                if kind not in ("todo", "blocker") or status not in (None, "", "done"):
                    raise ValueError("resolves_id закрывает todo или blocker со статусом done")
                status = "done"
            elif kind not in ("decision", "next") or (status or "").lower() == "done":
                raise ValueError("supersedes_id заменяет decision или next")
            existing = self.conn.execute(
                "SELECT * FROM job_records WHERE job_id=? AND (resolves_id=? OR supersedes_id=?)",
                (uid, target_id, target_id),
            ).fetchone()
            if existing:
                previous = self._job_record(existing, job_id)
                if ((event_id is None or event_id == previous.event_id)
                        and (previous.text, previous.status, previous.branch, previous.commit)
                        == (text, status, branch or "", commit or "")):
                    return previous
                raise ValueError("Конфликт: запись уже закрыта или заменена")
        ts = ts or _now()
        event_id = event_id or uuid4().hex
        cur = self.conn.execute(
            "INSERT INTO job_records (job_id, kind, text, status, ts, branch, commit_sha, suite_id,"
            " event_id, resolves_id, supersedes_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (uid, kind, text, status, ts, branch or "", commit or "", suite_id, event_id, resolves_id, supersedes_id),
        )
        if cur.rowcount != 1:
            raise sqlite3.IntegrityError("Запись журнала работы не добавлена")
        self._touch_job(uid)
        return JobRecord(id=int(cur.lastrowid), job_id=job_id, kind=kind,
                         text=text, status=status, ts=ts, branch=branch or "",
                         commit=commit or "", suite_id=suite_id, event_id=event_id,
                         resolves_id=resolves_id, supersedes_id=supersedes_id)

    def link_job_pr(self, job_id: int, pr_id: int, project: str = "", repo: str = "") -> None:
        uid = self._require_own_job(job_id)
        with self.conn:
            self._link_job_pr(uid, pr_id, project, repo)

    def _link_job_pr(self, uid: int, pr_id: int, project: str, repo: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO job_prs (job_id, pr_id, project, repo) VALUES (?, ?, ?, ?)",
            (uid, pr_id, project, repo),
        )
        self._touch_job(uid)

    @contextmanager
    def job_write(self):
        """Take the writer lock before checking job state; do not hold it over external work."""
        if self.conn.in_transaction:
            raise sqlite3.ProgrammingError("Изменение состояния работы требует отдельной транзакции")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def _require_job_not_removing(self, job_id: int, uid: int) -> None:
        if self.conn.execute(
            "SELECT 1 FROM job_cleanup_reservations WHERE workspace_id = ? AND job_uid = ? AND phase = 'removing'",
            (self.workspace_id, uid),
        ).fetchone():
            raise JobWorktreeConflict(f"У работы #{job_id} не завершено удаление рабочей копии. "
                                      "Дождитесь окончания или сверьте исходный путь и реестр.")

    def _job_transition_row(self, job_id: int) -> sqlite3.Row | None:
        return self.conn.execute(
            "SELECT id, status, lifecycle_token, previous_lifecycle_token FROM jobs WHERE num = ? AND workspace_id = ?",
            (job_id, self.workspace_id),
        ).fetchone()

    @staticmethod
    def _job_transition_is_noop(row: sqlite3.Row, target: str, lifecycle_token: str | None) -> bool:
        """Check under the writer lock. Only the current state or its immediate replay is valid."""
        if row["status"] == "done" and target != "done":
            raise ValueError(_JOB_DONE_TERMINAL)
        if lifecycle_token is None:
            return row["status"] == "done"
        if not lifecycle_token:
            raise ValueError("Нужен lifecycle_token из снимка работы до подтверждения операции.")
        if lifecycle_token == row["lifecycle_token"]:
            return row["status"] == target
        if lifecycle_token == row["previous_lifecycle_token"] and row["status"] == target:
            return True
        raise ValueError("Токен состояния работы устарел. Сверьте актуальный статус; для нового действия нужно новое решение.")

    def require_job_executor(self, uid: int, session: str) -> None:
        """Проверять назначение текущего поколения на том же соединении, что и запись."""
        row = self.conn.execute(
            "SELECT a.job_id, a.session, a.lifecycle_token = j.lifecycle_token AS valid"
            " FROM jobs j LEFT JOIN job_assignments a ON a.job_id=j.id"
            " WHERE j.id=? AND j.workspace_id=?", (uid, self.workspace_id),
        ).fetchone()
        if row is None:
            raise ValueError("Работа не найдена в этом workspace")
        if row["job_id"] is not None:
            if not row["valid"]:
                raise ValueError("У работы нет действующего исполнителя. После согласования используйте reopen с назначением.")
            if not session or session != row["session"]:
                raise ValueError("Действие доступно только назначенному исполнителю этой работы.")

    def transition_job(self, job_id: int, status: str, *, lifecycle_token: str,
                       session: str = "") -> tuple[bool, list[str]]:
        """User-facing status change: return whether written and any new context keys."""
        if status not in JOB_STATUSES:
            raise ValueError(f"Недопустимый статус {status!r}")
        # None is reserved for trusted internal writes; adapters must always validate a token.
        lifecycle_token = lifecycle_token or ""
        if status == "done":
            already_closed, keys = self.close_job(job_id, lifecycle_token=lifecycle_token, session=session)
            return not already_closed, keys
        with self.job_write():
            return self._set_job_status_locked(job_id, status, lifecycle_token, session=session), []

    def set_job_status(self, job_id: int, status: str, *, lifecycle_token: str | None = None) -> bool:
        """Set status; return False when no write is needed."""
        with self.job_write():
            return self._set_job_status_locked(job_id, status, lifecycle_token)

    def _set_job_status_locked(self, job_id, status, lifecycle_token=None, *, session=None):
        row = self._job_transition_row(job_id)
        if row is None:
            if lifecycle_token is not None:
                raise ValueError(f"Работа #{job_id} не найдена")
            return False
        if self._job_transition_is_noop(row, status, lifecycle_token):
            return False
        if session is not None:
            self.require_job_executor(row["id"], session)
        self._require_job_not_removing(job_id, row["id"])
        return self._update_job_status(job_id, status) == 1

    def reopen_job(self, job_id: int, *, lifecycle_token: str = "", session: str | None = None,
                   assign_current: bool = False, expected_scope: str = "") -> str:
        """Continue here. A completed job can change its cleanup executor but stays done."""
        with self.job_write():
            row = self._job_transition_row(job_id)
            if row is None:
                raise ValueError(f"Работа #{job_id} не найдена")
            if assign_current and (not session or not session.strip()):
                raise ValueError("Нужен текущий исполнитель.")
            if assign_current and row["status"] == "done":
                from .job_access import continue_cleanup
                continue_cleanup(self, self.get_job(job_id), session, lifecycle_token, expected_scope)
                return "done"
            if expected_scope:
                raise ValueError("Снимок уборки относится только к завершённой работе.")
            active = self._job_transition_is_noop(row, "active", lifecycle_token)
            assignment = self.conn.execute("SELECT lifecycle_token, session FROM job_assignments WHERE job_id=?",
                                           (row["id"],)).fetchone()
            if assign_current:
                if (active and assignment and assignment["session"] == session
                        and assignment["lifecycle_token"] == row["lifecycle_token"]):
                    return "active"
                if lifecycle_token != row["lifecycle_token"]:
                    raise ValueError("Снимок устарел. Сверьте текущего исполнителя.")
            elif active:
                return "active"
            elif session is not None and assignment:
                raise ValueError("Для возобновления назначенной работы подтвердите назначение текущего исполнителя.")
            from .job_transfer import pending_operations, preserve_results, require_idle_executor
            job = self.get_job(job_id)
            # Git has finished; the next chat can verify the original receipt without rerunning Git.
            registering = (active and assign_current and self.get_meta(self.checkout_receipt_key(job.uid))
                           and self.checkout_attempt(job.uid))
            pending = (pending_operations(self, job, session) if registering
                       else require_idle_executor(self, job, session or ""))
            if active and pending and not (registering and "worktree_registration" in pending
                                            and set(pending) <= {"worktree_registration", "git_grant"}):
                raise JobWorktreeConflict("До смены исполнителя завершите создание или уборку ресурса.")
            self._require_job_not_removing(job_id, row["id"])
            if not active and self._update_job_status(job_id, "active") != 1:
                raise sqlite3.IntegrityError("Статус работы не обновлён")
            if assign_current:
                if active:
                    preserve_results(self, job)
                    self.conn.execute("UPDATE jobs SET lifecycle_token=lower(hex(randomblob(16))),"
                                      " previous_lifecycle_token=lifecycle_token WHERE id=?", (row["id"],))
                    if registering:
                        if registering["generation"] != job.lifecycle_token:
                            raise JobWorktreeConflict("Попытка создания копии изменилась.")
                        registering.setdefault("receipt_generation", job.lifecycle_token)
                        registering["generation"] = self.resource_generation(job_id)[1]
                        self.write_workspace_meta_locked(f"checkout.attempt.{job.uid}", json.dumps(registering))
                if assignment:
                    self.conn.execute("UPDATE job_assignments SET session=?, lifecycle_token="
                                      "(SELECT lifecycle_token FROM jobs WHERE id=?) WHERE job_id=?",
                                      (session, row["id"], row["id"]))
                else:
                    self.assign_new_job(self.get_job(job_id), session, f"manual-job:{row['id']}")
            was = row["status"]
            text = "Назначен исполнитель" if active else f"Работа переоткрыта (была {was})"
            if assign_current and not active:
                text += ", назначен текущий исполнитель"
            self._insert_job_record(job_id, text, kind="phase")
            return was

    def _update_job_status(self, job_id: int, status: str) -> int:
        uid = self._require_own_job(job_id)
        if status in ("paused", "cancelled", "done"):
            from .job_transfer import preserve_results
            preserve_results(self, self.get_job(job_id))
        if status == "active":
            from .job_transfer import require_idle_executor
            require_idle_executor(self, self.get_job(job_id))
        if self.conn.execute(
            "SELECT 1 FROM worktree_removals m JOIN job_resources r ON r.ref=m.ref "
            "WHERE r.job_id=? AND r.kind='worktree' AND r.removed_at=''", (uid,)
        ).fetchone():
            raise JobWorktreeConflict("Дождитесь завершения удаления рабочей копии.")
        if self.conn.execute(
            "SELECT 1 FROM job_worktree_reservations WHERE job_id=?", (uid,)
        ).fetchone():
            raise JobWorktreeConflict("Создание рабочей копии не завершено. Сначала сверьте резервацию.")
        if status == "active" and self.conn.execute(
            "SELECT 1 FROM jobs old JOIN jobs other ON other.workspace_id=old.workspace_id "
            "LEFT JOIN job_assignments a ON a.job_id=old.id LEFT JOIN job_assignments b ON b.job_id=other.id "
            "WHERE old.id=? AND other.id!=old.id AND other.status='active' AND ("
            "a.object_key=b.object_key OR (old.task_key!='' AND old.task_key=other.task_key) OR EXISTS ("
            "SELECT 1 FROM job_prs p JOIN job_prs q ON p.pr_id=q.pr_id AND p.project=q.project AND p.repo=q.repo "
            "WHERE p.job_id=old.id AND q.job_id=other.id))", (uid,)
        ).fetchone():
            raise ValueError("По этому пункту уже есть активная работа")
        timestamp = _now()
        if status == "done":
            self.conn.execute("DELETE FROM meta WHERE key GLOB ?", (self.workspace_meta_key(f"generated.{uid}.*"),))
            # Cleanup entries advance jobs.updated_at; the filesystem cutoff must not move with them.
            self.conn.execute(
                "UPDATE job_resources SET meta=json_set(meta,'$.closed_at',?) WHERE job_id=? "
                "AND kind='path' AND removed_at='' AND json_valid(meta) AND json_extract(meta,'$.relation')='owned' "
                "AND json_type(meta,'$.directory')='array'",
                (timestamp, uid))
        return self.conn.execute(
            "UPDATE jobs SET status = ?, updated_at = ? WHERE num = ? AND workspace_id = ?",
            (status, timestamp, job_id, self.workspace_id),
        ).rowcount

    def close_job(self, job_id: int, *, summary: str | None = None, save_context: bool = True,
                  cleanup_preview_token: str = "", session: str = "",
                  lifecycle_token: str = "", request_cleanup: bool | None = None,
                  request_archive: bool | None = None) -> tuple[bool, list[str]]:
        """Close atomically against an observed lifecycle token or an explicit cleanup preview.

        Returns (already closed, keys of new context notes). An already-closed result
        describes the existing state, not who closed it or what summary was submitted.
        """
        from .handoff import from_job

        if summary is not None:
            summary = summary.strip()
            if not summary:
                raise ValueError("summary обязателен: одна строка простыми словами, что сделано")
        if lifecycle_token and cleanup_preview_token:
            raise ValueError("Передайте либо lifecycle_token, либо токен локального превью уборки.")
        observations = []
        if session and lifecycle_token:
            from . import scratch
            observed = self.get_job(job_id)
            if observed and observed.assigned_session == session and observed.lifecycle_token == lifecycle_token:
                observations = scratch.checkpoints(self, observed, closing=True)
        with self.job_write():
            row = self._job_transition_row(job_id)
            if row is None:
                raise ValueError(f"Работа #{job_id} не найдена")
            if not cleanup_preview_token and self._job_transition_is_noop(row, "done", lifecycle_token):
                return True, []
            if not cleanup_preview_token:
                self.require_job_executor(row["id"], session)
            job = self.get_job(job_id)
            assert job is not None  # same row under the write lock
            if cleanup_preview_token:
                from . import jobcleanup

                plan = jobcleanup.plan_to_close(self, job, cleanup_preview_token, session)
                if plan is None:
                    return True, []
            if request_cleanup is not None or request_archive is not None:
                from .job_decision import record_locked
                record_locked(self, job, session, request_cleanup, request_archive, closing=True)
            if summary is not None:
                job.records.append(self._insert_job_record(job_id, summary, kind="summary"))
            if observations:
                scratch.save_checkpoints(self, job, observations)
            if self._update_job_status(job_id, "done") != 1:
                raise sqlite3.IntegrityError("Статус работы не обновлён")
            job.status = "done"
            keys = self._insert_handoff_notes(from_job(job)) if save_context else []
            if cleanup_preview_token:
                jobcleanup.seal_close(self, job, cleanup_preview_token, plan, session)
        return False, keys

    def save_job_handoff(self, data: Handoff, *, author: str = "jwu") -> list[str]:
        """Записать все заметки передачи или ни одной."""
        from .job_access import require_write

        if self.conn.in_transaction:
            raise sqlite3.ProgrammingError("Запись контекста требует отдельной транзакции")
        with self.job_write():
            require_write(self, data.job.id)
            if data.job.uid and self.resource_generation(data.job.id) != (data.job.uid, data.job.lifecycle_token):
                raise ValueError("Работа изменилась с момента чтения передачи")
            return self._insert_handoff_notes(data, author=author)

    def _insert_handoff_notes(self, data: Handoff, *, author: str = "jwu") -> list[str]:
        from .handoff import summary_note

        job = data.job
        anchor = job.task_key or job.feature_key
        keys = ([anchor] if anchor else []) + [pr_note_key(p.project, p.repo, p.pr_id) for p in job.prs]
        keys = list(dict.fromkeys(keys))
        text = summary_note(data)
        for key in keys:
            self._insert_note(key, text, author)
        return keys

    def delete_job_without_resources(self, job_id: int, *, expected_uid: int,
                                     expected_job: Job | None = None) -> bool:
        """Delete the confirmed local record only; never run host or Git cleanup."""
        from . import cleanup_proof
        from .job_access import require_write
        from .job_transfer import pending_operations

        with self.worktree_write():
            current = self.get_job(job_id)
            if current is None or current.uid != expected_uid or (expected_job is not None and current != expected_job):
                return False
            uid = current.uid
            try:
                require_write(self, job_id, external=True, reconcile_closed=True)
            except ValueError:
                return False
            if cleanup_proof.missing(self, current) or pending_operations(self, current) or self.conn.execute(
                "SELECT 1 FROM job_resources WHERE job_id = ? AND removed_at = '' LIMIT 1", (uid,),
            ).fetchone():
                return False
            self._delete_job_rows(uid)
        return True

    def delete_job(self, job_id: int) -> bool:
        """Удалить только запись работы без действующих ресурсов и броней (также для TUI)."""
        uid = self.job_uid(job_id)
        return uid is not None and self.delete_job_without_resources(job_id, expected_uid=uid)

    def _delete_job_rows(self, uid: int) -> None:
        self.conn.execute("DELETE FROM job_cleanup_previews WHERE job_uid = ?", (uid,))
        self.conn.execute("DELETE FROM job_records WHERE job_id = ?", (uid,))
        self.conn.execute("DELETE FROM job_prs WHERE job_id = ?", (uid,))
        self.conn.execute("DELETE FROM job_resources WHERE job_id = ?", (uid,))
        self.conn.execute("DELETE FROM job_assignments WHERE job_id = ?", (uid,))
        self.conn.execute("DELETE FROM jobs WHERE id = ?", (uid,))

    # --- ресурсы работы ------------------------------------------------- #

    @contextmanager
    def worktree_write(self):
        """Serialize registry changes and ownership checks across all workspaces in this DB."""
        if self.conn.in_transaction:
            raise sqlite3.ProgrammingError("Операция с рабочей копией требует отдельной транзакции")
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            yield

    def check_worktree_path(self, ref: str | Path, *, resource_id: int | None = None,
                            reservation_uid: int | None = None, removal_attempt: str | None = None,
                            include_paths: bool = False, removals_only: bool = False) -> None:
        """Check canonical path ownership globally, without selecting a historical duplicate."""
        rows = self.conn.execute(
            "SELECT ref, id, kind, NULL AS reservation, NULL AS removal FROM job_resources "
            "WHERE NOT ? AND (kind IN ('worktree', 'report') OR (? AND kind = 'path')) AND removed_at = '' "
            "UNION ALL SELECT ref, NULL, NULL, job_id, NULL FROM job_worktree_reservations WHERE NOT ? "
            "UNION ALL SELECT ref, NULL, NULL, NULL, attempt FROM worktree_removals "
            "UNION ALL SELECT admin, NULL, NULL, NULL, attempt FROM worktree_removals",
            (removals_only, include_paths, removals_only),
        ).fetchall()
        try:
            path = resource_paths.canonical(str(Path(ref).resolve()))
            for row in rows:
                if (resource_id is not None and row["id"] == resource_id
                        or reservation_uid is not None and row["reservation"] == reservation_uid
                        or removal_attempt is not None and row["removal"] == removal_attempt):
                    continue
                # Legacy registrations can use aliases. A removal always reserves a
                # canonical path; refuse an ambiguous reservation rather than follow
                # a replacement symlink and forget the originally reserved spelling.
                original = Path(row["ref"])
                if not original.is_absolute():
                    raise JobWorktreeConflict("Неоднозначная запись пути в реестре; нужна ручная сверка.")
                if row["removal"] is not None:
                    try:
                        other = resource_paths.canonical(row["ref"])
                    except resource_paths.PathConflict as exc:
                        raise JobWorktreeConflict(f"Путь под бронью удаления {original} изменился; нужна ручная сверка.") from exc
                else:
                    other = resource_paths.canonical(str(original.resolve()))
                if not resource_paths.overlaps(path, other):
                    continue
                if row["removal"] is not None:
                    raise JobWorktreeConflict(f"Путь {path} пересекается с бронью удаления {original} "
                                              f"(операция {row['removal']}); дождитесь итога или сверьте вручную.")
                if row["reservation"] is not None:
                    raise JobWorktreeConflict(f"Рабочая копия {path} пересекается с незавершённой резервацией; "
                                              "нужна ручная сверка.")
                if row["kind"] in {"path", "report"}:
                    raise JobWorktreeConflict(f"Путь {path} пересекается с путём, зарегистрированным за работой; "
                                              "нужна ручная сверка.")
                raise JobWorktreeConflict(f"Копия зарегистрирована за работой либо её путь пересекается с {path}; "
                                          "нужна ручная сверка.")
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            if isinstance(exc, JobWorktreeConflict):
                raise
            raise JobWorktreeConflict(f"Не удалось проверить принадлежность пути {ref}") from exc

    def job_worktree_removal_target(self, job_id: int, resource_id: int, ref: str, *,
                                    attempt: str | None = None) -> JobWorktreeRemoval:
        row = self._job_transition_row(job_id)
        if row is None or row["status"] not in {"active", "done"}:
            raise JobWorktreeConflict("Для удаления нужна активная или закрытая работа в указанном воркспейсе")
        uid = row["id"]
        self._require_job_not_removing(job_id, uid)
        self._check_not_removing_path(ref)
        res = self._job_worktree_slot(job_id, uid, removal_attempt=attempt)
        if res is None or res["id"] != resource_id or res["ref"] != ref:
            raise JobWorktreeConflict("Путь и ID не совпадают с действующей регистрацией рабочей копии этой работы")
        if res["meta"].get("relation") != "owned":
            raise JobWorktreeConflict("Подключённая или неизвестная рабочая копия не удаляется")
        from .job_access import owner_for_checkout
        if (not owner_for_checkout(self, job_id, resource_id)
                and not self.conn.execute("SELECT 1 FROM job_assignments WHERE job_id=?", (uid,)).fetchone()):
            raise JobWorktreeConflict("Для ручной работы нет подтверждённого исполнителя удаления")
        from . import jobremoval

        try:
            previous_stand = []
            jobremoval.check_dependencies(self, self.get_job(job_id), res, previous_stand=previous_stand)
            admin = resource_paths.canonical(res["meta"].get("git_admin"))
            if resource_paths.overlaps(resource_paths.canonical(ref), admin):
                raise JobWorktreeConflict("Git admin пересекается с рабочей копией")
            self._check_not_removing_path(str(admin))
            self.check_worktree_path(admin, removal_attempt=attempt, include_paths=True)
        except (jobremoval.Keep, resource_paths.PathConflict) as exc:
            raise JobWorktreeConflict(str(exc)) from exc
        if self.conn.execute("SELECT 1 FROM job_cleanup_reservations WHERE resource_id = ?", (resource_id,)).fetchone():
            raise JobWorktreeConflict("Этот ресурс уже участвует в уборке")
        self.check_worktree_path(ref, resource_id=resource_id, removal_attempt=attempt, include_paths=True)
        from . import cleanup_instructions
        return JobWorktreeRemoval(self.workspace_id, job_id, uid, row["lifecycle_token"], res,
                                  cleanup_instructions.scope(self), tuple(previous_stand))

    def _check_job_worktree_removal(self, ref: Path, job: JobWorktreeRemoval, *, attempt: str | None = None) -> None:
        if (job.workspace_id != self.workspace_id
                or self.job_worktree_removal_target(job.job_id, job.resource["id"], str(ref), attempt=attempt) != job):
            raise JobWorktreeConflict("Статус или регистрация рабочей копии изменились")

    def reserve_worktree_removal(self, ref: Path, repo: Path, admin: Path, branch: str, head: str, *,
                                 job: JobWorktreeRemoval | None = None) -> str:
        """Reserve the canonical path globally; no Git or backup inside this transaction."""
        attempt = uuid4().hex
        with self.worktree_write():
            if not ref.is_absolute() or ref.resolve(strict=True) != ref:
                raise JobWorktreeConflict(f"Канонический путь рабочей копии изменился: {ref}")
            self._check_not_removing_path(str(admin))
            self.check_worktree_path(admin, include_paths=True)
            if resource_paths.overlaps(ref, admin):
                raise JobWorktreeConflict("Git admin пересекается с рабочей копией")
            if job is None:
                self._check_not_removing_path(str(ref))
                self.check_worktree_path(ref, include_paths=True)
            else:
                self._check_job_worktree_removal(ref, job)
                from .job_decision import require_cleanup
                require_cleanup(self, self.get_job(job.job_id))
                from .job_access import consume_checkout_decision
                consume_checkout_decision(self, job.job_id, job.resource["id"])
                meta = job.resource["meta"]
                if (meta["repo"], meta["branch"]) != (str(repo), branch) or meta.get("git_admin", str(admin)) != str(admin):
                    raise JobWorktreeConflict("Git не совпадает с точной регистрацией рабочей копии")
            self.conn.execute("INSERT INTO worktree_removals VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (str(ref), attempt, str(repo), str(admin), branch, head, _now()))
        return attempt

    def check_worktree_removal(self, ref: Path, attempt: str, *, job: JobWorktreeRemoval | None = None) -> None:
        row = self.conn.execute("SELECT admin FROM worktree_removals WHERE ref = ? AND attempt = ?",
                                (str(ref), attempt)).fetchone()
        if not row or (job and row["admin"] != job.resource["meta"]["git_admin"]):
            raise JobWorktreeConflict(f"Бронь удаления {ref} изменилась (операция {attempt})")
        self._check_not_removing_path(row["admin"])
        self.check_worktree_path(row["admin"], removal_attempt=attempt, include_paths=True)
        if job is None:
            self._check_not_removing_path(str(ref))
            self.check_worktree_path(ref, removal_attempt=attempt, include_paths=True)
        else:
            self._check_job_worktree_removal(ref, job, attempt=attempt)

    def finish_worktree_removal(self, ref: Path, attempt: str, *, removed_job: JobWorktreeRemoval | None = None) -> None:
        """Release this attempt, optionally retiring its exact job resource after verified Git success."""
        with self.worktree_write():
            if removed_job is not None:
                self.check_worktree_removal(ref, attempt, job=removed_job)
                retired = self.conn.execute(
                    "UPDATE job_resources SET removed_at = ? WHERE id = ? AND workspace_id = ? AND job_id = ? "
                    "AND kind = 'worktree' AND ref = ? AND removed_at = ''",
                    (_now(), removed_job.resource["id"], self.workspace_id, removed_job.uid, str(ref)),
                )
                if retired.rowcount != 1:
                    raise JobWorktreeConflict("Регистрация рабочей копии изменилась; запись не снята")
            result = self.conn.execute("DELETE FROM worktree_removals WHERE ref = ? AND attempt = ?",
                                       (str(ref), attempt))
            if result.rowcount != 1:
                raise JobWorktreeConflict(f"Бронь удаления {ref} изменилась (операция {attempt})")

    def resource_generation(self, job_id: int) -> tuple[int, str]:
        row = self._job_transition_row(job_id)
        if row is None:
            raise JobWorktreeConflict(f"Работа #{job_id} не найдена в текущем воркспейсе.")
        return row["id"], row["lifecycle_token"]

    def _resource_uid(self, job_id: int, expected: tuple[int, str] | None) -> int:
        current = self.resource_generation(job_id)
        if expected is not None and current != expected:
            raise JobWorktreeConflict(f"Работа #{job_id} изменилась; повтори проверку.")
        return current[0]

    def require_resource_executor(self, uid: int, session: str) -> None:
        try:
            self.require_job_executor(uid, session)
        except ValueError as exc:
            raise JobWorktreeConflict(str(exc)) from exc

    def register_job_worktree(self, job_id: int, ref: str, meta: dict | None = None, *,
                              session: str = "",
                              validate: Callable[[dict | None], dict] | None = None,
                              expected: tuple[int, str] | None = None) -> int:
        """Validate outside SQLite, keeping an unregistered path and job slot reserved until publication."""
        attempt = None
        with self.worktree_write():
            generation = self.resource_generation(job_id)
            if expected is not None and generation != expected:
                raise JobWorktreeConflict(f"Работа #{job_id} изменилась; повтори проверку.")
            uid = generation[0]
            self._require_job_not_removing(job_id, uid)
            current = self._job_worktree_slot(job_id, uid)
            if current is None:
                self._require_resource_open(uid)
                self.require_resource_executor(uid, session)
            if current is not None and current["ref"] != ref:
                raise JobWorktreeConflict(f"У работы #{job_id} уже есть рабочая копия {current['ref']}")
            self._check_not_removing_path(ref)
            if validate is None:
                return self._record_worktree_registration(job_id, uid, current, ref, meta)
            if current is None:
                self.check_worktree_path(ref)
                # Empty repo distinguishes a read-only manual validation from Git add.
                attempt = uuid4().hex
                self.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, ?, '', ?)",
                                  (uid, ref, attempt))

        try:
            meta = validate(current)
            with self.worktree_write():
                self._resource_uid(job_id, generation)
                self._require_job_not_removing(job_id, uid)
                if attempt is not None and not self._release_worktree_registration(uid, ref, attempt):
                    raise JobWorktreeConflict(f"Резервация рабочей копии #{job_id} изменилась.")
                # An existing row already prevents other owners/removal. If it was
                # removed, moved or rebound during validation, never return it as reused.
                if self._job_worktree_slot(job_id, uid) != current:
                    raise JobWorktreeConflict("Регистрация рабочей копии изменилась; повтори проверку")
                if current is None:
                    self.require_resource_executor(uid, session)
                self._check_not_removing_path(ref)
                return self._record_worktree_registration(job_id, uid, current, ref, meta)
        except BaseException:
            if attempt is not None:
                try:
                    with self.worktree_write():
                        self._release_worktree_registration(uid, ref, attempt)
                except sqlite3.Error as exc:
                    raise JobWorktreeConflict(f"Не удалось снять резервацию регистрации {ref}; нужна ручная сверка.") from exc
            raise

    def _release_worktree_registration(self, uid: int, ref: str, attempt: str) -> bool:
        return self.conn.execute(
            "DELETE FROM job_worktree_reservations WHERE job_id = ? AND ref = ? AND repo = '' AND branch = ?",
            (uid, ref, attempt),
        ).rowcount == 1

    def _record_worktree_registration(self, job_id: int, uid: int, current: dict | None, ref: str,
                                      meta: dict | None) -> int:
        if current is not None:
            if meta is None or meta == current["meta"]:
                return current["id"]
            raise JobWorktreeConflict(f"У работы #{job_id} уже есть рабочая копия {current['ref']}")
        if not _worktree_metadata(ref, meta):
            raise JobWorktreeConflict("Для записи рабочей копии нужны абсолютные пути копии и репозитория и её ветка.")
        self.check_worktree_path(ref)
        return self._insert_job_resource(uid, "worktree", ref, meta)

    def add_job_resource(self, job_id: int, kind: str, ref: str, meta: dict | None = None, *,
                         expected: tuple[int, str] | None = None, session: str = "") -> int:
        """Запомнить, что создала работа. Повтор того же (kind, ref) — не дублируется."""
        if kind == "worktree":
            return self.register_job_worktree(job_id, ref, meta, expected=expected, session=session)
        if kind == "report":
            raise JobWorktreeConflict("Временный отчёт должен быть создан штатной командой job report-start.")

        from . import resource_inventory
        with resource_inventory.registration_guard(self, kind), self.worktree_write():
            uid = self._resource_uid(job_id, expected)
            self._require_job_not_removing(job_id, uid)
            if kind == "path":
                self._check_not_removing_path(ref)
                self.check_worktree_path(ref, removals_only=True)
            row = self.conn.execute(
                "SELECT id FROM job_resources WHERE job_id = ? AND kind = ? AND ref = ? AND removed_at = ''",
                (uid, kind, ref),
            ).fetchone()
            if row:
                return int(row["id"])
            self._require_resource_open(uid)
            self.require_resource_executor(uid, session)
            return self._record_job_resource(uid, kind, ref, meta)

    def _check_not_removing_path(self, ref: str) -> None:
        try:
            resource_paths.check_removing(self.conn, resource_paths.canonical(ref))
        except resource_paths.PathConflict as exc:
            raise JobWorktreeConflict(str(exc)) from exc

    def _require_resource_open(self, uid: int) -> None:
        row = self.conn.execute("SELECT status FROM jobs WHERE id=? AND workspace_id=?",
                                (uid, self.workspace_id)).fetchone()
        if row and row["status"] == "done":
            raise JobWorktreeConflict("Нельзя добавить ресурс завершённой работе")
        if not row or row["status"] != "active":
            raise JobWorktreeConflict("Новый ресурс можно добавить только активной работе")

    def _insert_job_resource(self, uid: int, kind: str, ref: str, meta: dict | None) -> int:
        self._require_resource_open(uid)
        return self._record_job_resource(uid, kind, ref, meta)

    def _record_job_resource(self, uid: int, kind: str, ref: str, meta: dict | None) -> int:
        cur = self.conn.execute(
            "INSERT INTO job_resources (workspace_id, job_id, kind, ref, meta, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (self.workspace_id, uid, kind, ref, json.dumps(meta or {}, ensure_ascii=False), _now()),
        )
        rid = int(cur.lastrowid)
        if meta and (meta.get("relation") == "owned" or (kind == "port" and set(meta) == {"name"})):
            from . import cleanup_proof
            cleanup_proof.record(self, uid, rid)
        return rid

    def _job_worktree_slot(self, job_id: int, uid: int, *, removal_attempt: str | None = None) -> dict | None:
        pending = self.conn.execute(
            "SELECT ref FROM job_worktree_reservations WHERE job_id = ?", (uid,),
        ).fetchone()
        if pending is not None:
            raise JobWorktreeConflict(f"У работы #{job_id} уже зарезервирована рабочая копия {pending['ref']}. "
                                      "Если создание прервалось, сначала проверь её состояние; новую не создавай.")
        rows = self.conn.execute(
            "SELECT * FROM job_resources WHERE job_id = ? AND kind = 'worktree' AND removed_at = '' ORDER BY id",
            (uid,),
        ).fetchall()
        if len(rows) > 1:
            ids = ", ".join(f"#{row['id']}" for row in rows)
            raise JobWorktreeConflict(f"У работы #{job_id} несколько записей рабочих копий ({ids}); "
                                      "нужна ручная сверка, ни одна не выбрана.")
        if not rows:
            return None
        row = rows[0]
        try:
            meta = json.loads(row["meta"])
        except ValueError:
            meta = None
        if row["workspace_id"] != self.workspace_id or not _worktree_metadata(row["ref"], meta):
            raise JobWorktreeConflict(f"Неоднозначная запись рабочей копии #{row['id']}; нужна ручная сверка.")
        self.check_worktree_path(row["ref"], resource_id=row["id"], removal_attempt=removal_attempt)
        return {"id": int(row["id"]), "job_id": job_id, "kind": "worktree", "ref": row["ref"],
                "meta": meta, "created_at": row["created_at"], "removed_at": row["removed_at"]}

    def job_worktree(self, job_id: int) -> dict | None:
        """Read the sole registered copy, or explicitly refuse a pending/ambiguous slot."""
        return self._job_worktree_slot(job_id, self._require_own_job(job_id))

    def worktree_reservation(self, uid: int):
        row = self.conn.execute("SELECT ref,repo,branch FROM job_worktree_reservations WHERE job_id=?", (uid,)).fetchone()
        return tuple(row) if row else None

    def checkout_receipt_key(self, uid: int) -> str:
        return self.workspace_meta_key(f"checkout.receipt.{uid}")

    def checkout_attempt(self, uid):
        return json.loads(self.get_workspace_meta(f"checkout.attempt.{uid}") or "null")

    def _settle_checkout(self, job_id, uid, pending, outcome):
        from .gitpolicy import checkout_outcome_locked
        attempt = self.checkout_attempt(uid)
        if attempt is None:
            return  # Legacy reservation: never guess which grant was used.
        if (attempt["target"] != list(pending)
                or self.resource_generation(job_id) != (uid, attempt["generation"])):
            raise JobWorktreeConflict("Попытка создания копии изменилась.")
        checkout_outcome_locked(self, job_id, attempt["grant"], outcome,
                                receipt_generation=attempt.get("receipt_generation"))
        self.conn.execute("DELETE FROM meta WHERE key=?", (self.workspace_meta_key(f"checkout.attempt.{uid}"),))

    def record_checkout_result(self, job: Job, pending: tuple, session: str, receipt: str | None) -> None:
        """Called by the creator after Git exits. None means Git proved no checkout was made."""
        with self.worktree_write():
            uid = self._resource_uid(job.id, (job.uid, job.lifecycle_token))
            self._require_resource_open(uid)
            self.require_resource_executor(uid, session)
            if self.worktree_reservation(uid) != pending or self.get_meta(self.checkout_receipt_key(uid)):
                raise JobWorktreeConflict("Резервация рабочей копии изменилась.")
            if receipt is None:
                try:
                    Path(pending[0]).lstat()
                except FileNotFoundError:
                    self.conn.execute("DELETE FROM job_worktree_reservations WHERE job_id=?", (uid,))
                    self._settle_checkout(job.id, uid, pending, "failed")
                else:
                    raise JobWorktreeConflict("Путь рабочей копии занят.")
            else:
                self.conn.execute("INSERT INTO meta(key,value) VALUES(?,?)", (self.checkout_receipt_key(uid), receipt))

    def previous_pr_tree(self, job: Job, ref: str) -> tuple[Job, dict]:
        from .job_transfer import require_idle_executor
        row = self.conn.execute(
            "SELECT j.num FROM jobs j JOIN job_resources r ON r.job_id=j.id AND r.workspace_id=j.workspace_id "
            "WHERE j.workspace_id=? AND j.status='done' AND r.kind='worktree' AND r.ref=? AND r.removed_at=''",
            (self.workspace_id, ref)).fetchone()
        old = self.get_job(row["num"]) if row else None
        current = self.get_job(job.id)
        if (not old or not current or current.uid != job.uid or current.prs != job.prs
                or not any(p in old.prs for p in current.prs) or old.task_key != current.task_key
                or (not old.task_key and old.feature_key != current.feature_key)):
            raise JobWorktreeConflict("Ветка уже открыта. Нет завершённой работы с этой копией и тем же PR.")
        if require_idle_executor(self, old):
            raise JobWorktreeConflict("У прежней работы есть незавершённые операции.")
        tree = self.job_worktree(old.id)
        if (not tree or tree["ref"] != ref or tree["meta"].get("relation") != "owned"
                or self.conn.execute("SELECT 1 FROM job_cleanup_reservations WHERE job_uid IN (?,?)",
                                     (old.uid, job.uid)).fetchone()):
            raise JobWorktreeConflict("Не подтверждены принадлежность копии или отсутствие уборки.")
        return old, tree

    def require_pr_head(self, job: Job, old: Job, remote: str, branch: str, head: str) -> None:
        from .checkout_pr import require_current
        require_current(self, job, old, remote, branch, head)

    def inherit_pr_tree(self, job: Job, previous: Job, tree: dict, pending, session: str, head, remote, resources) -> dict:
        with self.worktree_write():
            uid = self._resource_uid(job.id, (job.uid, job.lifecycle_token))
            self._require_resource_open(uid)
            self.require_resource_executor(uid, session)
            old, live = self.previous_pr_tree(job, tree["ref"])
            self.require_pr_head(job, old, remote, tree["meta"]["branch"], head)
            if (old.uid != previous.uid or old.lifecycle_token != previous.lifecycle_token or tree != live
                    or resources != self.job_resources(old.id)
                    or self.worktree_reservation(uid) != pending):
                raise JobWorktreeConflict("Состояние рабочей копии изменилось; повторите осмотр.")
            if pending:
                try:
                    Path(pending[0]).lstat()
                except FileNotFoundError:
                    pass
                else:
                    raise JobWorktreeConflict("Зарезервированный путь уже занят.")
                self.conn.execute("DELETE FROM job_worktree_reservations WHERE job_id=?", (uid,))
            if self.job_worktree(job.id):
                raise JobWorktreeConflict("У работы уже есть рабочая копия.")
            self.check_worktree_path(tree["meta"]["git_admin"], include_paths=True)
            self.conn.execute("UPDATE job_resources SET removed_at=? WHERE id=?", (_now(), tree["id"]))
            self.check_worktree_path(tree["ref"], include_paths=True)
            meta = {**tree["meta"], "origin_uid": tree["meta"].get("origin_uid", old.uid),
                    "previous_jobs": [*tree["meta"].get("previous_jobs", []), old.uid]}
            rid = self._insert_job_resource(uid, "worktree", tree["ref"], meta)
            self._insert_job_record(job.id, f"Повторно использована копия работы №{old.id}: {tree['ref']}")
            return {**tree, "meta": meta, "id": rid, "job_id": job.id, "created": False}

    def reserve_job_worktree(self, job_id: int, uid: int, ref: str, repo: str, branch: str,
                             lifecycle_token: str | None = None, *, session: str = "", head: str = "",
                             grant_id: int | None = None, nodes=None) -> dict | None:
        """Commit a reservation before Git; an existing completed slot is returned without changes."""
        from contextlib import nullcontext
        if grant_id is not None and not self.conn.in_transaction:
            raise JobWorktreeConflict("Нужна транзакция расходования допуска.")
        with self.worktree_write() if grant_id is None else nullcontext():
            expected = (uid, lifecycle_token) if lifecycle_token is not None else None
            if uid != self._resource_uid(job_id, expected):
                raise JobWorktreeConflict(f"Работа #{job_id} изменилась; повтори проверку.")
            current = self._job_worktree_slot(job_id, uid)
            if current is not None:
                if grant_id is not None:
                    raise JobWorktreeConflict("Копия уже создана, допуск не израсходован.")
                return current
            self._require_resource_open(uid)
            self.require_resource_executor(uid, session)
            if not _worktree_metadata(ref, {"repo": repo, "branch": branch}):
                raise JobWorktreeConflict("Для резервации рабочей копии нужны абсолютные пути и ветка.")
            self._check_not_removing_path(ref)
            self.check_worktree_path(ref)
            self.conn.execute("INSERT INTO job_worktree_reservations VALUES (?, ?, ?, ?)", (uid, ref, repo, branch))
            if head:
                attempt = dict(id=uuid4().hex, generation=lifecycle_token, target=[ref, repo, branch],
                               head=head, grant=grant_id, nodes=nodes)
                self.conn.execute("INSERT INTO meta(key,value) VALUES (?,?)",
                                  (self.workspace_meta_key(f"checkout.attempt.{uid}"), json.dumps(attempt)))
            self.conn.execute("DELETE FROM meta WHERE key=?", (self.checkout_receipt_key(uid),))
        return None

    def finish_job_worktree(self, job_id: int, uid: int, ref: str, repo: str, branch: str, *,
                            identity_meta: dict, note: str, lifecycle_token: str | None = None,
                            session: str = "", receipt: str | None = None) -> int:
        """Replace the committed reservation, resource and journal atomically; on failure keep the reservation."""
        with self.worktree_write():
            expected = (uid, lifecycle_token) if lifecycle_token is not None else None
            if uid != self._resource_uid(job_id, expected):
                raise JobWorktreeConflict(f"Работа #{job_id} изменилась; повтори проверку.")
            self._check_not_removing_path(ref)
            self.require_resource_executor(uid, session)
            self.check_worktree_path(ref, reservation_uid=uid)
            if (self.get_meta(self.checkout_receipt_key(uid)) != receipt
                    or (self.checkout_attempt(uid) is not None and not receipt)):
                raise JobWorktreeConflict("Подтверждение Git изменилось.")
            self.conn.execute("DELETE FROM meta WHERE key=?", (self.checkout_receipt_key(uid),))
            removed = self.conn.execute(
                "DELETE FROM job_worktree_reservations WHERE job_id = ? AND ref = ? AND repo = ? AND branch = ?",
                (uid, ref, repo, branch),
            )
            if removed.rowcount != 1:
                raise JobWorktreeConflict(f"Резервация рабочей копии #{job_id} изменилась.")
            # An exact Git reservation predates publication, possibly even the
            # status guard. Never strand it or consume a manual validation slot.
            if not _worktree_metadata(ref, {"repo": repo, "branch": branch}):
                raise JobWorktreeConflict("Некорректная резервация рабочей копии")
            rid = self._record_job_resource(uid, "worktree", ref,
                                            {**identity_meta, "repo": repo, "branch": branch, "relation": "owned"})
            self._insert_job_record(job_id, note)
            self._settle_checkout(job_id, uid, (ref, repo, branch), "success")
        return rid

    def job_resources(self, job_id: int, *, include_removed: bool = False) -> list[dict]:
        uid = self.job_uid(job_id)
        if uid is None:
            return []
        sql = "SELECT * FROM job_resources WHERE job_id = ? AND workspace_id = ?"
        if not include_removed:
            sql += " AND removed_at = ''"
        rows = self.conn.execute(sql + " ORDER BY id", (uid, self.workspace_id)).fetchall()
        return [{"id": int(r["id"]), "job_id": job_id, "kind": r["kind"], "ref": r["ref"],
                 "meta": json.loads(r["meta"] or "{}"), "created_at": r["created_at"],
                 "removed_at": r["removed_at"]} for r in rows]

    def rebind_job_worktree(self, job_id: int, resource: dict, branch: str, *, worktrees: list[dict],
                            note: str, pr_link: PRRef | None = None,
                            pr_project: str = "", pr_repo: str = "") -> bool:
        """Commit the change and note under the caller's short-lived Git guard; never wait for SQLite."""
        from .job_access import require_write
        if self.conn.in_transaction:
            raise sqlite3.ProgrammingError("Перепривязка требует отдельной транзакции")
        after = json.dumps({**resource["meta"], "branch": branch}, ensure_ascii=False)
        timeout = int(self.conn.execute("PRAGMA busy_timeout").fetchone()[0])
        self.conn.execute("PRAGMA busy_timeout = 0")
        try:
            with self.worktree_write():
                require_write(self, job_id)
                row = self.conn.execute(
                    "SELECT id FROM jobs WHERE num = ? AND workspace_id = ? AND status = 'active'",
                    (job_id, self.workspace_id),
                ).fetchone()
                if row is None or worktrees != [resource] or resource["meta"].get("branch") == branch:
                    return False
                uid = row["id"]
                if self._job_worktree_slot(job_id, uid) != resource:
                    return False
                if pr_link is not None:
                    links = self.conn.execute(
                        "SELECT project, repo, pr_id FROM job_prs WHERE job_id = ? AND pr_id = ?"
                        " AND (? = '' OR project = ?) AND (? = '' OR repo = ?)",
                        (uid, pr_link[2], pr_project, pr_project, pr_repo, pr_repo),
                    ).fetchall()
                    if [tuple(link) for link in links] != [pr_link]:
                        return False
                cur = self.conn.execute(
                    "UPDATE job_resources SET meta = ? WHERE id = ? AND job_id = ? AND workspace_id = ? "
                    "AND kind = 'worktree' AND ref = ? AND removed_at = ''",
                    (after, resource["id"], uid, self.workspace_id, resource["ref"]),
                )
                if cur.rowcount != 1:
                    raise sqlite3.IntegrityError("Запись рабочей копии не обновлена")
                from . import cleanup_proof
                cleanup_proof.record(self, uid, resource["id"])
                self._insert_job_record(job_id, note)
        finally:
            self.conn.execute(f"PRAGMA busy_timeout = {timeout}")
        return True

    def mark_job_resource_removed(self, resource_id: int) -> None:
        self.conn.execute("UPDATE job_resources SET removed_at = ? WHERE id = ?", (_now(), resource_id))
        self.conn.commit()

    def all_open_job_resources(self) -> list[dict]:
        """Неубранные ресурсы всех работ воркспейса — для подсказки, что чистить при нехватке места."""
        rows = self.conn.execute(
            "SELECT r.*, j.status AS job_status, j.num AS job_num FROM job_resources r"
            " JOIN jobs j ON j.id = r.job_id"
            " WHERE r.workspace_id = ? AND r.removed_at = '' ORDER BY j.num, r.id",
            (self.workspace_id,),
        ).fetchall()
        return [{"id": int(r["id"]), "job_id": int(r["job_num"]), "kind": r["kind"], "ref": r["ref"],
                 "job_status": r["job_status"]} for r in rows]

    @staticmethod
    def _job_record(r: sqlite3.Row, num: int) -> JobRecord:
        return JobRecord(id=r["id"], job_id=num, kind=r["kind"], text=r["text"],
                         event_id=r["event_id"], resolves_id=r["resolves_id"], supersedes_id=r["supersedes_id"],
                         status=r["status"], ts=r["ts"], branch=r["branch"] or "",
                         commit=r["commit_sha"] or "", suite_id=r["suite_id"])

    def _job_records(self, uid: int, num: int) -> list[JobRecord]:
        rows = self.conn.execute("SELECT * FROM job_records WHERE job_id = ? ORDER BY id", (uid,))
        return [self._job_record(r, num) for r in rows]

    def _job_prs(self, job_id: int) -> list[JobPRLink]:
        rows = self.conn.execute(
            "SELECT pr_id, project, repo FROM job_prs WHERE job_id = ? ORDER BY pr_id",
            (job_id,),
        ).fetchall()
        return [JobPRLink(pr_id=r["pr_id"], project=r["project"], repo=r["repo"]) for r in rows]

    def _job_from_row(self, row, *, with_records: bool, prs=None) -> Job:
        keys = row.keys()
        job = Job(id=row["num"], uid=row["id"], task_key=row["task_key"], title=row["title"],
                  status=row["status"], created_at=row["created_at"], updated_at=row["updated_at"],
                  lifecycle_token=row["lifecycle_token"],
                  assigned_session=row["assigned_session"] or "", assigned_key=row["assigned_key"] or "",
                  closing_session=row["closing_session"] or "",
                  feature_id=row["feature_id"] if "feature_id" in keys else None,
                  feature_key=(row["feature_key"] or "") if "feature_key" in keys else "")
        job.prs = self._job_prs(job.uid) if prs is None else prs
        if with_records:
            job.records = self._job_records(job.uid, job.id)
        return job

    _JOB_COLUMNS = (
        "j.id, j.num, j.task_key, j.title, j.status, j.created_at, j.updated_at, j.feature_id,"
        " j.lifecycle_token, f.key AS feature_key, a.object_key AS assigned_key,"
        " CASE WHEN a.lifecycle_token=j.lifecycle_token THEN a.session END AS assigned_session,"
        " CASE WHEN j.status='done' AND a.lifecycle_token=j.previous_lifecycle_token THEN a.session END AS closing_session"
    )
    _JOB_FEATURE_JOIN = (" LEFT JOIN local_features f ON f.id = j.feature_id"
                         " LEFT JOIN job_assignments a ON a.job_id=j.id")

    def _job_header(self, job_id: int):
        return self.conn.execute(
            f"SELECT {self._JOB_COLUMNS} FROM jobs j{self._JOB_FEATURE_JOIN}"
            " WHERE j.num = ? AND j.workspace_id = ?",
            (job_id, self.workspace_id),
        ).fetchone()

    def job_assignment_state(self, job_id: int, uid: int) -> tuple[str, str, str, str] | None:
        """Scoped state for validating a linked record, without loading PRs or the journal."""
        row = self._job_header(job_id)
        if row is None or row["id"] != uid:
            return None
        return (row["lifecycle_token"], row["status"], row["assigned_key"] or "", row["assigned_session"] or "")

    def get_job(self, job_id: int) -> Job | None:
        row = self._job_header(job_id)
        return self._job_from_row(row, with_records=True) if row else None

    def jobs_count(self, workspace_id: int | None = None) -> int:
        """Сколько работ в контуре — одним COUNT, без материализации самих работ.

        Нужен ровно для счётчика в списке воркспейсов: раньше там звали ``list_jobs()``
        по каждому контуру, а он тянет работы вместе с их записями — на каждое обновление
        дашборда (раз в несколько секунд) это лишняя выборка всего журнала всех контуров.
        """
        row = self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE workspace_id = ?",
            (workspace_id if workspace_id is not None else self.workspace_id,),
        ).fetchone()
        return int(row[0])

    def jobs_on(self, day: str, tz=None) -> list[dict]:
        """Работы с записями за день ``day`` (YYYY-MM-DD) — по МЕСТНОМУ времени, не по UTC.

        Записи хранятся в UTC: ночная работа в UTC+7 по ``ts[:10]`` уезжала бы на вчера.
        ``tz`` — пояс дня (по умолчанию пояс компьютера). → [{id, task_key, status, title,
        summary (последний итог работы), today: ["ЧЧ:ММ [kind] текст", …]}].
        """
        from .dates import _to_dt

        zone = tz or datetime.now().astimezone().tzinfo
        out: list[dict] = []
        for job in self.list_jobs():
            today: list[str] = []
            for rec in job.records:
                ts = _to_dt(rec.ts)
                if ts is None:
                    continue
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                local = ts.astimezone(zone)
                if local.date().isoformat() == day:
                    today.append(f"{local:%H:%M} [{rec.kind}] {rec.text}")
            if today:
                summary = [r.text for r in job.records if r.kind == "summary"]
                out.append({"id": job.id, "task_key": job.task_key, "status": job.status, "title": job.title,
                            "anchor": getattr(job, "anchor", "") or job.task_key,
                            "summary": summary[-1] if summary else "", "today": today})
        return out

    def _job_rows(self, *, task_key: str | None = None, pr_id: int | None = None,
                  status: str | None = None, project: str | None = None,
                  repo: str | None = None, feature_id: int | None = None):
        sql = f"SELECT DISTINCT {self._JOB_COLUMNS} FROM jobs j{self._JOB_FEATURE_JOIN}"
        params: list = []
        if pr_id is not None:
            join = " JOIN job_prs p ON p.job_id = j.id AND p.pr_id = ?"
            params.append(pr_id)
            if project:
                join += " AND p.project = ?"
                params.append(project)
            if repo:
                join += " AND p.repo = ?"
                params.append(repo)
            sql += join
        conds: list[str] = ["j.workspace_id = ?"]
        params.append(self.workspace_id)
        if task_key is not None:
            conds.append("j.task_key = ?"); params.append(task_key)
        if feature_id is not None:
            conds.append("j.feature_id = ?"); params.append(feature_id)
        if status is not None:
            conds.append("j.status = ?"); params.append(status)
        sql += " WHERE " + " AND ".join(conds)
        sql += " ORDER BY j.updated_at DESC, j.id DESC"
        return self.conn.execute(sql, params).fetchall()

    def list_jobs(self, *, task_key: str | None = None, pr_id: int | None = None,
                  status: str | None = None, project: str | None = None,
                  repo: str | None = None, feature_id: int | None = None) -> list[Job]:
        rows = self._job_rows(task_key=task_key, pr_id=pr_id, status=status, project=project,
                              repo=repo, feature_id=feature_id)
        return [self._job_from_row(r, with_records=True) for r in rows]

    def job_briefs(self, **filters):
        rows = self._job_rows(**filters)
        result = []
        for offset in range(0, len(rows), 500):
            batch = rows[offset:offset + 500]
            ids = [r["id"] for r in batch]
            holes = ",".join("?" * len(ids))
            links = {uid: [] for uid in ids}
            for uid, number, project, repo in self.conn.execute(
                    f"SELECT job_id, pr_id, project, repo FROM job_prs WHERE job_id IN ({holes}) ORDER BY pr_id", ids):
                links[uid].append(JobPRLink(pr_id=number, project=project, repo=repo))
            briefs = {}
            for row in batch:
                job = self._job_from_row(row, with_records=False, prs=links[row["id"]])
                data = job.model_dump(exclude={"records"})
                data.update(records_count=0, last=None)
                briefs[job.uid] = data
                result.append(data)
            for uid, count, kind, ts, text, summary in self.conn.execute(
                    "SELECT j.job_id, j.n, r.kind, r.ts, r.text, s.text FROM "
                    "(SELECT job_id, count(*) AS n, max(id) AS last_id,"
                    " max(CASE WHEN kind='summary' THEN id END) AS summary_id FROM job_records"
                    f" WHERE job_id IN ({holes}) GROUP BY job_id) j"
                    " JOIN job_records r ON r.id=j.last_id"
                    " LEFT JOIN job_records s ON s.id=j.summary_id AND s.id!=j.last_id", ids):
                data = briefs[uid]
                data.update(records_count=count, last=dict(kind=kind, ts=ts, text=text[:300]))
                if summary is not None:
                    data["summary"] = summary[:300]
        return result

    def jobs_for_task(self, task_key: str) -> list[Job]:
        return self.list_jobs(task_key=task_key)

    def jobs_for_pr(self, pr_id: int, project: str = "", repo: str = "") -> list[Job]:
        return self.list_jobs(pr_id=pr_id, project=project or None, repo=repo or None)

