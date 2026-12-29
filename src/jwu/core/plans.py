"""Планы воркспейса: дерево шагов с зависимостями, ожиданиями, доказательствами и журналом.

План связывает работы, очередь и фичи и отвечает на «что дальше, что ждёт меня, что уже
сделано и чем это проверено». Шаг знает, чего ждёт: других шагов (``after``, в том числе из
другого плана) и прочего (``waits``: вопрос, владелец, внешнее событие, ресурс). Состояния
«заблокирован» и «ждёт владельца» jwu вычисляет сам — руками их не ставят.

Правила, которые держит jwu (а не память сессии):

1. Нет ``done`` без доказательства: хотя бы одно, плюс виды из ``needs`` шага (``code`` —
   tests или build, ``ui`` — browser или screenshot). Ссылки доказательств проверяются:
   файл существует, коммит есть в репозитории воркспейса, у работы есть прогон тестов.
2. Нет ``done`` с остатком: непустой ``leftovers`` — отказ, пока каждый пункт не стал шагом.
3. Зависимости: в ``doing`` — только когда всё из ``after`` сделано и ожидания сняты;
   цикл в ``after`` — отказ; откат сделанного шага, на котором уже строят, — только с force.

Примеры команд и порядок работы — docs/plans.md.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from .models import validate_suite_id

if TYPE_CHECKING:
    from .store import Store

PLAN_STATUSES = ("active", "paused", "done", "dropped")
STEP_STATUSES = ("todo", "doing", "review", "done", "dropped")     # ставятся руками
DERIVED = ("blocked", "waiting_owner")                              # вычисляются
EXECUTORS_FIXED = ("main", "owner")                                 # плюс agent:<имя>
WHERE = ("none", "branch", "main", "stand", "prod")
EVIDENCE_KINDS = ("tests", "build", "stand", "browser", "screenshot", "review", "owner")
NEEDS_ALIASES = {"code": {"tests", "build"}, "ui": {"browser", "screenshot"}}
REF_REQUIRED = {"tests", "build", "stand", "browser", "screenshot"}  # без ссылки — «на слово»
WAIT_KINDS = ("question", "owner", "external", "resource")
OWNER_WAITS = ("question", "owner")
LINK_KEYS = ("jobs", "job_id", "worktree", "commits", "migrations", "issue", "files")   # job_id → jobs
OPEN = ("todo", "doing", "review")

ICON = {"todo": "⬜", "doing": "🔄", "review": "👀", "done": "✅", "dropped": "✖️",
        "blocked": "⛔", "waiting_owner": "🙋"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS plans (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id INTEGER NOT NULL,
    num          INTEGER NOT NULL,
    title        TEXT NOT NULL,
    goal         TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL DEFAULT 'active',
    priority     INTEGER NOT NULL DEFAULT 0,
    focus        INTEGER NOT NULL DEFAULT 0,
    rules        TEXT NOT NULL DEFAULT '[]',
    needs        TEXT NOT NULL DEFAULT '[]',
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL,
    UNIQUE (workspace_id, num)
);
CREATE TABLE IF NOT EXISTS plan_steps (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id       INTEGER NOT NULL,
    key           TEXT NOT NULL,
    title         TEXT NOT NULL,
    detail        TEXT NOT NULL DEFAULT '',
    parent_id     INTEGER,
    position      INTEGER NOT NULL DEFAULT 0,
    status        TEXT NOT NULL DEFAULT 'todo',
    after         TEXT NOT NULL DEFAULT '[]',
    waits         TEXT NOT NULL DEFAULT '[]',
    together_with TEXT NOT NULL DEFAULT '[]',
    executor      TEXT NOT NULL DEFAULT 'main',
    model         TEXT NOT NULL DEFAULT '',
    est           TEXT NOT NULL DEFAULT '',
    spent         TEXT NOT NULL DEFAULT '',
    needs         TEXT NOT NULL DEFAULT '[]',
    evidence      TEXT NOT NULL DEFAULT '[]',
    links         TEXT NOT NULL DEFAULT '{}',
    where_        TEXT NOT NULL DEFAULT 'none',
    leftovers     TEXT NOT NULL DEFAULT '[]',
    created_at    TEXT NOT NULL,
    started_at    TEXT NOT NULL DEFAULT '',
    finished_at   TEXT NOT NULL DEFAULT '',
    UNIQUE (plan_id, key)
);
CREATE INDEX IF NOT EXISTS idx_plan_steps_plan ON plan_steps(plan_id, position);
CREATE TABLE IF NOT EXISTS plan_events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    plan_id  INTEGER NOT NULL,
    step_id  INTEGER,
    ts       TEXT NOT NULL,
    kind     TEXT NOT NULL,
    text     TEXT NOT NULL DEFAULT '',
    by       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_plan_events_plan ON plan_events(plan_id, id);
"""


class PlanError(ValueError):
    pass


