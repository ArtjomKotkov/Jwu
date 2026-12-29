"""Сервисный слой: связывает клиентов провайдера и SQLite-память.

CLI обращается только сюда. Здесь же — локальная доводка «упоминаний» и оркестрация sync.

У контура ОДИН провайдер задач и PR (см. ``Workspace.provider``), поэтому сервис держит
две ссылки — ``tasks_client`` и ``pr_client``, — а не по клиенту на каждую систему:

- ``jira``   → JiraClient (+Support) и BitbucketClient (+Jenkins);
- ``github`` → один GitHubClient в обеих ролях (Issues, PR, Actions);
- ``local``  → оба None: работы и фичи живут в памяти jwu и сети не требуют.

Свойства ``jira``/``bitbucket``/``github`` отвечают «а это клиент такого-то типа?» —
через них внешний код (CLI, MCP) проверяет, что доступно в текущем контуре.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import tempfile
from datetime import datetime, timedelta, timezone
import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import SplitResult, urlsplit
from uuid import uuid4

from .bitbucket import BitbucketClient, client_from_config as _bitbucket_client
from .config import (
    Config,
    github_token,
    jenkins_auth,
    jira_login,
    jira_proxy_basic,
    jira_token,
    load_config,
    support_enabled,
    support_login,
    support_proxy_basic,
    support_token,
)
from .github import GitHubClient
from .jenkins import JenkinsClient, JenkinsError, QueueRef, parse_build_url
from . import diffmap, notify
from . import thresholds as thresholds_mod
from .jira import JiraClient, build_create_fields, check_create_fields
from .models import (
    PR_TASK_STATES, PRAttachment, PRTask, check_task_text, pr_note_key,
    AUTOTEST_STATES,
    Attachment,
    Autotests,
    DOWNLOADABLE_ATTACH_KINDS,
    BuildReport,
    BuildStatus,
    Delta,
    github_task_from_pr,
    Issue,
    job_description_text,
    Job,
    LocalFeature,
    Mention,
    Note,
    PR,
    PRComment,
    TestCaseFailure,
    Workspace,
    WorkspacePath,
    WorkspaceRule,
)
from .store import Store
from . import attachments

# Маркер «ещё не вычисляли» для лениво создаваемых полей сервиса.
_UNSET = object()

_UNSAFE_NAME_RE = re.compile(r"[^\w.\- ]+", re.UNICODE)
# Ключ Jira-задачи в имени ветки/заголовке PR (напр. PROJ-123 / ABC-4567).
_PR_TASK_KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-[0-9]+)\b")
# project/repo/id из URL PR Bitbucket (для статусов сборок по dev-панели задачи).
_BITBUCKET_PR_URL_RE = re.compile(r"/projects/([^/]+)/repos/([^/]+)/pull-requests/(\d+)")
# То же для GitHub: https://github.com/owner/repo/pull/42
_GITHUB_PR_URL_RE = re.compile(r"github[^/]*/([^/]+)/([^/]+)/pull/(\d+)")
# Алиасы «ключ из ветки PR → канонический ключ задачи в Jira» — лежат одним JSON
# в meta под этим ключом. Нужны, когда Jira слила старую задачу в новый ключ
# (PR ссылается на старый, а snapshot пишется под канонический).
_PR_TASK_ALIAS_META = "pr_task_aliases"


def _load_pr_task_aliases(store: Store) -> dict[str, str]:
    raw = store.get_workspace_meta(_PR_TASK_ALIAS_META)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _jira_like_client(
    base_url: str,
    *,
    token: str | None = None,
    login: tuple[str, str] | None = None,
    proxy_basic: tuple[str, str] | None = None,
) -> JiraClient:
    """Собрать клиента Jira-подобного инстанса (Jira / Support) по кредам.

    ``login`` задан → сессионная авторизация за nginx Basic-гейтом (``proxy_basic``);
    иначе — обычный PAT через ``Authorization: Bearer``. При session_login сетевой
    логин происходит уже здесь (в конструкторе JiraClient).
    """
    if login is not None:
        return JiraClient(base_url, proxy_basic=proxy_basic, session_login=login)
    return JiraClient(base_url, token or "")


def _worklog_error(source: str, exc: Exception) -> str:
    status = getattr(exc, "status_code", None)
    reason = f"HTTP {status}" if isinstance(status, int) else type(exc).__name__
    return f"{source}: не удалось сверить ворклоги ({reason})."


def _build_support_client(cfg: Config) -> JiraClient:
    """Клиент Support по его СВОИМ кредам (сессия за гейтом либо PAT). Может кинуть
    JiraError на логине — вызывается лениво, поэтому падение Support не рушит Jira."""
    slogin = support_login(cfg)
    if slogin is not None:
        return _jira_like_client(
            cfg.support.base_url, login=slogin, proxy_basic=support_proxy_basic(cfg)
        )
    return _jira_like_client(cfg.support.base_url, token=support_token(cfg))


# Слова короче этого в поиск дублей не идут: предлоги и «для»/«при» только зашумляют.
_MIN_SEARCH_WORD = 4
_SEARCH_WORD_RE = re.compile(r"\w{%d,}" % _MIN_SEARCH_WORD, re.UNICODE)


def _text_search_terms(summary: str, *, limit: int = 3) -> list[str]:
    """Значимые слова summary для JQL ``text ~ …``, от самых длинных к коротким.

    Спецсимволы Lucene (кавычки, дефисы, скобки) в запрос не попадают вовсе: они меняют
    смысл запроса (ведущий дефис — это NOT) и ломают синтаксис. Берём только слова,
    длинные вперёд: именно они различают задачи, а короткие («для», «при») зашумляют.

    Список, а не строка, потому что слова надо соединять через AND: ``text ~ "a b"``
    в Jira — поиск ФРАЗЫ, и на реальных заголовках он не находит ничего.
    """
    words = _SEARCH_WORD_RE.findall(summary or "")
    uniq = list(dict.fromkeys(words))
    uniq.sort(key=len, reverse=True)
    return uniq[:limit]


def _safe_filename(name: str) -> str:
    """Обезвредить имя файла под запись на диск: убрать пути и спецсимволы."""
    name = (name or "").replace("\\", "/").split("/")[-1].strip()
    name = _UNSAFE_NAME_RE.sub("_", name)
    name = name[:120].encode("utf-8")[:220].decode("utf-8", "ignore")
    return "" if name in (".", "..") else name


# токены секций в sync_runs.views (для last_sync по вкладке)
SECTION_TOKEN = {
    "mine": "mine",
    "mentions": "mentions",
    "prs_mine": "prs:mine",
    "prs_review": "prs:review",
}


@dataclass
class SyncResult:
    run_id: int
    counts: dict[str, int]
    deltas: list[Delta]
    # Упоминания, впервые увиденные в этом синке: они не дельты (см. collect_mentions),
    # но уведомить о них надо так же, как о конфликте.
    new_mentions: list[Mention] = field(default_factory=list)
    notified: bool = False  # ушло ли уведомление после этого синка
    failed_sections: list[str] = field(default_factory=list)


@dataclass
class PRDetail:
    pr: PR
    comments: list[PRComment] = field(default_factory=list)
    commits: list[dict] = field(default_factory=list)
    # Заметки-контекст: по ключу PR и по ключу его задачи (из ветки/заголовка).
    notes: list[Note] = field(default_factory=list)
    task_key: str = ""
    pages: dict[str, dict] = field(default_factory=dict)


# Дельты, которые в кратком режиме не требуют действия: исчезновение из выборки —
# информационное, а апрувы/коммиты/комменты на ЧУЖИХ PR (где я ревьювер) — не моя работа.
_BRIEF_DROP_KINDS = {"gone", "pr_gone"}
_BRIEF_DROP_ON_REVIEW_PRS = {"reviewer_approved", "new_pr_commit", "new_pr_comment", "reviewer_needs_work"}


MENTION_MAX_AGE_DAYS = 14   # упоминание старше — уже не «ответить», даже если нашлось впервые


def _marks_pr(fn):
    """После удачной записи в PR (коммент, ревью, задача, правка) — пометить его для доски."""
    import functools

    @functools.wraps(fn)
    def wrapper(self, project, repo, pr_id, *args, **kwargs):
        result = fn(self, project, repo, pr_id, *args, **kwargs)
        if isinstance(result, dict) and (result.get("dry_run") or result.get("unchanged")):
            return result
        if self.store is not None:
            try:
                from . import todo

                default_project, default_repo = self.default_pr_ref()
                todo.mark_dirty(self.store, pr=(project or default_project, repo or default_repo, pr_id))
            except Exception:  # noqa: BLE001 — пометка для доски не повод ронять запись
                pass
        return result

    return wrapper


def _split_by_age(mentions: list[Mention], days: int, now: datetime | None = None) -> tuple[list, list]:
    from .dates import _to_dt

    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=days)
    fresh, old = [], []
    for m in mentions:
        ts = _to_dt(m.created)
        if ts is not None and ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        (old if ts is not None and ts < cutoff else fresh).append(m)
    return fresh, old


def _brief_dashboard(d: "DashboardData", user: str, *, mention_days: int) -> "DashboardData":
    """Отфильтровать данные дашборда до «требует действия» (см. collect_day_context)."""
    from datetime import timedelta, timezone

    mine_keys = {f"{p.project}/{p.repository}#{p.id}" for p in d.prs_mine}
    review_keys = {f"{p.project}/{p.repository}#{p.id}" for p in d.prs_review} - mine_keys
    deltas = [
        x for x in d.deltas
        if x.kind not in _BRIEF_DROP_KINDS
        and not (x.key in review_keys and x.kind in _BRIEF_DROP_ON_REVIEW_PRS)
    ]
    # PR на ревью: только те, где мой отзыв ещё не дан (или я поставил needs work и
    # жду доработку — это тоже моё)
    login = (user or "").casefold()

    def waits_for_me(pr: PR) -> bool:
        for r in pr.reviewers:
            if (r.name or "").casefold() == login:
                return (r.status or "UNAPPROVED") != "APPROVED"
        return True  # меня нет в списке ревьюверов, но PR в моей выборке — покажем

    prs_review = [p for p in d.prs_review if waits_for_me(p)]
    cutoff = datetime.now(timezone.utc) - timedelta(days=mention_days)
    mentions = []
    for m in d.mentions:
        if m.seen:
            continue
        try:
            created = datetime.fromisoformat((m.created or "").replace("Z", "+00:00"))
            if created.tzinfo is None:
                created = created.replace(tzinfo=timezone.utc)
        except ValueError:
            created = None
        if created is not None and created < cutoff:
            continue
        mentions.append(m)
    return dataclasses.replace(d, deltas=deltas, prs_review=prs_review, mentions=mentions)


@dataclass
class DayContext:
    """Расширенный контекст дня для анализа Claude Code (после фулл-синка)."""

    user: str = ""
    me_display: str = ""  # отображаемое имя (по нему отличают «на мне» от «не на мне»)
    synced_at: str | None = None
    deltas: list[Delta] = field(default_factory=list)
    mine: list[Issue] = field(default_factory=list)
    prs_mine: list[PR] = field(default_factory=list)
    prs_review: list[PR] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)
    # pr_id -> комменты (только для flagged PR: конфликт / NEEDS_WORK)
    pr_comments: dict[int, list[PRComment]] = field(default_factory=dict)
    brief: bool = False  # контекст отфильтрован до «требует действия»
    # Пороги «давно» этого контура и что по ним застряло (см. core.thresholds).
    thresholds: dict[str, int] = field(default_factory=dict)
    stuck: list[dict] = field(default_factory=list)
    # Закреплённые status-заметки по ключам задач и PR («почему висит»).
    status_notes: dict[str, str] = field(default_factory=dict)
    # brief: дельты показаны начиная с этого момента (прошлый анализ; первый — сутки назад)
    deltas_since: str = ""


@dataclass
class DashboardData:
    """Агрегированный снимок для дашборда (собирается из памяти, без сети)."""

    user: str = ""           # Jira-логин (name)
    display_name: str = ""   # человекочитаемое имя из /myself
    email: str = ""          # почта из /myself
    # время последнего синка по секциям: mine | mentions | prs_mine | prs_review
    last_sync: dict[str, str | None] = field(default_factory=dict)
    deltas: list[Delta] = field(default_factory=list)
    mine: list[Issue] = field(default_factory=list)
    mentions: list[Mention] = field(default_factory=list)
    prs_mine: list[PR] = field(default_factory=list)
    prs_review: list[PR] = field(default_factory=list)
    jobs: list[Job] = field(default_factory=list)
    # Контекст воркспейса: сам воркспейс, его папки и локальные фичи. Флаги интеграций
    # продублированы отдельно, чтобы TUI мог решать про видимость вкладок без workspace.
    workspace: Workspace | None = None
    # Все воркспейсы (со счётчиком работ) — вкладка «Workspace» управляет ими,
    # поэтому список нужен прямо в снимке, а не отдельным колбэком.
    workspaces: list[Workspace] = field(default_factory=list)
    paths: list[WorkspacePath] = field(default_factory=list)
    features: list[LocalFeature] = field(default_factory=list)
    rules: list[WorkspaceRule] = field(default_factory=list)
    # SSH-стенды контура: (SshServer, есть ли пароль) — секция в шапке «Структуры».
    ssh_servers: list = field(default_factory=list)
    # Провайдер контура: им TUI решает, какие вкладки показывать (см. tasks_enabled/prs_enabled).
    provider: str = "jira"
    bitbucket_enabled: bool = True
    # Куда и под кем мы залогинены — это должно быть видно в футере дашборда, чтобы
    # после смены контура нельзя было спутать рабочую Jira с личным GitHub.
    env_label: str = ""      # «PROJ @ jira.example.com» / «demo @ github.com»
    web_base: str = ""       # хост для ссылок на задачи (Jira base_url либо github web_url)
    owner: str = ""          # owner GitHub — нужен, чтобы собрать ссылку по ключу repo#42
    # key задачи → её последний известный статус и текущий assignee;
    # для колонок «Назначен» / «Статус» в PR-таблицах.
    task_status: dict[str, str] = field(default_factory=dict)
    task_assignee: dict[str, str] = field(default_factory=dict)
    # Закреплённые status-заметки по ключам задач и PR — колонка «почему висит».
    status_notes: dict[str, str] = field(default_factory=dict)

    @property
    def tasks_enabled(self) -> bool:
        """Есть ли откуда брать задачи (вкладки «Мои» и «Упоминания»)."""
        return self.provider in ("jira", "github")

    @property
    def prs_enabled(self) -> bool:
        """Есть ли откуда брать PR (вкладки «Мои PR» и «На ревью»)."""
        return self.provider == "github" or (
            self.provider == "jira" and self.bitbucket_enabled
        )

    @property
    def jira_enabled(self) -> bool:
        return self.provider == "jira"

    @property
    def github_enabled(self) -> bool:
        return self.provider == "github"

    def to_json_dict(self) -> dict:
        return {
            "user": self.user,
            "display_name": self.display_name,
            "email": self.email,
            "workspace": self.workspace.model_dump() if self.workspace else None,
            "workspaces": [w.model_dump() for w in self.workspaces],
            "paths": [p.model_dump() for p in self.paths],
            "features": [f.model_dump() for f in self.features],
            "rules": [r.model_dump() for r in self.rules],
            "provider": self.provider,
            "env_label": self.env_label,
            "web_base": self.web_base,
            "owner": self.owner,
            "jira_enabled": self.jira_enabled,
            "github_enabled": self.github_enabled,
            "bitbucket_enabled": self.bitbucket_enabled,
            "last_sync": self.last_sync,
            "deltas": [d.model_dump() for d in self.deltas],
            "mine": [i.model_dump() for i in self.mine],
            "mentions": [m.model_dump() for m in self.mentions],
            "prs_mine": [p.model_dump() for p in self.prs_mine],
            "prs_review": [p.model_dump() for p in self.prs_review],
            "jobs": [j.model_dump() for j in self.jobs],
            "task_status": self.task_status,
            "task_assignee": self.task_assignee,
        }


# ключ персистентного кэша личности пользователя в Store.meta
_IDENTITY_META = "identity"


def _read_identity(store: Store) -> dict:
    """Кэш личности (user/display_name/email + отпечаток кредов) из памяти."""
    raw = store.get_workspace_meta(_IDENTITY_META)
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001 — битый кэш не критичен
        return {}


def _environment(store: Store, ws: Workspace | None) -> dict:
    """Куда смотрит контур: подпись окружения, хост для ссылок и owner (для GitHub).

    Читается из настроек воркспейса, а не из глобального конфига: дашборд переключают
    между контурами прямо на ходу, и «где мы сейчас» обязано меняться вместе с ними.
    """
    if ws is None or ws.provider == "local":
        return {"env_label": "локальный контур" if ws is not None else "", }
    from urllib.parse import urlparse

    from .workspaces import config_for_workspace

    try:
        cfg = config_for_workspace(store, ws)
    except Exception:  # noqa: BLE001 — подпись окружения не стоит падения дашборда
        return {}
    if ws.provider == "github":
        host = urlparse(cfg.github.web_url).netloc or cfg.github.web_url
        repos = cfg.github.repo_list
        what = repos[0] if len(repos) == 1 else (cfg.github.owner or "")
        return {
            "env_label": f"{what} @ {host}".strip(" @"),
            "web_base": cfg.github.web_url,
            "owner": cfg.github.owner,
        }
    host = urlparse(cfg.jira.base_url).netloc or cfg.jira.base_url
    return {
        "env_label": f"{cfg.jira.project} @ {host}".strip(" @"),
        "web_base": cfg.jira.base_url,
    }


def _ssh_servers(store: Store) -> list:
    from . import ssh as ssh_mod

    wid = store.workspace_id
    return [(s, ssh_mod.has_password(store, wid, s.name)) for s in ssh_mod.list_servers(store, wid)]


def dashboard_from_memory(store: Store, user: str = "") -> DashboardData:
    """Собрать дашборд из памяти (свежайшие снапшоты по сущностям). Сеть/токены не нужны.

    Личность (имя/почта) берётся из персистентного кэша — поэтому показывается сразу
    после перезапуска, до первого синка.
    """
    ident = _read_identity(store)
    ws = store.get_workspace(store.workspace_id)
    # Список всех контуров со счётчиком работ — для вкладки управления воркспейсами.
    # Считаем COUNT'ом по чужим контурам: снимок собирается на каждом обновлении дашборда,
    # и вычитывать ради одной цифры весь журнал работ соседнего проекта незачем. Скоуп
    # store при этом не трогаем — дальше он читает данные текущего воркспейса.
    all_workspaces = store.list_workspaces()
    for item in all_workspaces:
        item.jobs_count = store.jobs_count(item.id)
    # Все известные задачи по ключу → статус (для колонки «Статус задачи» в PR-таблицах).
    # Берём из всех вью разом, чтобы статус был и для PR с чужой задачей (review).
    all_issues = store.latest_issues(None)
    task_status = {i.key: i.status for i in all_issues if i.key}
    task_assignee = {i.key: i.assignee for i in all_issues if i.key}
    # Алиасы из ключей в ветках PR → канонические ключи Jira (см. _snapshot_pr_tasks):
    # дублируем статус/assignee, чтобы lookup по pr_task_key(pr) сработал.
    for branch_key, canonical_key in _load_pr_task_aliases(store).items():
        if canonical_key in task_status and branch_key not in task_status:
            task_status[branch_key] = task_status[canonical_key]
        if canonical_key in task_assignee and branch_key not in task_assignee:
            task_assignee[branch_key] = task_assignee[canonical_key]
    mine = store.latest_issues("mine")
    prs_mine = store.latest_prs("mine")
    prs_review = store.latest_prs("review")
    store.attach_ci_history(prs_mine + prs_review)
    note_keys = [i.key for i in mine] + [pr_note_key(p.project, p.repository, p.id)
                                         for p in prs_mine + prs_review]
    status_notes = {k: v for k, v in store.status_notes(note_keys).items() if v}
    return DashboardData(
        user=user or ident.get("user", ""),
        display_name=ident.get("display_name", ""),
        email=ident.get("email", ""),
        last_sync={
            section: store.last_sync_at(token) for section, token in SECTION_TOKEN.items()
        },
        deltas=store.pending_changes(),  # накопленные изменения (до явного закрытия)
        mine=mine,
        mentions=store.list_mentions(),
        prs_mine=prs_mine,
        prs_review=prs_review,
        status_notes=status_notes,
        jobs=store.list_jobs(),  # все работы (включая закрытые/завершённые)
        workspace=ws,
        workspaces=all_workspaces,
        paths=ws.paths if ws else [],
        features=store.list_features(),
        rules=store.list_rules(),
        ssh_servers=_ssh_servers(store),
        provider=ws.provider if ws else "jira",
        bitbucket_enabled=ws.bitbucket_enabled if ws else True,
        **_environment(store, ws),
        task_status=task_status,
        task_assignee=task_assignee,
    )


def _save_backlog(store: Store, deltas: list[Delta], mentions: list[Mention], route: str) -> dict:
    """Под job_write. Поколение отличает даже два одинаковых набора событий."""
    batch = {"id": uuid4().hex, "route": route, "deltas": [d.model_dump(mode="json") for d in deltas],
             "mentions": [m.model_dump(mode="json") for m in mentions]}
    store.write_workspace_meta_locked(Service.NOTIFY_BACKLOG_META,
                                      json.dumps(batch, ensure_ascii=False) if deltas or mentions else "")
    return batch


def _read_backlog(store: Store, route: str) -> tuple[list[Delta], list[Mention]]:
    """Under job_write, park other routes and resume only this destination's batches."""
    key = Service.NOTIFY_BACKLOG_META
    current = store.get_workspace_meta(key)
    raw = json.loads(current or "{}")
    if current and (not route or raw.get("route") != route):
        store.write_workspace_meta_locked(f"{key}:held:{uuid4().hex}", current)
        store.write_workspace_meta_locked(key, "")
        raw = {}
    if route:
        for full_key, value in store.meta_items(store.workspace_meta_key(f"{key}:held:")).items():
            held = json.loads(value)
            if held.get("route") == route:
                for field in ("deltas", "mentions"):
                    raw.setdefault(field, []).extend(held.get(field, []))
                store.conn.execute("DELETE FROM meta WHERE key = ?", (full_key,))
    return [Delta(**d) for d in raw.get("deltas", [])], [Mention(**m) for m in raw.get("mentions", [])]


