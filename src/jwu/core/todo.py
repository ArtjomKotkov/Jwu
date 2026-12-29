"""Доска «что делать» (/jwu-todo): задачи, требующие действия, и раздача их по сессиям.

Только из кеша jwu — снапшоты последнего синка, без сети. Группы:

- ``simple`` — мой PR с конфликтом и/или красной сборкой и без замечаний людей;
- ``fixes`` — правки: needs work, открытые задачи в PR, задача вернулась с QA (в том числе
  с конфликтом и сборкой — они уходят сюда, а не в простое);
- ``todo`` — несделанные задачи на мне: не начата / в работе, без моего открытого PR;
- ``review`` — чужие PR, которые ждут моего ревью.

«Взято» = по задаче/PR есть активная или приостановленная работа. ``take`` сверяет ключ и ревизию
показанного действия перед атомарным взятием. Номера служат для отображения.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from . import board_groups
from .dates import fmt_ago
from .models import task_url

if TYPE_CHECKING:
    from .models import PR, Issue, Job
    from .store import Store

GROUPS = ("simple", "build", "fixes", "ai_review_wait", "prs", "demo", "reply", "move", "todo", "tasks", "review", "close")
GROUP_TITLES = {
    "reply": "📣 Ответить",
    "move": "➡️ Двигать дальше",
    "close": "🧹 Закрыть работу",
    "simple": "🔧 Конфликты и сборки",
    "build": "🧪 Запустить сборку",
    "fixes": "✍️ Правки по ревью и QA",
    "prs": "Мои PR",
    "tasks": "Мои задачи",
    "ai_review_wait": "⏳ Ожидает нейроревью",
    "demo": "🎬 Демо и подготовка",
    "todo": "📋 Несделанные задачи",
    "review": "👀 Ждут моего ревью",
}
ADDON_COLUMNS = ("№", "Пункт", "Откуда", "Взято")


def _addon_boards() -> list[dict]:
    """Группы доски от аддонов (хук ``board_groups``) — встают первыми, перед своими.

    Группа: ``{"group", "title", "items": fn(store, workspace_id, login) -> [{"key", "title",
    "problems", "job_id", "revision"?}], "take": fn(store, key, session) -> job_id, "columns"?,
    "hide_job": fn(job) -> bool?}`` — ``hide_job``: служебные работы аддона, которые доска не
    предлагает закрыть. ``take_locked`` выполняется вместо take под блокировкой SQLite,
    без сети и commit, возвращает dict с job_id и created.
    """
    from . import addons

    out: list[dict] = []
    for addon in addons.active():
        for g in addon.call("board_groups", default=[]) or []:
            if isinstance(g, dict) and g.get("group") and g["group"] not in GROUPS:
                out.append(g)
    return out


def groups(boards: Optional[list[dict]] = None) -> tuple[str, ...]:
    """Все группы доски по порядку: аддонов, потом свои."""
    boards = _addon_boards() if boards is None else boards
    return tuple(g["group"] for g in boards) + GROUPS


def group_titles(boards: Optional[list[dict]] = None) -> dict[str, str]:
    boards = _addon_boards() if boards is None else boards
    return {**{g["group"]: g.get("title") or g["group"] for g in boards}, **GROUP_TITLES}


def is_addon_group(group: str) -> bool:
    return group not in GROUPS


TODO_STATUSES_SETTING = "todo.statuses.todo"
QA_STATUSES_SETTING = "todo.statuses.qa_failed"
DEMO_STATUSES_SETTING = "todo.statuses.demo"
DEFAULT_TODO_STATUSES = ("open", "backlog", "to do", "selected for development", "in progress")
# Задача уже сделана мной и ждёт других (ревью, тесты) — на доске её ведут PR и «двигать дальше»
AFTER_WORK_MARKERS = ("REVIEW", "РЕВЬЮ", "TEST", "ТЕСТ", "QA")
# Задача на стенде разработки или ждёт показа — своя группа: подготовить и провести демо.
DEFAULT_DEMO_STATUSES = ("dev at stand", "demo")
DEFAULT_QA_STATUSES = ("defect", "need update", "qa failed", "reopened", "failed")
# Приоритет Jira → вес (меньше — важнее) и значок. Неизвестный — в конец.
PRIORITY_ORDER = {"blocker": 0, "highest": 0, "critical": 1, "high": 1, "major": 2, "medium": 2,
                  "minor": 3, "low": 3, "trivial": 4, "lowest": 4}
PRIORITY_ICON = {0: "🔴", 1: "🟠", 2: "🟡", 3: "🟢", 4: "⚪"}
# Статус внутри группы «несделанные»: что уже в работе — выше того, что не начато.
IN_WORK_STATUSES = ("in progress",)
STALE_MINUTES = 30
STALE_JOB_DAYS = 3      # работа висит дольше — на доске подсказка «давно: закрыть или продолжить?»
SESSION_MARK = "Взято сессией"
KEY_RE = re.compile(r"\b([A-Z][A-Z0-9]+-\d+)\b")


def looks_like_claim(text: str) -> bool:
    """Even a malformed or misclassified marker is not proof of *no* claim."""
    return text.lstrip().startswith(SESSION_MARK)


@dataclass
class Item:
    n: int
    group: str
    key: str                        # ключ задачи или PR-ссылка PROJ/repo#42
    title: str
    status: str = ""
    problems: list[str] = field(default_factory=list)
    pr: Optional[dict] = None       # {"id", "project", "repo", "title"}
    issue_key: str = ""
    taken: Optional[dict] = None    # {"job_id", "since", "ago", "session"}
    priority: str = ""
    fresh: str = ""                 # данные пункта обновлены jwu после синка — когда (ЧЧ:ММ)
    reply: str = ""                 # к пункту приклеено непрочитанное упоминание по той же задаче
    revision: str = ""
    sections: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Board:
    items: list[Item]
    synced_at: str = ""
    synced_ago: str = ""
    sync_state: dict = field(default_factory=dict)
    stale: bool = False
    session: str = ""
    syncing_since: str = ""   # синк идёт прямо сейчас — с какого времени
    statuses: dict = field(default_factory=dict)   # какие статусы задач в какие группы — видно, почему задачи нет
    task_base: str = ""       # адрес трекера — ячейки «Задача» ссылками (Jira base_url / github web_url)
    owner: str = ""           # owner GitHub — для ссылок по ключу repo#42
    layout: list[dict] = field(default_factory=list)

    def display_groups(self, boards):
        titles = group_titles(boards)
        for group in groups(boards):
            if self.layout and group == "simple":
                for section in self.layout:
                    part = [i for i in self.items if section["name"] in i.sections]
                    if part:
                        yield section["name"], part
            part = [i for i in self.items if i.group == group and not i.sections]
            if part:
                yield titles[group], part

    def to_dict(self) -> dict:
        return {"items": [i.to_dict() for i in self.items], "synced_at": self.synced_at,
                "synced_ago": self.synced_ago, "sync_state": self.sync_state, "stale": self.stale, "session": self.session,
                "syncing_since": self.syncing_since,
                "statuses": self.statuses, "sections": [g["name"] for g in self.layout],
                "task_base": self.task_base, "owner": self.owner}


def _statuses(store: "Store", workspace_id: int, key: str, default: Iterable[str]) -> set[str]:
    raw = (store.workspace_settings(workspace_id).get(key) or "").strip()
    values = [s for s in raw.split(",")] if raw else list(default)
    return {s.strip().casefold() for s in values if s.strip()}


def _pr_ref(pr: "PR") -> str:
    return f"{pr.project}/{pr.repository}#{pr.id}"


def _issue_key(pr: "PR") -> str:
    found = KEY_RE.search(pr.title or "") or KEY_RE.search(pr.source_branch or "")
    return found.group(1) if found else ""


def _my_status(pr: "PR", login: str) -> str:
    from .reviewq import my_status

    return my_status(pr, login)


def _taken_index(store: "Store") -> tuple[dict[str, "Job"], dict[tuple, "Job"]]:
    """Активные и приостановленные работы по ключу задачи и по PR."""
    by_key: dict[str, "Job"] = {}
    by_pr: dict[tuple, "Job"] = {}
    for job in store.list_jobs(status="active") + store.list_jobs(status="paused"):
        if job.task_key:
            by_key.setdefault(job.task_key, job)
        for link in job.prs:
            by_pr.setdefault((link.project, link.repo, link.pr_id), job)
    return by_key, by_pr


def _taken(job: Optional["Job"]) -> Optional[dict]:
    if job is None:
        return None
    return {"job_id": job.id, "since": job.created_at, "ago": fmt_ago(job.created_at),
            "session": job.assigned_session, "title": job.title, "via_key": job.assigned_key,
            "status": job.status}


def attachments(row, mine, owner=""):
    from .models import github_task_from_pr
    refs = set()
    if row.pr:
        refs.add(f"{row.pr['project']}/{row.pr['repo']}#{row.pr['id']}")
    if row.issue_key and row.group != "review":
        refs.update(_pr_ref(p) for p in mine if
                    (github_task_from_pr(p, owner) if "#" in row.issue_key else _issue_key(p)) == row.issue_key
                    and (not p.state or p.state.upper() == "OPEN"))
    return sorted(refs)


def _expired(last, now=None):
    try:
        dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
        return ((now or datetime.now(timezone.utc)) - dt).total_seconds() > STALE_MINUTES * 60
    except (AttributeError, TypeError, ValueError):
        return True


_BOARD_SECTIONS = {"tasks:mine", "prs:mine", "prs:review", "mentions", "ci"}


def _required_sections(row):
    if row.group == "review":
        return {"prs:review"}
    # Даже задача без PR зависит от списка своих веток: при взятии они привязываются к работе.
    required = {"prs:mine"}
    if row.issue_key:
        required.add("tasks:mine")
    if row.group == "reply":
        required.add("mentions")
    if row.group in ("build", "move"):
        required.add("ci")
    return required


def refresh_reason(board, row, refs, prs, pending, *, point=False, preview=False):
    if preview and refs and board.stale:
        point = True
    if board.syncing_since and not point:
        return "Идёт синхронизация"
    health = board.sync_state
    failed = set(health.get("failed", ()))
    if failed:
        required = _required_sections(row)
        if failed - _BOARD_SECTIONS or failed & required:
            return "Ошибка синхронизации"
        if not point:
            sections = health.get("sections", {})
            for key in required:
                if key == "prs:mine" and key not in sections and not refs:
                    continue
                stamp = sections.get(key, {}).get("success") or health.get("success")
                if _expired(stamp):
                    return "Снимок устарел"
    if (not point and (board.stale or _expired(board.synced_at))) or any(ref not in prs for ref in refs):
        return "Снимок устарел"
    # A PR preview is provisional: take rereads its dependencies before claiming it.
    return "" if preview and refs else pending_reason(row.issue_key, refs, prs, pending)


def pending_reason(issue_key, refs, prs, pending):
    for entry in pending:
        if entry["kind"] == "issue" and issue_key == entry["key"]:
            return "Задача требует обновления"
        if entry["kind"] == "pr" and f"{entry['project']}/{entry['repo']}#{entry['id']}".casefold() in {
            ref.casefold() for ref in refs
        }:
            return "PR требует обновления"
        if entry["kind"] == "branch" and any(
            ref.rsplit("#", 1)[0].casefold() == entry["remote"].casefold()
            and ref in prs and entry["branch"] in (prs[ref].source_branch, prs[ref].target_branch) for ref in refs
        ):
            return "Ветка требует обновления"
    return ""


def _history(store):
    index = {}
    for row in store.conn.execute(
            "SELECT j.num,j.status,j.task_key,j.lifecycle_token,p.project,p.repo,p.pr_id "
            "FROM jobs j LEFT JOIN job_prs p ON j.id=p.job_id WHERE j.workspace_id=?",
            (store.workspace_id,)):
        number, status, task, token, project, repo, pid = row
        for key in (task, f"{project}/{repo}#{pid}" if pid else ""):
            if key:
                index.setdefault(key, set()).add((number, status, token))
    return index


def launch_owner(task, targets, by_key, by_pr):
    owners = [by_key.get(task)]
    owners.extend(by_pr.get((pr.project, pr.repository, pr.id)) for pr in targets)
    return next((j for j in owners if j and j.status == "active"), None) or next(filter(None, owners), None)


BUILD_REQUIRED_SETTING = "todo.build.required"
NO_BUILD = "нет сборки на последнем коммите"
BUILD_RUNNING = "сборка идёт"
BUILD_RED = "сборка красная"
TESTS_RED = "тесты упали"
AI_REVIEW_FAILED = "нейроревью не пройдено"
AI_REVIEW_KEY_SETTING = "todo.review.check_key"


def _ai_review_state(pr: "PR", key: str) -> str:
    # builds содержит статусы текущего head, а не историю ревью PR.
    checks = [b for b in pr.builds if b.key.casefold() == key]
    latest = max(checks, key=lambda b: b.date_added, default=None)
    return latest.state.upper() if latest else ""


def _rejected_repeats(store: "Store", pr: "PR") -> int:
    """Сколько отклонённого снова подняло последнее внешнее ревью PR (история ревью, без сети)."""
    from . import reviewhist

    try:
        info = reviewhist.brief(store, reviewhist.PRRef(pr.id, pr.project, pr.repository))
    except Exception:  # noqa: BLE001
        return 0
    return info["repeat_rejected"] if info else 0


def tests_red(pr: "PR") -> bool:
    """Автотесты PR (от аддона) упали, а сборка на коммите об этом не говорит."""
    return bool(pr.autotests and pr.autotests.state == "failed") and pr.build_state != "FAILED"


def build_expected(store: "Store", workspace_id: int, prs=None) -> Callable[["PR"], bool]:
    """Ждём ли зелёную сборку у PR этого репозитория.

    Настройка ``todo.build.required``: репозитории через запятую, ``*`` — все, ``-`` — никакие.
    Не задана — по истории: сборки ждём там, где CI их вообще присылает в хостинг (есть хоть
    один PR со сборкой). У репозитория, чей CI статусы не шлёт, «нет сборки» — не блокер.
    """
    raw = (store.workspace_settings(workspace_id).get(BUILD_REQUIRED_SETTING) or "").strip()
    if raw == "-":
        return lambda pr: False
    if raw == "*":
        return lambda pr: True
    if raw:
        repos = {r.strip().casefold() for r in raw.split(",") if r.strip()}
        return lambda pr: (pr.repository or "").casefold() in repos
    with_builds = {(pr.project, pr.repository) for pr in (store.latest_prs() if prs is None else prs) if pr.builds}
    return lambda pr: (pr.project, pr.repository) in with_builds


def approvals_cell(pr: "PR") -> str:
    """Апрувы одним словом: «1/3», «3/3 ✓», «нет ревьюеров»."""
    if not pr.reviewers:
        return "нет ревьюеров"
    done = sum(1 for r in pr.reviewers if r.approved)
    return f"{done}/{len(pr.reviewers)}" + (" ✓" if done == len(pr.reviewers) else "")


def build_cell(pr: "PR", expected: bool) -> str:
    """Сборка на head-коммите одним словом — для доски; автотесты от аддона — через «·»."""
    state = pr.build_state
    if pr.ci_unavailable:
        cell = pr.ci_warning
    elif state == "SUCCESSFUL":
        cell = "✓ зелёная"
    elif state == "FAILED":
        cell = "✗ красная"
    elif state == "INPROGRESS":
        cell = "⏳ идёт"
    elif pr.queue_unavailable:
        cell = pr.ci_warning
    elif pr.build_queued:
        cell = "⏳ в очереди"
    else:
        cell = "— нет на последнем коммите" if expected else "— CI не сообщает"
    if state and pr.queue_unavailable and not pr.ci_unavailable:
        cell += " · " + pr.ci_warning
    if pr.autotests and pr.autotests.state != "unknown":
        cell += " · " + pr.autotests.summary()
    return cell


def build(store: "Store", workspace_id: int, login: str, *, session: str = "",
          now: Optional[datetime] = None, remember: bool = True,
          checked_at: dict[str, str] | None = None) -> Board:
    """Номера живут только в выдаче. При взятии сверяем ключ и ревизию действия."""
    from . import syncstate

    from .service import _environment
    env = _environment(store, store.get_workspace(workspace_id))
    owner = env.get("owner", "")
    layout = board_groups.read(store, workspace_id)
    health = syncstate.read(store, workspace_id)
    last = health.get("success", "")
    mine_unavailable = bool({"configuration", "sync", "prs:mine"} & set(health.get("failed", [])))

    todo_st = _statuses(store, workspace_id, TODO_STATUSES_SETTING, DEFAULT_TODO_STATUSES)
    demo_st = _statuses(store, workspace_id, DEMO_STATUSES_SETTING, DEFAULT_DEMO_STATUSES)
    qa_st = _statuses(store, workspace_id, QA_STATUSES_SETTING, DEFAULT_QA_STATUSES)
    issues = {i.key: i for i in store.latest_issues("mine")}
    by_key, by_pr = _taken_index(store)
    items: list[Item] = []
    covered: set[str] = set()
    all_prs = store.latest_prs()
    mine = store.latest_prs("mine")
    review_prs = store.latest_prs("review")
    store.attach_ci_history(mine + review_prs)
    expects_build = build_expected(store, workspace_id, all_prs)
    review_key = (store.workspace_settings(workspace_id).get(AI_REVIEW_KEY_SETTING) or "").strip().casefold()
    ai_review_repos = ({(pr.project, pr.repository) for pr in all_prs
                        if any(b.key.casefold() == review_key for b in pr.builds)} if review_key else set())

    for pr in mine:
        if pr.state and pr.state.upper() != "OPEN":
            continue
        key = _issue_key(pr)
        issue = issues.get(key)
        problems: list[str] = []
        review = []
        needs_work = [r.display_name or r.name for r in pr.reviewers if (r.status or "").upper() == "NEEDS_WORK"]
        if needs_work:
            review.append(f"needs work: {', '.join(needs_work)}")
        if pr.tasks_open:
            review.append(f"открыто задач в PR: {pr.tasks_open}")
        qa = bool(issue and (issue.status or "").casefold() in qa_st)
        if qa:
            review.append(f"QA: {issue.status}")
        ai_state = _ai_review_state(pr, review_key) if review_key else ""
        ai_blocked = (pr.project, pr.repository) in ai_review_repos and ai_state != "SUCCESSFUL"
        if ai_state == "FAILED":
            review.append(AI_REVIEW_FAILED)
        tech = []
        if pr.conflicted is True:
            tech.append("конфликт")
        elif pr.conflicted is None:
            tech.append("конфликт: неизвестно — jwu pr")
        if pr.build_state == "FAILED":
            tech.append(BUILD_RED)
        elif tests_red(pr):
            tech.append(TESTS_RED)
        elif (not mine_unavailable and not pr.ci_unavailable and not pr.queue_unavailable and not ai_blocked
              and not pr.build_state and not pr.tests_pending and expects_build(pr)
              and not (issue and (issue.status or "").casefold() in demo_st)):
            # сродни конфликту: без сборки на последнем коммите PR дальше не двигают; в очереди
            # CI — ждём («➡️ Двигать дальше» скажет «дождаться»), не в очереди — запустить
            tech.append(NO_BUILD)
        if not review and not tech and not ai_blocked and not pr.ci_warning:
            continue
        if review:
            group = "fixes"
        elif tech or (pr.ci_warning and not ai_blocked):
            group = "build" if tech == [NO_BUILD] else "simple"
        else:
            group = "ai_review_wait"
        problems = review + tech
        if ai_blocked and ai_state != "FAILED":
            problems.append("нейроревью идёт" if ai_state == "INPROGRESS" else "нет результата на последнем коммите")
        if pr.autotests and pr.autotests.state not in ("unknown", "failed"):
            problems.append(pr.autotests.summary())     # «тесты не запускали», «в очереди 10 ч» …
        repeats = _rejected_repeats(store, pr)
        if repeats:
            problems.append(f"повтор отклонённого: {repeats}")   # внешнее ревью снова подняло отклонённое
        job = by_pr.get((pr.project, pr.repository, pr.id)) or (by_key.get(key) if key else None)
        items.append(Item(n=0, group=group, key=_pr_ref(pr), title=pr.title, status=issue.status if issue else "",
                          priority=issue.priority if issue else "",
                          problems=problems, issue_key=key,
                          pr={"id": pr.id, "project": pr.project, "repo": pr.repository, "title": pr.title,
                              "approvals": approvals_cell(pr)},
                          taken=_taken(job)))
        if key:
            covered.add(key)

    open_pr_keys = {_issue_key(pr) for pr in mine
                    if not pr.state or pr.state.upper() == "OPEN"}
    # одна задача — несколько моих открытых PR: правки в разных ветках, пометить на доске
    prs_by_key: dict[str, list[str]] = {}
    for pr in mine:
        if (not pr.state or pr.state.upper() == "OPEN") and _issue_key(pr):
            prs_by_key.setdefault(_issue_key(pr), []).append(f"{pr.repository}#{pr.id}")
    for item in items:
        others = [ref for ref in prs_by_key.get(item.issue_key, [])
                  if not item.pr or ref != f"{item.pr['repo']}#{item.pr['id']}"]
        if others:
            item.problems.append(f"⚠️ ещё PR по задаче: {', '.join(others)}")
    for key, issue in issues.items():
        status = (issue.status or "").casefold()
        if key in covered:
            continue
        if status in qa_st:
            items.append(Item(n=0, group="fixes", key=key, title=issue.summary, status=issue.status,
                              priority=issue.priority, problems=[f"QA: {issue.status}"], issue_key=key,
                              taken=_taken(by_key.get(key))))
        elif status in demo_st:
            demo_prs = [pr for pr in mine
                        if _issue_key(pr) == key and (not pr.state or pr.state.upper() == "OPEN")]
            pr0 = demo_prs[0] if demo_prs else None
            items.append(Item(n=0, group="demo", key=key, title=issue.summary, status=issue.status,
                              priority=issue.priority, issue_key=key, taken=_taken(by_key.get(key)),
                              problems=[f"{pr.repository}#{pr.id} · апрувы {approvals_cell(pr)}" for pr in demo_prs],
                              pr={"id": pr0.id, "project": pr0.project, "repo": pr0.repository, "title": pr0.title,
                                  "approvals": approvals_cell(pr0)} if pr0 else None))
        elif key in open_pr_keys:
            continue
        elif status in todo_st:
            items.append(Item(n=0, group="todo", key=key, title=issue.summary, status=issue.status,
                              priority=issue.priority, problems=[], issue_key=key, taken=_taken(by_key.get(key))))
        elif not _finished(issue):
            # статус вне настроек доски: не теряем задачу молча — в «сделать» с пометкой
            items.append(Item(n=0, group="todo", key=key, title=issue.summary, status=issue.status,
                              priority=issue.priority, issue_key=key, taken=_taken(by_key.get(key)),
                              problems=[f"статус «{issue.status or '—'}» не из настроек доски ({TODO_STATUSES_SETTING})"]))

    for pr in review_prs:
        if pr.state and pr.state.upper() != "OPEN":
            continue
        if _my_status(pr, login) in ("APPROVED", "NEEDS_WORK"):
            continue
        items.append(Item(n=0, group="review", key=_pr_ref(pr), title=pr.title,
                          problems=[f"автор {pr.author}"] if pr.author else [], issue_key=_issue_key(pr),
                          pr={"id": pr.id, "project": pr.project, "repo": pr.repository, "title": pr.title},
                          taken=_taken(by_pr.get((pr.project, pr.repository, pr.id)))))

    # Группы аддонов: работа у пункта появляется, только когда его взяли
    boards = _addon_boards()
    for board in boards:
        try:
            from ..addon_api import WorkspaceState
            entries = board["items"](WorkspaceState(store), workspace_id, login) or []
        except Exception:  # noqa: BLE001 — аддон не должен ронять доску
            entries = []
        for e in entries:
            taken = None
            if e.get("job_id"):
                job = store.get_job(int(e["job_id"]))
                info = _taken(job) if job else None
                taken = info if job and job.status == "active" else None
            items.append(Item(n=0, group=board["group"], key=str(e["key"]), title=str(e.get("title") or ""),
                              problems=list(e.get("problems") or []), taken=taken, revision=e.get("revision", "")))

    listed = {i.key for i in items}
    _extra_groups(store, login, items, listed, issues, qa_st, boards, by_key, by_pr,
                  mine, review_prs, all_prs, expects_build, demo_st)
    if mine_unavailable:
        items = [item for item in items if item.group != "move"]

    if layout:
        listed = {i.key for i in items}
        statuses = {i.key: i.status for i in store.latest_issues()}
        sources = {rule["source"] for section in layout for rule in section["rules"]}
        if "prs" in sources:
            for pr in mine:
                if _pr_ref(pr) in listed or (pr.state and pr.state.upper() != "OPEN"):
                    continue
                key = _issue_key(pr)
                issue = issues.get(key)
                items.append(Item(0, "prs", _pr_ref(pr), pr.title, issue_key=key,
                                  status=issue.status if issue else "", priority=issue.priority if issue else "",
                                  pr={"id": pr.id, "project": pr.project, "repo": pr.repository, "title": pr.title}))
        if "tasks" in sources:
            for key, issue in issues.items():
                if key not in listed:
                    items.append(Item(0, "tasks", key, issue.summary, status=issue.status,
                                      priority=issue.priority, issue_key=key))
        visible = []
        for item in items:
            if item.group in GROUPS and item.group not in ("reply", "close"):
                if not item.status:
                    item.status = statuses.get(item.issue_key) or ""
                item.sections = board_groups.sections(layout, item)
                if not item.sections:
                    continue
            visible.append(item)
        items = visible

    history = _history(store)
    linked = {_pr_ref(pr): pr for pr in all_prs}
    for item in items:
        if item.group in GROUPS and item.group != "close":
            targets = (linked[r] for r in attachments(item, mine, owner) if r in linked)
            item.taken = _taken(launch_owner(item.issue_key, targets, by_key, by_pr))

    # Группы — в фиксированном порядке; внутри: свободное выше взятого, в работе выше не начатого,
    # дальше от важного приоритета к неважному.
    order = groups(boards)
    items.sort(key=lambda i: (order.index(i.group) if i.group in order else len(order), i.taken is not None,
                              0 if (i.status or "").casefold() in IN_WORK_STATUSES else 1,
                              _prio(i.priority), i.key))
    if layout:
        positions = {g["name"]: n for n, g in enumerate(layout)}
        items.sort(key=lambda i: (positions[i.sections[0]], i.taken is not None) if i.sections else
                   (-1 if is_addon_group(i.group) else len(layout), False))
    for n, item in enumerate(items, 1):
        item.n = n
    by_item_key = {i.key: i.n for i in items}
    for item in items:
        via = (item.taken or {}).get("via_key", "")
        if via and via != item.key and via in by_item_key:
            item.taken["via"] = by_item_key[via]      # взято другим пунктом той же задачи
    _mark_fresh(store, items, last_pass=last, prune=remember)
    refs = {(pr.project, pr.repository, pr.id): pr for scope in (mine, review_prs) for pr in scope}
    for item in items:
        head = ""
        pr = None
        if item.pr:
            pr = refs.get((item.pr["project"], item.pr["repo"], item.pr["id"]))
            item.pr["url"] = pr.url if pr else ""
            head = pr.latest_commit if pr else ""
        action = [workspace_id, session, item.key, item.group, item.issue_key, item.status,
                  item.title, item.problems, head, item.revision]
        if item.sections:
            action.append(item.sections)
        if item.group in GROUPS and item.group != "close":
            targets = attachments(item, mine, owner)
            if item.group == "review" and pr:
                action.append(_my_status(pr, login))
            # During take a completed background sync alone cannot invalidate a
            # successful point read. All action fields still come from this build.
            action.append(checked_at.get(item.key, last) if checked_at else last)
            issue = issues.get(item.issue_key)
            if issue:
                action.append((issue.assignee, issue.status, issue.summary))
            action.append([(ref, linked[ref].source_branch, linked[ref].target_branch,
                            linked[ref].latest_commit) for ref in targets if ref in linked])
            action.append(sorted({cycle for key in [item.issue_key, *targets]
                                  for cycle in history.get(key, ())}))
        item.revision = hashlib.sha256(json.dumps(action, ensure_ascii=False).encode()).hexdigest()
        # Возраст наблюдения меняется при каждом показе и не меняет ревизию действия.
        if pr and pr.ci_warning:
            item.problems.append(pr.ci_warning)
    failed = set(health.get("failed", ()))
    if failed and failed <= _BOARD_SECTIONS:
        # При частичном сбое время полного успеха может быть пустым. Для каждой
        # карточки refresh_reason отдельно проверяет возраст её источников.
        fresh = _BOARD_SECTIONS - failed
        last = max([last] + [info["success"] for key, info in health.get("sections", {}).items()
                             if key in fresh and info.get("success")])
    stale = _expired(last, now) or bool(failed - _BOARD_SECTIONS)
    from .daemon import pass_in_progress

    running = pass_in_progress(store) or store.pending_board_sync(health.get("success", ""))
    return Board(items=items, layout=layout, synced_at=last, synced_ago=fmt_ago(last) if last else "ещё не было",
                 sync_state=health, stale=stale, session=session, syncing_since=running or "",
                 task_base=env.get("web_base", ""), owner=env.get("owner", ""),
                 statuses={"todo": sorted(todo_st), "demo": sorted(demo_st), "qa_failed": sorted(qa_st),
                           "skipped": "сделано / на ревью / на тестах: " + ", ".join(DONE_STATUSES)
                           + ", resolution, *review*, *test*, *qa*",
                           "other": "прочие незакрытые — в todo с пометкой"})


DONE_STATUSES = ("done", "closed", "resolved", "закрыта", "решена")


def _mark_fresh(store: "Store", items: list, *, last_pass: str, prune: bool = True) -> None:
    """Пункт, дотянутый jwu после последнего синка, — пометка «обновлено jwu ЧЧ:ММ»."""
    try:
        fresh = json.loads(store.get_workspace_meta(FRESH_META) or "{}")
    except ValueError:
        return
    if not fresh:
        return
    keep = {ref: ts for ref, ts in fresh.items() if not last_pass or ts > last_pass}
    if prune and keep != fresh:
        store.set_workspace_meta(FRESH_META, json.dumps(keep))   # синк прошёл позже — пометка не нужна
    for item in items:
        ts = keep.get(item.key) or keep.get(item.issue_key)
        if ts:
            try:
                item.fresh = datetime.fromisoformat(ts).astimezone().strftime("%H:%M")
            except ValueError:
                pass


def _finished(issue: "Issue") -> bool:
    """Сделано или ждёт не меня: закрыта, решена, на ревью или тестах."""
    status = (issue.status or "").strip()
    return (status.casefold() in DONE_STATUSES or bool(issue.resolution)
            or any(m in status.upper() for m in AFTER_WORK_MARKERS))


def _extra_groups(store: "Store", login: str, items: list, listed: set, issues: dict, qa_st: set,
                  boards: list[dict], by_key, by_pr, mine, review, snapshots, expects_build, demo_st) -> None:
    """То, что раньше давал дневной анализ: двигать дальше, ответить, закрыть работу."""
    from .store import is_testing_status

    mine_prs = [pr for pr in mine if not pr.state or pr.state.upper() == "OPEN"]

    # ➡️ апрувы собраны, блокеров нет — задачу перевести дальше / мержить
    for pr in mine_prs:
        ref = _pr_ref(pr)
        if ref in listed or not pr.reviewers or not all(r.approved for r in pr.reviewers):
            continue
        if (pr.ci_unavailable or pr.queue_unavailable or pr.conflicted is not False
                or pr.build_state == "FAILED" or tests_red(pr) or pr.tasks_open):
            continue
        expected = expects_build(pr)
        if expected and not pr.build_state and not pr.tests_pending:
            continue   # нет сборки на последнем коммите и не в очереди — «🧪 Запустить сборку»
        key = _issue_key(pr)
        issue = issues.get(key)
        status = issue.status if issue else ""
        if status.casefold() in demo_st:
            continue   # задача на стенде/демо — её ведёт «🎬 Демо и подготовка», не «двигать»
        if pr.autotests and pr.autotests.pending:
            nxt = f"апрувы собраны, {pr.autotests.summary()} — дождаться"
        elif pr.build_state == "INPROGRESS":
            nxt = "апрувы собраны, сборка идёт — дождаться зелёной"
        elif expected and not pr.build_state:
            nxt = "апрувы собраны, сборка в очереди — дождаться зелёной"
        elif is_testing_status(status):
            nxt = "задача уже на тестах — мержить по готовности"
        elif expected:
            nxt = "апрувы и зелёная сборка — перевести задачу в тестирование"
        else:
            nxt = "апрувы собраны, CI сборку не сообщает — проверь её, потом перевести задачу в тестирование"
        items.append(Item(n=0, group="move", key=ref, title=pr.title, status=status,
                          priority=issue.priority if issue else "", issue_key=key,
                          problems=[f"апрувы {len(pr.reviewers)}/{len(pr.reviewers)}",
                                    "сборка: " + build_cell(pr, expected), nxt],
                          pr={"id": pr.id, "project": pr.project, "repo": pr.repository, "title": pr.title},
                          taken=_taken(by_pr.get((pr.project, pr.repository, pr.id)) or by_key.get(key))))
        listed.add(ref)

    # 📣 непрочитанные упоминания — от меня чего-то ждут
    seen_keys: dict[str, list] = {}
    for m in store.unseen_mentions():
        if not m.from_chat:          # из чатов — не задача: их показывает /mentions, не доска
            seen_keys.setdefault(m.task_key, []).append(m)
    for task_key, ms in seen_keys.items():
        last = ms[-1]
        text = " ".join((last.text or "").split())
        said = f"{last.author}: {text[:70]}" + (f" (+{len(ms) - 1})" if len(ms) > 1 else "")
        same = [i for i in items if i.issue_key == task_key and i.group in GROUPS and i.group != "close"]
        if same:
            # задача уже на доске — коммент к её пункту, а не второй пункт той же задачи
            for item in same:
                item.problems.append(f"↩ {said}")
                item.reply = said
            continue
        items.append(Item(n=0, group="reply", key=f"{task_key} ↩", title=last.summary or task_key,
                          issue_key=task_key, problems=[said], taken=_taken(by_key.get(task_key))))

    # 🧹 работа открыта, а задача закрыта или ушла от меня
    all_prs = {(pr.project, pr.repository, pr.id): pr for pr in snapshots}
    in_review = {(pr.project, pr.repository, pr.id) for pr in review}
    hidden = [b["hide_job"] for b in boards if callable(b.get("hide_job"))]
    for job in store.list_jobs(status="active"):
        if any(hide(job) for hide in hidden):
            continue
        review_prs = _review_prs(job, all_prs, login)
        if review_prs:
            # ревью чужого PR: задача по определению не моя — «ушло» значит PR закрыт или я не ревьюер
            reason = _review_gone(review_prs, all_prs, in_review)
            if reason:
                items.append(Item(n=0, group="close", key=f"#{job.id}", title=job.title,
                                  issue_key=job.task_key, problems=[reason]))
            continue
        if not job.task_key:
            continue
        issue = issues.get(job.task_key)
        if issue is None:
            reason = "задача ушла из моих (переназначена или закрыта)"
        elif (issue.status or "").casefold() in DONE_STATUSES or issue.resolution:
            reason = f"задача в статусе {issue.status}"
        else:
            continue
        items.append(Item(n=0, group="close", key=f"#{job.id}", title=job.title, issue_key=job.task_key,
                          problems=[reason]))


def _review_prs(job: "Job", all_prs: dict, login: str) -> list[tuple]:
    """PR работы ревью (чужие): по цели «Ревью…» или по автору PR — не я."""
    refs = [(link.project, link.repo, link.pr_id) for link in job.prs]
    if not refs:
        return []
    if job.title.startswith("Ревью"):
        return refs
    return [ref for ref in refs if ref in all_prs and login and all_prs[ref].author
            and all_prs[ref].author.casefold() != login.casefold()]


def _review_gone(refs: list[tuple], all_prs: dict, in_review: set) -> str:
    reasons = []
    for ref in refs:
        pr = all_prs.get(ref)
        label = f"PR #{ref[2]}"
        if pr is None:
            return ""
        if pr.state and pr.state.upper() != "OPEN":
            reasons.append(f"{label} {'смержен' if pr.state.upper() == 'MERGED' else 'закрыт'} — ревью больше не нужно")
        elif ref not in in_review:
            reasons.append(f"{label} больше не ждёт моего ревью (сняли с ревьюеров или закрыт)")
        else:
            return ""
    return "; ".join(reasons)


# --------------------------------------------------------------------------- #
# Грязное: jwu сам поменял PR/задачу — доска дотягивает их точечно, не ждёт синка
# --------------------------------------------------------------------------- #

DIRTY_META = "todo:dirty"          # [{"kind": "pr"|"branch"|"issue", ...}] — что обновить
FRESH_META = "todo:fresh"          # {ключ пункта: время точечного обновления}
DIRTY_ATTEMPTS = 3


def mark_dirty(store: "Store", **what) -> None:
    """Отметить затронутое действием jwu: pr=(project, repo, id) | branch=(remote, branch) | issue=key.

    Без сети и без ошибок: не вышло записать — доска просто дождётся синка.
    """
    try:
        if what.get("pr"):
            project, repo, pr_id = what["pr"]
            entry = {"kind": "pr", "project": project, "repo": repo, "id": int(pr_id)}
        elif what.get("branch"):
            remote, branch = what["branch"]
            entry = {"kind": "branch", "remote": remote, "branch": branch}
        elif what.get("issue"):
            entry = {"kind": "issue", "key": what["issue"]}
        else:
            return
        with store.job_write():
            items = [i for i in dirty(store) if not entry.items() <= i.items()]
            # A second push to the same branch invalidates an in-flight point read.
            items.append(dict(entry, changed=datetime.now(timezone.utc).isoformat()))
            store.write_workspace_meta_locked(DIRTY_META, json.dumps(items[-30:]))
    except Exception:  # noqa: BLE001
        pass


def dirty(store: "Store") -> list[dict]:
    try:
        return json.loads(store.get_workspace_meta(DIRTY_META) or "[]")
    except ValueError:
        return []


def refresh_dirty(store: "Store", svc) -> dict:
    """Дотянуть отмеченное: несколько запросов вместо полного синка. Не вышло — ещё попытки."""
    items = dirty(store)
    if not items:
        return {"refreshed": [], "failed": []}
    res = svc.refresh_points(items)
    with store.job_write():
        left = []
        for entry in dirty(store):
            if entry not in items:
                left.append(entry)
            elif entry in res["failed"] and entry.get("tries", 0) + 1 < DIRTY_ATTEMPTS:
                left.append(dict(entry, tries=entry.get("tries", 0) + 1))
        store.write_workspace_meta_locked(DIRTY_META, json.dumps(left))
    try:
        fresh = json.loads(store.get_workspace_meta(FRESH_META) or "{}")
    except ValueError:
        fresh = {}
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for ref in res["refreshed"]:
        fresh[ref] = stamp
    store.set_workspace_meta(FRESH_META, json.dumps(fresh))
    return res


# --------------------------------------------------------------------------- #
# Обновить кеш
# --------------------------------------------------------------------------- #

REFRESH_TIMEOUT = 600


def refresh(store: "Store", *, timeout: float = REFRESH_TIMEOUT, sleep=None) -> dict:
    """Свежие данные для доски: синк делает демон — один на все сессии.

    Демон запущен — будим его и ждём конца прохода: пять сессий не пойдут в Jira и Bitbucket
    разом. Проход **тихий**: данные обновятся, а уведомления отложатся и уйдут со следующим
    обычным синком. Демона нет — синкаем этот контур сами, тоже тихо.
    """
    import time

    from . import daemon, syncstate

    sleep = sleep or time.sleep
    ws_id = store.workspace_id
    previous = syncstate.read(store, ws_id).get("daemon", {})
    before = previous.get("id")
    # синк уже идёт (его запустила другая сессия или расписание) — не будим, просто ждём его
    running = daemon.pass_in_progress(store)
    if running and previous.get("started") == running:
        return syncstate.response(previous["failed"], "daemon (уже шёл)", waited_s=0)
    pid = daemon.SingleInstance().holder_pid() if running else daemon.kick(store, silent=True)
    if pid is not None:
        waited = 0.0
        while waited < timeout:
            interval = min(2, timeout - waited)
            sleep(interval)
            waited += interval
            outcome = syncstate.read(store, ws_id).get("daemon", {})
            if outcome.get("id") != before:
                return syncstate.response(outcome["failed"], "daemon" if not running else "daemon (уже шёл)",
                                          waited_s=int(waited))
        return {"ok": False, "how": "daemon", "waited_s": int(waited),
                "error": "демон не закончил проход за отведённое время — показываю, что есть"}
    ws = store.get_workspace(store.workspace_id)
    svc = None
    try:
        svc = daemon._default_factory(ws)
        svc.defer_notifications = True
        result = svc.sync()
    except Exception as exc:  # noqa: BLE001
        syncstate.record(store, ws_id, failed=["sync" if svc else "configuration"])
        return {"ok": False, "how": "sync", "error": str(exc)}
    finally:
        if svc is not None:
            svc.close()
    return syncstate.response(result.failed_sections, "sync")


# --------------------------------------------------------------------------- #
# Взять в работу
# --------------------------------------------------------------------------- #


def _goal(item: Item) -> str:
    pr = f" PR #{item.pr['id']}" if item.pr else ""
    if item.group == "prs":
        return f"Разобрать{pr}"
    if item.group == "tasks":
        return "Разобрать задачу"
    if item.group == "simple":
        what = " и ".join(p for p in item.problems if p in ("конфликт", BUILD_RED, TESTS_RED, NO_BUILD))
        if not what:
            return f"Проверить доступность CI{pr}"
        return (f"{what.capitalize()}{pr}".replace("Сборка красная", "Красная сборка").replace("сборка красная", "красная сборка")
                .replace("Нет сборки на последнем коммите", "Нет сборки").replace("нет сборки на последнем коммите", "нет сборки"))
    if item.group == "fixes":
        return f"Правки по ревью{pr}" if any(not p.startswith(("QA:", "тесты ")) for p in item.problems
                                             if p not in ("конфликт", BUILD_RED, TESTS_RED, NO_BUILD)) \
            else f"Правки по возврату QA{pr}"
    if item.group == "build":
        return f"Запустить сборку{pr}"
    if item.group == "demo":
        return "Подготовить и провести демо"
    if item.group == "review":
        return f"Ревью{pr}"
    if item.group == "move":
        return f"Довести{pr}: апрувы собраны"
    if item.group == "reply":
        return "Ответить на упоминание"
    if item.group == "todo" and item.reply:
        return "Разбор возврата QA"      # вернули в работу и ждут ответа
    return "Сделать задачу"


def validate_selection(numbers, keys, revisions, group: str) -> None:
    """Validate the caller's original selection before refreshing or invoking any addon."""
    if (not keys or (numbers and len(numbers) != len(keys)) or len(keys) != len(revisions)
          or not all(k.strip() for k in keys) or not all(r.strip() for r in revisions)):
        raise ValueError("Для каждой строки нужны точный ключ и revision из одного показа доски")