def ensure_schema(conn) -> None:
    from .schema_sql import execute_schema

    execute_schema(conn, SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _j(value) -> str:
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Модель
# --------------------------------------------------------------------------- #


@dataclass
class Plan:
    id: int
    workspace_id: int
    num: int
    title: str
    goal: str = ""
    status: str = "active"
    priority: int = 0
    focus: bool = False
    rules: list = field(default_factory=list)
    needs: list = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""

    @property
    def key(self) -> str:
        return f"PLAN-{self.num}"

    def to_dict(self) -> dict:
        return {"key": self.key, "title": self.title, "plan_label": f"План: {self.title}",
                "goal": self.goal, "status": self.status,
                "priority": self.priority, "focus": self.focus, "rules": self.rules, "needs": self.needs,
                "created_at": self.created_at, "updated_at": self.updated_at}


@dataclass
class Step:
    id: int
    plan_id: int
    key: str
    title: str
    detail: str = ""
    parent_id: Optional[int] = None
    position: int = 0
    status: str = "todo"
    after: list = field(default_factory=list)          # id шагов
    waits: list = field(default_factory=list)          # [{kind, text, resolved}]
    together_with: list = field(default_factory=list)  # id шагов
    executor: str = "main"
    model: str = ""
    est: str = ""
    spent: str = ""
    needs: list = field(default_factory=list)
    evidence: list = field(default_factory=list)       # [{kind, text, ref, at, by}]
    links: dict = field(default_factory=dict)
    where: str = "none"
    leftovers: list = field(default_factory=list)
    created_at: str = ""
    started_at: str = ""
    finished_at: str = ""


def _plan(row) -> Plan:
    return Plan(id=row["id"], workspace_id=row["workspace_id"], num=row["num"], title=row["title"],
                goal=row["goal"], status=row["status"], priority=row["priority"], focus=bool(row["focus"]),
                rules=json.loads(row["rules"] or "[]"), needs=json.loads(row["needs"] or "[]"),
                created_at=row["created_at"], updated_at=row["updated_at"])


def _step(row) -> Step:
    return Step(id=row["id"], plan_id=row["plan_id"], key=row["key"], title=row["title"], detail=row["detail"],
                parent_id=row["parent_id"], position=row["position"], status=row["status"],
                after=json.loads(row["after"] or "[]"), waits=json.loads(row["waits"] or "[]"),
                together_with=json.loads(row["together_with"] or "[]"), executor=row["executor"],
                model=row["model"], est=row["est"], spent=row["spent"], needs=json.loads(row["needs"] or "[]"),
                evidence=json.loads(row["evidence"] or "[]"), links=json.loads(row["links"] or "{}"),
                where=row["where_"], leftovers=json.loads(row["leftovers"] or "[]"), created_at=row["created_at"],
                started_at=row["started_at"], finished_at=row["finished_at"])


# --------------------------------------------------------------------------- #
# Чтение
# --------------------------------------------------------------------------- #


_PLAN_RE = re.compile(r"^\s*(?:PLAN-)?(\d+)\s*$", re.I)


def get_plan(store: "Store", key: str | int) -> Plan:
    m = _PLAN_RE.match(str(key))
    if not m:
        raise PlanError(f"План «{key}»: нужен ключ вида PLAN-3")
    row = store.conn.execute("SELECT * FROM plans WHERE workspace_id = ? AND num = ?",
                             (store.workspace_id, int(m.group(1)))).fetchone()
    if row is None:
        raise PlanError(f"Плана {str(key).upper()} в этом воркспейсе нет")
    return _plan(row)


def list_plans(store: "Store", status: Optional[str] = None) -> list[Plan]:
    rows = store.conn.execute(
        "SELECT * FROM plans WHERE workspace_id = ? AND (? IS NULL OR status = ?)"
        " ORDER BY focus DESC, priority DESC, num", (store.workspace_id, status, status)).fetchall()
    return [_plan(r) for r in rows]


def summaries(store: "Store") -> list[dict]:
    rows = []
    for plan in list_plans(store):
        items = steps(store, plan)
        done, total = _counts(store, plan, items)
        rows.append({**plan.to_dict(), "done": done, "total": total, **_overview(plan, items, _positions(store, plan, items))})
    return rows


def steps(store: "Store", plan: Plan) -> list[Step]:
    rows = store.conn.execute("SELECT * FROM plan_steps WHERE plan_id = ? ORDER BY position, id",
                              (plan.id,)).fetchall()
    return [_step(r) for r in rows]


def _step_by_id(store: "Store", step_id: int) -> Optional[Step]:
    row = store.conn.execute("SELECT * FROM plan_steps WHERE id = ?", (step_id,)).fetchone()
    return _step(row) if row else None


def _plan_by_id(store: "Store", plan_id: int) -> Optional[Plan]:
    row = store.conn.execute("SELECT * FROM plans WHERE id = ?", (plan_id,)).fetchone()
    return _plan(row) if row else None


def get_step(store: "Store", ref: str, plan: Optional[Plan] = None) -> tuple[Plan, Step]:
    """«PLAN-3/4а» — шаг по полному адресу; «4а» — в ``plan``."""
    ref = str(ref).strip()
    if "/" in ref:
        plan_key, step_key = ref.split("/", 1)
        plan = get_plan(store, plan_key)
    else:
        step_key = ref
    if plan is None:
        raise PlanError(f"Шаг «{ref}»: укажи план — PLAN-3/{ref}")
    row = store.conn.execute("SELECT * FROM plan_steps WHERE plan_id = ? AND key = ?",
                             (plan.id, step_key.strip())).fetchone()
    if row is None:
        raise PlanError(f"В {plan.key} нет шага «{step_key}»")
    return plan, _step(row)


def step_ref(store: "Store", step: Step, home: Optional[Plan] = None) -> str:
    """Адрес шага: «4а» внутри своего плана, «PLAN-2/5» — из чужого."""
    if home is not None and step.plan_id == home.id:
        return step.key
    plan = _plan_by_id(store, step.plan_id)
    return f"{plan.key}/{step.key}" if plan else f"#{step.id}"


_DISPLAY_REF = re.compile(r"(?<![\w/-])PLAN-([0-9]+)(?:/([\w-]+))?(?![\w/-])", re.I)


def _display_refs(store, text, *, include_step=True):
    """Resolve text for display only; keep the original journal and scope intact."""
    def label(match):
        number, key = match.groups()
        row = store.conn.execute(
            "SELECT p.title, s.title FROM plans p LEFT JOIN plan_steps s ON s.plan_id=p.id AND s.key=? "
            "WHERE p.workspace_id=? AND p.num=?", (key, store.workspace_id, number)
        ).fetchone()
        if not row:
            return "«план не найден»"
        title = f"«{row[0]}»"
        if key and include_step:
            title += f" (шаг «{_display_refs(store, row[1], include_step=False)}»)" if row[1] else " (шаг не найден)"
        return title

    return _DISPLAY_REF.sub(label, text)


def _positions(store, plan, items):
    """Main steps keep their display order; nested steps inherit the root position."""
    roots = [s for s in items if s.parent_id is None and s.status != "dropped"]
    order = {s.id: i for i, s in enumerate(roots, 1)}
    by_id = {s.id: s for s in items}
    result = {}
    for step in items:
        node, seen = step, set()
        while node and node.parent_id is not None and node.status != "dropped":
            if node.id in seen:
                node = None
                break
            seen.add(node.id)
            node = by_id.get(node.parent_id)
        position = order.get(node.id) if node and plan.status != "dropped" else None
        suffix = f" {position}/{len(roots)}" if position else ""
        result[step.id] = {"plan_title": plan.title, "step_title": _display_refs(store, step.title),
                           "step_position": position, "main_steps": len(roots),
                           "plan_label": f"План: {plan.title}{suffix}"}
    return result


def _overview(plan, items, positions):
    doing = [s for s in items if s.status in ("doing", "review") and plan.status == "active"]
    roots = [s for s in items if s.parent_id is None and s.status != "dropped"]
    label = positions[doing[0].id]["plan_label"] if len(doing) == 1 else f"План: {plan.title}"
    return {"plan_label": label, "main_steps": len(roots),
            "main_done": sum(s.status == "done" for s in roots)}


def step_display(store, ref, home=None):
    plan, step = get_step(store, ref, home)
    return _positions(store, plan, steps(store, plan))[step.id]


def describe_step(store, ref, home=None):
    data = step_display(store, ref, home)
    return f"{data['plan_label']} · {data['step_title']}"


def _dependency_name(store, dep, home):
    title = _display_refs(store, dep.title)
    if home and dep.plan_id == home.id:
        return f"«{title}»"
    owner = _plan_by_id(store, dep.plan_id)
    return f"«{title}» плана «{owner.title}»" if owner else f"«{title}»"


def events(store: "Store", plan: Plan, *, since_id: int = 0, step: Optional[Step] = None,
           limit: int = 50) -> list[dict]:
    rows = store.conn.execute(
        "SELECT * FROM plan_events WHERE plan_id = ? AND id > ? AND (? IS NULL OR step_id = ?)"
        " ORDER BY id DESC LIMIT ?", (plan.id, since_id, step.id if step else None,
                                      step.id if step else None, limit)).fetchall()
    return [dict(r) for r in reversed(rows)]


# --------------------------------------------------------------------------- #
# Состояние шага: что держит
# --------------------------------------------------------------------------- #


def blockers(store: "Store", step: Step, home: Optional[Plan] = None) -> list[str]:
    """Чего шаг ждёт прямо сейчас — по-русски; пусто — ничего."""
    out = []
    for sid in step.after:
        dep = _step_by_id(store, sid)
        if dep is None:
            out.append(f"шаг #{sid} удалён — сними зависимость")
        elif dep.status == "dropped" or (dep.status != "done" and dep.plan_id != step.plan_id
                                         and _plan_by_id(store, dep.plan_id).status == "dropped"):
            out.append(f"отменённый шаг {_dependency_name(store, dep, home)} — сними зависимость или отмени и этот")
        elif dep.status != "done":
            out.append(f"шаг {_dependency_name(store, dep, home)} ({dep.status})")
    for w in step.waits:
        if not w.get("resolved"):
            out.append({"question": "ответ владельца", "owner": "владелец", "external": "внешнее",
                         "resource": "ресурс"}.get(w.get("kind"), w.get("kind", "?")) + f": {w.get('text', '')}")
    for num in step.links.get("jobs", []):
        uid = step.links.get("job_uids", {}).get(str(num))
        if not uid or store.job_uid(num) != uid:
            out.append(f"требуется сверка связи с работой №{num}")
    return out


def effective(store: "Store", step: Step, home: Optional[Plan] = None) -> str:
    """Статус для показа: открытый шаг с неснятыми ожиданиями — blocked или waiting_owner."""
    if step.status not in ("todo", "doing"):
        return step.status
    if any(not w.get("resolved") and w.get("kind") in OWNER_WAITS for w in step.waits):
        return "waiting_owner"
    if step.status == "todo" and blockers(store, step, home):
        return "blocked"
    return step.status


def _dependents(store: "Store", step: Step) -> list[Step]:
    rows = store.conn.execute("SELECT * FROM plan_steps WHERE after LIKE ?", (f"%{step.id}%",)).fetchall()
    return [s for s in map(_step, rows) if step.id in s.after]


def cancellation_preview(store: "Store", ref: str) -> dict:
    """Открытые шаги, для которых появится блокировка отменённым источником."""
    if "/" in ref:
        plan, target = get_step(store, ref)
        sources = [target] if target.status != "dropped" else []
    else:
        plan, target = get_plan(store, ref), None
        sources = [s for s in steps(store, plan) if s.status in OPEN] if plan.status != "dropped" else []

    grouped = {}
    labels = {}
    snapshot = []
    for source in sources:
        for dep in _dependents(store, source):
            if dep.status not in OPEN or (target is None and dep.plan_id == plan.id):
                continue
            home = _plan_by_id(store, dep.plan_id)
            if home.workspace_id != plan.workspace_id or home.status in ("done", "dropped"):
                continue
            dependent = f"{home.key}/{dep.key}"
            upstream = f"{plan.key}/{source.key}"
            grouped.setdefault(dependent, []).append(upstream)
            labels[dependent] = f"«{home.title}» — «{_display_refs(store, dep.title)}»"
            labels[upstream] = f"«{plan.title}» — «{_display_refs(store, source.title)}»"
            snapshot.append((source.id, source.status, dep.id, dep.status, home.status))
    affected = [f"{key} зависит от {', '.join(sorted(refs))}" for key, refs in sorted(grouped.items())]
    if not affected:
        return {"affected": [], "affected_labels": [], "preview_token": ""}
    descriptions = [f"{labels[key]} зависит от {', '.join(labels[k] for k in sorted(refs))}"
                    for key, refs in sorted(grouped.items())]
    # После отмены и возврата к прежнему статусу старое согласие уже недействительно.
    latest = events(store, plan, limit=1)
    shape = [plan.workspace_id, plan.id, plan.status, target.id if target else None,
             latest[0]["id"] if latest else None, affected, descriptions, sorted(snapshot)]
    token = hashlib.sha256(_j(shape).encode()).hexdigest()
    return {"affected": affected, "affected_labels": descriptions, "preview_token": token}


def _confirm_cancellation(store, ref, preview_token, user_approved):
    """Повторная сверка под блокировкой записи, включая исчезнувшие связи."""
    preview = cancellation_preview(store, ref)
    if preview_token and preview_token != preview["preview_token"]:
        raise PlanError("Превью отмены устарело — проверь зависимости заново")
    if not preview["affected"]:
        return ""
    details = "; ".join(preview["affected_labels"])
    if not preview_token or user_approved is not True:
        raise PlanError(f"Подтверди отмену с сохранением связей: {details}")
    return "Отмена подтверждена, связи сохранены: " + details


def _children(store: "Store", step: Step) -> list[Step]:
    rows = store.conn.execute("SELECT * FROM plan_steps WHERE parent_id = ? ORDER BY position, id",
                              (step.id,)).fetchall()
    return [_step(r) for r in rows]


def _cycle(store: "Store", step_id: int, after: list[int]) -> Optional[list[int]]:
    """Путь, замыкающий круг, если ``step_id`` начнёт ждать ``after``."""
    stack = [(a, [step_id, a]) for a in after]
    seen = set()
    while stack:
        cur, path = stack.pop()
        if cur == step_id:
            return path
        if cur in seen:
            continue
        seen.add(cur)
        dep = _step_by_id(store, cur)
        if not dep:
            continue
        for nxt in dep.after + [c.id for c in _children(store, dep) if c.status in OPEN]:
            stack.append((nxt, path + [nxt]))
    return None


# --------------------------------------------------------------------------- #
# Доказательства
# --------------------------------------------------------------------------- #


_SHA_RE = re.compile(r"^(?:commit:)?([0-9a-f]{7,40})$", re.I)


def _repo_paths(store: "Store") -> list[str]:
    try:
        return [p.path for p in store.workspace_paths(store.workspace_id)]
    except Exception:  # noqa: BLE001
        return []


def _required_suite(value: str) -> str:
    try:
        suite = validate_suite_id(value)
    except ValueError as exc:
        raise PlanError(str(exc)) from exc
    if not suite:
        raise PlanError("нужен непустой suite_id")
    return suite


def _job_ref(ref: str, kind: str) -> tuple[int, str]:
    number, sep, suffix = ref[4:].partition(":")
    if not re.fullmatch(r"[0-9]{1,19}", number) or int(number) > 2**63 - 1:
        raise PlanError("нужен номер работы job:<id>")
    if sep and kind != "tests":
        raise PlanError("job:<id>:<suite_id> допустим только для tests")
    return int(number), _required_suite(suffix) if sep else ""


def check_evidence(store: "Store", ev: dict) -> dict:
    """Проверить доказательство: вид, текст, ссылку. → нормализованное или PlanError."""
    kind = str(ev.get("kind") or "").strip()
    text = str(ev.get("text") or "").strip()
    ref = str(ev.get("ref") or "").strip()
    if kind not in EVIDENCE_KINDS:
        raise PlanError(f"доказательство: вид «{kind}» — бывает {', '.join(EVIDENCE_KINDS)}")
    if not text:
        raise PlanError(f"доказательство {kind}: нужен text — что именно проверено и с каким итогом")
    if kind in REF_REQUIRED and not ref:
        raise PlanError(f"доказательство {kind}: нужна ref — путь к файлу, коммит, job:<id> или ссылка; "
                        "без неё это «готово на слово»")
    binding = {}
    if ref:
        if ref.startswith(("http://", "https://")):
            pass
        elif ref.startswith("job:"):
            number, suite = _job_ref(ref, kind)
            if suite and ref != ev["ref"]:
                raise PlanError("лишние пробелы в ссылке на suite_id")
            if suite:
                ref = f"job:{number}:{suite}"
            job = store.get_job(number)
            if job is None:
                raise PlanError(f"доказательство {kind}: работы {ref} нет")
            binding["job_uid"] = job.uid
            if kind == "tests":
                from .job_summary import event_time

                dated = [(event_time(r), r) for r in job.records if r.commit or r.kind in ("test-pass", "test-fail")]
                if any(ts is None for ts, _ in dated):
                    raise PlanError("доказательство tests: неизвестно время записи, проверь хронологию")
                runs = [(ts, r) for ts, r in dated if r.kind in ("test-pass", "test-fail")
                        and (not suite or r.suite_id == suite)]
                run = max(runs, key=lambda pair: (pair[0], pair[1].kind == "test-fail"), default=(None, None))[1]
                if not run or run.kind != "test-pass":
                    raise PlanError(f"доказательство tests: последний прогон {ref} должен быть test-pass")
                latest = max((ts for ts, r in dated if r.commit), default=None)
                if not run.commit or {r.commit for ts, r in dated if ts == latest and r.commit} != {run.commit}:
                    raise PlanError(f"доказательство tests: нужен test-pass с последней известной ревизией {ref}")
                binding.update(record_id=run.id, commit=run.commit)
            if any(k in ev and ev[k] != value for k, value in binding.items()):
                raise PlanError(f"доказательство {ref} устарело: требуется сверка работы и прогона")
        elif _SHA_RE.match(ref):
            sha = _SHA_RE.match(ref).group(1)
            if not any(subprocess.run(["git", "-C", p, "cat-file", "-e", f"{sha}^{{commit}}"],
                                      capture_output=True).returncode == 0 for p in _repo_paths(store)):
                raise PlanError(f"доказательство {kind}: коммита {sha} нет в репозиториях воркспейса")
        else:
            path = Path(ref).expanduser()
            if not path.is_absolute():
                raise PlanError(f"доказательство {kind}: ref «{ref}» — абсолютный путь, коммит, job:<id> "
                                "или http(s)-ссылка")
            if not path.exists():
                raise PlanError(f"доказательство {kind}: файла {path} нет")
            ref = str(path)
    return {"kind": kind, "text": text, "ref": ref, **binding}


def _current_evidence(store, ev):
    if not ev.get("ref", "").startswith("job:"):
        return True
    if not ev.get("job_uid") or (ev["kind"] == "tests" and not ev.get("record_id")):
        return False
    try:
        check_evidence(store, ev)
    except PlanError:
        return False
    return True


def _needs_met(needs: list, evidence: list) -> list[str]:
    have = {e["kind"] for e in evidence}
    for ev in evidence:
        if ev["kind"] == "tests" and ev["ref"].startswith("job:"):
            _, suite = _job_ref(ev["ref"], ev["kind"])
            if suite:
                have.add(f"tests:{suite}")
    missing = []
    for need in needs:
        options = NEEDS_ALIASES.get(need, {need})
        if not have & options:
            missing.append(need if need not in NEEDS_ALIASES else f"{need} ({' или '.join(sorted(options))})")
    return missing


# --------------------------------------------------------------------------- #
# Запись
# --------------------------------------------------------------------------- #


def _event(store: "Store", plan: Plan, step: Optional[Step], kind: str, text: str, by: str = "") -> None:
    store.conn.execute("INSERT INTO plan_events (plan_id, step_id, ts, kind, text, by) VALUES (?, ?, ?, ?, ?, ?)",
                       (plan.id, step.id if step else None, _now(), kind, text[:1000], by))


def _touch(store: "Store", plan: Plan) -> None:
    store.conn.execute("UPDATE plans SET updated_at = ? WHERE id = ?", (_now(), plan.id))


def _check_needs_list(needs: list) -> list:
    bad = []
    for n in needs:
        if isinstance(n, str) and n.startswith("tests:"):
            _required_suite(n[6:])
        elif not isinstance(n, str) or (n not in EVIDENCE_KINDS and n not in NEEDS_ALIASES):
            bad.append(str(n))
    if bad:
        raise PlanError(f"needs: {', '.join(bad)} — бывает {', '.join(EVIDENCE_KINDS + tuple(NEEDS_ALIASES))}, tests:<suite_id>")
    return list(dict.fromkeys(needs))


def create_plan(store: "Store", title: str, goal: str = "", *, rules: Optional[list] = None,
                needs: Optional[list] = None, priority: int = 0, focus: bool = False, by: str = "") -> Plan:
    if not title.strip():
        raise PlanError("у плана нужен заголовок")
    num = (store.conn.execute("SELECT MAX(num) FROM plans WHERE workspace_id = ?",
                              (store.workspace_id,)).fetchone()[0] or 0) + 1
    now = _now()
    if focus:
        store.conn.execute("UPDATE plans SET focus = 0 WHERE workspace_id = ?", (store.workspace_id,))
    cur = store.conn.execute(
        "INSERT INTO plans (workspace_id, num, title, goal, priority, focus, rules, needs, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (store.workspace_id, num, title.strip(), goal.strip(), int(priority), int(focus),
         _j([r for r in (rules or []) if str(r).strip()]), _j(_check_needs_list(needs or [])), now, now))
    plan = _plan_by_id(store, cur.lastrowid)
    _event(store, plan, None, "plan", f"план создан: {plan.title}", by)
    store.conn.commit()
    return plan