class Service:
    def __init__(
        self,
        cfg: Config,
        tasks: "JiraClient | GitHubClient | None",
        prs: "BitbucketClient | GitHubClient | None",
        store: Store,
        jenkins: JenkinsClient | None = None,
        support: JiraClient | None = None,
        support_factory: "Callable[[], JiraClient] | None" = None,
        workspace: Workspace | None = None,
    ) -> None:
        self.cfg = cfg
        # Воркспейс, в контексте которого работает сервис (None — старый глобальный режим).
        # Его provider определяет, какие клиенты вообще созданы.
        self.workspace = workspace
        # Клиент задач и клиент PR. У GitHub-контура это ОДИН объект в обеих ролях.
        self.tasks_client = tasks
        # Второй Jira-инстанс (Support): строится ЛЕНИВО (self._support_factory) при первом
        # обращении к его ключу — чтобы недоступный/неверно настроенный Support не рушил
        # работу с основной Jira. Задачи с его префиксом ключа обслуживаются им, всё
        # остальное (вью/синк/дашборд) остаётся на основной Jira. Тесты могут передать
        # готовый клиент через support=...
        self.support = support
        self._support_factory = support_factory
        self.pr_client = prs
        self.jenkins = jenkins
        self.store = store
        self._me: dict | None = None      # кэш /myself на время жизни сервиса
        self._cred_fp: str | None = None  # кэш отпечатка кредов
        self._notifier: object = _UNSET   # отправщик уведомлений (лениво, см. notifier())
        # Выключатель хука после синка: тестам и разовым скриптам уведомления не нужны.
        self.notifications_enabled = True

    # --- какой провайдер перед нами --------------------------------------- #

    @property
    def provider(self) -> str:
        """local | jira | github — по типу клиентов (или по воркспейсу, если их нет)."""
        if isinstance(self.tasks_client, GitHubClient) or isinstance(self.pr_client, GitHubClient):
            return "github"
        if self.tasks_client is not None or self.pr_client is not None:
            return "jira"
        return self.workspace.provider if self.workspace else "local"

    @property
    def jira(self) -> JiraClient | None:
        """Клиент Jira — или None, если задачи берутся не из Jira."""
        return self.tasks_client if isinstance(self.tasks_client, JiraClient) else None

    @property
    def bitbucket(self) -> BitbucketClient | None:
        """Клиент Bitbucket — или None, если PR приходят не оттуда."""
        return self.pr_client if isinstance(self.pr_client, BitbucketClient) else None

    @property
    def github(self) -> GitHubClient | None:
        """Клиент GitHub — или None, если контур не на GitHub."""
        return self.pr_client if isinstance(self.pr_client, GitHubClient) else None

    @classmethod
    def for_builds(cls, cfg: Config | None = None, *, db_path: str | None = None,
                   workspace_id: int | None = None) -> "Service":
        """Лёгкий сервис для CI-сборок: только Bitbucket + Jenkins, без логина в Jira.

        Разбор упавших сборок нужен ровно тогда, когда CI красный, — и не должен зависеть
        от доступности Jira. Поэтому build/builds ходят через этот фабричный метод.
        """
        from .config import db_path as default_db_path

        cfg = cfg or load_config()
        bitbucket = _bitbucket_client(cfg)
        jenkins = JenkinsClient(cfg.jenkins.base_url, jenkins_auth(cfg))
        store = Store(db_path or str(default_db_path()), workspace_id)
        return cls(cfg, None, bitbucket, store, jenkins)

    @staticmethod
    def _github_client(cfg: Config) -> GitHubClient:
        """Клиент GitHub по конфигу воркспейса — он же и задачи, и PR, и сборки."""
        return GitHubClient(
            cfg.github.api_url,
            github_token(cfg),
            owner=cfg.github.owner,
            repos=cfg.github.repo_list,
            web_url=cfg.github.web_url,
            views=cfg.github.views,
        )

    @classmethod
    def for_workspace(
        cls, workspace: Workspace, cfg: Config | None = None, *, db_path: str | None = None,
        read_only: bool = False,
    ) -> "Service":
        """Сервис в контексте воркспейса: клиенты ровно под его провайдера.

        Локальный контур вообще не требует кредов — ни один токен не запрашивается,
        и работа с фичами/работами возможна «из коробки».

        Store открывается ПЕРВЫМ: конфиг воркспейса (и его секреты) читаются из этой же
        БД, поэтому источник секретов должен держать живое соединение сервиса, а не чужое.
        """
        from .config import db_path as default_db_path
        from .workspaces import config_for_workspace

        store = Store(db_path or str(default_db_path()), workspace.id, read_only=read_only)
        cfg = cfg or config_for_workspace(store, workspace)

        if workspace.provider == "github":
            gh = cls._github_client(cfg)
            # Один клиент в обеих ролях: у GitHub задачи, PR и сборки живут на одном хосте.
            return cls(cfg, gh, gh, store, workspace=workspace)

        jira = None
        support_factory = None
        if workspace.jira_enabled:
            login = jira_login(cfg)
            if login is not None:
                jira = _jira_like_client(
                    cfg.jira.base_url, login=login, proxy_basic=jira_proxy_basic(cfg)
                )
                if not cfg.jira.username:
                    cfg.jira.username = login[0]
            else:
                jira = _jira_like_client(cfg.jira.base_url, token=jira_token(cfg))
            support_factory = (lambda: _build_support_client(cfg)) if support_enabled(cfg) else None

        bitbucket = jenkins = None
        if workspace.bitbucket_enabled:
            bitbucket = _bitbucket_client(cfg)
            jenkins = JenkinsClient(cfg.jenkins.base_url, jenkins_auth(cfg))

        return cls(cfg, jira, bitbucket, store, jenkins,
                   support_factory=support_factory, workspace=workspace)

    @classmethod
    def builds_for_workspace(
        cls, workspace: Workspace, cfg: Config | None = None, *, db_path: str | None = None,
        read_only: bool = False,
    ) -> "Service":
        """Хостинг + CI в контексте воркспейса, без логина в трекер (см. for_builds).

        Разбор красной сборки не должен зависеть от доступности Jira — поэтому у
        Jira-контура здесь поднимаются только Bitbucket и Jenkins. У GitHub-контура
        клиент всё равно один, но роль задач намеренно остаётся пустой.
        """
        from .config import db_path as default_db_path
        from .workspaces import config_for_workspace

        store = Store(db_path or str(default_db_path()), workspace.id, read_only=read_only)
        cfg = cfg or config_for_workspace(store, workspace)
        if workspace.provider == "github":
            return cls(cfg, None, cls._github_client(cfg), store, workspace=workspace)
        bitbucket = _bitbucket_client(cfg)
        jenkins = JenkinsClient(cfg.jenkins.base_url, jenkins_auth(cfg))
        return cls(cfg, None, bitbucket, store, jenkins, workspace=workspace)

    def close(self) -> None:
        if self._notifier not in (_UNSET, None) and callable(getattr(self._notifier, "close", None)):
            self._notifier.close()
            self._notifier = _UNSET
        clients = [self.tasks_client, self.pr_client, self.support, self.jenkins,
                   getattr(self, "_confluence", None)]
        seen: list[int] = []
        for client in clients:
            # tasks_client и pr_client у GitHub-контура — один и тот же объект
            if client is None or id(client) in seen:
                continue
            seen.append(id(client))
            client.close()
        self.store.close()

    def __enter__(self) -> "Service":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- Jira ----------------------------------------------------------- #

    def _support_client(self) -> JiraClient | None:
        """Материализовать Support-клиент при первом обращении (здесь и происходит логин).

        Тесты могут передать готовый клиент через ``support=`` — тогда фабрика не нужна.
        """
        if self.support is None and self._support_factory is not None:
            self.support = self._support_factory()
        return self.support

    def _key_is_support(self, key: str) -> bool:
        """Принадлежит ли ключ инстансу Support (по совпадению префикса с support.project)."""
        if not support_enabled(self.cfg):
            return False
        return key.split("-", 1)[0].upper() == self.cfg.support.project.upper()

    def _client_for_key(self, key: str) -> "JiraClient | GitHubClient | None":
        """Выбрать инстанс по префиксу ключа: Support-* → Support-инстанс, иначе основная Jira.

        Резолвинг по одной задаче (карточка/worklog/вложения) ходит в тот инстанс,
        которому принадлежит ключ. Вью/синк/дашборд остаются на основной Jira.
        Support строится лениво прямо здесь, поэтому его логин случается только для его
        ключей — и его ошибки не задевают команды по основной Jira.
        """
        if self._key_is_support(key):
            client = self._support_client()
            if client is not None:
                return client
        return self.tasks_client

    def _require_tasks(self) -> "JiraClient | GitHubClient":
        """Клиент задач или внятный отказ: у локального контура его нет вовсе."""
        if self.tasks_client is None:
            raise ValueError(
                "В этом воркспейсе нет провайдера задач (локальный контур). "
                "Задачи ведутся фичами: jwu feature add"
            )
        return self.tasks_client

    def _myself(self) -> dict:
        """Личность из провайдера задач, с кэшем на время жизни сервиса."""
        if self.tasks_client is None:
            return {}  # локальный контур — личности «извне» просто нет
        if self._me is None:
            try:
                self._me = self.tasks_client.myself()
            except Exception:  # noqa: BLE001 — данные о пользователе не критичны
                self._me = {}
        return self._me

    def _configured_username(self) -> str:
        """Логин, заданный в настройках провайдера (пусто — узнаем у самого провайдера)."""
        return self.cfg.github.username if self.provider == "github" else self.cfg.jira.username

    def _resolve_username(self) -> str:
        return self._configured_username() or (self._myself().get("name", "") or "")

    def pr_username(self) -> str:
        """В Basic логин Bitbucket может отличаться от учётной записи Jira."""
        return (self.bitbucket and self.bitbucket.username) or self._resolve_username()

    def _views(self) -> dict[str, str]:
        """Именованные выборки задач текущего провайдера (JQL либо поиск GitHub)."""
        return self.cfg.github.views if self.provider == "github" else self.cfg.jira.views

    def _mention_marker(self, login: str) -> str:
        """Как выглядит упоминание меня в тексте: ``[~login]`` в Jira, ``@login`` в GitHub."""
        marker = getattr(self.tasks_client, "mention_marker", None)
        return marker(login) if callable(marker) else f"[~{login}]"

    def _cred_fingerprint(self) -> str:
        """Хэш кредов (base_url + логин + токен/сессия). Меняется при смене кредов.

        Сами секреты не хранятся — только sha256. Чтение из keychain мемоизируется
        на время жизни сервиса.
        """
        if self._cred_fp is not None:
            return self._cred_fp
        if self.provider == "github":
            mats = [self.cfg.github.api_url, self.cfg.github.owner, self.cfg.github.username]
            fns = (github_token,)
        else:
            mats = [self.cfg.jira.base_url, self.cfg.jira.username]
            fns = (jira_token, jira_login, jira_proxy_basic)
        for fn in fns:
            try:
                mats.append(repr(fn(self.cfg)))
            except Exception:  # noqa: BLE001 — нет кредов/keychain недоступен
                mats.append("")
        self._cred_fp = hashlib.sha256("\x00".join(mats).encode("utf-8")).hexdigest()
        return self._cred_fp

    def _identity(self) -> tuple[str, str, str]:
        """(login, displayName, email) для шапки дашборда.

        Кэшируется в Store с отпечатком кредов. Пока креды не изменились —
        `/myself` не дёргаем; кэш переживает перезапуск.
        """
        fp = self._cred_fingerprint()
        cached = _read_identity(self.store)
        if cached.get("fp") == fp and cached.get("user"):
            return cached["user"], cached.get("display_name", ""), cached.get("email", "")
        me = self._myself()
        if not me:  # сеть недоступна — отдаём, что было в кэше
            return (cached.get("user", self._configured_username()),
                    cached.get("display_name", ""), cached.get("email", ""))
        login = self._configured_username() or me.get("name", "") or ""
        display = me.get("displayName", "") or ""
        email = me.get("emailAddress", "") or ""
        if login:
            self.store.set_workspace_meta(_IDENTITY_META, json.dumps({
                "fp": fp, "user": login,
                "display_name": display, "email": email,
            }))
        return login, display, email

    def tasks(self, view: str = "mine", *, jql: str | None = None,
              offset: int | None = None, limit: int | None = None) -> list[Issue] | dict:
        """Список задач по именованному вью или произвольному запросу провайдера."""
        client = self._require_tasks()
        views = self._views()
        mentions = view == "mentions" and jql is None
        if jql is None:
            jql = views.get(view)
            if jql is None:
                raise ValueError(f"Неизвестный вью: {view!r}. Доступны: {', '.join(views)}")
        if offset is not None or limit is not None:
            if not isinstance(client, JiraClient):
                raise ValueError("Страницы поиска доступны только в Jira, для GitHub режим недоступен")
            page = client.search_page(jql, offset=0 if offset is None else offset,
                                      limit=50 if limit is None else limit)
            issues = page["items"]
            if mentions:
                page["pagination"] = "candidates"
                issues = self._filter_mentions(issues)
            page["items"] = [i.brief() for i in issues]
            return page
        issues = client.search(jql)
        if mentions:
            issues = self._filter_mentions(issues)
        return issues

    def _filter_mentions(self, issues: list[Issue]) -> list[Issue]:
        """Локально оставить задачи, где меня реально упомянули в комментариях.

        Поиск обоих провайдеров отдаёт задачи, где я «фигурирую», — а упоминание живёт
        в тексте комментария, поэтому последнее слово всегда за локальной проверкой.
        """
        strict = isinstance(self.tasks_client, JiraClient)
        username = self._resolve_username()
        if not username or self.tasks_client is None:
            if strict:
                raise ValueError("Для фильтра mentions нужен логин Jira")
            return issues  # имени нет — не можем уточнить, отдаём как есть
        marker = self._mention_marker(username)
        kept: list[Issue] = []
        for issue in issues:
            # комментов может не быть в списочном ответе — дотягиваем карточку
            if not issue.comments or issue.comments_incomplete:
                try:
                    issue = self.tasks_client.issue(issue.key, with_dev=False)
                except Exception:  # noqa: BLE001
                    if strict:
                        raise
                    continue
            if issue.comments_incomplete:
                raise ValueError(f"{issue.key}: комментарии прочитаны не полностью, повторите поиск mentions")
            if any(marker in (c.body or "") for c in issue.comments):
                kept.append(issue)
        return kept

    def collect_mentions(self, *, failures: set[str] | None = None) -> list[Mention]:
        """Найти НОВЫЕ упоминания меня и записать их в память. Возвращает только новые.

        Упоминание — событие, а не задача: запись создаётся один раз и дальше живёт сама
        по себе, поэтому здесь нет ни снапшотов, ни дельт. Кандидатов даёт JQL вью
        ``mentions``; карточку с комментариями тянем только у тех задач, что изменились
        с прошлого разбора — иначе каждый синк перечитывал бы весь двухнедельный хвост.
        """
        jql = self._views().get("mentions")
        user = self._resolve_username()
        if self.tasks_client is None or not jql or not user:
            return []
        marker = self._mention_marker(user)
        scanned = self.store.mention_scan_state()
        found: list[Mention] = []
        seen_versions: list[tuple[str, str]] = []
        for issue in self.tasks_client.search(jql):
            if issue.updated and scanned.get(issue.key) == issue.updated:
                continue  # задача не менялась — новым упоминаниям взяться неоткуда
            try:
                full = self.tasks_client.issue(issue.key, with_dev=False)
            except Exception:  # noqa: BLE001 — нет доступа/сеть: разберём в следующий раз
                if failures is not None:
                    failures.add("mentions")
                continue
            for c in full.comments:
                if marker in (c.body or ""):
                    found.append(Mention(
                        task_key=full.key, comment_id=c.id, author=c.author,
                        text=c.body or "", created=c.created, summary=full.summary,
                    ))
            if full.comments_incomplete:
                if failures is not None:
                    failures.add("mentions")
                continue  # не считать версию просмотренной: повторить в следующий синк
            seen_versions.append((full.key, full.updated or issue.updated))
        self.store.set_mention_scans(seen_versions)
        # задача попала в кандидаты по свежему изменению, а комменты в ней — за всю жизнь:
        # старые упоминания запоминаем прочитанными, чтобы не всплывали «новыми»
        fresh, old = _split_by_age(found, MENTION_MAX_AGE_DAYS)
        self.store.add_mentions(old, archived=True)
        return self.store.add_mentions(fresh)

    def issue(self, key: str) -> Issue:
        self._require_tasks()
        return self._client_for_key(key).issue(key, with_dev=True)

    def task_slice(self, key: str, *, brief: bool, comments_offset: int | None = None,
                   comments_limit: int | None = None) -> dict:
        self._require_tasks()
        client = self._client_for_key(key)
        if not isinstance(client, JiraClient):
            raise ValueError("Краткая карточка и страницы комментариев недоступны для GitHub")
        if brief:
            if comments_offset is not None or comments_limit is not None:
                raise ValueError("brief и страница комментариев несовместимы")
            return client.issue_brief(key)
        page = client.comments_page(key, offset=0 if comments_offset is None else comments_offset,
                                    limit=10 if comments_limit is None else comments_limit)
        return {"key": key, **page, "items": [c.model_dump() for c in page["items"]]}

    def add_worklog(
        self,
        key: str,
        time_spent: str,
        *,
        comment: str | None = None,
        started: str | None = None,
    ) -> dict:
        """Залогировать время по задаче в таймтрекер Jira (worklog).

        У GitHub таймтрекера нет — клиент честно откажет (см. GitHubClient.add_worklog).
        """
        self._require_tasks()
        return self._client_for_key(key).add_worklog(
            key, time_spent, comment=comment, started=started
        )

    def worklog_chain(self, items: list[dict], *, start: str, day: str, tz: str = "",
                      dry_run: bool = True, reconcile_id: str | None = None) -> dict:
        """Ворклоги цепочкой: каждый начинается, где закончился предыдущий.

        ``items`` — [{key, time, comment}] по порядку; ``start`` — «10:00»; ``day`` —
        YYYY-MM-DD; ``tz`` — пояс (пусто — настройка контура ``worklog.timezone``).
        ``dry_run`` — только план + сверка с уже затреканным за день (без записи).
        ``reconcile_id`` — только ручная сверка одного unknown с указанным ID Jira.
        После отдельного подтверждения dry_run=False обновляет только локальный журнал.
        Запись идёт по порядку и останавливается на первой ошибке: цепочка не должна
        рваться молча. ВНЕШНЯЯ запись — только после подтверждения пользователя.
        """
        from datetime import date as _date

        from . import timechain

        self._require_tasks()
        tz_name = tz or (timechain.get_timezone(self.store, self.store.workspace_id) if self.store else "")
        if not tz_name:
            raise timechain.ChainError(
                "Часовой пояс для трекинга не задан — спроси пользователя и сохрани: "
                "jwu_worklog_timezone(tz=…) / jwu worklog-tz Europe/Moscow")
        local_day = _date.fromisoformat(day)
        zone = timechain.resolve_tz(tz_name)
        chain = timechain.plan(items, start=start, day=local_day, tz_name=tz_name)
        if reconcile_id is not None:
            timechain.checked_id(reconcile_id)
            if len(chain) != 1:
                raise timechain.ChainError("Для сверки укажите ровно один пункт")
        keys = list(dict.fromkeys(i.key for i in chain))
        failed = None
        sources = []
        source = "Jwu"
        try:
            if self.store is None or self.store.conn.in_transaction:
                raise timechain.ChainError("Недоступен журнал ворклогов")
            # Проверяем все трекеры цепочки до первого POST.
            targets = {}
            for key in keys:
                source = "Support" if self._key_is_support(key) else "Jira"
                targets.setdefault(source, []).append(key)
            end_day = chain[-1].finish.astimezone(zone).date()
            scopes, existing = {}, {}
            for source, selected in targets.items():
                client = self._support_client() if source == "Support" else self.tasks_client
                if client is None:
                    raise timechain.ChainError("Нет клиента трекера")
                scope = timechain.read_day(client, selected, local_day, end_day, existing)
                scopes.update(dict.fromkeys(selected, scope))
                sources.append(source)
        except Exception as exc:  # noqa: BLE001 — план доступен, запись запрещена
            existing = {}
            failed = {"key": "", "from": "", "source": source,
                      "error": _worklog_error(source, exc) + " Запись не начата."}
        result = {
            "timezone": tz_name, "day": day,
            "items": [i.as_dict() for i in chain],
            "total": timechain.fmt_duration(sum(i.seconds for i in chain)),
            "overlaps": timechain.overlaps(chain, existing, tz=zone),
            "existing_ends_at": timechain.latest_end(existing, tz_name, day=local_day),
            "written": [], "failed": failed, "checks": [], "checked_sources": sources,
        }
        if not failed:
            timechain.record_chain(self.store, chain, scopes, existing, result, self.add_worklog,
                                   dry_run=dry_run, reconcile_id=reconcile_id)
        return result

    def _workspace_repo_roots(self) -> dict[str, str]:
        """Каталоги git-репозиториев воркспейса → имя репозитория (из origin)."""
        from . import gitinfo

        roots: dict[str, str] = {}
        for path in (self.workspace.paths if self.workspace else []):
            for info in gitinfo.find_repos(path.path):
                roots[info.root] = info.name
        return roots

    def task_branch_reach(
        self, key: str, *, patterns: list[str] | None = None
    ) -> dict:
        """В какие релизные ветки доехал фикс задачи, а в какие — нет.

        Вопрос поддержки почти всегда одной формы: «баг известный, есть ли фикс в версии
        клиента». Ответ собирается из dev-панели задачи (коммиты и PR) и локальных клонов
        репозиториев воркспейса: где коммит физически есть, там git и говорит, какие ветки
        его содержат.

        ``dev_ok=False`` в ответе значит, что dev-панель Jira ответила не полностью —
        тогда пустой список коммитов означает «не знаем», а не «коммитов нет».
        Репозитории, в которых ни одного коммита задачи не нашлось, в ответ не попадают.
        """
        from . import gitbranches

        issue = self.issue(key)
        # Dev-панель отдаёт один коммит несколько раз (он приходит и от repository,
        # и от ветки) — иначе он посчитается дважды в «доехало N из M».
        commits = list({c.id: c for c in issue.commits if c.id}.values())
        shas = [c.id for c in commits]
        roots = self._workspace_repo_roots()
        repos = gitbranches.reach(
            list(roots), shas, names=roots,
            patterns=patterns or list(gitbranches.DEFAULT_BRANCH_PATTERNS),
        )
        return {
            "key": issue.key,
            "summary": issue.summary,
            "status": issue.status,
            "dev_ok": issue.dev_ok,
            "commits": [{"sha": c.id, "message": (c.message or "").splitlines()[0][:120]}
                        for c in commits],
            "prs": self._pr_targets(issue.pull_requests),
            "searched_repos": len(roots),
            "repos": [
                {
                    "name": r.name, "root": r.root, "error": r.error,
                    "commits": [{"sha": c.sha, "found": c.found, "branches": c.branches}
                                for c in r.commits],
                    "reached": r.reached, "partial": r.partial, "missing": r.missing,
                }
                for r in repos
            ],
        }

    def _pr_targets(self, prs: list) -> list[dict]:
        """Целевые ветки PR из dev-панели: куда фикс вливался (best-effort).

        PR в dev-панели приходит без целевой ветки — её знает только хостинг, поэтому
        подтягиваем детали по URL. Хостинг недоступен или PR из чужого проекта — оставляем
        ветку пустой, но сам PR из ответа не выкидываем.
        """
        out: list[dict] = []
        for pr in prs:
            item = {"id": pr.id, "status": pr.status, "name": pr.name, "url": pr.url,
                    "target_branch": "", "repository": ""}
            for pattern in (_BITBUCKET_PR_URL_RE, _GITHUB_PR_URL_RE):
                match = pattern.search(pr.url or "")
                if not match:
                    continue
                try:
                    detail = self.pr(int(match.group(3)),
                                     project=match.group(1), repo=match.group(2))
                except Exception:  # noqa: BLE001 — нет доступа/сети: ветка просто неизвестна
                    break
                item["target_branch"] = detail.target_branch
                item["repository"] = detail.repository
                break
            out.append(item)
        return out

    def issue_create_meta(self, project: str, issuetype: str = "") -> dict:
        self._require_tasks()
        client = self._client_for_key(project)
        if not isinstance(client, JiraClient):
            raise ValueError("Требуется Jira или Support")
        return client.create_meta(project, issuetype)

    def create_issue(
        self,
        project: str,
        summary: str,
        *,
        description: str | None = None,
        issuetype: str = "Task",
        priority: str | None = None,
        assignee: str | None = None,
        labels: list[str] | None = None,
        components: list[str] | None = None,
        fix_versions: list[str] | None = None,
        parent: str | None = None,
        from_job: int | None = None,
        check_duplicates: bool = True,
        dry_run: bool = True,
        custom_fields: dict | None = None,
        expected_plan: str = "",
    ) -> dict:
        """Создать задачу в трекере, предварительно сверив поля с createmeta проекта.

        Инстанс выбирается по ключу проекта тем же правилом, что и по ключу задачи
        (Support-* → Support-инстанс). Порядок такой: собрать payload → проверить по
        createmeta → и только если проверка чистая, отправить POST. ``dry_run`` даёт
        первые два шага без записи — ровно то, что показывается пользователю до «да».

        Возвращает ``{"ok", "fields", "check", "similar", "issue"}``; при ``ok=False``
        в ``check`` лежат внятные причины (какого поля не хватает, какие значения
        допустимы), а ``issue`` пустой — наружу ничего не ушло. ``similar`` заполняется
        только на превью: похожие по тексту задачи проекта, чтобы не завести дубль.
        """
        self._require_tasks()
        client = self._client_for_key(project)
        if from_job is not None and not description:
            description = self.job_description_draft(from_job)
        fields = build_create_fields(
            project, summary,
            description=description, issuetype=issuetype, priority=priority,
            assignee=assignee, labels=labels, components=components,
            fix_versions=fix_versions, parent=parent,
        )
        check = check_create_fields(self.issue_create_meta(project, issuetype), fields, custom_fields)
        # Отправляем payload, приведённый по createmeta: тип задачи, приоритет,
        # компоненты и версии уходят идентификаторами, а не именами (по имени этот
        # инстанс их может не разрезолвить). Показываем пользователю тот же payload —
        # dry-run обязан совпадать с тем, что реально уедет.
        fields = check["fields"]
        plan_id = self._preview_id(client.base_url, fields)
        check["server"] = client.base_url
        check["plan_id"] = plan_id
        check["scope"] = "Проверены только сведения createmeta; дополнительные правила сервера возможны"
        if not dry_run and expected_plan != plan_id:
            check["ok"] = False
            check["problems"].append("Нет подтверждённого превью или изменились сервер/поля Jira")
        if dry_run or not check["ok"]:
            # Похожие задачи ищем только на превью: это подсказка человеку до отправки,
            # а на самом создании лишний запрос ни на что не влияет.
            similar = self.find_similar_issues(project, summary) if dry_run and check_duplicates else []
            return {"ok": False, "dry_run": dry_run, "fields": fields, "check": check,
                    "similar": similar, "issue": {}}
        return {"ok": True, "dry_run": False, "fields": fields, "check": check,
                "similar": [], "issue": client.create_issue(fields)}

    def add_comment(self, key: str, text: str, *, client_facing: bool = False) -> dict:
        """Написать комментарий в задачу. Для Support нужно отдельное согласие.

        У двух случаев принципиально разная цена ошибки: комментарий во внутреннюю
        задачу читает команда, а комментарий в Support читает КЛИЕНТ. Поэтому случайно
        отправить черновик клиенту нельзя: для ключей Support требуется явный
        ``client_facing=True`` (в CLI — флаг ``--to-client``).
        """
        self._require_tasks()
        if not (text or "").strip():
            raise ValueError("Пустой комментарий отправлять некуда")
        if self._key_is_support(key) and not client_facing:
            raise ValueError(
                f"{key} — задача Support, её комментарии читает КЛИЕНТ. Если текст готов "
                f"для клиента, подтверди это явно: CLI — флаг --to-client, "
                f"MCP — client_facing=True."
            )
        return self._client_for_key(key).add_comment(key, text)

    # --- правка и удаление (JWU-53): только своё, ВНЕШНЯЯ запись после «да» ---- #

    def _ensure_mine(self, author: str, what: str, *, pr: bool = False) -> None:
        login = self.bitbucket.username if pr and self.bitbucket else ""
        me = {login.casefold()} if login else {n.casefold() for n in self._me_names() if n}
        if not author or author.casefold() not in me:
            raise ValueError(f"{what} — не твой (автор {author or '?'}): jwu правит и удаляет только своё.")

    def _ensure_client_ok(self, key: str, client_facing: bool) -> None:
        if self._key_is_support(key) and not client_facing:
            raise ValueError(f"{key} — задача Support, её комментарии видит КЛИЕНТ. Подтверди явно: "
                             f"CLI — --to-client, MCP — client_facing=True.")

    def _own_entry(self, key: str, entry_id: str, *, worklog: bool = False) -> tuple[JiraClient | GitHubClient, dict]:
        client = self._support_client() if self._key_is_support(key) else self._require_tasks()
        if client is None:
            raise ValueError("Нет клиента целевого инстанса Support")
        entry = client.get_worklog(key, entry_id) if worklog else client.get_comment(key, entry_id)
        author = entry.get("author") or {}
        me = client.myself()
        # Сравниваем идентификаторы одного инстанса; отображаемое имя не уникально.
        for field in ("accountId", "key", "name"):
            value = me.get(field)
            if value and author.get(field):
                if isinstance(value, str) and value.strip() and author[field] == value:
                    return client, entry
                break
        what = "Ворклог" if worklog else "Комментарий"
        raise ValueError(f"{what} {entry_id} — не твой или авторство не подтверждено.")

    def issue_comment_update(self, key: str, comment_id: str, text: str, *,
                             client_facing: bool = False) -> dict:
        """Поправить СВОЙ комментарий в задаче. Для Support — только с client_facing."""
        self._require_tasks()
        if not (text or "").strip():
            raise ValueError("Пустой текст — для удаления есть отдельная команда")
        self._ensure_client_ok(key, client_facing)
        client, old = self._own_entry(key, comment_id)
        client.update_comment(key, comment_id, text)
        return {"key": key, "id": str(comment_id), "before": old.get("body", "") or "", "after": text}

    def issue_comment_delete(self, key: str, comment_id: str, *, client_facing: bool = False) -> dict:
        self._require_tasks()
        self._ensure_client_ok(key, client_facing)
        client, old = self._own_entry(key, comment_id)
        client.delete_comment(key, comment_id)
        return {"key": key, "id": str(comment_id), "deleted": True, "text": old.get("body", "") or ""}

    def issue_update(self, key: str, *, summary: str | None = None, description: str | None = None,
                     assignee: str | None = None, priority: str | None = None,
                     labels: list[str] | None = None) -> dict:
        """Поправить поля задачи Jira. Удаления задач в jwu нет — сознательно."""
        self._require_tasks()
        fields: dict = {}
        if summary is not None:
            if not summary.strip():
                raise ValueError("Пустой заголовок")
            fields["summary"] = summary.strip()
        if description is not None:
            fields["description"] = description
        if assignee is not None:
            fields["assignee"] = {"name": assignee} if assignee else None
        if priority is not None:
            fields["priority"] = {"name": priority}
        if labels is not None:
            fields["labels"] = list(labels)
        if not fields:
            raise ValueError("Нечего менять: задай хотя бы одно поле")
        self._client_for_key(key).update_issue(key, fields)
        return {"key": key, "fields": sorted(fields)}

    def worklog_update(self, key: str, worklog_id: str, *, time: str | None = None,
                       started: str | None = None, comment: str | None = None) -> dict:
        """Поправить СВОЙ ворклог. ``started`` — ISO со смещением либо «YYYY-MM-DD HH:MM»
        (тогда в поясе контура ``worklog.timezone``)."""
        from . import timechain

        self._require_tasks()
        if time is None and started is None and comment is None:
            raise ValueError("Нечего менять: время, начало или описание")
        if time is not None:
            time = timechain.fmt_duration(timechain.parse_duration(time))
        if started is not None:
            started = timechain.to_jira_started(started, timechain.get_timezone(self.store, self.store.workspace_id))
        client, old = self._own_entry(key, worklog_id, worklog=True)
        client.update_worklog(key, worklog_id, time_spent=time, started=started, comment=comment)
        return {"key": key, "id": str(worklog_id),
                "before": {"time": old.get("timeSpent", ""), "started": old.get("started", ""),
                           "comment": old.get("comment", "")},
                "after": {k: v for k, v in (("time", time), ("started", started), ("comment", comment))
                          if v is not None}}

    def worklog_delete(self, key: str, worklog_id: str) -> dict:
        self._require_tasks()
        client, old = self._own_entry(key, worklog_id, worklog=True)
        client.delete_worklog(key, worklog_id)
        return {"key": key, "id": str(worklog_id), "deleted": True,
                "time": old.get("timeSpent", ""), "started": old.get("started", "")}

    # --- Confluence (JWU-54): чтение, создание, правка. Удаления нет. ------------ #

    def confluence(self):
        """Клиент Confluence контура (лениво). Адрес — настройка confluence.base_url,
        креды — как у Jira (гейт + логин): учётка общая."""
        from . import confluence as conf_mod

        if getattr(self, "_confluence", None) is None:
            settings = self.store.workspace_settings(self.store.workspace_id) if self.store else {}
            base = (settings.get(conf_mod.BASE_URL_SETTING) or "").strip()
            if not base:
                raise ValueError("Confluence не настроен: jwu confluence setup --url https://conf.example.com")
            self._confluence = conf_mod.ConfluenceClient(
                base, proxy_basic=jira_proxy_basic(self.cfg), session_login=jira_login(self.cfg))
        return self._confluence

    def zephyr(self, *, require_project: bool = True):
        """Клиент Zephyr Scale контура — через Jira (та же сессия). Проект кейсов — zephyr.project."""
        from . import zephyr as z

        if self.jira is None:
            raise ValueError("Zephyr Scale живёт в Jira — в этом контуре Jira нет")
        key = z.project(self.store, self.store.workspace_id) if self.store else ""
        if require_project and not key:
            raise ValueError("Zephyr не настроен: jwu zephyr setup --project KEY")
        return z.ZephyrClient(self.jira, key)

    def confluence_space(self, space: str | None = None) -> str:
        from . import confluence as conf_mod

        value = space or (self.store.workspace_settings(self.store.workspace_id).get(conf_mod.SPACE_SETTING) or "")
        if not value:
            raise ValueError("Не знаю пространство Confluence: передай space или задай "
                             "jwu confluence setup --space KEY (или создавай под родительской страницей)")
        return value

    def confluence_create(self, *, title: str, body: str, parent_id: str | None = None,
                          space: str | None = None, fmt: str = "storage", dry_run: bool = True) -> dict:
        """Создать страницу (под ``parent_id`` — пространство берётся у родителя).
        ``dry_run`` — превью без записи. ВНЕШНЯЯ запись — только после «да»."""
        if not (title or "").strip() or not (body or "").strip():
            raise ValueError("Нужны заголовок и текст страницы")
        client = self.confluence()
        parent = client.page(parent_id, with_body=False) if parent_id else None
        space_key = parent["space"] if parent else self.confluence_space(space)
        clash = client.find_by_title(space_key, title.strip())
        if clash:
            raise ValueError(f"В пространстве {space_key} уже есть страница «{title.strip()}» "
                             f"(id {clash['id']}) — правь её (jwu_confluence_update) или выбери другой заголовок")
        preview = {"space": space_key, "title": title.strip(), "format": fmt,
                   "parent": {"id": parent["id"], "title": parent["title"], "path": parent["path"]} if parent else None,
                   "body_chars": len(body)}
        if dry_run:
            return {"dry_run": True, **preview}
        created = client.create_page(space=space_key, title=title.strip(),
                                     body=client.to_storage(body, fmt), parent_id=parent_id)
        return {"dry_run": False, **preview, **created}

    def confluence_update(self, page_id: str, *, title: str | None = None, body: str | None = None,
                          fmt: str = "storage", message: str = "", dry_run: bool = True,
                          expected_version: int | None = None) -> dict:
        """Новая версия страницы: заголовок и/или текст (None — оставить). Удаления нет.
        Для записи после согласования передайте ``version`` из превью как ``expected_version``."""
        if title is None and body is None:
            raise ValueError("Нечего менять: заголовок или текст")
        if not dry_run and (type(expected_version) is not int or expected_version < 1):
            raise ValueError("Для записи нужна версия из превью (expected_version)")
        client = self.confluence()
        current = client.page(page_id, with_body=True)
        if not dry_run and (current["id"] != str(page_id) or current["version"] != expected_version):
            raise ValueError("Страница или её версия изменилась. Повторите превью и согласование.")
        preview = {"id": current["id"], "space": current["space"], "version": current["version"],
                   "title_before": current["title"], "title_after": (title or current["title"]).strip(),
                   "body_changed": body is not None, "body_chars_before": len(current["body"]),
                   "body_chars_after": len(body) if body is not None else len(current["body"]),
                   "url": current["url"]}
        if dry_run:
            return {"dry_run": True, **preview}
        new_body = client.to_storage(body, fmt) if body is not None else current["body"]
        updated = client.update_page(page_id, title=preview["title_after"], body=new_body,
                                     version=current["version"], message=message)
        return {"dry_run": False, **preview, **updated}

    def key_is_client_facing(self, key: str) -> bool:
        """Уедет ли запись по этому ключу клиенту (Support), а не только команде."""
        return self._key_is_support(key)

    def find_similar_issues(
        self, project: str, summary: str, *, months: int = 12, limit: int = 5
    ) -> list[dict]:
        """Похожие по тексту задачи проекта — проверка на дубль ПЕРЕД созданием.

        Не украшение: баг, который сегодня разбирают, вполне может оказаться точной
        копией задачи годичной давности по другому аккаунту — и находится это обычно
        случайно. Часть задач после такой проверки вообще не заводится.

        Ищем по значимым словам summary (``text ~``), в пределах проекта и последних
        ``months`` месяцев. Поиск нечёткий: это подсказка человеку, а не приговор.
        """
        terms = _text_search_terms(summary)
        if not terms or self.provider == "github":
            return []
        weeks = max(1, int(months * 4.35))
        client = self._client_for_key(project)
        # Лесенка от строгого к мягкому: сперва все значимые слова через AND, потом
        # отбрасываем самые короткие. На узком запросе ответ точный, а если он пуст —
        # дубля с таким набором слов нет, и стоит поискать по главному слову.
        for size in range(len(terms), 0, -1):
            jql = (f'project = "{project}" AND text ~ "{" AND ".join(terms[:size])}" '
                   f'AND created >= -{weeks}w ORDER BY created DESC')
            try:
                found = client.search(jql, max_results=limit)
            except Exception:  # noqa: BLE001 — поиск дублей не должен мешать созданию
                return []
            if found:
                return [
                    {"key": i.key, "summary": i.summary, "status": i.status,
                     "resolution": i.resolution, "created": i.created}
                    for i in found[:limit]
                ]
        return []

    def job_description_draft(self, job_id: int) -> str:
        """Черновик описания задачи из лога работы (фазы, баги, ревью, прогоны тестов)."""
        job = self.store.get_job(job_id)
        if job is None:
            raise ValueError(f"Работа #{job_id} не найдена в этом воркспейсе")
        return job_description_text(job)

    def link_issues(self, inward: str, outward: str, link_type: str) -> dict:
        """Связать две задачи. Тип связи сверяется со списком инстанса до отправки.

        Инстанс берётся по ключу первой задачи: связывать задачи РАЗНЫХ инстансов
        (Jira ↔ Support) нельзя — это разные Jira, и такая связь просто не существует.
        """
        self._require_tasks()
        if self._key_is_support(inward) != self._key_is_support(outward):
            raise ValueError(
                f"{inward} и {outward} живут в разных инстансах Jira — связать их нельзя. "
                f"Сошлись на задачу ссылкой в тексте."
            )
        client = self._client_for_key(inward)
        known = [str(t.get("name", "")) for t in client.link_types() if t.get("name")]
        if known and link_type.lower() not in {n.lower() for n in known}:
            raise ValueError(
                f"Тип связи «{link_type}» инстансу неизвестен. Доступные: {', '.join(known)}"
            )
        exact = next((n for n in known if n.lower() == link_type.lower()), link_type)
        return client.link_issues(inward, outward, exact)

    def transitions(self, key: str) -> list[dict]:
        """Доступные сейчас переходы задачи: сначала показать, потом выполнять."""
        self._require_tasks()
        return self._client_for_key(key).transitions(key)

    def transition(self, key: str, target: str) -> dict:
        result = self._transition(key, target)
        if self.store is not None:
            from . import todo

            todo.mark_dirty(self.store, issue=key)
        return result

    def _transition(self, key: str, target: str) -> dict:
        """Перевести задачу по имени перехода (или по его id).

        Имя сверяется с тем, что инстанс отдаёт для ТЕКУЩЕГО статуса: набор переходов
        зависит от статуса и схемы проекта, поэтому «нет такого перехода» — это почти
        всегда «из этого статуса так нельзя», и список доступных нужен в самой ошибке.
        """
        self._require_tasks()
        available = self.transitions(key)
        match = next(
            (t for t in available
             if t["id"] == target or t["name"].lower() == target.lower()),
            None,
        )
        if match is None:
            names = ", ".join(t["name"] for t in available) or "—"
            raise ValueError(
                f"Перехода «{target}» у {key} сейчас нет. Доступные: {names}"
            )
        self._client_for_key(key).do_transition(key, match["id"])
        return {"key": key, "transition": match["name"], "status": match["to"]}

    def add_attachment(self, key: str, paths: list[str], *, expected_plan: str | None = None) -> list[dict]:
        """Приложить файлы к задаче (har, скриншот, выгрузка, собранные при разборе).

        Файлы проверяются ДО отправки: половина загруженных вложений — худший исход,
        чем внятный отказ. Возвращает по записи на файл: имя, размер, id в Jira.
        """
        self._require_tasks()
        if expected_plan is not None:
            from contextlib import ExitStack
            from .attachment_snapshot import capture

            if not expected_plan:
                raise ValueError("Нужен expected_plan из превью вложений")
            with ExitStack() as stack:
                plan, uploads, client = capture(self, key, paths, stack)
                if plan.get("plan_id") != expected_plan:
                    raise ValueError("Вложения или адресат изменились. Повторите превью и согласование.")
                return self._upload_attachments(client, key, uploads)
        targets = [Path(p).expanduser() for p in paths]
        missing = [str(p) for p in targets if not p.is_file()]
        if missing:
            raise ValueError(f"Не файлы или не найдены: {', '.join(missing)}")
        if not targets:
            raise ValueError("Не задан ни один файл")
        return self._upload_attachments(self._client_for_key(key), key, targets)

    @staticmethod
    def _upload_attachments(client, key, targets):
        out: list[dict] = []
        for path in targets:
            for created in client.add_attachment(key, path):
                out.append({
                    "id": str(created.get("id", "")),
                    "filename": created.get("filename", path.name),
                    "size": int(created.get("size", 0) or 0),
                    "path": str(path),
                })
        return out

    def link_types(self, key: str = "") -> list[str]:
        """Имена доступных типов связей (инстанс — по ключу задачи, если он задан)."""
        self._require_tasks()
        client = self._client_for_key(key) if key else self._require_tasks()
        return [str(t.get("name", "")) for t in client.link_types() if t.get("name")]

    def worklog_day(self, keys: list[str], date: str) -> dict:
        """Сводка дня по ключам с явными предупреждениями о пропусках."""
        warnings = []
        targets = keys or self.my_worklog_keys_on(date, warnings=warnings)
        result = self.my_worklogs_on(targets, date, warnings=warnings)
        return {**result, "_warnings": warnings} if warnings else result

    def my_worklog_keys_on(self, date: str, *, warnings=None) -> list[str]:
        """Задачи, в которые я что-то трекал за дату — по JQL, без списка ключей заранее.

        Без этого «посмотреть, что вообще затрекано за день» можно было только зная
        заранее, куда трекал, — а нужно ровно обратное, когда разносишь время задним
        числом. Ищем в обоих инстансах (Jira и Support): время уходит и туда, и туда.
        У GitHub таймтрекера нет вовсе — там список всегда пуст.
        """
        if self.provider == "github":
            return []
        jql = f'worklogAuthor = currentUser() AND worklogDate = "{date}" ORDER BY updated DESC'
        keys: list[str] = []
        clients = [self.tasks_client]
        if support_enabled(self.cfg):
            try:
                clients.append(self._support_client())
            except Exception as exc:
                if warnings is not None:
                    warnings.append(_worklog_error("Support", exc))
        for client in clients:
            if client is None:
                continue
            try:
                keys.extend(issue.key for issue in client.search(jql, fields="summary"))
            except Exception as exc:
                if warnings is not None:
                    warnings.append(_worklog_error("Jira" if client is self.tasks_client else "Support", exc))
        return list(dict.fromkeys(keys))

    def my_worklogs_on(self, keys: list[str], date: str, *, warnings=None) -> dict[str, list[dict]]:
        """Мои worklog-записи по задачам за дату — чтобы не задвоить трекинг.

        ``date`` — YYYY-MM-DD, сравнивается с датой поля ``started`` (как его отдаёт Jira,
        в таймзоне пользователя). Возвращает только задачи, где за этот день у меня
        что-то уже залогировано: ``{KEY: [{time, seconds, comment, started}, ...]}``.
        """
        out: dict[str, list[dict]] = {}
        if not keys:
            return out
        me = self._resolve_username()
        for key in dict.fromkeys(k for k in keys if k):  # уникальные, порядок сохранён
            try:
                wls = self._client_for_key(key).worklogs(key)
            except Exception as exc:
                if warnings is not None:
                    warnings.append(_worklog_error(key, exc))
                continue
            mine = [
                {
                    "id": str(w.get("id", "") or ""),
                    "time": w.get("timeSpent", "") or "",
                    "seconds": int(w.get("timeSpentSeconds", 0) or 0),
                    "comment": w.get("comment", "") or "",
                    "started": w.get("started", "") or "",
                }
                for w in wls
                if (w.get("author") or {}).get("name") == me
                and (w.get("started", "") or "")[0:10] == date
            ]
            if mine:
                out[key] = mine
        return out

    def attachments_dir(self, key: str) -> Path:
        """Resolve the destination without creating it on list-only requests."""
        source = "support" if self._key_is_support(key) else self.provider
        return self._attachment_root() / source / (_safe_filename(key) or "issue")

    def _attachment_root(self):
        ws = self.workspace or self.store.get_workspace(self.store.workspace_id)
        return Path(tempfile.gettempdir()) / "jwu" / "attachments" / f"{ws.id}-{_safe_filename(ws.slug)}"

    def attachment_reserve(self, low_disk_ok=False):
        return attachments.reserve_bytes(self.store, low_disk_ok)

    def downloaded_file(self, att, path, *, key=None, pr=None):
        ws = self.workspace or self.store.get_workspace(self.store.workspace_id)
        if key is not None:
            source = "support" if self._key_is_support(key) else self.provider
            fields = {"filename": att.filename, "id": att.id, "key": key}
        else:
            source = "bitbucket"
            fields = {"name": att.name, "comment_id": att.comment_id, "project": pr.project,
                      "repo": pr.repository, "pr": pr.id}
        return {**fields, "workspace": ws.slug, "source": source, "kind": att.kind,
                "path": str(path), "bytes": path.stat().st_size}

    def _download_files(self, client, items, dest, kinds, low_disk_ok):
        wanted = set(kinds) if kinds is not None else set(DOWNLOADABLE_ATTACH_KINDS)
        results = []
        reserve = self.attachment_reserve(low_disk_ok)
        for att in items:
            if att.kind not in wanted or not att.url:
                continue
            name = _safe_filename(att.filename if isinstance(att, Attachment) else att.name) or "attachment"
            expected = getattr(att, "size", None) or None
            path = client.download_attachment(att.url, dest / name, expected=expected, reserve=reserve)
            results.append((att, path))
        return results

    def download_attachments(
        self,
        key: str,
        *,
        kinds: Optional[list[str]] = None,
        dest: Optional[Path] = None,
        issue: Optional[Issue] = None,
        low_disk_ok: bool = False,
    ) -> list[tuple[Attachment, Path]]:
        """Скачать вложения задачи выбранных видов в каталог dest.

        kinds — какие виды качать (по умолчанию image/log/doc/archive; видео явно).
        Возвращает пары (вложение, локальный путь). Имена санитизируются, коллизии
        разводятся номером перед расширением.
        """
        client = self._client_for_key(key)
        issue = issue or client.issue(key, with_dev=False)
        dest = Path(dest) if dest is not None else self.attachments_dir(key)
        return self._download_files(client, issue.attachments, dest, kinds, low_disk_ok)

    # --- PR (Bitbucket либо GitHub) -------------------------------------- #

    def _require_prs(self) -> "BitbucketClient | GitHubClient":
        """Клиент PR или внятный отказ."""
        if self.pr_client is None:
            raise ValueError("В этом воркспейсе не подключён хостинг репозиториев (PR негде брать)")
        return self.pr_client

    def default_pr_ref(self) -> tuple[str, str]:
        """Проект/репозиторий по умолчанию для команд, где их не указали явно."""
        if self.provider == "github":
            repos = self.cfg.github.repo_list
            return self.cfg.github.owner, (repos[0] if repos else "")
        return self.cfg.bitbucket.project, self.cfg.bitbucket.repo

    def _fill_merge_status(self, pr: PR) -> None:
        """Догрузить статус merge-конфликта у PR (у провайдеров это разные запросы)."""
        client = self.pr_client
        if client is None or not (pr.project and pr.repository):
            return
        try:
            filler = getattr(client, "fill_merge_status", None)
            if callable(filler):
                filler(pr)
            else:
                pr.apply_merge_status(client.merge_status(pr.project, pr.repository, pr.id))
        except Exception:  # noqa: BLE001 — конфликт не критичен, PR полезен и без него
            pass

    def _fill_commit_builds(self, pr: PR) -> None:
        """Оставить известный HEAD при отказе чтения статусов."""
        pr.ci_unavailable = False
        try:
            client = self._require_prs()
            if not pr.latest_commit:
                pr.latest_commit = (client.latest_commit(pr.project, pr.repository, pr.id) or "").strip()
            if pr.latest_commit:
                pr.builds = client.build_statuses(
                    pr.latest_commit, project=pr.project, repo=pr.repository
                )
            else:
                pr.ci_unavailable = True
                pr.builds = []
        except Exception:  # noqa: BLE001 — без сборок PR всё равно полезен
            pr.ci_unavailable = True
            pr.builds = []

    def _fill_builds(self, pr: PR) -> None:
        """Догрузить head-коммит, статусы CI-сборок, очередь CI и автотесты PR (ошибки не критичны)."""
        if self.pr_client is None or not (pr.project and pr.repository):
            return
        self._fill_commit_builds(pr)
        self._mark_build_kinds(pr)
        # очередь — независимо от статусов на коммите: там бывают и сборки «не тесты»
        refs = self._jenkins_queue()
        matches = {ref.matches(pr.project, pr.repository, pr.id, pr.source_branch)
                   if isinstance(ref, QueueRef) else None for ref in refs}
        pr.build_queued = True in matches
        # Неоднозначность относится к этому PR, а не к общей доступности Jenkins.
        pr.queue_unavailable = getattr(self, "_queue_unavailable", False) or (
            not pr.build_queued and None in matches)
        pr.queue_checked = not pr.queue_unavailable and getattr(self.jenkins, "auth", None) is not None
        pr.autotests = self._autotests(pr)

    NOT_TESTS_SETTING = "builds.not_tests"

    def _mark_build_kinds(self, pr: PR) -> None:
        """Сборки «не тесты» (маски ключа или имени из builds.not_tests) → kind="other"."""
        if self.store is None or not pr.builds:
            return
        import fnmatch

        raw = self.store.workspace_settings(self.store.workspace_id).get(self.NOT_TESTS_SETTING) or ""
        masks = [m.strip().casefold() for m in raw.split(",") if m.strip()]
        for b in pr.builds:
            names = {(b.key or "").casefold(), (b.name or "").casefold()} - {""}
            b.kind = "other" if any(fnmatch.fnmatch(n, m) for n in names for m in masks) else "tests"

    def _autotests(self, pr: PR) -> "Autotests | None":
        """Автотесты PR от аддонов (хук ``pr_autotests(cfg, pr)`` → dict или None); первый ответ."""
        from . import addons

        for addon in addons.active():
            from ..addon_api import _config
            raw = addon.call("pr_autotests", _config(self.cfg, ("bitbucket.token", "bitbucket.password")), pr)
            if not raw:
                continue
            try:
                found = Autotests.model_validate({**raw, "source": raw.get("source") or addon.name})
            except Exception:  # noqa: BLE001 — кривой ответ аддона не роняет синк
                continue
            if found.state not in AUTOTEST_STATES:
                found.state = "unknown"
            return found
        return None

    _REVIEW_ROUND_KEYS = ("side", "label", "findings", "commit", "ts", "verdict", "ref", "source_key", "full_pass")

    def _import_review_sources(self, ref, comments: list) -> int:
        """Комменты PR → круги истории ревью: сначала аддоны (хук ``pr_review_rounds(cfg, pr, comments)``
        → [круг]; поле ``comment_ids`` — какие комменты круг забрал себе), остальное — треды людей."""
        from . import addons, reviewhist

        consumed: set[str] = set()
        added = 0
        pr = {"project": ref.project, "repo": ref.repo, "pr_id": ref.pr_id}
        for addon in addons.active():
            from ..addon_api import _config
            for raw in addon.call("pr_review_rounds", _config(self.cfg, ()), pr, comments) or []:
                if not isinstance(raw, dict):
                    continue
                consumed.update(str(x) for x in raw.get("comment_ids") or [])
                kwargs = {k: raw[k] for k in self._REVIEW_ROUND_KEYS if k in raw}
                kwargs.setdefault("side", "external")
                kwargs.setdefault("label", addon.name)
                try:
                    res = reviewhist.add_round(self.store, ref, **kwargs)
                except (reviewhist.ReviewError, TypeError, ValueError):   # кривой круг аддона — мимо
                    continue
                added += 0 if res["skipped"] else 1
        try:
            me = self.pr_username()
        except Exception:  # noqa: BLE001 — без логина свои треды тоже попадут, это не страшно
            me = ""
        rest = [c for c in comments if str(c.id) not in consumed]
        added += reviewhist.import_pr_comments(self.store, ref, rest, me)
        self.store.set_workspace_meta(f"review:checked:{ref.project}/{ref.repo}#{ref.pr_id}",
                                      datetime.now(timezone.utc).isoformat())
        return added

    def pr_review_history(self, project: str | None, repo: str | None, pr_id: int, *,
                          fetch_comments: bool = False, max_chars: int = 5000) -> dict:
        """История ревью PR: дотянуть круги из журналов работ и комментов PR, отдать выжимку."""
        from . import reviewhist

        default_project, default_repo = self.default_pr_ref()
        ref = reviewhist.PRRef(pr_id, project or default_project, repo or default_repo)
        if not fetch_comments:
            out = reviewhist.history(self.store, ref, max_chars=max_chars, ensure=False)
            return {**out, "pr_id": pr_id, "project": ref.project, "repo": ref.repo, "cached": True}
        source = self._pr_source_branch(ref, online=True)
        if source:
            self._link_jobs_by_branch([(ref, source)])
        reviewhist.import_job_reviews(self.store, ref, source)
        warning = ""
        if self.pr_client is not None:
            try:
                self._import_review_sources(ref, self.pr_client.pr_comments(ref.project, ref.repo, pr_id))
            except Exception as exc:  # noqa: BLE001 — треды не достали, история из журналов всё равно есть
                warning = f"комменты PR не прочитаны: {exc}"
        reviewhist.relink(self.store, ref)    # дёшево; чинит связи, записанные до 3.4.1 не по порядку
        out = reviewhist.history(self.store, ref, max_chars=max_chars)
        out.update(pr_id=pr_id, project=ref.project, repo=ref.repo)
        if warning:
            out["warning"] = warning
        return out

    def _pr_source_branch(self, ref, *, online: bool) -> str:
        """Ветка-источник PR: из снапшота синка, иначе (online) — у хостинга."""
        for pr in self.store.latest_prs():
            if (pr.id, pr.project, pr.repository) == (ref.pr_id, ref.project, ref.repo) and pr.source_branch:
                return pr.source_branch if self._pr_url_matches(pr) else ""
        if online and self.pr_client is not None:
            try:
                pr = self.pr_client.pr(ref.project, ref.repo, ref.pr_id)
                return pr.source_branch if self._pr_url_matches(pr) else ""
            except Exception:  # noqa: BLE001
                return ""
        return ""

    def _pr_server(self) -> SplitResult | None:
        """Сервер Git берём из веб-адреса провайдера, сверяя его с клиентом PR."""
        try:
            if self.workspace and self.workspace.provider != self.provider:
                return None
            if self.provider == "github":
                cfg = self.cfg.github
                base = cfg.web_url
                if self.pr_client is not None and (
                    not self.github or self.github.web_url.rstrip("/") != base.rstrip("/")
                    or self.github.api_url.rstrip("/") != cfg.api_url.rstrip("/")
                ):
                    return None
                api = urlsplit(cfg.api_url)
                web = urlsplit(base)
                if (api.scheme != "https" or api.username is not None or api.query or api.fragment
                        or api.port == 0 or (api.port or 443) != (web.port or 443)):
                    return None
                if (api.hostname != web.hostname
                        and (api.hostname, web.hostname) != ("api.github.com", "github.com")):
                    return None
            elif self.provider == "jira" and (not self.workspace or self.workspace.bitbucket_enabled):
                base = self.cfg.bitbucket.base_url
                if self.pr_client is not None and (
                    not self.bitbucket or self.bitbucket.base_url.rstrip("/") != base.rstrip("/")
                ):
                    return None
                web = urlsplit(base)
            else:
                return None
            if (web.scheme != "https" or not web.hostname or web.username is not None
                    or web.query or web.fragment or web.port == 0):
                return None
            return web
        except (AttributeError, TypeError, ValueError):
            return None

    def _pr_url_matches(self, pr) -> bool:
        """У PRRef нет URL; у снимка PR адрес не должен противоречить конфигу."""
        if not getattr(pr, "url", ""):
            return True
        server = self._pr_server()
        if not server:
            return False
        try:
            url = urlsplit(pr.url)
            path = (f"/{pr.project}/{pr.repository}/pull/{pr.id}" if self.provider == "github" else
                    f"/projects/{pr.project}/repos/{pr.repository}/pull-requests/{pr.id}")
            expected = server.path.rstrip("/") + path
            return (url.scheme == server.scheme and url.hostname == server.hostname
                    and url.username is None and url.port != 0 and (url.port or 443) == (server.port or 443)
                    and url.path.removesuffix("/overview").rstrip("/").lower() == expected.lower())
        except (AttributeError, TypeError, ValueError):
            return False

    def _origin_slug(self, address: str, server: SplitResult) -> str:
        from .checkout_pr import origin_slug
        return origin_slug(address, server, self.provider)

    def _job_remote(self, job, branch: str) -> str:
        from . import jobspace
        from .store import JobWorktreeConflict

        server = self._pr_server()
        if not server:
            return ""
        try:
            copy = self.store.job_worktree(job.id)
            if not copy or copy["meta"]["branch"] != branch:
                return ""
            meta = copy["meta"]
            identity = jobspace._checked_worktree(Path(copy["ref"]), Path(meta["repo"]), branch, jobspace._run)
            if any(meta.get(k) != v for k, v in identity.registration_meta().items()):
                return ""
            remotes = set()
            for flags in ((), ("--push",)):
                cmd = ["git", "-C", copy["ref"], "remote", "get-url", *flags, "--all", "origin"]
                code, url = jobspace._run(cmd)
                if code or len(url.splitlines()) != 1:
                    return ""
                remotes.add(self._origin_slug(url, server))
            return remotes.pop() if len(remotes) == 1 else ""
        except (JobWorktreeConflict, jobspace.JobSpaceError, OSError, KeyError, ValueError):
            return ""

    def _link_jobs_by_branch(self, prs: list) -> int:
        """Привязать к PR активные (и отложенные) работы, чья ветка в журнале — ветка PR.

        prs — [(PRRef | PR, source_branch)]. Без привязки работа теряет свои круги ревью в истории PR."""
        conn = self.store.conn
        if conn.in_transaction:
            return 0
        generation = conn.execute("PRAGMA data_version").fetchone()[0]
        by_branch: dict[str, list] = {}
        for status in ("active", "paused"):
            for job in self.store.list_jobs(status=status):
                branch = next((r.branch for r in reversed(job.records) if r.branch), "")
                if branch:
                    by_branch.setdefault(branch, []).append(job)
        candidates: dict[tuple, set] = {}
        for ref, source in prs:
            if not source or source in ("main", "master", "develop", "dev") or source.startswith("release"):
                continue   # общие ветки: по ним работы не узнать
            pr_id = getattr(ref, "pr_id", None) or ref.id
            project = getattr(ref, "project", "")
            repo = getattr(ref, "repo", None) or getattr(ref, "repository", "")
            if project and repo and source in by_branch and self._pr_url_matches(ref):
                candidates.setdefault((source, f"{project}/{repo}".lower()), set()).add((pr_id, project, repo))
        links = []
        for (source, remote), refs in candidates.items():
            if len(refs) != 1:
                continue
            pr_id, project, repo = next(iter(refs))
            matches = [job for job in by_branch[source] if self._job_remote(job, source) == remote]
            if len(matches) != 1:
                continue
            job = matches[0]
            if any((p.pr_id, p.project, p.repo) == (pr_id, project, repo) for p in job.prs):
                continue
            links.append((job.uid, pr_id, project, repo))
        if not links:
            return 0
        with self.store.job_write():
            if generation != conn.execute("PRAGMA data_version").fetchone()[0]:
                return 0
            for link in links:
                self.store._link_job_pr(*link)
        return len(links)

    def review_brief(self, project: str, repo: str, pr_id: int) -> "dict | None":
        """История ревью PR коротко (без сети): открыто, повтор отклонённого в последнем внешнем круге."""
        from . import reviewhist

        try:
            return reviewhist.brief(self.store, reviewhist.PRRef(pr_id, project, repo))
        except Exception:  # noqa: BLE001 — подсказка, не повод ронять сборки/доску
            return None

    def _sync_review_rounds(self, prs: list, limit: int = 10) -> None:
        """Rotate the bounded sync budget even when the first PRs fail."""
        from . import reviewhist

        if self.pr_client is None or not prs:
            return
        ordered = sorted(prs, key=lambda p: (p.project, p.repository, p.id))
        cursor = self.store.get_workspace_meta("review:cursor") or ""
        start = int(cursor) % len(ordered) if cursor.isdecimal() else 0
        for pr in (ordered[start:] + ordered[:start])[:limit]:
            if not (pr.project and pr.repository):
                continue
            try:
                ref = reviewhist.PRRef(pr.id, pr.project, pr.repository)
                self._import_review_sources(ref, self.pr_client.pr_comments(pr.project, pr.repository, pr.id))
            except Exception:  # noqa: BLE001 — не прочитали сейчас, прочитаем в следующий синк
                continue
        if len(ordered) > limit:
            self.store.set_workspace_meta("review:cursor", str((start + limit) % len(ordered)))

    def run_autotests(self, project: str | None, repo: str | None, pr_id: int, options: dict | None = None,
                      *, expected_head: str = "") -> dict:
        """Запустить автотесты PR через аддон (хук ``pr_autotests_run(cfg, pr, options)``) — ВНЕШНЯЯ запись."""
        from . import addons

        from ..addon_api import _config

        if not isinstance(expected_head, str) or not expected_head.strip():
            raise ValueError("Для запуска нужен expected_head подтверждённого PR")
        active = addons.active()
        runners = [a for a in active if a.has("pr_autotests_run")]
        if not runners:
            raise ValueError("Запускать автотесты этого PR некому: нет хука pr_autotests_run")
        # _autotests берёт первый ответ. Нельзя проверить один источник и запустить другой.
        if len(runners) != 1 or [a for a in active if a.has("pr_autotests")] != runners:
            raise ValueError("Не удалось однозначно определить аддон проверки и запуска автотестов")
        addon = runners[0]
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        client = self._require_prs()
        pr = client.pr(project, repo, pr_id)
        if not project or not repo or (pr.project, pr.repository, pr.id) != (project, repo, pr_id):
            raise ValueError("Получен другой PR")
        if pr.state != "OPEN":
            raise ValueError("Для запуска нужен открытый PR")
        if pr.latest_commit and pr.latest_commit != expected_head:
            raise ValueError("Head PR не совпадает с expected_head")
        addon.error = ""
        self._queue_cache = None
        self._fill_builds(pr)
        if pr.ci_unavailable or pr.queue_unavailable:
            raise ValueError("CI или очередь Jenkins недоступны")
        if addon.error or not pr.autotests or pr.autotests.state == "unknown":
            raise ValueError(f"Статус автотестов недоступен: {addon.error or addon.name}")
        if pr.tests_pending or any(b.kind != "other" and b.state == "INPROGRESS" for b in pr.builds):
            raise ValueError("Автотесты уже в очереди или выполняются")
        if pr.latest_commit != expected_head or client.latest_commit(project, repo, pr_id) != expected_head:
            raise ValueError("Head PR не совпадает с expected_head")
        result = addon.call("pr_autotests_run", _config(self.cfg, ("bitbucket.token", "bitbucket.password")),
                            pr, dict(options or {}))
        if addon.error or not result or (isinstance(result, dict) and (
            result.get("error") or result.get("errors") or result.get("ok") is False or result.get("success") is False
        )):
            raise ValueError(f"Аддон {addon.name} не подтвердил запуск: {addon.error or 'ошибка ответа'}")
        return {"ok": True, "source": addon.name, **(result if isinstance(result, dict) else {"message": str(result)})}

    _QUEUE_TTL = 60.0

    def queue_error_key(self) -> str:
        return f"ci:queue_error:{self.store.workspace_id}" if self.store is not None else ""

    def _jenkins_queue(self) -> set[QueueRef]:
        """Очередь Jenkins — один запрос на проход синка (кеш на минуту); нет доступа — пусто.

        Нет прав (401/403/404) — не молча: текст ошибки ложится в meta ``ci:queue_error:<ws>``
        (его показывают doctor и ``jwu builds``), снимается, когда очередь снова читается.
        """
        import time as _time

        if self.jenkins is None or getattr(self.jenkins, "auth", None) is None:
            self._queue_unavailable = False
            return set()
        cached = getattr(self, "_queue_cache", None)
        if cached and _time.monotonic() - cached[0] < self._QUEUE_TTL:
            return cached[1]
        error, ok = "", False
        try:
            refs = self.jenkins.queued_refs()
            ok = True
        except JenkinsError as exc:
            refs = set()
            if exc.status_code in (401, 403, 404):
                error = f"очередь Jenkins недоступна: нет прав у токена (HTTP {exc.status_code})"
        except Exception:  # noqa: BLE001 — состояние очереди неизвестно
            refs = set()
        self._queue_unavailable = not ok
        self._queue_cache = (_time.monotonic(), refs)
        self._queue_error = error
        return refs

    def _persist_queue_status(self):
        key = self.queue_error_key()
        error = getattr(self, "_queue_error", "")
        ok = hasattr(self, "_queue_cache") and not getattr(self, "_queue_unavailable", True)
        if key:
            try:
                if error:
                    if self.store.get_meta(key) != error:
                        self.store.set_meta(key, error)
                        logging.getLogger(__name__).warning(error)
                elif ok and self.store.get_meta(key):
                    self.store.delete_meta(key)
            except Exception:  # noqa: BLE001
                pass
    def _fill_tasks(self, pr: PR) -> None:
        """Счётчики задач на комментах (один запрос; у GitHub задач нет — молча 0)."""
        client = self.pr_client
        counter = getattr(client, "pr_task_count", None)
        if counter is None or not (pr.project and pr.repository):
            return
        try:
            pr.tasks_open, pr.tasks_resolved = counter(pr.project, pr.repository, pr.id)
        except Exception:  # noqa: BLE001 — счётчик не критичен
            pass

    def prs(self, view: str = "review", *, with_conflicts: bool = True,
            with_builds: bool = True) -> list[PR]:
        prs = self._require_prs().dashboard_prs(view)
        for pr in prs:
            if with_conflicts:
                self._fill_merge_status(pr)
            if with_builds:
                self._fill_builds(pr)
            self._fill_tasks(pr)
        if with_builds and self.store is not None:
            self.store.attach_ci_history(prs)
        return prs

    # --- дифф, комментарии и ревью PR (оба провайдера) ----------------------- #

    def pr_diff(self, project: str | None, repo: str | None, pr_id: int, *,
                path: str | None = None, max_chars: int | None = None,
                include: list[str] | None = None, exclude: list[str] | None = None,
                context: int | None = None, ignore_whitespace: bool = False) -> str:
        """Совместимый текстовый интерфейс."""
        return self.pr_diff_view(project, repo, pr_id, path=path, max_chars=max_chars,
                                 include=include, exclude=exclude, context=context,
                                 ignore_whitespace=ignore_whitespace)["diff"]

    def pr_diff_view(self, project: str | None, repo: str | None, pr_id: int, *,
                     path: str | None = None, max_chars: int | None = None,
                     include: list[str] | None = None, exclude: list[str] | None = None,
                     context: int | None = None, ignore_whitespace: bool = False,
                     numbered: bool = False) -> dict:
        """Читательское представление PR. Привязка комментариев читает исходный diff отдельно."""
        if not isinstance(ignore_whitespace, bool):
            raise ValueError("ignore_whitespace: нужно логическое значение")
        for name, value in (("context", context), ("max_chars", max_chars)):
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError(f"{name}: нужно целое число ≥ 0")
        for patterns in (include, exclude):
            if patterns is not None and (not isinstance(patterns, list) or any(
                    not isinstance(p, str) or not p for p in patterns)):
                raise ValueError("include/exclude: нужен список непустых glob-шаблонов")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        args = (project or default_project, repo or default_repo, pr_id)
        bitbucket = isinstance(client, BitbucketClient)
        if bitbucket:
            text = client.pr_diff(*args, path=path, context=3 if context is None else context,
                                  ignore_whitespace=ignore_whitespace)
        else:
            if context is not None or ignore_whitespace:
                raise ValueError("GitHub PR diff не поддерживает context и ignore_whitespace")
            # Match exact paths against headers only; the raw client is also used for anchors.
            text = client.pr_diff(*args)
        return {"pr": pr_id, "path": path, **diffmap.view(
            text, include=include, exclude=exclude, exact=None if bitbucket else path,
            numbered_lines=numbered, max_chars=max_chars, upstream_known=bitbucket)}

    def pr_head(self, project: str, repo: str, pr_id: int, expected: str | None = None) -> str:
        from .pr_revision import checked_head

        return checked_head(self._require_prs(), project, repo, pr_id, expected)

    @_marks_pr
    def pr_comment_add(
        self, project: str | None, repo: str | None, pr_id: int, text: str, *,
        parent_id: int | str | None = None, path: str | None = None, line: int | None = None,
        line_type: str | None = None, side: str | None = None, expected_head: str | None = None,
    ) -> dict:
        """Коммент к PR: общий, ответ в тред (``parent_id``) или на строку файла.

        У inline-коммента тип строки (ADDED/CONTEXT/REMOVED) и сторона берутся из диффа
        PR: иначе Bitbucket создаёт коммент без привязки к диффу. Строки нет в диффе —
        ``DiffLineError`` ДО отправки. После отправки коммент перечитывается, и в ответ
        добавляются ``anchored`` (привязался ли) и ``line_type``/``file_type``.

        ВНЕШНЯЯ запись — звать после подтверждения пользователя.
        """
        text = (text or "").strip()
        if not text:
            raise ValueError("Пустой комментарий")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        if parent_id is not None or not path or line is None:
            if expected_head is not None:
                if path and parent_id is None:
                    raise ValueError("Для inline-комментария нужна строка")
                self.pr_head(project, repo, pr_id, expected_head)
            return client.pr_comment_add(project, repo, pr_id, text, parent_id=parent_id,
                                         path=path, line=line)
        # Контекст 10 строк — как в веб-интерфейсе Bitbucket: коммент на строку контекста
        # чуть дальше от правки там тоже цепляется.
        diff = client.pr_diff(project, repo, pr_id, path=path, context=10)
        kind, file_type = diffmap.locate(diff, path, int(line), side=side, line_type=line_type)
        if expected_head is not None:
            self.pr_head(project, repo, pr_id, expected_head)
        if expected_head is not None and isinstance(client, GitHubClient):
            from .pr_revision import github_inline

            raw = github_inline(client, project, repo, pr_id, text, path, line, file_type, expected_head)
        else:
            raw = client.pr_comment_add(project, repo, pr_id, text, path=path, line=int(line),
                                        line_type=kind, file_type=file_type)
        raw = dict(raw)
        raw.update({"line_type": kind, "file_type": file_type,
                    "anchored": self._comment_anchored(client, project, repo, pr_id, raw)})
        if raw["anchored"] is False:
            raw["warning"] = (f"Коммент #{raw.get('id')} создан, но к строке {path}:{line} в диффе "
                              f"не привязался — виден только в общей ленте. Удали его "
                              f"(jwu_pr_comment_delete) и проверь строку по jwu_pr_diff(numbered=True).")
        return raw

    @staticmethod
    def _comment_anchored(client, project: str, repo: str, pr_id: int, raw: dict) -> bool | None:
        """Привязан ли свежий inline-коммент к диффу. None — проверить не удалось."""
        if isinstance(client, GitHubClient):
            # GitHub отвечает 422 на строку вне диффа; созданный коммент без line/position — устарел
            return raw.get("line") is not None or raw.get("position") is not None
        cid = str(raw.get("id", ""))
        try:
            comments = client.pr_comments(project, repo, pr_id)
        except Exception:  # noqa: BLE001 — коммент уже отправлен, проверка вторична
            return None
        for c in comments:
            if c.id == cid:
                return c.anchor_idx >= 0 and bool(c.context)
        return None

    def _pr_destination(self):
        return self.github.api_url if self.github else self._require_prs().base_url

    def _pr_comment_plan(self, project, repo, pr_id, comment_id, raw, head, text):
        github = self.github is not None
        author = (raw.get("user") or {}).get("login") if github else (raw.get("author") or {}).get("name")
        self._ensure_mine(author, f"Комментарий #{comment_id}", pr=True)
        before = raw.get("body" if github else "text")
        version = raw.get("updated_at" if github else "version")
        if (str(raw.get("id")) != str(comment_id) or not isinstance(before, str)
                or (not github and type(version) is not int)):
            raise ValueError("Не подтверждены номер, текст или версия комментария")
        plan = dict(project=project, repo=repo, pr_id=pr_id, comment_id=str(comment_id), head=head,
                    action="delete" if text is None else "edit", before=before, after=text,
                    author=author, version=version, kind=raw.get("_kind"))
        return dict(plan, plan_id=self._preview_id(self._pr_destination(), plan))

    def pr_comment_preview(self, project, repo, pr_id, comment_id, text=None):
        if text is not None and not text.strip():
            raise ValueError("Для правки нужен непустой текст")
        head = self.pr_head(project, repo, pr_id)
        raw = self._require_prs().pr_comment_get(project, repo, pr_id, comment_id)
        return self._pr_comment_plan(project, repo, pr_id, comment_id, raw, head,
                                     text.strip() if text is not None else None)

    def pr_comment_update(self, project: str | None, repo: str | None, pr_id: int,
                          comment_id: int | str, text: str, *, expected_head: str | None = None,
                          expected_plan: str = "") -> dict:
        """Поправить СВОЙ коммент в PR. ВНЕШНЯЯ запись — после подтверждения."""
        text = (text or "").strip()
        if not text:
            raise ValueError("Пустой текст — для удаления есть jwu_pr_comment_delete")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        raw = client.pr_comment_get(project, repo, pr_id, comment_id)
        if isinstance(client, GitHubClient):
            author = ((raw.get("user") or {}).get("login", "") or "")
            before = raw.get("body", "") or ""
        else:
            author = ((raw.get("author") or {}).get("name", "") or "")
            before = raw.get("text", "") or ""
        if expected_head is None:
            self._ensure_mine(author, f"Комментарий #{comment_id}", pr=True)
        else:
            self.pr_head(project, repo, pr_id, expected_head)
            plan = self._pr_comment_plan(project, repo, pr_id, comment_id, raw, expected_head, text)
            if expected_plan != plan["plan_id"]:
                raise ValueError("Комментарий или правка изменились. Повторите превью и согласование.")
        if isinstance(client, GitHubClient):
            client.pr_comment_update(project, repo, pr_id, comment_id, text, kind=raw.get("_kind", "pull"))
        else:
            client.pr_comment_update(project, repo, pr_id, comment_id, text, int(raw.get("version", 0) or 0))
        return {"id": str(comment_id), "before": before, "after": text}

    def _preview_id(self, destination: str, payload: dict) -> str:
        data = json.dumps([self.store.workspace_id, destination, payload], sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(data.encode()).hexdigest()

    @_marks_pr
    def pr_reviewers(self, project: str, repo: str, pr_id: int, *, add: list[str], remove: list[str],
                     dry_run: bool = True, expected_plan: str = "", user_approved: bool = False) -> dict:
        """Replace only the requested logins on an explicitly selected, owned Bitbucket PR."""
        from .bitbucket import BitbucketError

        client = self._require_bitbucket()
        if pr_id <= 0 or not all(re.fullmatch(r"[\w~][\w.~-]*", v) for v in (project, repo)):
            raise ValueError("Нужны точные project, repo и номер PR")
        if not dry_run and not (user_approved and expected_plan):
            raise ValueError("Нужны подтверждение и plan_id из превью")

        def logins(names):
            if any(not isinstance(n, str) or not n or any(c.isspace() or ord(c) < 32 for c in n) for n in names):
                raise ValueError("Нужны точные логины ревьюеров")
            if len({n.casefold() for n in names}) != len(names):
                raise ValueError("Повторяющиеся или противоречивые логины")
            return names

        def snapshot():
            raw = client.pr_raw(project, repo, pr_id)
            target = (raw.get("toRef") or {}).get("repository") or {}
            head = (raw.get("fromRef") or {}).get("latestCommit")
            if (raw.get("id") != pr_id or raw.get("state") != "OPEN" or not head
                    or type(raw.get("version")) is not int or not raw.get("title") or not (raw.get("toRef") or {}).get("displayId")
                    or not isinstance(raw.get("reviewers"), list)
                    or (target.get("project") or {}).get("key", "").casefold() != project.casefold()
                    or target.get("slug", "").casefold() != repo.casefold()):
                raise ValueError("Не подтверждены открытый PR, репозиторий, версия, HEAD или ревьюеры")
            author = ((raw.get("author") or {}).get("user") or {}).get("name", "")
            self._ensure_mine(author, f"PR #{pr_id}", pr=True)
            names = logins([(r.get("user") or {}).get("name") for r in raw["reviewers"]])
            return raw, names, head, author

        logins(add + remove)
        raw, before, head, author = snapshot()
        if author.casefold() in {n.casefold() for n in add}:
            raise ValueError("Нельзя добавить автора")
        if any(n not in before and n.casefold() in {v.casefold() for v in before} for n in remove):
            raise ValueError("Укажите логин ревьюера в точном регистре")
        after = logins([n for n in before if n not in remove] + [n for n in add if n not in before])
        plan = dict(project=project, repo=repo, pr_id=pr_id, author=author, version=raw["version"],
                    head=head, before=before, after=after, server=client.base_url)
        plan_id = self._preview_id(client.base_url, {**plan, "title": raw["title"],
                                                  "description": raw.get("description"), "target": raw["toRef"]["displayId"]})
        result = {**plan, "plan_id": plan_id, "dry_run": dry_run, "updated": False, "unchanged": before == after}
        if dry_run or before == after:
            return result
        if expected_plan != plan_id:
            raise ValueError("PR или план изменился. Получите новое превью")
        error = None
        try:
            client.set_reviewers(project, repo, pr_id, raw, after)
        except (BitbucketError, ValueError) as exc:
            error = str(exc)
        try:
            current, actual, current_head, _ = snapshot()
        except (BitbucketError, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"Изменение PR не подтверждено, сверьте PR без повтора PUT: {exc}") from exc
        if (set(actual) != set(after) or current_head != head or current["version"] <= raw["version"]
                or any(current.get(k) != raw.get(k) for k in ("title", "description"))
                or current["toRef"].get("displayId") != raw["toRef"].get("displayId")):
            raise ValueError(f"{error or 'После PUT состояние PR расходится с планом'}. Ревьюеры: {actual}. Не повторяйте PUT")
        return {**result, "updated": error is None, "verified": True, "response_uncertain": error is not None,
                "new_version": current["version"], "warning": error}

    @_marks_pr
    def pr_update(self, project: str | None, repo: str | None, pr_id: int, *,
                  title: str | None = None, description: str | None = None) -> dict:
        """Поправить заголовок/описание СВОЕГО PR. ВНЕШНЯЯ запись — после подтверждения."""
        if title is None and description is None:
            raise ValueError("Нечего менять: заголовок или описание")
        if title is not None and not title.strip():
            raise ValueError("Пустой заголовок")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        pull = client.pr(project, repo, pr_id, with_merge=False)
        if isinstance(client, GitHubClient):
            author = pull.author
        else:
            author = ((client.pr_raw(project, repo, pr_id).get("author") or {}).get("user") or {}).get("name", "")
        self._ensure_mine(author, f"PR #{pr_id}", pr=True)
        client.pr_update(project, repo, pr_id, title=title, description=description)
        return {"pr": pr_id, "before": {"title": pull.title, "description": pull.description},
                "after": {k: v for k, v in (("title", title), ("description", description)) if v is not None}}

    def pr_task_update(self, task_id: int, text: str) -> PRTask:
        """Поправить текст СВОЕЙ задачи на комменте PR (до 10 слов)."""
        text = check_task_text(text)
        client = self._require_bitbucket()
        raw = client.task_get(task_id)
        self._ensure_mine(((raw.get("author") or {}).get("name", "") or ""), f"Задача #{task_id}", pr=True)
        return client.task_update_text(task_id, text)

    def pr_task_delete(self, task_id: int) -> dict:
        client = self._require_bitbucket()
        raw = client.task_get(task_id)
        self._ensure_mine(((raw.get("author") or {}).get("name", "") or ""), f"Задача #{task_id}", pr=True)
        client.task_delete(task_id)
        return {"id": int(task_id), "deleted": True, "text": raw.get("text", "") or ""}

    def pr_comment_delete(self, project: str | None, repo: str | None, pr_id: int,
                          comment_id: int | str, *, expected_head: str | None = None, expected_plan: str = "") -> dict:
        """Удалить СВОЙ коммент в PR. Чужой — отказ. ВНЕШНЯЯ запись — после подтверждения."""
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        login = (self.pr_username() or "").casefold()
        raw = client.pr_comment_get(project, repo, pr_id, comment_id)
        if isinstance(client, GitHubClient):
            author = ((raw.get("user") or {}).get("login", "") or "")
        else:
            author = ((raw.get("author") or {}).get("name", "") or "")
        if not login or author.casefold() != login:
            raise ValueError(f"Комментарий #{comment_id} — не твой (автор {author or '?'}), "
                             f"jwu удаляет только свои.")
        text = raw.get("body") if isinstance(client, GitHubClient) else raw.get("text")
        if expected_head is not None:
            self.pr_head(project, repo, pr_id, expected_head)
            plan = self._pr_comment_plan(project, repo, pr_id, comment_id, raw, expected_head, None)
            if expected_plan != plan["plan_id"]:
                raise ValueError("Комментарий изменился. Повторите превью и согласование.")
        if isinstance(client, GitHubClient):
            client.pr_comment_delete(project, repo, pr_id, comment_id, kind=raw.get("_kind", "pull"))
        else:
            client.pr_comment_delete(project, repo, pr_id, comment_id, int(raw.get("version", 0) or 0))
        return {"id": str(comment_id), "deleted": True, "text": text or ""}

    @_marks_pr
    def pr_review(self, project: str | None, repo: str | None, pr_id: int, status: str,
                  body: str = "", *, expected_head: str | None = None) -> dict:
        """Мой статус ревью на PR: APPROVED | NEEDS_WORK | UNAPPROVED. ВНЕШНЯЯ запись."""
        status = (status or "").upper().replace("-", "_")
        if status not in ("APPROVED", "NEEDS_WORK", "UNAPPROVED"):
            raise ValueError("Статус ревью: APPROVED | NEEDS_WORK | UNAPPROVED")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        login = self.pr_username()
        if expected_head is not None:
            project, repo = project or default_project, repo or default_repo
            self.pr_head(project, repo, pr_id, expected_head)
            if isinstance(client, GitHubClient):
                from .pr_revision import github_review

                return github_review(client, project, repo, pr_id, status, body, expected_head)
        if isinstance(client, GitHubClient):
            return client.pr_review(project or default_project, repo or default_repo, pr_id,
                                    login, status, body=body)
        if not login:
            raise ValueError("Не знаю свой логин Bitbucket — задай jira.username в конфиге")
        return client.pr_review(project or default_project, repo or default_repo, pr_id, login, status)

    def pr_draft_from_job(self, job_id: int) -> tuple[str, str]:
        """(заголовок, описание) PR из работы: ключ задачи + название, описание из журнала."""
        job = self.store.get_job(job_id)
        if job is None:
            raise ValueError(f"Работа #{job_id} не найдена в этом воркспейсе")
        return self._pr_draft(job)

    @staticmethod
    def _pr_draft(job) -> tuple[str, str]:
        anchor = job.task_key or job.feature_key
        title = f"{anchor}: {job.title}" if anchor and job.title else (job.title or anchor)
        return title, job_description_text(job)

    def create_pr_for_job(self, project: str | None, repo: str | None, *, source: str | None,
                          target: str, title: str | None, description: str, reviewers: list[str],
                          from_job: int | None, dry_run: bool, expected_plan: str | None = None) -> dict:
        """Create once; a subsequent local failure must not look like a failed POST."""
        from . import gitinfo, job_access, jobgit

        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        job = None
        uses_draft = from_job is not None and (not title or not description)
        if from_job is not None:
            job = self.store.get_job(from_job)
            if not job or job.status != "active":
                raise ValueError("Нужна активная работа выбранного воркспейса")
            copy = self.store.job_worktree(job.id)
            if copy:
                branch, _ = jobgit.checkout_state(Path(copy["ref"]), copy)
                if not branch or (source and source != branch):
                    raise ValueError("Ветка не совпадает с рабочей копией")
                if self._job_remote(job, branch) != f"{project}/{repo}".lower():
                    raise ValueError("Не подтверждён репозиторий рабочей копии")
                source = branch
            if uses_draft:
                draft_title, draft_body = self._pr_draft(job)
                title, description = title or draft_title, description or draft_body
        else:
            source = source or gitinfo.head_state(Path.cwd())[0]
        if not source or not source.strip() or not target or not project or not repo:
            raise ValueError("Укажите репозиторий, ветку-источник и целевую ветку")
        title = (title or source).strip()
        preview = {"from": source, "to": target, "title": title, "description": description,
                   "reviewers": reviewers, "project": project, "repo": repo, "from_job": from_job}
        if dry_run or expected_plan or (uses_draft and expected_plan is not None):
            identity = (job.uid, job.lifecycle_token) if job else None
            plan_id = self._preview_id(self._pr_destination(), dict(preview, identity=identity))
            if dry_run:
                return dict(preview, plan_id=plan_id)
            if expected_plan != plan_id:
                raise ValueError("Нужно актуальное превью PR. Сверьте черновик и передайте expected_plan.")

        def check_assignment():
            job_access.require_write(self.store, job.id, external=True)
            expected = (job.lifecycle_token, "active", job.assigned_key, job.assigned_session)
            if (self.store.job_assignment_state(job.id, job.uid) != expected
                    or self.store.job_worktree(job.id) != copy):
                raise ValueError("Работа, исполнитель или рабочая копия изменились")

        # GitHub requests reviewers with another POST. Defer it until the job is revalidated.
        github = self.github if job is not None else None
        deferred = [name for name in reviewers if name] if github else []
        if job is not None:
            with self.store.job_write():
                check_assignment()
        pull = self.pr_create(project, repo, source=source, target=target, title=title,
                              description=description, reviewers=[] if deferred else reviewers)
        result = pull.model_dump()
        if job is not None:
            try:
                with self.store.job_write():
                    check_assignment()
                    if (pull.id <= 0 or pull.target_branch != target
                            or (pull.project.casefold(), pull.repository.casefold()) != (project.casefold(), repo.casefold())
                            or pull.source_branch != source):
                        raise ValueError("Работа или PR изменились")
                    self.store._link_job_pr(job.uid, pull.id, pull.project, pull.repository)
                    if not any((link.pr_id, link.project, link.repo) == (pull.id, pull.project, pull.repository)
                               for link in self.store._job_prs(job.uid)):
                        raise ValueError("Привязка не сохранена")
                result["job_linked"] = True
            except Exception:  # POST succeeded; even an unexpected local failure must preserve the receipt.
                result.update(job_linked=False, warning=f"PR #{pull.id} создан, связь с работой #{job.id} "
                              "не подтверждена. Проверьте привязку, не создавайте PR повторно.")
            if deferred:
                result["reviewers_requested"] = False
                if not result["job_linked"]:
                    result["warning"] += " Запрос ревьюерам не отправлен."
                else:
                    try:
                        github._post(f"/repos/{project}/{repo}/pulls/{pull.id}/requested_reviewers",
                                     {"reviewers": deferred})
                        result["reviewers_requested"] = True
                    except Exception:
                        result["warning"] = (f"PR #{pull.id} создан и привязан. Запрос ревьюерам не подтверждён. "
                                             "Сверьте состав ревьюеров, не создавайте PR повторно.")
        return result

    def pr_create(self, project: str | None, repo: str | None, *, source: str, target: str,
                  title: str, description: str = "", reviewers: list[str] | None = None) -> PR:
        """Создать PR. ВНЕШНЯЯ запись — только после подтверждения пользователя."""
        if not (source and target and title.strip()):
            raise ValueError("Нужны ветка-источник, целевая ветка и заголовок")
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        return client.pr_create(project or default_project, repo or default_repo,
                                source=source, target=target, title=title.strip(),
                                description=description, reviewers=reviewers)

    def usual_reviewers(self, limit: int = 6) -> list[dict]:
        """Кого пользователь обычно ставит ревьюверами: по его PR из последнего синка."""
        from collections import Counter

        me = (self.pr_username() or "").casefold()
        counts: Counter = Counter()
        names: dict[str, str] = {}
        for pr in (self.store.latest_prs("mine") if self.store else []):
            for r in pr.reviewers:
                if r.name and r.name.casefold() != me:
                    counts[r.name] += 1
                    names[r.name] = r.display_name or r.name
        return [{"name": n, "display_name": names[n], "prs": c} for n, c in counts.most_common(limit)]

    def find_people(self, query: str, limit: int = 10) -> list[dict]:
        """Человек по тому, как его назвали словами: «Миша Пример», «Тестовский», логин.

        Сначала среди тех, кого пользователь обычно ставит, потом поиск хостинга по началу
        латинского написания каждого слова; выше — у кого совпало больше слов запроса
        (транслит, уменьшительные имена, опечатки — core.people).
        """
        from . import people

        words = [w for w in query.replace(",", " ").split() if len(w) >= 2]
        found: dict[str, dict] = {u["name"]: u for u in self.usual_reviewers(limit=30)}
        if not any(people.score(query, u) == len(words) for u in found.values()):
            client = self._require_prs()
            for w in sorted(words, key=len, reverse=True):
                for key in people.search_keys(w):
                    for u in client.users(key):
                        found.setdefault(u["name"], u)
        ranked = sorted(found.values(), key=lambda u: (-people.score(query, u), u.get("display_name", "")))
        best = people.score(query, ranked[0]) if ranked else 0
        return [{"name": u["name"], "display_name": u.get("display_name", "")}
                for u in ranked if best and people.score(query, u) == best][:limit]

    # --- задачи на комментах PR (Bitbucket tasks) ------------------------- #

    def _require_bitbucket(self) -> BitbucketClient:
        client = self.bitbucket
        if client is None:
            raise ValueError(
                "Задачи на комментах PR есть только у Bitbucket: у GitHub-контура "
                "такого механизма нет (там — чек-листы в теле PR)."
            )
        return client

    def pr_tasks(self, project: str | None, repo: str | None, pr_id: int) -> list[PRTask]:
        client = self._require_bitbucket()
        default_project, default_repo = self.default_pr_ref()
        return client.pr_tasks(project or default_project, repo or default_repo, pr_id)

    @_marks_pr
    def pr_task_add(
        self, project: str | None, repo: str | None, pr_id: int, text: str, *,
        comment_id: int | str | None = None, comment_text: str | None = None,
        path: str | None = None, line: int | None = None,
    ) -> PRTask:
        """Повесить задачу на коммент PR. ВНЕШНЯЯ запись — звать после подтверждения.

        Без ``comment_id`` задача вешается на СВОЙ новый коммент: общий или, если задан
        ``path`` (и ``line``), на строку файла. Текст коммента — ``comment_text``, по
        умолчанию тот же, что у задачи. Текст задачи проверяется: не пустой, до 10 слов.
        """
        text = check_task_text(text)
        client = self._require_bitbucket()
        default_project, default_repo = self.default_pr_ref()
        project = project or default_project
        repo = repo or default_repo
        if comment_id is None:
            # через сервис: у inline-коммента тип строки берётся из диффа (иначе не привяжется)
            raw = self.pr_comment_add(
                project, repo, pr_id, comment_text or text, path=path, line=line
            )
            comment_id = raw.get("id")
            if comment_id is None:
                raise ValueError("Bitbucket не вернул id созданного комментария")
        return client.task_create(comment_id, text)

    def pr_task_set_state(self, task_ids: list[int], state: str) -> list[PRTask]:
        """Закрыть (RESOLVED) / открыть (OPEN) задачи. ВНЕШНЯЯ запись — после подтверждения."""
        if state not in PR_TASK_STATES:
            raise ValueError(f"Недопустимое состояние {state!r}: {' | '.join(PR_TASK_STATES)}")
        client = self._require_bitbucket()
        return [client.task_set_state(int(tid), state) for tid in task_ids]

    def my_reviews(self, *, on: str | None = None) -> list[PR]:
        """PR на ревью, где мой статус — APPROVED или NEEDS_WORK, с датой моего ревью.

        Заполняет у каждого PR `my_review_status` и `my_review_at` (дата из activities,
        epoch ms). Если задан `on` (YYYY-MM-DD, локальная дата) — оставляет только ревью,
        поставленные в этот день; PR без даты моего ревья при фильтре отбрасываются.
        """
        client = self._require_prs()
        login = self.pr_username()
        out: list[PR] = []
        for pr in client.dashboard_prs("review"):
            mine = next((r for r in pr.reviewers if r.name == login), None)
            if mine is None or mine.status not in ("APPROVED", "NEEDS_WORK"):
                continue
            if not (pr.project and pr.repository):
                continue
            ts = client.my_review_at(pr.project, pr.repository, pr.id, login)
            pr.my_review_status = mine.status
            pr.my_review_at = ts
            if on is not None:
                if ts is None:
                    continue
                if datetime.fromtimestamp(ts / 1000).date().isoformat() != on:
                    continue
            out.append(pr)
        return out

    def pr(self, pr_id: int, *, project: str | None = None, repo: str | None = None) -> PR:
        default_project, default_repo = self.default_pr_ref()
        return self._require_prs().pr(
            project or default_project,
            repo or default_repo,
            pr_id,
        )

    # --- sync / changes ------------------------------------------------- #

    def _sync_tasks(self, run_id: int, views: list[str], failures: set[str]) -> dict[str, int]:
        seen: dict[str, Issue] = {}
        key_views: dict[str, set[str]] = {}
        counts: dict[str, int] = {}
        for view in views:
            try:
                issues = self.tasks(view)
            except Exception:  # noqa: BLE001 — кривой вью/JQL не валит синк
                failures.add(f"tasks:{view}")
                continue
            counts[f"tasks:{view}"] = len(issues)
            for issue in issues:
                seen.setdefault(issue.key, issue)
                key_views.setdefault(issue.key, set()).add(view)
        # детальный снапшот: комменты + связанные ветки/PR
        for key in seen:
            try:
                full = self.tasks_client.issue(key, with_dev=True)
            except Exception:  # noqa: BLE001
                failures.update(f"tasks:{view}" for view in key_views[key])
                full = seen[key]
            self.store.save_issue_snapshot(run_id, full, sorted(key_views.get(key, [])))
        return counts

    def _sync_prs(self, run_id: int, views: list[str], failures: set[str]) -> dict[str, int]:
        pr_seen: dict[tuple[str, str, int], PR] = {}
        pr_views: dict[tuple[str, str, int], set[str]] = {}
        counts: dict[str, int] = {}
        for view in views:
            try:
                prs = self.pr_client.dashboard_prs(view)
            except Exception:  # noqa: BLE001
                failures.add(f"prs:{view}")
                continue
            counts[f"prs:{view}"] = len(prs)
            for pr in prs:
                # PR опознаётся вместе с репозиторием: в GitHub нумерация в каждом своя
                ref = (pr.project, pr.repository, pr.id)
                pr_seen.setdefault(ref, pr)
                pr_views.setdefault(ref, set()).add(view)
        for ref, pr in pr_seen.items():
            if pr.project and pr.repository:
                self._fill_merge_status(pr)
                # Сборки по head-коммиту едут в снапшот вместе с PR: красный билд — такое
                # же состояние PR, как конфликт, и дельта «сборка упала» считается по нему.
                self._fill_builds(pr)
                if pr.ci_unavailable or pr.queue_unavailable:
                    failures.add("ci")
                # Счётчики задач на комментах — для состояния «открытые задачи» и дельт.
                self._fill_tasks(pr)
            self.store.save_pr_snapshot(run_id, pr, sorted(pr_views.get(ref, [])))
        # Работы, чья ветка — ветка моего PR, привязать к нему (иначе их круги ревью теряются)
        try:
            self._link_jobs_by_branch([(pr, pr.source_branch) for ref, pr in pr_seen.items()
                                       if "mine" in pr_views.get(ref, set()) and pr.source_branch])
        except Exception:  # noqa: BLE001
            pass
        self._persist_queue_status()
        self._sync_review_rounds(list(pr_seen.values()))
        # Подтянуть статус/assignee задач, на которые ссылаются PR — нужно для
        # колонок «Назначен»/«Статус» в дашборде. PR на чужой релизной задаче
        # никогда не попадёт в mine/mentions, но ключ в branch/title есть.
        self._snapshot_pr_tasks(run_id, list(pr_seen.values()))
        return counts

    def _task_key_from_pr(self, pr: PR) -> str:
        """Ключ задачи, к которой относится PR: из имени ветки, иначе из заголовка.

        В Jira-контуре это ``PROJ-123`` (ветка ``PROJ-123-fix``), в GitHub — номер issue:
        ветка ``42-fix-crash`` (так их называет сам GitHub) либо ``#42`` в заголовке PR.
        """
        if self.provider != "github":
            for src in (pr.source_branch, pr.title):
                match = _PR_TASK_KEY_RE.search(src or "")
                if match:
                    return match.group(1)
            return ""
        return github_task_from_pr(pr, self.cfg.github.owner)

    def _snapshot_pr_tasks(self, run_id: int, prs: list[PR]) -> None:
        """Снапшотим задачи, упомянутые в branch/title PR, если их ещё нет в этом run.

        Jira может прислать другой канонический ключ (старый ключ замёрджен в новый),
        в этом случае запоминаем алиас requested_key → full.key в meta-таблице,
        чтобы дашборд разрезолвил статус/assignee по ключу из ветки PR.
        """
        keys: set[str] = set()
        for pr in prs:
            key = self._task_key_from_pr(pr)
            if key:
                keys.add(key)
        aliases = _load_pr_task_aliases(self.store)
        # Уже снапшотнутые в этом прогоне задачи (из mine/mentions) трогать нельзя:
        # их снапшот богаче (with_dev=True, есть pr_ids/branches), а pr_link-дубль
        # обеднён (pr_ids=[]). Два разных снапшота одного ключа в одном прогоне ломают
        # сравнение в compute_changes — каждый синк заново плодит ложные new_pr.
        existing = self.store.snapshotted_issue_keys(run_id)
        changed = False
        for key in keys:
            if key in existing or aliases.get(key) in existing:
                continue
            try:
                full = self._client_for_key(key).issue(key, with_dev=False)
            except Exception:  # noqa: BLE001 — отсутствующая/недоступная задача не валит синк
                continue
            if full.key not in existing:
                self.store.save_issue_snapshot(run_id, full, ["pr_link"])
                existing.add(full.key)
            if full.key and full.key != key:
                if aliases.get(key) != full.key:
                    aliases[key] = full.key
                    changed = True
            elif key in aliases:
                # ключ снова совпадает сам с собой — алиас устарел
                aliases.pop(key, None)
                changed = True
        if changed:
            self.store.set_workspace_meta(_PR_TASK_ALIAS_META, json.dumps(aliases, ensure_ascii=False))

    def refresh_points(self, items: list[dict]) -> dict:
        """Точечно перечитать PR/задачи, которые поменял сам jwu (пуш, переход, правка PR).

        Снапшоты — в отдельный прогон ``point``: свежие поля видны доске сразу, а база для
        дельт следующего синка остаётся прежней (см. ``Store._NOT_POINT``). Состав вкладок
        не меняется — только данные уже известных PR и задач. → {"refreshed": [ключи пунктов],
        "failed": [записи, что не вышло]}.
        """
        refreshed: list[str] = []
        failed: list[dict] = []
        known = {}
        if any(e.get("kind") == "branch" for e in items):
            known = {(pr.project, pr.repository, pr.id): pr for view in ("mine", "review")
                     for pr in self.store.latest_prs(view)}
        run_id = self.store.start_sync_run(["point"])
        count = 0

        def one_pr(ref: tuple) -> None:
            nonlocal count
            pr = self._require_prs().pr(*ref, with_merge=False)
            if (pr.project, pr.repository, pr.id) != ref:
                raise ValueError("Ответ относится к другому PR")
            if pr.project and pr.repository:
                self._fill_merge_status(pr)
                self._fill_builds(pr)
                self._fill_tasks(pr)
            views = self.store.latest_views(pr=ref)
            self.store.save_pr_snapshot(run_id, pr, views)
            self._persist_queue_status()
            if pr.ci_unavailable or pr.queue_unavailable:
                raise ValueError("Не удалось обновить CI")
            refreshed.append(f"{pr.project}/{pr.repository}#{pr.id}")
            count += 1

        for entry in items:
            try:
                if entry.get("kind") == "pr":
                    one_pr((entry["project"], entry["repo"], int(entry["id"])))
                elif entry.get("kind") == "branch":
                    slug = (entry.get("remote") or "").casefold()
                    refs = [ref for ref, pr in known.items()
                            if f"{ref[0]}/{ref[1]}".casefold() == slug
                            and entry.get("branch") in (pr.source_branch, pr.target_branch)
                            and (not pr.state or pr.state.upper() == "OPEN")]
                    for ref in refs:
                        one_pr(ref)
                elif entry.get("kind") == "issue" and self.tasks_client is not None:
                    issue = self.issue(entry["key"])
                    if issue.key != entry["key"]:
                        raise ValueError("Ответ относится к другой задаче")
                    self.store.save_issue_snapshot(run_id, issue, self.store.latest_views(key=entry["key"]))
                    refreshed.append(issue.key)
                    count += 1
            except Exception:  # noqa: BLE001 — сеть/доступ: попробуем при следующей доске
                failed.append(dict(entry))
        self.store.finish_sync_run(run_id, {"point": count})
        return {"refreshed": refreshed, "failed": failed}

    def _sync_health(self, result: SyncResult, failures: set[str], *, full: bool) -> SyncResult:
        from . import syncstate

        sections = set(result.counts) | failures
        if full and any(key.startswith("prs:") for key in sections):
            if any(key.startswith("prs:") for key in failures):
                failures.add("ci")
            sections.add("ci")
        result.failed_sections = sorted(failures)
        syncstate.record(self.store, self.store.workspace_id, failed=failures, sections=sections, full=full)
        return result

    def _sync_mentions(self, failures: set[str]) -> list[Mention]:
        try:
            return self.collect_mentions(failures=failures)
        except (RuntimeError, OSError):  # отказ провайдера не мешает обновлению остальных секций
            failures.add("mentions")
            return []

    def sync(self) -> SyncResult:
        """Полный синк всех секций в одном прогоне (для `jwu sync`).

        Секции отключённых интеграций пропускаются целиком — и в ``views`` прогона их
        тоже нет, иначе детекция исчезновения решила бы, что вкладка «опустела».
        """
        views: list[str] = []
        if self.tasks_client is not None:
            # «mentions» остаётся в списке вью только ради отметки времени синка в
            # шапке вкладки: снапшотов у упоминаний нет (см. counts ниже).
            views += ["mine", "mentions"]
        if self.pr_client is not None:
            views += ["prs:mine", "prs:review"]
        run_id = self.store.start_sync_run(views)
        counts: dict[str, int] = {}
        new_mentions: list[Mention] = []
        failures: set[str] = set()
        if self.tasks_client is not None:
            counts |= self._sync_tasks(run_id, ["mine"], failures)
            # Упоминания живут отдельной сущностью, вне снапшотов и дельт (см.
            # collect_mentions): их «изменение» — это появление нового упоминания.
            new_mentions = self._sync_mentions(failures)
            if "mentions" not in failures:
                counts["mentions"] = len(new_mentions)
        if self.pr_client is not None:
            counts |= self._sync_prs(run_id, ["mine", "review"], failures)
        if not views:
            failures.add("configuration")
        # counts фиксируем ДО compute_changes: детекция исчезновения (gone/pr_gone)
        # опирается на надёжность прогона по counts, а ради «вкладка реально пуста»
        # vs «фетч упал» это должно быть видно уже для текущего прогона.
        self.store.finish_sync_run(run_id, counts)
        deltas = self.store.compute_changes(run_id, me=self._me_names())
        self.store.add_pending_changes(run_id, deltas)  # копим до явного закрытия
        result = SyncResult(run_id=run_id, counts=counts, deltas=deltas,
                            new_mentions=new_mentions)
        self._notify_after_sync(result)
        return self._sync_health(result, failures, full=True)

    def sync_section(self, section: str) -> SyncResult:
        """Синк одной секции/вкладки: mine | mentions | prs_mine | prs_review."""
        failures: set[str] = set()
        if section == "mentions":
            if self.tasks_client is None:
                raise ValueError("В этом воркспейсе нет провайдера задач")
            run_id = self.store.start_sync_run(["mentions"])
            mentions = self._sync_mentions(failures)
            counts = {} if failures else {"mentions": len(mentions)}
            self.store.finish_sync_run(run_id, counts)
            return self._sync_health(SyncResult(run_id=run_id, counts=counts, deltas=[]), failures, full=False)
        if section == "mine":
            if self.tasks_client is None:
                raise ValueError("В этом воркспейсе нет провайдера задач")
            run_id = self.store.start_sync_run([section])
            counts = self._sync_tasks(run_id, [section], failures)
        elif section in ("prs_mine", "prs_review"):
            if self.pr_client is None:
                raise ValueError("В этом воркспейсе не подключён хостинг репозиториев")
            view = "mine" if section == "prs_mine" else "review"
            run_id = self.store.start_sync_run([f"prs:{view}"])
            counts = self._sync_prs(run_id, [view], failures)
        else:
            raise ValueError(f"Неизвестная секция: {section!r}")
        self.store.finish_sync_run(run_id, counts)  # counts до compute_changes (см. sync())
        deltas = self.store.compute_changes(run_id, me=self._me_names())
        self.store.add_pending_changes(run_id, deltas)  # копим до явного закрытия
        result = SyncResult(run_id=run_id, counts=counts, deltas=deltas)
        self._notify_after_sync(result)
        return self._sync_health(result, failures, full=False)

    def _me_names(self) -> tuple[str, ...]:
        """Мои логин и отображаемое имя — без сети, если личность уже известна."""
        names: list[str] = []
        try:
            login, display, _ = self._identity()
            names += [login, display]
        except Exception:  # noqa: BLE001 — личность не обязательна для дельт
            pass
        names.append(self._configured_username())
        return tuple(n for n in names if n)

    # --- Telegram: ответы боту → заметки ----------------------------------- #

    def poll_telegram_replies(self) -> list[dict]:
        """Забрать новые сообщения боту: команды выполнить, ответы записать заметками.

        Логика — в ``core.bot``; здесь только сборка контекста. Вне демона «/sync»
        будит демон сигналом, если он запущен.
        """
        import os

        from . import bot, notify
        from .daemon_control import SingleInstance, wake

        instance = SingleInstance()
        holder = instance.holder_pid()
        if holder and holder != os.getpid():
            # Бота уже читает демон: второй getUpdates даёт Telegram 409 и рвёт его опрос.
            raise notify.NotifyError(f"Бота читает демон jwu (pid {holder}) — ответы он забирает сам; "
                                     "второй читатель сломал бы ему опрос.")
        sender = self.notifier()
        if sender is None:
            return []
        ws = self.workspace or self.store.get_workspace(self.store.workspace_id)
        if ws is None:
            return []
        names = self._me_names()
        return bot.process_updates(
            self.store, ws, self.cfg, sender, login=names[0] if names else "",
            on_sync=lambda: wake(instance.holder_pid()) is not None,
        )

    # --- уведомления после синка ------------------------------------------ #

    def notifier(self):
        """Отправщик уведомлений по конфигу воркспейса (None — не настроен). Кэшируется."""
        if self._notifier is _UNSET:
            try:
                self._notifier = notify.notifier_from_config(self.cfg)
            except Exception:  # noqa: BLE001 — кривой конфиг уведомлений не ломает синк
                self._notifier = None
        return self._notifier

    NOTIFY_BACKLOG_META = "notify:backlog"   # отложенное тихим синком — уйдёт со следующим обычным
    NOTIFY_UNKNOWN_PREFIX = "notify:backlog:unknown:"

    def _notify_after_sync(self, result: SyncResult) -> None:
        """Хук после ЛЮБОГО сетевого синка: отобрать важное и отправить. Никогда не бросает.

        ``defer_notifications`` (тихий синк — доска /jwu-todo) — не слать, а отложить: события
        копятся в meta воркспейса и уходят вместе со следующим обычным синком, а не теряются.
        """
        if not self.notifications_enabled:
            return
        try:
            deferred = getattr(self, "defer_notifications", False)
            sender = self.notifier()
            if not deferred and sender is None:
                return
            store = self.store
            route = notify.delivery_route(store.workspace_id, sender)
            if self.workspace and self.workspace.id != store.workspace_id:
                route = ""
            with store.job_write():
                deltas, mentions = _read_backlog(store, route)
                deltas.extend(result.deltas)
                mentions.extend(result.new_mentions)
                if not deltas and not mentions:
                    return
                batch = _save_backlog(store, deltas, mentions, route)
            if deferred or not route:
                return
            from . import notifyprefs

            slug = self.workspace.slug if self.workspace else ""
            prefs = notifyprefs.load(self.store)
            note = notify.build_notification(slug, deltas, mentions, kinds=prefs.kinds())
            note.roles = self._notification_roles(note)
            note = notifyprefs.filter_note(note, prefs)
            groups = notify.message_groups(note, links=notify.links_from_config(self.cfg)) if note else []
            if not groups:
                groups = [(None, [], [])]
            while groups:
                text, current_deltas, current_mentions = groups.pop(0)
                key = Service.NOTIFY_UNKNOWN_PREFIX + batch["id"]
                with store.job_write():
                    if route != notify.delivery_route(store.workspace_id, sender):
                        return
                    # Пока получали роли или отправляли, другой синк мог забрать
                    # остаток или дополнить его. Новая версия остаётся в очереди.
                    if json.loads(store.get_workspace_meta(self.NOTIFY_BACKLOG_META) or "{}") != batch:
                        return
                    batch = _save_backlog(store, [d for _, ds, _ in groups for d in ds],
                                          [m for _, _, ms in groups for m in ms], route)
                    if text is None:
                        return
                    store.write_workspace_meta_locked(key, json.dumps({"route": route, "text": text}))
                full_key = store.workspace_meta_key(key)
                try:
                    notifyprefs.deliver(store, sender, text, prefs=prefs)
                except Exception as exc:
                    if not getattr(exc, "delivery_unknown", False):
                        with store.job_write():
                            rest_deltas, rest_mentions = _read_backlog(store, route)
                            _save_backlog(store, current_deltas + rest_deltas, current_mentions + rest_mentions, route)
                            store.conn.execute("DELETE FROM meta WHERE key = ?", (full_key,))
                    raise
                result.notified = True
                store.delete_meta(full_key)
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("сбой уведомления после синка: %s", type(exc).__name__)

    def _notification_roles(self, note: "notify.Notification") -> dict:
        """Моя роль по каждому ключу уведомления + кто перевёл статус и на ком задача.

        Роль — из памяти (снапшоты задач и PR). Для смен статуса — один запрос истории
        изменений на задачу (их в уведомлении единицы). Любая ошибка — уведомление уйдёт
        без ролей, как раньше: синк и доставку это не должно ронять.
        """
        try:
            keys = [d.key for d in note.deltas] + [m.task_key for m in note.mentions]
            if not keys:
                return {}
            issues = {i.key: i for i in self.store.latest_issues(None)}
            status: dict[str, dict] = {}
            for d in note.deltas:
                # «ушла из выборки» — тоже: без «куда, на кого и кто перевёл» она бесполезна
                if (d.kind not in notify.STATUS_KINDS and d.kind != "gone") or d.key in status:
                    continue
                client = self._client_for_key(d.key) if self.tasks_client is not None else None
                if client is None or not hasattr(client, "status_actor"):
                    continue
                try:
                    status[d.key] = client.status_actor(d.key)
                except Exception:  # noqa: BLE001 — без «кто перевёл» уведомление всё равно полезно
                    pass
            for d in note.deltas:
                if d.kind == "gone" and d.key in status:
                    d.detail = notify.explain_gone(status[d.key], issues.get(d.key), me=self._me_names())
            return notify.resolve_roles(
                keys, me=self._me_names(), issues=issues,
                my_prs=self.store.latest_prs("mine"), review_prs=self.store.latest_prs("review"),
                mention_keys=[m.task_key for m in note.mentions], status=status,
            )
        except Exception as exc:  # noqa: BLE001
            logging.getLogger(__name__).warning("роли для уведомления не вычислены: %s", type(exc).__name__)
            return {}

    def pr_selection(self, project: str | None, repo: str | None, pr_id: int, *,
                     brief: bool, page: str | None, start: int, limit: int | None) -> dict:
        """Выборочное чтение PR без CI, истории и локальных работ."""
        client = self.bitbucket
        if client is None:
            raise ValueError("Краткая карточка и страницы PR доступны только для Bitbucket")
        if brief:
            if page is not None or start or limit is not None:
                raise ValueError("brief несовместим с page, start и limit")
            pull = self.pr(pr_id, project=project, repo=repo)
            return pull.model_dump(include={
                "id", "project", "repository", "title", "state", "author", "source_branch",
                "target_branch", "reviewers", "comment_count", "conflicted", "can_merge",
            })
        if page not in ("threads", "commits"):
            raise ValueError("Укажите page: threads или commits")
        if limit is None:
            limit = 5 if page == "threads" else 25
        if type(start) is not int or start < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Нужны start >= 0 и limit от 1 до 100")
        default_project, default_repo = self.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        items, meta = client.pr_section(project, repo, pr_id, page, start=start, limit=limit,
                                        single_page=True)
        result = {"id": pr_id, "project": project, "repository": repo, "page": page, **meta}
        if page == "threads":
            result["comments"] = [c.model_dump() for c in items]
        else:
            result["commits"] = items
        return result

    def pr_detail(self, project: str | None, repo: str | None, pr_id: int) -> "PRDetail":
        """Лениво: PR + статус конфликта + комменты (с дифф-контекстом) + коммиты."""
        client = self._require_prs()
        default_project, default_repo = self.default_pr_ref()
        project = project or default_project
        repo = repo or default_repo
        pr = client.pr(project, repo, pr_id)
        pages = {}
        if isinstance(client, BitbucketClient):
            comments, pages["threads"] = client.pr_section(project, repo, pr_id, "threads")
            commits, pages["commits"] = client.pr_section(project, repo, pr_id, "commits")
        else:
            try:
                comments = client.pr_comments(project, repo, pr_id)
            except Exception:  # noqa: BLE001
                comments = []
            try:
                commits = client.pr_commits(project, repo, pr_id)
            except Exception:  # noqa: BLE001
                commits = []
        # head-коммит, сборки по нему и «в очереди CI» — как в синке (ошибки глушатся там же)
        self._fill_builds(pr)
        self.store.attach_ci_history([pr])
        tasks = [t for c in comments for t in c.tasks]
        pr.tasks_open = sum(1 for t in tasks if not t.resolved)
        pr.tasks_resolved = sum(1 for t in tasks if t.resolved)
        task_key = self._task_key_from_pr(pr)
        notes = self.store.get_notes(pr_note_key(project, repo, pr_id))
        if task_key:
            notes += self.store.get_notes(task_key)
        return PRDetail(pr=pr, comments=comments, commits=commits, notes=notes, task_key=task_key,
                        pages=pages)

    def pr_attachments_dir(self, project: str, repo: str, pr_id: int) -> Path:
        return (self._attachment_root() / "bitbucket" / (_safe_filename(project) or "project")
                / (_safe_filename(repo) or "repo") / str(pr_id))

    def download_pr_attachments(
        self, project: str | None, repo: str | None, pr_id: int, *,
        dest: Optional[Path] = None, detail: "PRDetail | None" = None,
        kinds: Optional[list[str]] = None,
        low_disk_ok: bool = False,
    ) -> list[tuple[PRAttachment, Path]]:
        """Скачать файлы из описания PR и комментов (скриншоты ревьюверов) в dest.

        Возвращает пары (вложение, локальный путь); у вложения есть ``comment_id`` —
        по нему видно, к какой реплике относится картинка. Только Bitbucket: у GitHub
        картинки в комментах — обычные URL, их качать незачем через jwu.
        """
        client = self._require_bitbucket()
        default_project, default_repo = self.default_pr_ref()
        project = project or default_project
        repo = repo or default_repo
        detail = detail or self.pr_detail(project, repo, pr_id)
        items = list(detail.pr.attachments) + [a for c in detail.comments for a in c.attachments]
        dest = Path(dest) if dest is not None else self.pr_attachments_dir(project, repo, pr_id)
        return self._download_files(client, items, dest, kinds, low_disk_ok)

    def build_statuses_for_pr(self, project: str, repo: str, pr_id: int) -> list[BuildStatus]:
        """Статусы CI-сборок по head-коммиту PR (то, что видно на странице PR)."""
        client = self._require_prs()
        sha = client.latest_commit(project, repo, pr_id)
        if not sha:
            return []
        # GitHub ищет сборки только внутри репозитория, Bitbucket — по всему инстансу;
        # project/repo передаём всегда, лишними они не будут.
        return client.build_statuses(sha, project=project, repo=repo)

    def pr_ci(self, project: str, repo: str, pr_id: int) -> dict:
        """CI PR целиком: сборки по head-коммиту (kind: tests | other), сводный статус сборок
        тестов, очередь CI и автотесты от аддона — то, что отдают ``jwu builds`` / ``jwu_builds``."""
        pr = self._require_prs().pr(project, repo, pr_id)
        self._fill_builds(pr)
        if self.store is not None:
            self.store.attach_ci_history([pr])
        tests = pr.autotests
        key = self.queue_error_key()
        return {
            "pr": pr.id, "project": pr.project, "repo": pr.repository, "commit": pr.latest_commit,
            "builds": [b.model_dump() for b in pr.builds],
            "build_state": pr.build_state,
            "ci_unavailable": pr.ci_unavailable,
            "queue_unavailable": pr.queue_unavailable,
            "queue_checked": pr.queue_checked,
            "ci_history": pr.ci_history,
            "ci_warning": pr.ci_warning,
            "build_queued": pr.build_queued,
            "autotests": {**tests.model_dump(), "summary": tests.summary()} if tests else None,
            "queue_error": self._queue_error if hasattr(self, "_queue_error") else
                           ((self.store.get_meta(key) or "") if key else ""),
            "review": self.review_brief(pr.project, pr.repository, pr.id),
        }

    def task_builds(self, issue: Issue) -> tuple[dict[str, list[BuildStatus]], dict[str, dict]]:
        """До пяти OPEN-PR. Пустой список означает успешный ответ; при отказе есть только статус."""
        from collections import Counter

        counts = Counter(p.id for p in issue.pull_requests)
        rows = {}
        for index, link in enumerate(issue.pull_requests):
            if link.status != "OPEN":
                continue
            match = _BITBUCKET_PR_URL_RE.search(link.url) or _GITHUB_PR_URL_RE.search(link.url)
            key = link.id if link.id and counts[link.id] == 1 else ""
            if match:
                project, repo, number = match.groups()
                pr = PR(project=project, repository=repo, id=int(number))
                self._fill_commit_builds(pr)
                key = key or f"{project}/{repo}#{number}"
            else:
                pr = PR(id=0, ci_unavailable=True)
            if not key or key in rows:
                key = f"pull_requests[{index}]"
            rows[key] = (index, pr)
            if len(rows) == 5:
                break
        if self.store is not None:
            self.store.attach_ci_history([pr for _, pr in rows.values()])
        builds = {key: pr.builds for key, (_, pr) in rows.items() if not pr.ci_unavailable}
        status = {key: {"index": index, "commit": pr.latest_commit, "ci_unavailable": pr.ci_unavailable,
                        "ci_history": pr.ci_history, "ci_warning": pr.ci_warning}
                  for key, (index, pr) in rows.items()}
        return builds, status

    def build_statuses_for_pr_url(self, url: str) -> list[BuildStatus]:
        """Статусы сборок по URL PR из карточки задачи (парсит project/repo/id из URL)."""
        for pattern in (_BITBUCKET_PR_URL_RE, _GITHUB_PR_URL_RE):
            match = pattern.search(url or "")
            if match:
                return self.build_statuses_for_pr(
                    match.group(1), match.group(2), int(match.group(3))
                )
        return []

    def build_report(
        self,
        project: str | None,
        repo: str | None,
        pr_id: int,
        *,
        build_url: str | None = None,
    ) -> BuildReport | None:
        """Детальный разбор сборки PR: статус из хостинга + причина падения из CI.

        По умолчанию берётся упавшая сборка (иначе — первая по head-коммиту), либо
        конкретная по ``build_url``. Без доступа к CI (нет токена Jenkins, протухли логи
        Actions) отчёт деградирует до статуса с пояснением в ``note``. None — если по
        коммиту сборок нет вовсе.
        """
        default_project, default_repo = self.default_pr_ref()
        project = project or default_project
        repo = repo or default_repo
        statuses = self.build_statuses_for_pr(project, repo, pr_id)
        if build_url:
            chosen = next((b for b in statuses if b.url == build_url), None) or BuildStatus(url=build_url)
        else:
            chosen = next((b for b in statuses if b.state == "FAILED"), None)
            chosen = chosen or next((b for b in statuses if b.state == "INPROGRESS"), None)
            chosen = chosen or (statuses[0] if statuses else None)
        if chosen is None:
            return None

        # У GitHub-контура за детализацию отвечает сам клиент (Actions живут там же).
        if self.github is not None:
            return self.github.build_report(project, repo, chosen)

        report = BuildReport(
            state=chosen.state, name=chosen.name, url=chosen.url, description=chosen.description,
        )
        parsed = parse_build_url(chosen.url)
        if parsed:
            report.job_path, report.number = parsed

        if self.jenkins is None or self.jenkins.auth is None:
            report.note = "Jenkins-токен не настроен — детализация недоступна (`jwu configure`)."
            return report
        if parsed is None:
            report.note = f"Не удалось разобрать URL сборки Jenkins: {chosen.url!r}"
            return report

        job_path, number = parsed
        try:
            info = self.jenkins.build_info(job_path, number)
            report.details_available = True
            report.result = info["result"] or ""
            report.building = info["building"]
            report.sha = info["sha"]
            report.branch = info["branch"]
            report.summary = self.jenkins.test_summary(job_path, number)
            report.failures = [
                TestCaseFailure(
                    class_name=c["class"], name=c["name"], status=c["status"],
                    error_details=c["error_details"], stack=c["stack"],
                )
                for c in self.jenkins.failed_cases(job_path, number)
            ]
            # Консольный хвост нужен только для разбора провала (не для зелёной/идущей).
            if not report.building and report.result not in ("", "SUCCESS"):
                report.console_tail = self.jenkins.console_tail(job_path, number)
        except JenkinsError as exc:
            report.note = f"Jenkins недоступен: {exc}"
        return report

    def collect_day_context(self, *, max_pr_comments: int = 8, brief: bool = False,
                            mention_days: int = 14) -> DayContext:
        """Фулл-синк + расширенный контекст для дневного анализа Claude Code.

        ``brief`` — только то, что требует действия: без дельт об исчезновении и
        без чужих апрувов/коммитов на PR, где я ревьювер; из PR на ревью — только
        ждущие именно меня; из упоминаний — непрочитанные не старше ``mention_days``.
        Полный контекст на 80+ КБ каждый разбор — дорого, а действий из него столько же.
        """
        self.sync()
        login, display, _ = self._identity()
        user = login or self._configured_username()
        d = dashboard_from_memory(self.store, user)
        th = thresholds_mod.load(self.store, self.store.workspace_id)
        stuck = thresholds_mod.collect_stuck(prs_mine=d.prs_mine, prs_review=d.prs_review,
                                             mine=d.mine, th=th, login=user)
        note_keys = [i.key for i in d.mine] + [
            pr_note_key(p.project, p.repository, p.id) for p in d.prs_mine + d.prs_review
        ]
        status_notes = {k: v for k, v in self.store.status_notes(note_keys).items() if v}
        deltas_since = ""
        if brief:
            # дельты копятся, пока их не очистят, а демон синкает весь день: в кратком
            # контексте — только новое с прошлого анализа (первый раз — за сутки)
            meta_key = f"day:analyzed_at:{self.store.workspace_id}"
            deltas_since = self.store.get_meta(meta_key) or (
                datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
            d = dataclasses.replace(d, deltas=self.store.pending_changes(since=deltas_since))
            d = _brief_dashboard(d, user, mention_days=th.mention_days or mention_days)
            self.store.set_meta(meta_key, datetime.now(timezone.utc).isoformat(timespec="seconds"))

        # подтянуть комменты только для проблемных PR (конфликт / есть NEEDS_WORK)
        pr_comments: dict[int, list[PRComment]] = {}
        flagged = [
            p for p in (d.prs_mine + d.prs_review)
            if p.conflicted or any((r.status or "") == "NEEDS_WORK" for r in p.reviewers)
        ]
        seen: set[int] = set()
        for pr in flagged:
            if pr.id in seen or len(pr_comments) >= max_pr_comments:
                continue
            seen.add(pr.id)
            if pr.project and pr.repository and self.pr_client is not None:
                try:
                    pr_comments[pr.id] = self.pr_client.pr_comments(
                        pr.project, pr.repository, pr.id
                    )
                except Exception:  # noqa: BLE001
                    pass
        return DayContext(
            user=user,
            me_display=display,
            synced_at=self.store.last_sync_at(),
            deltas=d.deltas,
            mine=d.mine,
            prs_mine=d.prs_mine,
            prs_review=d.prs_review,
            mentions=d.mentions,
            pr_comments=pr_comments,
            brief=brief,
            thresholds=th.as_dict(),
            stuck=stuck,
            status_notes=status_notes,
            deltas_since=deltas_since,
        )

    def changes(self) -> list[Delta]:
        return self.store.pending_changes()

    def ack_changes(self) -> None:
        """Явно закрыть накопленные изменения."""
        self.store.clear_pending_changes()

    def dashboard(self) -> DashboardData:
        """Дашборд из памяти (после возможного sync)."""
        login, display, email = self._identity()
        data = dashboard_from_memory(self.store, login)
        data.display_name = display
        data.email = email
        return data

    # --- заметки -------------------------------------------------------- #

    def add_note(self, key: str, text: str) -> Note:
        return self.store.add_note(key, text)

    def get_notes(self, key: str) -> list[Note]:
        return self.store.get_notes(key)

    def jobs_for_task(self, key: str) -> list[Job]:
        return self.store.jobs_for_task(key)

    def jobs_for_pr(self, pr_id: int, project: str = "", repo: str = "") -> list[Job]:
        return self.store.jobs_for_pr(pr_id, project, repo)

    # --- auth ----------------------------------------------------------- #

    def auth_check(self) -> dict:
        """Проверка доступов по системам текущего провайдера.

        Ключи в ответе — имена систем (jira/support/bitbucket/github/jenkins); отсутствие
        ключа значит «в этом контуре такой системы нет», а не «не проверяли».
        """
        result: dict = {}
        if self.github is not None:
            try:
                me = self.github.myself()
                result["github"] = {
                    "ok": True, "user": me.get("name"), "name": me.get("displayName"),
                }
            except Exception as exc:  # noqa: BLE001
                result["github"] = {"ok": False, "error": str(exc)}
            return result
        if self.jira is None:
            return result  # локальный контур — проверять нечего
        try:
            me = self.jira.myself()
            result["jira"] = {"ok": True, "user": me.get("name"), "name": me.get("displayName")}
        except Exception as exc:  # noqa: BLE001
            result["jira"] = {"ok": False, "error": str(exc)}
        # Support — второй Jira-инстанс: проверяем, только если подключён. Материализация
        # (логин) идёт лениво и её ошибка не мешает отчёту по Jira/Bitbucket.
        if support_enabled(self.cfg):
            try:
                me = self._support_client().myself()
                result["support"] = {"ok": True, "user": me.get("name"), "name": me.get("displayName")}
            except Exception as exc:  # noqa: BLE001
                result["support"] = {"ok": False, "error": str(exc)}
        if self.bitbucket is not None:
            try:
                self.bitbucket.ping()
                result["bitbucket"] = {"ok": True}
            except Exception as exc:  # noqa: BLE001
                result["bitbucket"] = {"ok": False, "error": str(exc)}
        # Jenkins опционален: проверяем, только если настроен токен.
        if self.jenkins is not None and self.jenkins.auth is not None:
            try:
                self.jenkins.ping()
                result["jenkins"] = {"ok": True}
            except Exception as exc:  # noqa: BLE001
                result["jenkins"] = {"ok": False, "error": str(exc)}
        result.update(self._auth_extras())
        return result

    def _auth_extras(self) -> dict:
        """Confluence и Zephyr — только если настроены в контуре; иначе ключа нет в ответе."""
        out: dict = {}
        try:
            conf = self.confluence()
        except ValueError:
            conf = None
        if conf is not None:
            try:
                me = conf.myself()
                out["confluence"] = {"ok": True, "user": me.get("username"), "name": me.get("displayName")}
            except Exception as exc:  # noqa: BLE001
                out["confluence"] = {"ok": False, "error": str(exc)}
        zephyr = getattr(self, "zephyr", None)
        if callable(zephyr):
            try:
                client = zephyr()
            except ValueError:
                client = None
            if client is not None:
                try:
                    out["zephyr"] = {"ok": True, **client.ping()}
                except Exception as exc:  # noqa: BLE001
                    out["zephyr"] = {"ok": False, "error": str(exc)}
        return out