def selection_version(store: "Store") -> tuple[int, int]:
    return store.conn.execute("PRAGMA data_version").fetchone()[0], store.conn.total_changes


def _refresh_selection(store, board, rows, pending):
    """Fetch only validated board identities, before acquiring the take lock."""
    from .service import Service
    ws = store.get_workspace(store.workspace_id)
    mine = store.latest_prs("mine")
    prs = {_pr_ref(p): p for p in store.latest_prs()}
    targets = {}
    required = {}
    for row in rows:
        refs = attachments(row, mine, board.owner)
        if not board.syncing_since and not (refs and (board.stale or pending_reason(row.issue_key, refs, prs, pending))):
            continue
        if refresh_reason(board, row, refs, prs, (), point=True):
            continue
        required[row.key] = set(refs)
        if row.issue_key and (not row.pr or (ws and ws.jira_enabled) or pending_reason(row.issue_key, [], {}, pending)):
            required[row.key].add(row.issue_key)
            targets[row.issue_key] = dict(kind="issue", key=row.issue_key)
        for ref in refs:
            pr = prs[ref]
            targets[ref] = dict(kind="pr", project=pr.project, repo=pr.repository, id=pr.id)
    refreshed = set()
    if targets and ws and not ws.archived and ws.provider in ("jira", "github"):
        try:
            with Service.for_workspace(ws, db_path=store.path) as svc:
                svc.defer_notifications = True
                result = svc.refresh_points(list(targets.values()))
            if store.get_workspace(store.workspace_id) == ws:
                refreshed = set(result["refreshed"])
        except Exception:
            pass
    return {key: sorted(deps - refreshed) if deps else [key] for key, deps in required.items()}, prs


