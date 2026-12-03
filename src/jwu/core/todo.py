"""Доска «что делать» (/jwu-todo): задачи, требующие действия, и раздача их по сессиям.

Только из кеша jwu — снапшоты последнего синка, без сети. Группы:

- ``simple`` — мой PR с конфликтом и/или красной сборкой и без замечаний людей;
- ``fixes`` — правки: needs work, открытые задачи в PR, задача вернулась с QA (в том числе
  с конфликтом и сборкой — они уходят сюда, а не в простое);
- ``todo`` — несделанные задачи на мне: не начата / в работе, без моего открытого PR;
- ``review`` — чужие PR, которые ждут моего ревью.

«Взято» = по задаче/PR есть активная работа (кем и когда — из её записей). ``take``
заводит работы атомарно: две сессии не возьмут одно и то же. Номера привязаны к тому
списку, который показали этой сессии (``todo:board:<сессия>`` в meta), — между запусками
синк мог обновиться, а «1» должна остаться той задачей, что ты видел.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, Iterable, Optional

from .dates import fmt_ago
from .models import task_url

if TYPE_CHECKING:
    from .models import PR, Issue, Job
    from .store import Store

GROUPS = ("simple", "build", "fixes", "ai_review_wait", "demo", "reply", "move", "todo", "review", "close")
GROUP_TITLES = {
    "reply": "📣 Ответить",
    "move": "➡️ Двигать дальше",
    "close": "🧹 Закрыть работу",
    "simple": "🔧 Конфликты и сборки",
    "build": "🧪 Запустить сборку",
    "fixes": "✍️ Правки по ревью и QA",
    "ai_review_wait": "⏳ Ожидает нейроревью",
    "demo": "🎬 Демо и подготовка",
    "todo": "📋 Несделанные задачи",
    "review": "👀 Ждут моего ревью",
}
ADDON_COLUMNS = ("№", "Пункт", "Откуда", "Взято")


def _addon_boards() -> list[dict]:
    """Группы доски от аддонов (хук ``board_groups``) — встают первыми, перед своими.

    Группа: ``{"group", "title", "items": fn(store, workspace_id, login) -> [{"key", "title",
    "problems", "job_id"}], "take": fn(store, key, session) -> job_id, "columns"?,
    "hide_job": fn(job) -> bool?}`` — ``hide_job``: служебные работы аддона, которые доска не
    предлагает закрыть.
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

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class Board:
    items: list[Item]
    synced_at: str = ""
    synced_ago: str = ""
    stale: bool = False
    session: str = ""
    syncing_since: str = ""   # синк идёт прямо сейчас — с какого времени
    sessions: dict = field(default_factory=dict)
    statuses: dict = field(default_factory=dict)   # какие статусы задач в какие группы — видно, почему задачи нет
    task_base: str = ""       # адрес трекера — ячейки «Задача» ссылками (Jira base_url / github web_url)
    owner: str = ""           # owner GitHub — для ссылок по ключу repo#42

    def to_dict(self) -> dict:
        return {"items": [i.to_dict() for i in self.items], "synced_at": self.synced_at,
                "synced_ago": self.synced_ago, "stale": self.stale, "session": self.session,
                "syncing_since": self.syncing_since,
                "sessions": self.sessions, "statuses": self.statuses,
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
    """Активные работы по ключу задачи и по PR (project, repo, id)."""
    by_key: dict[str, "Job"] = {}
    by_pr: dict[tuple, "Job"] = {}
    for job in store.list_jobs(status="active"):
        if job.task_key:
            by_key.setdefault(job.task_key, job)
        for link in job.prs:
            by_pr.setdefault((link.project, link.repo, link.pr_id), job)
    return by_key, by_pr


def _taken(job: Optional["Job"]) -> Optional[dict]:
    if job is None:
        return None
    session = via = ""
    for rec in job.records:
        if rec.text.startswith(SESSION_MARK):
            m = re.match(rf"{SESSION_MARK}\s*«([^»]*)»(?::\s*(.+?)\s+—)?", rec.text)
            session = m.group(1) if m else ""
            via = (m.group(2) or "") if m else ""
    return {"job_id": job.id, "since": job.created_at, "ago": fmt_ago(job.created_at),
            "session": session, "title": job.title, "via_key": via}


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


def build_expected(store: "Store", workspace_id: int) -> Callable[["PR"], bool]:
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
    with_builds = {(pr.project, pr.repository) for pr in store.latest_prs() if pr.builds}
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
    if state == "SUCCESSFUL":
        cell = "✓ зелёная"
    elif state == "FAILED":
        cell = "✗ красная"
    elif state == "INPROGRESS":
        cell = "⏳ идёт"
    elif pr.build_queued:
        cell = "⏳ в очереди"
    else:
        cell = "— нет на последнем коммите" if expected else "— CI не сообщает"
    if pr.autotests and pr.autotests.state != "unknown":
        cell += " · " + pr.autotests.summary()
    return cell


def build(store: "Store", workspace_id: int, login: str, *, session: str = "",
          now: Optional[datetime] = None, remember: bool = True) -> Board:
    """Собрать доску из кеша и запомнить её номера за сессией.

    remember=False — только собрать: так делает take, чтобы номера по-прежнему значили то,
    что сессии последний раз показали, а не нумерацию на момент взятия.
    """
    from .daemon import LAST_PASS_META

    todo_st = _statuses(store, workspace_id, TODO_STATUSES_SETTING, DEFAULT_TODO_STATUSES)
    demo_st = _statuses(store, workspace_id, DEMO_STATUSES_SETTING, DEFAULT_DEMO_STATUSES)
    qa_st = _statuses(store, workspace_id, QA_STATUSES_SETTING, DEFAULT_QA_STATUSES)
    issues = {i.key: i for i in store.latest_issues("mine")}
    by_key, by_pr = _taken_index(store)
    items: list[Item] = []
    covered: set[str] = set()
    expects_build = build_expected(store, workspace_id)
    review_key = (store.workspace_settings(workspace_id).get(AI_REVIEW_KEY_SETTING) or "").strip().casefold()
    ai_review_repos = ({(pr.project, pr.repository) for pr in store.latest_prs()
                        if any(b.key.casefold() == review_key for b in pr.builds)} if review_key else set())

    for pr in store.latest_prs("mine"):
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
        elif (not ai_blocked and not pr.build_state and not pr.tests_pending and expects_build(pr)
              and not (issue and (issue.status or "").casefold() in demo_st)):
            # сродни конфликту: без сборки на последнем коммите PR дальше не двигают; в очереди
            # CI — ждём («➡️ Двигать дальше» скажет «дождаться»), не в очереди — запустить
            tech.append(NO_BUILD)
        if not review and not tech and not ai_blocked:
            continue
        if review:
            group = "fixes"
        elif tech:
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

    open_pr_keys = {_issue_key(pr) for pr in store.latest_prs("mine")
                    if not pr.state or pr.state.upper() == "OPEN"}
    # одна задача — несколько моих открытых PR: правки в разных ветках, пометить на доске
    prs_by_key: dict[str, list[str]] = {}
    for pr in store.latest_prs("mine"):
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
            demo_prs = [pr for pr in store.latest_prs("mine")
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

    for pr in store.latest_prs("review"):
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
            entries = board["items"](store, workspace_id, login) or []
        except Exception:  # noqa: BLE001 — аддон не должен ронять доску
            entries = []
        for e in entries:
            taken = None
            if e.get("job_id"):
                job = store.get_job(int(e["job_id"]))
                info = _taken(job) if job else None
                taken = info if info and info["session"] else None
            items.append(Item(n=0, group=board["group"], key=str(e["key"]), title=str(e.get("title") or ""),
                              problems=list(e.get("problems") or []), taken=taken))

    listed = {i.key for i in items}
    _extra_groups(store, workspace_id, login, items, listed, issues, qa_st, boards)

    # Группы — в фиксированном порядке; внутри: свободное выше взятого, в работе выше не начатого,
    # дальше от важного приоритета к неважному.
    order = groups(boards)
    items.sort(key=lambda i: (order.index(i.group) if i.group in order else len(order), i.taken is not None,
                              0 if (i.status or "").casefold() in IN_WORK_STATUSES else 1,
                              _prio(i.priority), i.key))
    for n, item in enumerate(items, 1):
        item.n = n
    by_item_key = {i.key: i.n for i in items}
    for item in items:
        via = (item.taken or {}).get("via_key", "")
        if via and via != item.key and via in by_item_key:
            item.taken["via"] = by_item_key[via]      # взято другим пунктом той же задачи
    _mark_fresh(store, items, last_pass=store.get_meta(LAST_PASS_META) or "")
    pr_urls = {(pr.project, pr.repository, pr.id): pr.url
               for scope in ("mine", "review") for pr in store.latest_prs(scope) if pr.url}
    for item in items:
        if item.pr:
            item.pr["url"] = pr_urls.get((item.pr["project"], item.pr["repo"], item.pr["id"]), "")
    if remember:
        store.set_workspace_meta(_shown_meta(session),
                                 json.dumps([{"n": i.n, "key": i.key, "group": i.group, "issue_key": i.issue_key}
                                             for i in items]))
    last = store.get_meta(LAST_PASS_META) or ""
    stale = True
    if last:
        try:
            dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            stale = ((now or datetime.now(timezone.utc)) - dt).total_seconds() > STALE_MINUTES * 60
        except ValueError:
            pass
    from .daemon import pass_in_progress

    running = pass_in_progress(store)
    from .service import _environment

    env = _environment(store, store.get_workspace(workspace_id))
    return Board(items=items, synced_at=last, synced_ago=fmt_ago(last) if last else "ещё не было",
                 stale=stale, session=session, syncing_since=running or "",
                 sessions=sessions(store), task_base=env.get("web_base", ""), owner=env.get("owner", ""),
                 statuses={"todo": sorted(todo_st), "demo": sorted(demo_st), "qa_failed": sorted(qa_st),
                           "skipped": "сделано / на ревью / на тестах: " + ", ".join(DONE_STATUSES)
                           + ", resolution, *review*, *test*, *qa*",
                           "other": "прочие незакрытые — в todo с пометкой"})


DONE_STATUSES = ("done", "closed", "resolved", "закрыта", "решена")


def _mark_fresh(store: "Store", items: list, *, last_pass: str) -> None:
    """Пункт, дотянутый jwu после последнего синка, — пометка «обновлено jwu ЧЧ:ММ»."""
    try:
        fresh = json.loads(store.get_workspace_meta(FRESH_META) or "{}")
    except ValueError:
        return
    if not fresh:
        return
    keep = {ref: ts for ref, ts in fresh.items() if not last_pass or ts > last_pass}
    if keep != fresh:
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


def _extra_groups(store: "Store", workspace_id: int, login: str, items: list, listed: set,
                  issues: dict, qa_st: set, boards: list[dict]) -> None:
    """То, что раньше давал дневной анализ: двигать дальше, ответить, закрыть работу."""
    from .store import is_testing_status

    by_key, by_pr = _taken_index(store)
    mine_prs = [pr for pr in store.latest_prs("mine") if not pr.state or pr.state.upper() == "OPEN"]
    expects_build = build_expected(store, workspace_id)
    demo_st = _statuses(store, workspace_id, DEMO_STATUSES_SETTING, DEFAULT_DEMO_STATUSES)

    # ➡️ апрувы собраны, блокеров нет — задачу перевести дальше / мержить
    for pr in mine_prs:
        ref = _pr_ref(pr)
        if ref in listed or not pr.reviewers or not all(r.approved for r in pr.reviewers):
            continue
        if pr.conflicted is not False or pr.build_state == "FAILED" or tests_red(pr) or pr.tasks_open:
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
    all_prs = {(pr.project, pr.repository, pr.id): pr for pr in store.latest_prs()}
    in_review = {(pr.project, pr.repository, pr.id) for pr in store.latest_prs("review")}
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
    for ref in refs:
        pr = all_prs.get(ref)
        label = f"PR #{ref[2]}"
        if pr is not None and pr.state and pr.state.upper() != "OPEN":
            return f"{label} {'смержен' if pr.state.upper() == 'MERGED' else 'закрыт'} — ревью больше не нужно"
        if pr is not None and ref not in in_review:
            return f"{label} больше не ждёт моего ревью (сняли с ревьюеров или закрыт)"
    return ""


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
        items = json.loads(store.get_workspace_meta(DIRTY_META) or "[]")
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
        if not any({k: v for k, v in i.items() if k != "tries"} == entry for i in items):
            items.append(entry)
        store.set_workspace_meta(DIRTY_META, json.dumps(items[-30:]))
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
    left = []
    for entry in res["failed"]:
        entry["tries"] = int(entry.get("tries", 0)) + 1
        if entry["tries"] < DIRTY_ATTEMPTS:
            left.append(entry)
    store.set_workspace_meta(DIRTY_META, json.dumps(left))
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
# Имя сессии
# --------------------------------------------------------------------------- #

_ADJ = ("Shiny", "Brave", "Quiet", "Swift", "Lucky", "Sunny", "Calm", "Bold", "Clever", "Happy",
        "Mighty", "Silent", "Rapid", "Gentle", "Wild", "Bright", "Cosmic", "Frosty", "Golden", "Witty")
_NOUN = ("Gold", "Fox", "Otter", "Falcon", "Maple", "Comet", "Pebble", "Tiger", "Harbor", "Lotus",
         "Raven", "Cedar", "Badger", "Meteor", "Willow", "Panda", "Orbit", "Lynx", "Coral", "Ember")


def random_session_name(taken: Iterable[str] = ()) -> str:
    """Имя сессии вроде «Shiny-Gold»: не спрашиваем — придумываем, чтобы не мешать."""
    import random

    used = set(taken)
    for _ in range(50):
        name = f"{random.choice(_ADJ)}-{random.choice(_NOUN)}"
        if name not in used:
            return name
    return f"{random.choice(_ADJ)}-{random.choice(_NOUN)}-{random.randint(10, 99)}"


def active_session_names(store: "Store") -> set[str]:
    names = set()
    for job in store.list_jobs(status="active"):
        info = _taken(job)
        if info and info["session"]:
            names.add(info["session"])
    return names


# --------------------------------------------------------------------------- #
# Живые сессии
# --------------------------------------------------------------------------- #

SESSION_META = "session:"       # session:<имя> → {"pid", "cwd", "seen"} — общий meta БД
SESSION_ALIVE_MIN = 10


def heartbeat(store: "Store", name: str, *, pid: int, cwd: str) -> None:
    store.set_meta(SESSION_META + name, json.dumps(
        {"pid": pid, "cwd": cwd, "seen": datetime.now(timezone.utc).isoformat(timespec="seconds")}))


def _pid_alive(pid: int) -> bool:
    import os

    try:
        os.kill(int(pid), 0)
    except (OSError, ValueError, TypeError):
        return False
    return True


def sessions(store: "Store") -> dict[str, dict]:
    """Сессии, которые отмечались: жива ли (процесс есть и отмечалась ≤ 10 мин назад)."""
    out: dict[str, dict] = {}
    for key, raw in store.meta_items(SESSION_META).items():
        try:
            info = json.loads(raw)
        except ValueError:
            continue
        seen = info.get("seen", "")
        age_min = _days_since(seen) * 1440 if seen else 1e9
        info["alive"] = age_min <= SESSION_ALIVE_MIN and _pid_alive(info.get("pid", 0))
        info["seen_ago"] = fmt_ago(seen) if seen else "давно"
        out[key[len(SESSION_META):]] = info
    return out


def release(store: "Store", session: str) -> list[int]:
    """Освободить работы молчащей сессии: в паузу с записью — их задачи снова свободны."""
    released = []
    for job in store.list_jobs(status="active"):
        info = _taken(job)
        if info and info["session"] == session:
            store.set_job_status(job.id, "paused")
            store.add_job_record(job.id, f"Освобождено: сессия «{session}» не отвечает — задача снова свободна", kind="note")
            released.append(job.id)
    store.delete_meta(SESSION_META + session)
    return released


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

    from . import daemon

    sleep = sleep or time.sleep
    before = store.get_meta(daemon.LAST_PASS_META) or ""
    # синк уже идёт (его запустила другая сессия или расписание) — не будим, просто ждём его
    running = daemon.pass_in_progress(store)
    pid = daemon.SingleInstance().holder_pid() if running else daemon.kick(store, silent=True)
    if pid is not None:
        waited = 0.0
        while waited < timeout:
            sleep(2)
            waited += 2
            if (store.get_meta(daemon.LAST_PASS_META) or "") != before:
                return {"ok": True, "how": "daemon" if not running else "daemon (уже шёл)",
                        "waited_s": int(waited)}
        return {"ok": False, "how": "daemon", "waited_s": int(waited),
                "error": "демон не закончил проход за отведённое время — показываю, что есть"}
    ws = store.get_workspace(store.workspace_id)
    svc = daemon._default_factory(ws)
    svc.defer_notifications = True
    try:
        svc.sync()
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "how": "sync", "error": str(exc)}
    finally:
        svc.close()
    store.set_meta(daemon.LAST_PASS_META, datetime.now(timezone.utc).isoformat(timespec="seconds"))
    return {"ok": True, "how": "sync"}


# --------------------------------------------------------------------------- #
# Взять в работу
# --------------------------------------------------------------------------- #


def _goal(item: Item) -> str:
    pr = f" PR #{item.pr['id']}" if item.pr else ""
    if item.group == "simple":
        what = " и ".join(p for p in item.problems if p in ("конфликт", BUILD_RED, TESTS_RED, NO_BUILD))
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


def _shown_meta(session: str) -> str:
    return f"todo:board:{session or '-'}"


def take(store: "Store", workspace_id: int, login: str, *, numbers: Iterable[int] = (),
         group: str = "", session: str = "", shown_by: str = "",
         keys: Iterable[str] = ()) -> dict:
    """Взять пункты в работу сессией ``session``: по номерам последней показанной доски или всю группу.

    Номера разрешаются по доске, которую последний раз показали сессии ``shown_by`` (по
    умолчанию — самой ``session``); оркестратор берёт для воркера по своей доске. Доску take
    не перезаписывает: несколько взятий подряд по одному показу берут ровно показанное.
    ``keys`` — ожидаемые ключи по тем же номерам (по порядку): разошлось — отказ, а не
    взятие соседнего пункта.

    Атомарно: под BEGIN IMMEDIATE проверяем, что по задаче/PR нет активной работы, и
    заводим её. Уже взятое другой сессией — в ``skipped`` с тем, кем и когда.
    """
    board = build(store, workspace_id, login, session=session, remember=False)
    shown = json.loads(store.get_workspace_meta(_shown_meta(shown_by or session)) or "[]")
    wanted_keys: list[str] = []
    numbers = [int(n) for n in numbers]
    expected = [str(k).strip() for k in keys]
    if expected and len(expected) != len(numbers):
        raise ValueError(f"keys: нужно столько же ключей, сколько номеров ({len(numbers)})")
    skipped: list[dict] = []
    asked_n: dict[str, int] = {}      # ключ → номер, которым его попросили (в ответе — он, а не новый)
    shown_builds: set[str] = set()
    if numbers:
        by_n = {row["n"]: row for row in shown}
        for idx, n in enumerate(numbers):
            row = by_n.get(n)
            if row is None:
                skipped.append({"n": n, "reason": "нет такого номера в показанном списке"})
                continue
            want = expected[idx] if expected else ""
            if want and want not in (row["key"], row.get("issue_key", "")):
                skipped.append({"n": n, "key": row["key"], "reason":
                                f"№{n} на показанной доске — {row['key']}, а не {want}: покажи доску заново"})
                continue
            wanted_keys.append(row["key"])
            asked_n.setdefault(row["key"], n)
            if row.get("group") == "build":
                shown_builds.add(row["key"])
    if group:
        wanted_keys += [i.key for i in board.items if i.group == group and i.taken is None]
    items = {i.key: i for i in board.items}
    taken: list[dict] = []
    # Пункты групп аддонов берёт сам аддон: работа у них заводится только сейчас
    takers = {b["group"]: b["take"] for b in _addon_boards() if callable(b.get("take"))}
    for key in [k for k in dict.fromkeys(wanted_keys) if items.get(k) and items[k].group in takers]:
        item = items[key]
        if item.taken:
            skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": f"уже взято сессией «{item.taken['session']}», {item.taken['ago']}"})
            continue
        job_id = takers[item.group](store, key, session)
        taken.append({"n": asked_n.get(key, item.n), "key": key, "group": item.group, "job_id": job_id,
                      "goal": item.title, "issue_key": "", "pr": None})
    wanted_keys = [k for k in wanted_keys if not (items.get(k) and items[k].group in takers)]
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    try:
        by_key, by_pr = _taken_index(store)
        claimed: set[str] = set()
        for key in dict.fromkeys(wanted_keys):
            item = items.get(key)
            if item is None:
                skipped.append({"key": key, "reason": "больше не требует действия (синк обновился)"})
                continue
            if item.group == "ai_review_wait":
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "ожидает нейроревью"})
                continue
            if key in shown_builds and AI_REVIEW_FAILED in item.problems:
                skipped.append({"key": key, "n": asked_n[key], "reason": f"{AI_REVIEW_FAILED}: покажи доску заново"})
                continue
            if item.group == "close":
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": f"это закрытие работы {key}: «закрой работу {key}» (jwu-close-job)"})
                continue
            job = (by_pr.get((item.pr["project"], item.pr["repo"], item.pr["id"])) if item.pr else None) \
                or (by_key.get(item.issue_key) if item.issue_key else None)
            if item.issue_key and item.issue_key in claimed:
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "та же задача уже взята этим запуском"})
                continue
            if job is not None:
                info = _taken(job)
                skipped.append({"key": key, "n": asked_n.get(key, item.n), "reason": "уже взято"
                                + (f" сессией «{info['session']}»" if info["session"] else "")
                                + f", {info['ago']}", "job_id": job.id})
                continue
            cur = conn.execute(
                "INSERT INTO jobs (task_key, title, status, created_at, updated_at, workspace_id)"
                " VALUES (?, ?, 'active', ?, ?, ?)",
                (item.issue_key, _goal(item), _iso(), _iso(), store.workspace_id))
            uid = job_id = int(cur.lastrowid)       # связи — по внутреннему id, наружу — номер
            if item.pr:
                conn.execute("INSERT OR IGNORE INTO job_prs (job_id, pr_id, project, repo) VALUES (?, ?, ?, ?)",
                             (job_id, item.pr["id"], item.pr["project"], item.pr["repo"]))
            if item.group != "review" and item.issue_key:
                # все мои открытые PR по этой задаче — в работу: правки в нескольких ветках
                for pr in store.latest_prs("mine"):
                    if (not pr.state or pr.state.upper() == "OPEN") and _issue_key(pr) == item.issue_key:
                        conn.execute("INSERT OR IGNORE INTO job_prs (job_id, pr_id, project, repo)"
                                     " VALUES (?, ?, ?, ?)", (job_id, pr.id, pr.project, pr.repository))
            conn.execute(
                "INSERT INTO job_records (job_id, kind, text, ts) VALUES (?, 'note', ?, ?)",
                (job_id, f"{SESSION_MARK} «{session or 'без имени'}»: {item.key} — {', '.join(item.problems)}", _iso()))
            if item.issue_key:
                claimed.add(item.issue_key)
            job_id = conn.execute("SELECT num FROM jobs WHERE id = ?", (uid,)).fetchone()[0] or uid
            taken.append({"n": asked_n.get(key, item.n), "key": key, "group": item.group, "job_id": job_id,
                          "goal": _goal(item), "issue_key": item.issue_key, "pr": item.pr})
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
    who = f"«{item.taken['session']}»" if item.taken["session"] else f"работа #{item.taken['job_id']}"
    via = f" (через №{item.taken['via']})" if item.taken.get("via") else ""
    cell = f"⏳ {who}{via}, {item.taken['ago']}"
    state = _SESSIONS_SEEN.get(item.taken["session"]) if item.taken["session"] else None
    if state is not None and not state.get("alive"):
        cell += f" 💤 сессия молчит ({state.get('seen_ago', '')})"
    elif _days_since(item.taken["since"]) >= STALE_JOB_DAYS:
        cell += " ⚠️ давно"
    return _cell(cell)