def _serialized(fn):
    @wraps(fn)
    def write(store, *args, **kwargs):
        with store.job_write():
            return fn(store, *args, **kwargs)
    return write


@dataclass(frozen=True)
class ProgressPreview:
    workspace: str
    session: str
    scope: str
    step: str
    # Step, linked work generation and last decision ID (including revocation).
    available: tuple[tuple[int, str, int], ...]
    message: str
    access: str = ""
    previous_owner: str = ""
    legacy_approval: bool = False


def _progress_binding(store, step, session, scope, *, local=False):
    jobs = []
    for num in step.links.get("jobs", []):
        uid = step.links.get("job_uids", {}).get(str(num))
        assignment = store.job_assignment_state(num, uid) if uid else None
        if not assignment:
            raise PlanError(f"Требуется сверка связи с работой №{num}")
        if local and assignment[1] == "done":
            jobs.append(uid)
            continue
        store.require_job_executor(uid, session)
        if assignment[2] and assignment[1] != "active":
            raise PlanError(f"Назначенная работа №{num} не активна")
        jobs.append(uid if local else (uid, assignment))
    return hashlib.sha256(_j([scope, step.id, jobs]).encode()).hexdigest()


def _legacy_progress(store, step, scope, owner, previous):
    """4.4 stored the active session and generation in the approval, even for a local plan."""
    jobs = []
    for num in step.links.get("jobs", []):
        uid = step.links["job_uids"][str(num)]
        token, status, key, current = store.job_assignment_state(num, uid)
        if key and (current != owner or status == "done"):
            token = store._job_transition_row(num)["previous_lifecycle_token"]
        jobs.append((uid, (token, "active", key, owner if key else "")))
    return previous == hashlib.sha256(_j([scope, step.id, jobs]).encode()).hexdigest()