def take(store: "Store", workspace_id: int, login: str, *, numbers: Iterable[int] = (),
         group: str = "", session: str = "", shown_by: str | None = None,
         keys: Iterable[str] = (), revisions: Iterable[str] = (), manual: bool = False,
         expected_version: tuple[int, int] | None = None) -> dict:
    """Взять только перечисленные ключи. Ревизия включает действие и контекст показа.
    Старый параметр numbers нужен лишь для подписи результата, не для выбора объекта.

    Атомарно: под BEGIN IMMEDIATE проверяем, что по задаче/PR нет активной работы, и
    заводим её. Уже взятое другой сессией — в ``skipped`` с тем, кем и когда.
    """
    if store.workspace_id != workspace_id:
        raise ValueError("Воркспейс доски не совпадает с текущим")
    conn = store.conn

    numbers = [int(n) for n in numbers]
    expected = [str(k).strip() for k in keys]
    revisions = list(revisions)
    validate_selection(numbers, expected, revisions, group)
    observed = selection_version(store) if expected_version is None else expected_version
    workspace = store.get_workspace(workspace_id)
    board = build(store, workspace_id, login, session=session if shown_by is None else shown_by, remember=False)
    wanted_keys: list[str] = []
    skipped: list[dict] = []
    asked_n: dict[str, int] = {}      # ключ → номер, которым его попросили (в ответе — он, а не новый)
    items = {i.key: i for i in board.items}
    if len(items) != len(board.items):
        raise ValueError("Неоднозначные ключи на доске; проверьте список")
    for idx, (key, revision) in enumerate(zip(expected, revisions)):
        current = items.get(key)
        if not current or current.revision != revision or (group and current.group != group):
            reason = AI_REVIEW_FAILED if current and AI_REVIEW_FAILED in current.problems else "пункт или действие изменились"
            skipped.append({"key": key, "reason": f"{reason}: покажи доску заново"})
            continue
        wanted_keys.append(key)
        if numbers:
            asked_n.setdefault(key, numbers[idx])
    taken: list[dict] = []
    before = dirty(store)
    point_keys = set()
    if board.syncing_since or board.stale or before:
        rows = [items[k] for k in sorted(set(wanted_keys)) if not items[k].taken
                and items[k].group in GROUPS and items[k].group not in ("close", "ai_review_wait")]
        checks, old_prs = _refresh_selection(store, board, rows, before)
        for key, missing in checks.items():
            if missing:
                skipped.append({"key": key, "reason": f"Не удалось обновить: {', '.join(missing)}",
                                "action": "refresh"})
                wanted_keys = [k for k in wanted_keys if k != key]
            else:
                point_keys.add(key)
    # Пункты групп аддонов берёт сам аддон: работа у них заводится только сейчас
    from ..addon_api import WorkspaceState
    addons = _addon_boards()
    atomic = {b["group"]: b["take_locked"] for b in addons if callable(b.get("take_locked"))}
    takers = {b["group"]: b["take"] for b in addons if callable(b.get("take")) and b["group"] not in atomic}
    for key in [k for k in dict.fromkeys(wanted_keys) if items.get(k) and items[k].group in takers]:
        item = items[key]
        if item.taken:
            skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": f"уже взято сессией «{item.taken['session']}», {item.taken['ago']}"})
            continue
        job_id = takers[item.group](WorkspaceState(store, write=True), key, session)
        taken.append({"n": asked_n.get(key, item.n), "key": key, "group": item.group, "job_id": job_id,
                      "goal": item.title, "issue_key": "", "pr": None})
    wanted_keys = [k for k in wanted_keys if not (items.get(k) and items[k].group in takers)]
    conn.execute("BEGIN IMMEDIATE")
    try:
        prs = {_pr_ref(p): p for p in store.latest_prs()}
        if point_keys or observed != selection_version(store):
            # Статистика и другие проекты тоже меняют data_version. Под блокировкой
            # сверяем выбранные действия, владельцев и связи с PR.
            if not workspace or workspace.archived or store.get_workspace(workspace_id) != workspace:
                raise ValueError("Сменился воркспейс доски")
            checked_at = {k: board.sync_state.get("success", "") for k in point_keys}
            board = build(store, workspace_id, login, session=session if shown_by is None else shown_by,
                          remember=False, checked_at=checked_at)
            fresh = {i.key: i for i in board.items}
            if not conn.in_transaction:
                raise ValueError("Проверка доски прервана")
            for k in set(wanted_keys):
                if len(fresh) != len(board.items) or k not in fresh or fresh[k].revision != items[k].revision:
                    reason = "Пункт изменился при обновлении"
                    if k not in fresh:
                        reason = "Пункт исчез с доски"
                    elif k in point_keys and k in prs and old_prs[k].latest_commit != prs[k].latest_commit:
                        reason = "Изменился HEAD выбранного PR"
                    elif fresh[k].group != items[k].group:
                        reason = "Изменилось действие по пункту"
                    elif fresh[k].status != items[k].status:
                        reason = "Изменился статус задачи"
                    skipped.append({"key": k, "reason": f"{reason}: покажи доску заново"})
                    wanted_keys = [key for key in wanted_keys if key != k]
            items = fresh
        by_key, by_pr = _taken_index(store)
        mine = store.latest_prs("mine")
        pending = dirty(store)
        # Shared branches can still be pending for other cards.
        since_check = [entry for entry in pending if entry not in before]
        claimed: set[str] = set()
        review_jobs = {}
        for key in dict.fromkeys(wanted_keys):
            item = items.get(key)
            if item is None:
                skipped.append({"key": key, "reason": "больше не требует действия (синк обновился)"})
                continue
            if item.group == "ai_review_wait":
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "ожидает нейроревью"})
                continue
            if item.group in atomic:
                result = atomic[item.group](WorkspaceState(store, write=True), key, session)
                if result["created"]:
                    taken.append({"n": asked_n.get(key, item.n), "key": key, "group": item.group,
                                  "job_id": result["job_id"], "goal": item.title, "issue_key": "", "pr": None})
                else:
                    skipped.append({"key": key, "job_id": result["job_id"], "reason": "уже взято"})
                continue
            if item.group == "close":
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": f"это закрытие работы {key}: «закрой работу {key}» (jwu-close-job)"})
                continue
            refs = attachments(item, mine, board.owner)
            if key in point_keys and item.group == "review" and (key not in prs or not _my_status(prs[key], login)):
                skipped.append({"key": key, "reason": "Не подтверждено назначение на ревью"})
                continue
            job = launch_owner(item.issue_key, (prs[r] for r in refs if r in prs), by_key, by_pr)
            sibling = review_jobs.get(item.issue_key) if item.group == "review" else None
            if claimed.intersection(refs) or (item.issue_key in claimed and sibling is None):
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "та же задача уже взята этим запуском"})
                continue
            if job is not None:
                if job.status == "paused":
                    skipped.append({"key": key, "job_id": job.id, "action": "continue",
                                    "reason": f"на паузе: продолжить работу №{job.id}"})
                    continue
                info = _taken(job)
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "уже взято"
                                + (f" сессией «{info['session']}»" if info["session"] else "")
                                + f", {info['ago']}", "job_id": job.id})
                continue
            reason = refresh_reason(board, item, refs, prs, since_check if key in point_keys else pending,
                                    point=key in point_keys)
            if reason:
                skipped.append({"key": key, "reason": f"{reason}. Обновить доску", "action": "refresh"})
                continue
            notes = (", ".join(item.problems),) if item.problems else ()
            if sibling is not None:
                assigned = sibling
            elif manual:
                assigned = store._insert_job(item.issue_key, _goal(item))
                for note in notes:
                    store._insert_job_record(assigned.id, note)
            else:
                assigned = store.create_assigned_job(item.key, session, _goal(item),
                                                     task_key=item.issue_key, notes=notes)
                if item.group == "review" and item.issue_key:
                    review_jobs[item.issue_key] = assigned
            job_id = assigned.uid
            for ref in refs:
                pr = prs[ref]
                conn.execute("INSERT OR IGNORE INTO job_prs (job_id, pr_id, project, repo) VALUES (?, ?, ?, ?)",
                             (job_id, pr.id, pr.project, pr.repository))
            claimed.update(refs)
            if item.issue_key:
                claimed.add(item.issue_key)
            job_id = assigned.id
            taken.append({"n": asked_n.get(key, item.n), "key": key, "group": item.group, "job_id": job_id,
                          "goal": _goal(item), "issue_key": item.issue_key, "pr": item.pr, "prs": refs,
                          "primary": key if key in refs else "", "related": [ref for ref in refs if ref != key]})
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"taken": taken, "skipped": skipped}