_SESSIONS_SEEN: dict = {}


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
    return [str(i.n), pr, key, _title(i), _cell(author), _taken_cell(i)]


def render_md(board: Board, *, disk: str = "") -> str:
    """Готовая сводка таблицами — агент показывает её как есть, ничего не перерисовывая."""
    head = ([f"**Сессия:** {board.session}"] if board.session else []) + [f"**Синк:** {board.synced_ago}"]
    if board.syncing_since:
        head.append(f"⏳ идёт обновление (начато {fmt_ago(board.syncing_since)}) — можно подождать")
    elif board.stale:
        head.append("⚠️ данные старые")
    if disk:
        head.append(disk.replace("Диск:", "**Диск:**", 1))
    _SESSIONS_SEEN.clear()
    _SESSIONS_SEEN.update(board.sessions)
    _LINKS.update(base=board.task_base, owner=board.owner)
    lines = [" · ".join(head)]
    # В строке «Сессии» — только живые: молчащие видны там, где важны, — в ячейке «взято»
    # у их работ (💤), и тогда же подсказка, как эти работы освободить.
    alive = [name for name, info in board.sessions.items() if info.get("alive")]
    if alive:
        lines.append("**Сессии:** " + " · ".join(
            f"🟢 {name}" + (" (эта)" if name == board.session else "") for name in alive))
    if any(i.taken and i.taken.get("session") and not board.sessions.get(i.taken["session"], {}).get("alive", True)
           for i in board.items):
        lines.append("Работы молчащей сессии (💤) можно освободить: «освободи <имя>».")
    lines.append("")
    free = sum(1 for i in board.items if not i.taken)
    lines.append(f"Всего {len(board.items)}, свободно {free}. Взять: «делай 1 и 3» или «бери все конфликты и падения».")
    boards = _addon_boards()
    titles = group_titles(boards)
    columns = {b["group"]: tuple(b.get("columns") or ADDON_COLUMNS) for b in boards}
    for group in groups(boards):
        part = [i for i in board.items if i.group == group]
        if not part:
            continue
        cols = _COLUMNS.get(group) or columns.get(group, ADDON_COLUMNS)
        lines += ["", f"### {titles[group]} · {len(part)}", "",
                  "| " + " | ".join(cols) + " |",
                  "|" + "|".join(":-:" if c == "№" else "---" for c in cols) + "|"]
        lines += ["| " + " | ".join(_row(group, i)) + " |" for i in part]
    if not board.items:
        lines += ["", "Делать нечего: конфликтов, красных сборок, правок и несделанных задач нет."]
    return "\n".join(lines)