def preserve_progress(store, job):
    """Convert a matching 4.4 approval while its assignment is still available."""
    for plan in list_plans(store, status="active"):
        items = steps(store, plan)
        for step in items:
            if step.status not in OPEN or step.links.get("job_uids", {}).get(str(job.id)) != job.uid:
                continue
            event = store.conn.execute(
                "SELECT kind,text,by FROM plan_events WHERE step_id=? AND kind IN "
                "('progress-approval','progress-revoked') ORDER BY id DESC LIMIT 1", (step.id,)).fetchone()
            if not event or event["kind"] != "progress-approval":
                continue
            scope = _scope(plan, items)
            try:
                stable = _progress_binding(store, step, event["by"], scope, local=True)
            except ValueError:
                continue
            if stable != event["text"] and _legacy_progress(store, step, scope, event["by"], event["text"]):
                _event(store, plan, step, "progress-approval", stable, event["by"])


def progress_preview(store, ref, session, *, expected_scope, access="", local=False) -> Optional[ProgressPreview]:
    """Return the exact offer for a human decision, or None for an existing grant."""
    plan, target = get_step(store, ref)
    items = steps(store, plan)
    if not session or ref != f"{plan.key}/{target.key}" or expected_scope != _scope(plan, items):
        raise PlanError("Проверьте чат, адрес шага и согласованный объём плана")
    if access not in ("", "revoke", "reassign"):
        raise PlanError("Неизвестное действие с правом прогресса")
    if (plan.status != "active" or target.status not in OPEN or target.executor != "main"
            or (not access and blockers(store, target, plan))):
        raise PlanError("Шаг недоступен для записи прогресса")
    positions = _positions(store, plan, items)
    if not positions[target.id]["step_position"]:
        raise PlanError("Родительский шаг отменён")
    grants = {row["step_id"]: (row["text"], row["by"] if row["kind"] == "progress-approval" else "", row["id"])
              for row in store.conn.execute(
        "SELECT step_id, text, by, kind, id FROM plan_events WHERE plan_id=? "
        "AND kind IN ('progress-approval','progress-revoked') ORDER BY id",
        (plan.id,))}
    binding = _progress_binding(store, target, session, expected_scope, local=local)
    previous, owner, decision = grants.get(target.id, ("", "", 0))
    legacy = bool(local and owner and previous != binding
                  and _legacy_progress(store, target, expected_scope, owner, previous))
    workspace = store.get_workspace(store.workspace_id).slug
    if access:
        if (previous != binding and not legacy) or not owner:
            raise PlanError("Нет действующего согласования для этого шага")
        if access == "reassign" and session == owner:
            raise PlanError("Право уже принадлежит этому чату")
        action = (f"передать его текущему чату Build ({session})" if access == "reassign"
                  else "оставить шаг без допуска до нового согласования")
        message = (f"{workspace} · {positions[target.id]['plan_label']}\n"
                   f"Шаг {ref}: {_j(positions[target.id]['step_title'])}.\n"
                   f"Отозвать право записи прогресса у чата {owner} и {action}?\n"
                   f"Статус, доказательства, назначения работ и Goal не изменятся. Снимок: {expected_scope}")
        return ProgressPreview(workspace, session, expected_scope, ref, ((target.id, binding, decision),),
                               message, access, owner)
    if previous == binding and owner:
        if owner != session and not local:
            raise PlanError("Этот шаг согласован для другого чата")
        return None

    def describe(item):
        conditions = {"условия": item.detail, "требования": item.needs, "модель": item.model,
                      "где": item.where, "оценка": item.est, "работы": item.links.get("jobs", [])}
        details = {key: value for key, value in conditions.items() if value and value != "none"}
        title = _j(positions[item.id]["step_title"])
        return f"{item.key}: {title}" + (f" · {_j(details)}" if details else "")

    available = [(target.id, binding, decision)]
    labels = []
    for item in items:
        if (item.id == target.id or item.executor != "main" or item.status not in OPEN
                or not positions[item.id]["step_position"]):
            continue
        try:
            candidate = _progress_binding(store, item, session, expected_scope, local=local)
        except ValueError:
            continue  # A different assignment cannot be included in this offer.
        old, assigned, last = grants.get(item.id, ("", "", 0))
        if old != candidate or not assigned:
            available.append((item.id, candidate, last))
            labels.append(describe(item))
    message = (f"{workspace} · {positions[target.id]['plan_label']} · {plan.key}\n"
               f"Разрешить этому чату Build отмечать статусы вперёд и доказательства "
               f"для шага {describe(target)}?\n"
               f"Цель плана: {_j(plan.goal)}\nПравила: {_j(plan.rules)}\n"
               f"Требования плана: {_j(plan.needs)}\n"
               f"Без редактирования плана и смены Goal. Снимок: {expected_scope}")
    if labels:
        message += "\nДополнительно можно включить перечисленные шаги:\n" + "\n".join(labels)
    return ProgressPreview(workspace, session, expected_scope, ref, tuple(available), message, legacy_approval=legacy)