def _prio(priority: str) -> int:
    return PRIORITY_ORDER.get((priority or "").casefold(), len(PRIORITY_ICON))


def _days_since(ts: str) -> float:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() / 86400


def _iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------- #
# Вывод
# --------------------------------------------------------------------------- #


def _cell(text: str, limit: int = 0) -> str:
    text = " ".join((text or "").split()).replace("|", "\\|")
    if limit and len(text) > limit:
        text = text[:limit - 1].rstrip() + "…"
    return text or "—"


def _taken_cell(item: Item) -> str:
    if not item.taken:
        return "свободно"
    if item.taken.get("status") == "paused":
        return f"на паузе · продолжить №{item.taken['job_id']}"
    who = f"«{item.taken['session']}»" if item.taken["session"] else f"работа #{item.taken['job_id']}"
    via = f" (через №{item.taken['via']})" if item.taken.get("via") else ""
    cell = f"⏳ {who}{via}, {item.taken['ago']}"
    if _days_since(item.taken["since"]) >= STALE_JOB_DAYS:
        cell += " ⚠️ давно"
    return _cell(cell)




def _prio_cell(item: Item) -> str:
    if not item.priority:
        return "—"
    return f"{PRIORITY_ICON.get(_prio(item.priority), '⚪')} {_cell(item.priority)}"


# Колонки по группе: у «несделанных» проблем нет — там важны статус и приоритет.
_COLUMNS = {
    "reply":  ("№", "Задача", "Заголовок", "Кто и что", "Взято"),
    "move":   ("№", "PR", "Задача", "Заголовок", "Статус", "Сборка", "Что дальше", "Взято"),
    "close":  ("№", "Работа", "Задача", "Почему"),
    "simple": ("№", "PR", "Задача", "Заголовок", "Апрувы", "Приоритет", "Что не так", "Взято"),
    "build":  ("№", "PR", "Задача", "Заголовок", "Апрувы", "Приоритет", "Статус", "Взято"),
    "fixes":  ("№", "PR", "Задача", "Заголовок", "Приоритет", "Статус", "Что не так", "Взято"),
    "ai_review_wait": ("№", "PR", "Задача", "Заголовок", "Приоритет", "Статус", "Нейроревью", "Взято"),
    "todo":   ("№", "Задача", "Заголовок", "Приоритет", "Статус", "Взято"),
    "demo":   ("№", "Задача", "Заголовок", "Приоритет", "Статус", "PR", "Взято"),
    "review": ("№", "PR", "Задача", "Заголовок", "Автор", "Взято"),
}


def _title(i: Item) -> str:
    """Заголовок без ключа в начале (у PR он часто начинается с «KEY: …»)."""
    title = i.title or ""
    if i.issue_key and title.startswith(i.issue_key):
        title = title[len(i.issue_key):].lstrip(" :—-")
    fresh = f" · 🔄 обновлено jwu {i.fresh}" if i.fresh else ""
    return _cell(title, 60) + fresh