@_serialized
def record_session_progress(store, ref, session, *, workspace, expected_scope, status=None, evidence=None,
                            approved: Optional[ProgressPreview] = None, include_listed=False, local=False):
    """Only a trusted interactive transport supplies approved, never a tool argument."""
    ws = store.get_workspace(store.workspace_id)
    if not ws or ws.slug != workspace or ws.archived:
        raise PlanError("Нужен точный активный workspace")
    access = approved.access if approved else ""
    current = progress_preview(store, ref, session, expected_scope=expected_scope, access=access, local=local)
    if approved != current:
        raise PlanError("Нет подтверждения для этого чата или изменились условия плана")
    if current:
        plan, target = get_step(store, ref)
        if access:
            if status is not None or evidence is not None or include_listed:
                raise PlanError("Смена права не меняет прогресс или другие шаги")
            binding = current.available[0][1]
            _event(store, plan, target, "progress-revoked", binding, session)
            if access == "reassign":
                _event(store, plan, target, "progress-approval", binding, session)
            return {"step": ref, "access": access, "status": target.status,
                    **_positions(store, plan, steps(store, plan))[target.id]}
        selected = current.available if include_listed else current.available[:1]
        for sid, binding, _ in selected:
            _event(store, plan, _step_by_id(store, sid), "progress-approval", binding, session)
    return _record_progress_locked(store, ref, session, expected_scope=expected_scope,
                                   status=status, evidence=evidence)


def _record_progress_locked(store, ref, session, *, expected_scope, status=None, evidence=None):
    plan, step = get_step(store, ref)
    if not session or not expected_scope or step.executor != "main":
        raise PlanError("Нужны текущий снимок плана, чат и шаг основного исполнителя")
    if not status and not evidence:
        raise PlanError("Укажите продвижение или доказательство")
    if status == step.status and not evidence:
        raise PlanError("Статус уже записан")
    if evidence is not None:
        if not 1 <= len(evidence) <= 6:
            raise PlanError("Нужно от одного до шести доказательств")
        for ev in evidence:
            if (not isinstance(ev, dict) or set(ev) != {"kind", "text", "ref"} or not all(isinstance(v, str) for v in ev.values())
                    or ev["kind"] not in ("tests", "review", "build", "stand", "browser", "screenshot")
                    or not ev["text"].strip() or len(ev["text"]) > 1500 or len(ev["ref"]) > 500
                    or re.search(r"[\x00-\x1f@]", ev["text"] + ev["ref"])
                    or not re.fullmatch(r"/.+|job:[0-9]+(?::\S+)?|[0-9a-f]{7,40}|https://[^\s?#]+", ev["ref"])):
                raise PlanError("Недопустимое доказательство прогресса")
    result = _update_step_locked(store, ref, status=status, evidence=evidence, by=session,
                                 expected_scope=expected_scope)
    return {"step": ref, "status": result.step.status, "evidence": len(result.step.evidence),
            **_positions(store, plan, steps(store, plan))[step.id]}


# Trusted in-process callers only. External sessions use record_session_progress.
record_progress = _serialized(_record_progress_locked)


@_serialized
def edit_plan(store: "Store", key: str, *, title: Optional[str] = None, goal: Optional[str] = None,
              status: Optional[str] = None, priority: Optional[int] = None, focus: Optional[bool] = None,
              rules: Optional[list] = None, needs: Optional[list] = None, by: str = "",
              preview_token: str = "", user_approved: bool = False) -> Plan:
    plan = get_plan(store, key)
    audit = _confirm_cancellation(store, plan.key, preview_token, user_approved) if status == "dropped" else ""
    changes = {}
    if title is not None:
        changes["title"] = title.strip() or plan.title
    if goal is not None:
        changes["goal"] = goal.strip()
    if status is not None:
        if status not in PLAN_STATUSES:
            raise PlanError(f"статус плана: {', '.join(PLAN_STATUSES)}")
        if status == "done" and any(s.status in OPEN for s in steps(store, plan)):
            raise PlanError("у плана остались открытые шаги")
        changes["status"] = status
    if priority is not None:
        changes["priority"] = int(priority)
    if focus is not None:
        if focus:
            store.conn.execute("UPDATE plans SET focus = 0 WHERE workspace_id = ?", (store.workspace_id,))
        changes["focus"] = int(focus)
    if rules is not None:
        changes["rules"] = _j([r for r in rules if str(r).strip()])
    if needs is not None:
        changes["needs"] = _j(_check_needs_list(needs))
    if changes:
        sets = ", ".join(f"{k} = ?" for k in changes)
        store.conn.execute(f"UPDATE plans SET {sets}, updated_at = ? WHERE id = ?",
                           (*changes.values(), _now(), plan.id))
        text = "план изменён: " + ", ".join(sorted(changes))
        if status == "dropped":
            text += f" ({plan.status} → dropped)"
        _event(store, plan, None, "plan", text + ("; " + audit if audit else ""), by)
    return get_plan(store, key)


def _resolve_refs(store: "Store", plan: Plan, refs: list) -> list[int]:
    out = []
    for ref in refs or []:
        _, st = get_step(store, str(ref), plan)
        out.append(st.id)
    return list(dict.fromkeys(out))


def _waits(items: list) -> list[dict]:
    out = []
    for w in items or []:
        if isinstance(w, str):
            w = {"kind": "external", "text": w}
        kind = str(w.get("kind") or "external")
        if kind not in WAIT_KINDS:
            raise PlanError(f"ожидание: вид «{kind}» — бывает {', '.join(WAIT_KINDS)} "
                            "(другие шаги — через after)")
        if not str(w.get("text") or "").strip():
            raise PlanError("ожидание: нужен text — чего именно ждём")
        out.append({"kind": kind, "text": str(w["text"]).strip(), "resolved": bool(w.get("resolved"))})
    return out


def _check_executor(executor: str) -> str:
    executor = (executor or "main").strip()
    if executor not in EXECUTORS_FIXED and not re.match(r"^agent:\S+$", executor):
        raise PlanError("исполнитель: main | owner | agent:<имя>")
    return executor