_LINKS = {"base": "", "owner": ""}


def _link(label: str, url: str) -> str:
    return f"[{label}]({url.replace(')', '%29')})" if url else label


def _key_cell(key: str) -> str:
    if not key:
        return "—"
    return _link(f"**{_cell(key)}**", task_url(_LINKS["base"], key, _LINKS["owner"]))


def _pr_cell(pr: Optional[dict]) -> str:
    if not pr:
        return "—"
    return _link(f"{pr['repo']}#{pr['id']}", pr.get("url", ""))


def _row(group: str, i: Item) -> list[str]:
    key_md = _key_cell(i.issue_key)
    pr_md = _pr_cell(i.pr)
    if group == "reply":
        return [str(i.n), key_md, _cell(i.title, 50), _cell(", ".join(i.problems), 80), _taken_cell(i)]
    if group == "move":
        build = next((p[len("сборка: "):] for p in i.problems if p.startswith("сборка: ")), "—")
        nxt = next((p for p in reversed(i.problems) if not p.startswith("↩ ")), "")
        nxt += f" · ↩ {i.reply}" if i.reply else ""
        return [str(i.n), pr_md, key_md, _title(i), _cell(i.status), _cell(build), _cell(nxt), _taken_cell(i)]
    if group == "close":
        return [str(i.n), f"**{i.key}**", key_md, _cell(", ".join(i.problems))]
    if is_addon_group(group):
        return [str(i.n), f"**{i.key}** {_cell(i.title, 70)}", _cell(", ".join(i.problems), 50), _taken_cell(i)]
    pr, key = pr_md, key_md
    problems = _cell(", ".join(p for p in i.problems if not p.startswith("автор ")))
    approvals = _cell((i.pr or {}).get("approvals", "")) or "—"
    if group == "simple":
        return [str(i.n), pr, key, _title(i), approvals, _prio_cell(i), problems, _taken_cell(i)]
    if group == "build":
        return [str(i.n), pr, key, _title(i), approvals, _prio_cell(i), _cell(i.status), _taken_cell(i)]
    if group in ("fixes", "ai_review_wait"):
        return [str(i.n), pr, key, _title(i), _prio_cell(i), _cell(i.status), problems, _taken_cell(i)]
    if group == "todo":
        status = _cell(i.status) + (" ⚠️ нет в настройках доски" if any("не из настроек доски" in p for p in i.problems) else "")
        status += f" · ↩ {_cell(i.reply, 60)}" if i.reply else ""
        return [str(i.n), key, _title(i), _prio_cell(i), status, _taken_cell(i)]
    if group == "demo":
        return [str(i.n), key, _title(i), _prio_cell(i), _cell(i.status), _cell("; ".join(i.problems)) or "—", _taken_cell(i)]
    author = next((p[len("автор "):] for p in i.problems if p.startswith("автор ")), "")
    title = _title(i) + (f" · {problems}" if problems else "")
    return [str(i.n), pr, key, title, _cell(author), _taken_cell(i)]