@_serialized
def add_step(store: "Store", plan_key: str, title: str, *, detail: str = "", key: str = "",
             parent: str = "", after: Optional[list] = None, waits: Optional[list] = None,
             together_with: Optional[list] = None, executor: str = "main", model: str = "", est: str = "",
             needs: Optional[list] = None, by: str = "") -> Step:
    plan = get_plan(store, plan_key)
    if plan.status != "active":
        raise PlanError(f"{plan.key} {plan.status} — шаги добавляют в активный план")
    if not title.strip():
        raise PlanError("у шага нужен заголовок")
    parent_id = get_step(store, parent, plan)[1].id if parent else None
    if parent_id and _step_by_id(store, parent_id).status not in OPEN:
        raise PlanError("нельзя добавить подшаг к закрытому шагу")
    if not key:
        nums = [int(r[0]) for r in store.conn.execute("SELECT key FROM plan_steps WHERE plan_id = ?", (plan.id,))
                if str(r[0]).isdigit()]
        key = str(max(nums, default=0) + 1)
    key = key.strip()
    if "/" in key or not key:
        raise PlanError("ключ шага — без «/», например 4а")
    if store.conn.execute("SELECT 1 FROM plan_steps WHERE plan_id = ? AND key = ?", (plan.id, key)).fetchone():
        raise PlanError(f"шаг {plan.key}/{key} уже есть")
    after_ids = _resolve_refs(store, plan, after or [])
    position = (store.conn.execute("SELECT MAX(position) FROM plan_steps WHERE plan_id = ?",
                                   (plan.id,)).fetchone()[0] or 0) + 1
    cur = store.conn.execute(
        "INSERT INTO plan_steps (plan_id, key, title, detail, parent_id, position, after, waits, together_with,"
        " executor, model, est, needs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (plan.id, key, title.strip(), detail.strip(), parent_id, position, _j(after_ids), _j(_waits(waits)),
         _j(_resolve_refs(store, plan, together_with or [])), _check_executor(executor), model, est,
         _j(_check_needs_list(needs or [])), _now()))
    step = _step_by_id(store, cur.lastrowid)
    path = _cycle(store, step.id, after_ids)
    if path:
        raise PlanError("зависимость замыкает круг: " + " → ".join(
            step_ref(store, _step_by_id(store, i), plan) if _step_by_id(store, i) else key for i in path))
    _event(store, plan, step, "step", f"шаг {key} добавлен: {step.title}", by)
    _touch(store, plan)
    return step


@dataclass
class StepResult:
    plan: Plan
    step: Step
    freed: list = field(default_factory=list)        # шаги, у которых снялось последнее ожидание
    hanging: list = field(default_factory=list)      # зависели от отменённого — решить вручную
    notes: list = field(default_factory=list)


def _update_step_locked(store: "Store", ref: str, *, status: Optional[str] = None, evidence: Optional[list] = None,
                links: Optional[dict] = None, leftovers: Optional[list] = None, where: Optional[str] = None,
                add_after: Optional[list] = None, remove_after: Optional[list] = None,
                add_waits: Optional[list] = None, resolve_waits: Optional[list] = None,
                together_with: Optional[list] = None, executor: Optional[str] = None,
                title: Optional[str] = None, detail: Optional[str] = None, est: Optional[str] = None,
                spent: Optional[str] = None, model: Optional[str] = None, needs: Optional[list] = None,
                force: bool = False, by: str = "", expected_scope: Optional[str] = None,
                expected_job_uid: Optional[int] = None, preview_token: str = "",
                user_approved: bool = False) -> StepResult:
    """Правка шага с проверкой правил 1–3. Ошибка правила — PlanError с причиной."""
    plan, step = get_step(store, ref)
    if expected_scope is not None:
        if force or preview_token or user_approved or any(v is not None for v in (
                links, leftovers, where, add_after, remove_after, add_waits, resolve_waits,
                together_with, executor, title, detail, est, spent, model, needs)):
            raise PlanError("запись прогресса не меняет условия плана")
        if expected_scope != _scope(plan, steps(store, plan)):
            raise PlanError("изменился согласованный объём плана")
        if plan.status != "active" or step.status not in OPEN or blockers(store, step, plan):
            raise PlanError("шаг недоступен для записи прогресса")
        if status is not None and (status not in ("doing", "review", "done")
                                   or STEP_STATUSES.index(status) < STEP_STATUSES.index(step.status)):
            raise PlanError("нельзя откатить прогресс")
    res = StepResult(plan, step)
    was_blocked = {s.id: bool(blockers(store, s, plan)) for s in _dependents(store, step)}
    log = []

    if status == "dropped":
        audit = _confirm_cancellation(store, ref, preview_token, user_approved)
        if audit:
            log.append(audit)

    if title is not None and title.strip():
        step.title = title.strip()
    if detail is not None:
        step.detail = detail.strip()
    if est is not None:
        step.est = est
    if spent is not None:
        step.spent = spent
    if model is not None:
        step.model = model
    if executor is not None:
        step.executor = _check_executor(executor)
    if needs is not None:
        step.needs = _check_needs_list(needs)
    if where is not None:
        if where not in WHERE:
            raise PlanError(f"where: {', '.join(WHERE)}")
        if where != step.where:
            log.append(f"где: {step.where} → {where}")
        step.where = where
    if links:
        bad = set(links) - set(LINK_KEYS)
        if bad:
            raise PlanError(f"links: {', '.join(sorted(bad))} — бывает {', '.join(LINK_KEYS)}")
        links = dict(links)
        if links.get("job_id"):
            links["jobs"] = list(links.get("jobs") or []) + [links.pop("job_id")]
        for jid in links.get("jobs") or []:
            uid = store.job_uid(int(jid))
            if uid is None:
                raise PlanError(f"links.jobs: работы #{jid} нет")
            if expected_job_uid is not None and uid != expected_job_uid:
                raise PlanError(f"работа №{jid} изменилась до привязки")
            bindings = step.links.setdefault("job_uids", {})
            if int(jid) in step.links.get("jobs", []) and bindings.get(str(int(jid))) != uid:
                raise PlanError(f"требуется сверка связи с работой №{jid}")
            bindings[str(int(jid))] = uid
        if links.get("jobs"):
            links["jobs"] = [int(j) for j in links["jobs"]]
            log.append("работы: " + ", ".join(f"#{j}" for j in links["jobs"] if j not in step.links.get("jobs", [])))
        for k, v in links.items():
            if k in ("jobs", "commits", "migrations", "files"):
                step.links[k] = list(dict.fromkeys(list(step.links.get(k, [])) + list(v or [])))
            else:
                step.links[k] = v
    if leftovers is not None:
        step.leftovers = [str(x).strip() for x in leftovers if str(x).strip()]
    if evidence:
        for ev in evidence:
            checked = check_evidence(store, ev)
            suite = ""
            if "job_uid" in checked:
                num, suite = _job_ref(checked["ref"], checked["kind"])
                if num in step.links.get("jobs", []) and step.links.get("job_uids", {}).get(str(num)) != checked["job_uid"]:
                    raise PlanError(f"требуется сверка связи с работой №{num}")
            if expected_scope is not None:
                fields = ("ref", "job_uid", "record_id") if suite else ("kind", "text", "ref")
                if (checked["kind"] == "owner" or not checked["ref"]
                        or any(all(old.get(k) == checked[k] for k in fields) for old in step.evidence)):
                    raise PlanError("нужно новое доказательство со ссылкой без решения владельца")
            step.evidence.append({**checked, "at": _now(), "by": by})
            log.append(f"доказательство {checked['kind']}: {checked['text']}")
    if remove_after:
        drop = set(_resolve_refs(store, plan, remove_after))
        step.after = [a for a in step.after if a not in drop]
        log.append("сняты зависимости: " + ", ".join(map(str, remove_after)))
    if add_after:
        new = [a for a in _resolve_refs(store, plan, add_after) if a not in step.after]
        path = _cycle(store, step.id, new)
        if path:
            raise PlanError("зависимость замыкает круг: " + " → ".join(
                step_ref(store, _step_by_id(store, i), plan) for i in path))
        step.after += new
        if new:
            log.append("ждёт: " + ", ".join(map(str, add_after)))
    if together_with is not None:
        step.together_with = _resolve_refs(store, plan, together_with)
    if add_waits:
        step.waits += _waits(add_waits)
        log.append("ожидания: " + "; ".join(w["text"] for w in _waits(add_waits)))
    if resolve_waits:
        for i in resolve_waits:
            if not 0 <= int(i) < len(step.waits):
                raise PlanError(f"ожидания №{i} нет (их {len(step.waits)}, счёт с 0)")
            step.waits[int(i)]["resolved"] = True
            log.append(f"снято ожидание: {step.waits[int(i)]['text']}")

    if status is not None and status != step.status:
        if status not in STEP_STATUSES:
            raise PlanError(f"статус шага: {', '.join(STEP_STATUSES)} (blocked и waiting_owner jwu ставит сам)")
        _check_transition(store, plan, step, status, force)
        log.append(f"статус: {step.status} → {status}")
        if status == "doing" and not step.started_at:
            step.started_at = _now()
        step.finished_at = _now() if status == "done" else ("" if status != "dropped" else _now())
        step.status = status

    store.conn.execute(
        "UPDATE plan_steps SET title = ?, detail = ?, status = ?, after = ?, waits = ?, together_with = ?,"
        " executor = ?, model = ?, est = ?, spent = ?, needs = ?, evidence = ?, links = ?, where_ = ?,"
        " leftovers = ?, started_at = ?, finished_at = ? WHERE id = ?",
        (step.title, step.detail, step.status, _j(step.after), _j(step.waits), _j(step.together_with),
         step.executor, step.model, step.est, step.spent, _j(step.needs), _j(step.evidence), _j(step.links),
         step.where, _j(step.leftovers), step.started_at, step.finished_at, step.id))
    for line in log:
        _event(store, plan, step, "step", line, by)
    _touch(store, plan)
    res.step = _step_by_id(store, step.id)
    for dep in _dependents(store, step):
        if was_blocked.get(dep.id) and not blockers(store, dep, plan) and dep.status == "todo":
            res.freed.append(step_ref(store, dep, plan))
        if step.status == "dropped" and dep.status in OPEN:
            res.hanging.append(step_ref(store, dep, plan))
    return res


update_step = _serialized(_update_step_locked)


def link_new_job_locked(store, ref, job, by):
    if not store.conn.in_transaction:
        raise PlanError("Привязка новой работы требует транзакции")
    plan, step = get_step(store, ref)
    if plan.status != "active" or step.status not in OPEN or blockers(store, step, plan):
        raise PlanError("Шаг недоступен для новой работы")
    _update_step_locked(store, ref, links={"jobs": [job.id]}, by=by, expected_job_uid=job.uid)
    return _positions(store, plan, steps(store, plan))[step.id]


def _check_transition(store: "Store", plan: Plan, step: Step, status: str, force: bool) -> None:
    if plan.status != "active":
        raise PlanError(f"план {plan.key} не активен")
    if status == "doing" and step.status != "doing" and step.links.get("files"):
        overlap = set(step.links["files"]) & _busy_files(store, exclude=step.id)
        if overlap:
            raise PlanError("Файлы заняты другим шагом: " + ", ".join(sorted(overlap)))
    if status in ("doing", "review"):
        waiting = blockers(store, step, plan)
        if waiting and not force:
            raise PlanError(f"шаг {step.key} ещё ждёт: " + "; ".join(waiting))
    if status == "done":
        current = [ev for ev in step.evidence if _current_evidence(store, ev)]
        if not current:
            raise PlanError(f"шаг {step.key}: «готово» только с доказательством — evidence "
                            f"({', '.join(EVIDENCE_KINDS)}) со ссылкой на прогон, коммит, файл")
        missing = _needs_met(list(dict.fromkeys(plan.needs + step.needs)), current)
        if missing:
            raise PlanError(f"шаг {step.key}: для «готово» не хватает доказательств: {', '.join(missing)}")
        if step.leftovers:
            raise PlanError(f"шаг {step.key}: остаток не разобран ({'; '.join(step.leftovers)}) — сделай каждый "
                            "пункт шагом (jwu_plan_step_add) или вопросом и очисти leftovers")
        open_children = [c.key for c in _children(store, step) if c.status not in ("done", "dropped")]
        if open_children:
            raise PlanError(f"шаг {step.key}: открыты подшаги {', '.join(open_children)}")
        waiting = blockers(store, step, plan)
        if waiting and not force:
            raise PlanError(f"шаг {step.key} ещё ждёт: " + "; ".join(waiting))
    if step.status == "done" and status != "done":
        built = [step_ref(store, d, plan) for d in _dependents(store, step) if d.status in ("doing", "review", "done")]
        if built and not force:
            raise PlanError(f"на шаге {step.key} уже строят: {', '.join(built)} — откат только с force=True, "
                            "и проверь их")


def link_job(store: "Store", ref: str, job_id: int, by: str = "", *, expected_uid: Optional[int] = None) -> Step:
    """Привязать текущий цикл работы к шагу."""
    return update_step(store, ref, links={"jobs": [job_id]}, by=by, expected_job_uid=expected_uid).step


def review_link(store, ref: str, job_id: int, decision: str, *, apply=False, preview_token="",
                user_approved=False, by="") -> dict:
    """Подтвердить или снять неопределённую связь. Доказательства не переносятся."""
    from contextlib import nullcontext
    from .link_review import review_job_link

    with store.job_write() if apply else nullcontext():
        plan, step = get_step(store, ref)
        if job_id not in step.links.get("jobs", []):
            raise PlanError("У шага нет такой ссылки")
        bindings = step.links.setdefault("job_uids", {})
        try:
            result, audit = review_job_link(
                store, target=f"{plan.key}/{step.key}", title=_display_refs(store, step.title), number=job_id,
                previous_uid=bindings.get(str(job_id)), snapshot=[_scope(plan, steps(store, plan)), plan.status,
                                                                  step.status, step.evidence],
                decision=decision, apply=apply, preview_token=preview_token, user_approved=user_approved)
        except ValueError as exc:
            raise PlanError(str(exc)) from exc
        if apply:
            if decision == "confirm":
                bindings[str(job_id)] = audit["candidate_uid"]
            else:
                step.links["jobs"].remove(job_id)
                bindings.pop(str(job_id), None)
            step.links.setdefault("job_reviews", []).append(audit)
            store.conn.execute("UPDATE plan_steps SET links = ? WHERE id = ?", (_j(step.links), step.id))
            _event(store, plan, step, "step", f"Сверка связи с работой №{job_id}: {decision}", by)
            _touch(store, plan)
        return result


def steps_for_job(store: "Store", job_id: int) -> list[dict]:
    """Шаги планов воркспейса, к которым привязана работа: [{step, title, status, plan}]."""
    out = []
    uid = store.job_uid(int(job_id))
    if uid is None:
        return out
    for p in list_plans(store):
        items = steps(store, p)
        positions = _positions(store, p, items)
        for s in items:
            if int(job_id) in s.links.get("jobs", []) and s.links.get("job_uids", {}).get(str(job_id)) == uid:
                out.append({"step": f"{p.key}/{s.key}", "title": s.title, "status": effective(store, s, p),
                            "plan": p.title, **positions[s.id]})
    return out


# --------------------------------------------------------------------------- #
# Что брать, что идёт, сводки
# --------------------------------------------------------------------------- #


def _leaf(store: "Store", step: Step) -> bool:
    return not any(c.status in OPEN for c in _children(store, step))


def _busy_files(store, *, exclude=None):
    return {path for plan in list_plans(store, "active") for step in steps(store, plan)
            if step.id != exclude and step.status in ("doing", "review")
            for path in (step.links.get("files") or [])}