def render_md(board: Board, *, disk: str = "") -> str:
    """Готовая сводка таблицами — агент показывает её как есть, ничего не перерисовывая."""
    head = ([f"**Сессия:** {board.session}"] if board.session else []) + [f"**Синк:** {board.synced_ago}"]
    if board.sync_state.get("failed"):
        labels = {"tasks:mine": "задачи", "prs:mine": "мои PR", "prs:review": "ревью",
                  "ci": "CI", "mentions": "упоминания", "configuration": "подключение", "sync": "синхронизация"}
        stale = []
        for key in board.sync_state["failed"]:
            success = board.sync_state.get("sections", {}).get(key, {}).get("success")
            stale.append(labels.get(key, key) + (f" (данные {fmt_ago(success)})" if success else ""))
        head.append("⚠️ Не обновились: " + ", ".join(stale))
    if board.syncing_since:
        head.append(f"⏳ идёт обновление (начато {fmt_ago(board.syncing_since)}) — при взятии выбранный пункт проверяется отдельно")
    elif board.stale:
        head.append("⚠️ данные старые")
    if disk:
        head.append(disk.replace("Диск:", "**Диск:**", 1))
    _LINKS.update(base=board.task_base, owner=board.owner)
    lines = [" · ".join(head)]
    lines.append("")
    free = sum(1 for i in board.items if not i.taken)
    lines.append(f"Всего {len(board.items)}, свободно {free}. Взять: «делай 1 и 3» или «бери все конфликты и падения».")
    boards = _addon_boards()
    columns = {b["group"]: tuple(b.get("columns") or ADDON_COLUMNS) for b in boards}
    for title, part in board.display_groups(boards):
        group = part[0].group
        mixed = group in ("prs", "tasks") or any(i.group != group for i in part)
        cols = _COLUMNS["fixes"] if mixed else _COLUMNS.get(group) or columns.get(group, ADDON_COLUMNS)
        lines += ["", f"### {title} · {len(part)}", "",
                  "| " + " | ".join(cols) + " |",
                  "|" + "|".join(":-:" if c == "№" else "---" for c in cols) + "|"]
        lines += ["| " + " | ".join(_row("fixes" if mixed else group, i)) + " |" for i in part]
    if not board.items:
        lines += ["", "Делать нечего: конфликтов, красных сборок, правок и несделанных задач нет."]
    return "\n".join(lines)