def next_steps(store: "Store", plan_key: Optional[str] = None, slots: int = 3) -> list[dict]:
    """Что можно брать сейчас: открыто (todo), ничего не ждёт, не владельцу, без открытых подшагов,
    файлы не пересекаются с идущими шагами. Есть план в фокусе — без plan_key только из него."""
    plans = [get_plan(store, plan_key)] if plan_key else list_plans(store, "active")
    if plan_key and plans[0].status != "active":
        return []
    if not plan_key and any(p.focus for p in plans):
        plans = [p for p in plans if p.focus]
    busy_files = _busy_files(store)
    out = []
    for p in plans:
        items = steps(store, p)
        positions = _positions(store, p, items)
        for s in items:
            if s.status != "todo" or s.executor == "owner" or blockers(store, s, p) or not _leaf(store, s):
                continue
            files = set(s.links.get("files") or [])
            if files & busy_files:
                continue
            out.append({"step": f"{p.key}/{s.key}", "title": s.title, "executor": s.executor, "model": s.model,
                        "est": s.est, "files": sorted(files), **positions[s.id]})
            busy_files |= files
            if len(out) >= max(1, slots):
                return out
    return out


def _counts(store: "Store", plan: Plan, items: list[Step]) -> tuple[int, int]:
    live = [s for s in items if s.status != "dropped"]
    return sum(1 for s in live if s.status == "done"), len(live)


def now(store: "Store", plan_key: Optional[str] = None) -> dict:
    """«Чо там»: по каждому плану — идёт, ждёт владельца, стоит и почему, следующее."""
    plans = [get_plan(store, plan_key)] if plan_key else list_plans(store, "active")
    out = []
    for p in plans:
        items = steps(store, p)
        done, total = _counts(store, p, items)
        positions = _positions(store, p, items)
        row = {"plan": p.key, "title": p.title, "focus": p.focus, "done": done, "total": total,
               **_overview(p, items, positions),
               "doing": [], "owner": [], "blocked": [], "next": next_steps(store, p.key, slots=5)}
        for s in items:
            state = effective(store, s, p)
            ref = s.key
            if s.status in ("doing", "review"):
                row["doing"].append({"step": ref, "title": s.title, "status": s.status, "executor": s.executor,
                                     "why": blockers(store, s, p), **positions[s.id]})
            if state == "waiting_owner" or (s.executor == "owner" and s.status in OPEN):
                row["owner"].append({"step": ref, "title": s.title, "why": blockers(store, s, p) or ["делает владелец"], **positions[s.id]})
            elif state == "blocked":
                row["blocked"].append({"step": ref, "title": s.title, "why": blockers(store, s, p), **positions[s.id]})
        out.append(row)
    return {"plans": out, "markdown": render_now(out)}


def render_now(rows: list[dict]) -> str:
    if not rows:
        return "Активных планов нет."
    L = []
    for r in rows:
        star = " ⭐ в фокусе" if r["focus"] else ""
        L.append(f"### {r['plan_label']}{star}")
        L.append(f"Завершено основных шагов: {r['main_done']} из {r['main_steps']}.")
        if r["owner"]:
            L.append("🙋 **Ждёт тебя:** " + "; ".join(f"{x['step_title']} ({', '.join(x['why'])})"
                                                     for x in r["owner"]))
        if r["doing"]:
            L.append("🔄 **Идёт:** " + "; ".join((f"{x['plan_label']} · " if len(r["doing"]) > 1 else "") + x['step_title']
                                                + (" — на проверке" if x["status"] == "review" else "")
                                                + (" — ждёт: " + "; ".join(x["why"]) if x["why"] else "")
                                                for x in r["doing"]))
        if r["blocked"]:
            L.append("⛔ **Стоит:** " + "; ".join(f"{x['step_title']} ← {', '.join(x['why'])}" for x in r["blocked"]))
        if r["next"]:
            L.append("➡️ **Можно брать:** " + "; ".join(x["step_title"] for x in r["next"]))
        if not (r["owner"] or r["doing"] or r["blocked"] or r["next"]):
            L.append("Открытых шагов нет." if r["done"] == r["total"] else "Всё остальное отменено.")
        L.append("")
    return "\n".join(L).rstrip()


def step_dict(store: "Store", plan: Plan, s: Step, *, positions=None) -> dict:
    if positions is None:
        positions = _positions(store, plan, steps(store, plan))
    return {"step": f"{plan.key}/{s.key}", "key": s.key, "title": s.title, "detail": s.detail,
            **positions[s.id],
            "status": s.status, "state": effective(store, s, plan), "waiting_for": blockers(store, s, plan),
            "parent": step_ref(store, _step_by_id(store, s.parent_id), plan) if s.parent_id else "",
            "after": [step_ref(store, _step_by_id(store, a), plan) for a in s.after if _step_by_id(store, a)],
            "together_with": [step_ref(store, _step_by_id(store, a), plan) for a in s.together_with
                              if _step_by_id(store, a)],
            "waits": s.waits, "executor": s.executor, "model": s.model, "est": s.est, "spent": s.spent,
            "needs": list(dict.fromkeys(plan.needs + s.needs)), "evidence": s.evidence, "links": s.links,
            "unverified_evidence": [ev["ref"] for ev in s.evidence if not _current_evidence(store, ev)],
            "where": s.where, "leftovers": s.leftovers, "started_at": s.started_at, "finished_at": s.finished_at}


def _scope(plan, items):
    """Снимок условий. Сам по себе не даёт права записи."""
    shape = [plan.workspace_id, plan.id, plan.key, plan.created_at, plan.title, plan.goal, plan.rules, plan.needs,
             plan.priority, plan.focus,
             [[s.id, s.key, s.title, s.detail, s.executor, s.model, s.parent_id, s.after, s.together_with,
               s.needs, s.waits, s.links, s.leftovers, s.where, s.est, s.status == "dropped"] for s in items]]
    return hashlib.sha256(json.dumps(shape, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def view(store: "Store", plan_key: str) -> dict:
    """План целиком: шаги деревом, правила, последние события; markdown — готовая сводка."""
    plan = get_plan(store, plan_key)
    items = steps(store, plan)
    by_parent: dict = {}
    for s in items:
        by_parent.setdefault(s.parent_id, []).append(s)
    positions = _positions(store, plan, items)
    overview = _overview(plan, items, positions)
    L = [f"## {overview['plan_label']}",
         f"Завершено основных шагов: {overview['main_done']} из {overview['main_steps']} ({plan.status})."]
    if plan.goal:
        L.append(f"Цель: {_display_refs(store, plan.goal)}")
    if plan.rules:
        L.append("Правила: " + _display_refs(store, "; ".join(plan.rules)))
    if plan.needs:
        L.append("Для «готово» нужно: " + ", ".join(plan.needs))
    L.append("")

    def walk(parent, depth):
        for s in by_parent.get(parent, []):
            state = effective(store, s, plan)
            bits = []
            if s.executor != "main":
                bits.append(s.executor)
            if s.where != "none":
                bits.append(f"где: {s.where}")
            current = [ev for ev in s.evidence if _current_evidence(store, ev)]
            if current:
                bits.append("✓ " + ", ".join(dict.fromkeys(e["kind"] for e in current)))
            if len(current) != len(s.evidence):
                bits.append("требуется сверка доказательств")
            why = blockers(store, s, plan)
            if why:
                bits.append("ждёт: " + "; ".join(why))
            extra = f" — {' · '.join(bits)}" if bits else ""
            number = positions[s.id]["step_position"]
            prefix = f"{number}. " if number and not depth else ""
            L.append(f"{'  ' * depth}- {ICON.get(state, '•')} {prefix}{positions[s.id]['step_title']}{extra}")
            walk(s.id, depth + 1)

    walk(None, 0)
    if not items:
        L.append("Шагов пока нет.")
    recent = events(store, plan, limit=8)
    if recent:
        L += ["", "Последнее:"]
        L += [f"- {e['ts'][:16].replace('T', ' ')} {_display_refs(store, e['text'])}" for e in recent]
    return {**plan.to_dict(), **overview, "scope_digest": _scope(plan, items),
            "steps": [step_dict(store, plan, s, positions=positions) for s in items],
            "events": recent, "markdown": "\n".join(L)}
