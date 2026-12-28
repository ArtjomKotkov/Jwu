"""Local dashboard projections. Owner authorization belongs to the HTTP boundary."""
import hashlib
import json
import re
from collections import defaultdict

from ..core import job_summary, plans
from ..core.models import job_brief
from ..core.store import _worktree_metadata
from ..core.todo import AI_REVIEW_KEY_SETTING, looks_like_claim
from .board import _pr
from .safe import text, url


def _scope(store, ws):
    current = store.get_workspace(ws.id)
    if not current or current.slug != ws.slug or current.archived or ws.archived or ws.id != store.workspace_id:
        raise ValueError("Воркспейс недоступен")


def _message(store, value, limit=500, *, display=plans._display_refs):
    if looks_like_claim(value or ""):
        return "[назначение скрыто]"
    shown = display(store, job_summary.safe_text(value or ""))
    return text(re.sub(r"PLAN-\d+(?:/[\w.-]+)?", "план", shown, flags=re.I), limit)


def _brief(store, row, *, display=plans._display_refs):
    last = row.get("last") or {}
    return dict(id=row["id"], title=_message(store, row["title"], display=display), task=text(row["task_key"]),
                status=text(row["status"]), updated=text(row["updated_at"]), last_time=text(last.get("ts") or ""),
                assignment=row["assignment"], last=_message(store, last.get("text"), display=display))


def _cards(store):
    briefs = store.job_briefs()
    if not briefs:
        return []
    # Public job numbers can be reused. Match the brief's version before joining by internal id.
    slots = {}
    for uid, num, token, ref, raw in store.conn.execute(
        "SELECT j.id,j.num,j.lifecycle_token,r.ref,r.meta FROM jobs j "
        "LEFT JOIN job_worktree_reservations w ON w.job_id=j.id "
        "LEFT JOIN job_resources r ON r.job_id=j.id AND r.workspace_id=j.workspace_id "
        "AND r.kind='worktree' AND r.removed_at='' AND w.job_id IS NULL "
        "WHERE j.workspace_id=?", (store.workspace_id,)
    ):
        try:
            meta = json.loads(raw or "{}")
        except ValueError:
            meta = None
        branch = text(meta["branch"]) if ref and _worktree_metadata(ref, meta) else ""
        key = num, token
        slots[key] = (uid, "" if key in slots else branch)

    homes = plans.list_plans(store)
    by_key = {p.key: p for p in homes}
    steps = defaultdict(list)
    step_titles = {}
    for row in store.conn.execute(
        "SELECT s.* FROM plan_steps s JOIN plans p ON p.id=s.plan_id WHERE p.workspace_id=? ORDER BY s.position,s.id",
        (store.workspace_id,),
    ):
        step = plans._step(row)
        steps[step.plan_id].append(step)
        step_titles[step.plan_id, step.key] = step.title

    # Resolve journal references from the same snapshot, without a query per reference.
    def display(store, value, include_step=True):
        def label(match):
            number, key = match.groups()
            home = by_key.get("PLAN-" + number.lstrip("0"))
            if not home:
                return "«план не найден»"
            title = f"«{home.title}»"
            if key and include_step:
                name = step_titles.get((home.id, key))
                title += f" (шаг «{display(store, name, False)}»)" if name else " (шаг не найден)"
            return title
        return plans._DISPLAY_REF.sub(label, value)

    linked = defaultdict(list)
    for plan in homes:
        items = steps[plan.id]
        overview = plans._overview(plan, items, plans._positions(store, plan, items))
        summary = dict(key=plan.key, title=_message(store, plan.title, display=display),
                       label=_message(store, overview["plan_label"], display=display))
        targets = {(num, s.links.get("job_uids", {}).get(str(num)))
                   for s in items for num in s.links.get("jobs", [])}
        for num, uid in targets:
            if uid:
                linked[num, uid].append(summary)

    cards = []
    for row in briefs:
        uid, branch = slots.get((row["id"], row["lifecycle_token"]), (None, ""))
        cards.append(dict(_brief(store, row, display=display), branch=branch,
                          plans=linked.get((row["id"], uid), []),
                          prs=[dict(repo=text(p["repo"]), number=p["pr_id"]) for p in row["prs"]]))
    return _with_tasks(store, cards, display=display)


def _pull_requests(store, links):
    if not links:
        return []
    settings = store.workspace_settings(store.workspace_id)
    ai_key = settings.get(AI_REVIEW_KEY_SETTING, "").strip().casefold()
    snapshots = {(p.project, p.repository, p.id): p for p in store.latest_prs()}
    rows = []
    for link in links:
        pr = snapshots.get((link.project, link.repo, link.pr_id))
        rows.append(dict(repo=text(link.repo), number=link.pr_id, snapshot=_pr(pr, ai_key) if pr else None))
    return rows


def _with_tasks(store, rows, *, detail=False, display=plans._display_refs):
    keys = {row["task"] for row in rows if row["task"]}
    if keys:
        issues = {i.key: i for i in store.latest_issues() if i.key in keys}
        for row in rows:
            if issue := issues.get(row["task"]):
                if not row["title"].strip():
                    row["title"] = _message(store, issue.summary, display=display)
                row["assignee"] = text(issue.assignee)
                if detail:
                    row["description"] = _message(store, issue.description or issue.summary)
    return rows


def _resource_status(store, job, resource):
    meta = resource["meta"]
    if not resource["removed_at"]:
        return "Унаследована" if resource["kind"] == "worktree" and meta.get("previous_jobs") else ""
    rid = resource["id"]
    if resource["kind"] == "worktree":
        for row in store.conn.execute(
            "SELECT meta FROM job_resources WHERE workspace_id=? AND kind='worktree' AND ref=? AND id>?",
            (store.workspace_id, resource["ref"], rid),
        ):
            try:
                previous = json.loads(row["meta"]).get("previous_jobs")
            except (ValueError, TypeError, AttributeError):
                continue
            if isinstance(previous, list) and job.uid in previous:
                return "Передана другой работе"
        if any(r.text.startswith(f"Удалена рабочая копия #{rid}: {resource['ref']};") for r in job.records):
            return "Копия удалена"
    if resource["kind"] == "report" and any(
        r.text.startswith(f"Убраны временный отчёт и его каталог, ресурс #{rid}.") for r in job.records
    ):
        return "Отчёт удалён"
    return "Регистрация снята"


def _job(store, number, writable):
    job = store.get_job(number)
    if not job:
        raise ValueError("Работа не найдена")
    result = _brief(store, job_brief(job))
    projection = job_summary.summary(job)
    for key in ("result", "blocker", "next_action"):
        result[key] = [_message(store, i["text"]) for i in projection[key]["items"]
                       if key != "blocker" or i["kind"] == "blocker"]
    result["checks"] = [dict(kind=i["kind"], text=_message(store, i["text"]))
                        for i in projection["checks"]["items"]]
    result["journal"] = [
        dict(time=text(r.ts), kind=text(r.kind), status=text(r.status if r.status in ("done", "pending") else ""),
             text=_message(store, r.text, 4000), branch=text(r.branch), suite=text(r.suite_id or ""))
        for r in reversed(job.records)
    ]
    result["plans"] = [
        dict(key=s["step"].split("/")[0], label=_message(store, s["plan_label"]),
             title=_message(store, s["step_title"]))
        for s in plans.steps_for_job(store, number)
    ]
    result["resources"] = [
        dict(kind=text(r["kind"]), ref=text(r["ref"]), removed=text(r["removed_at"]),
             branch=text(r["meta"].get("branch", "")), status=_resource_status(store, job, r))
        for r in store.job_resources(number, include_removed=True)
    ]
    result["prs"] = _pull_requests(store, job.prs)
    if writable and not job.assigned_key and job.status in ("paused", "cancelled"):
        result["lifecycle_token"] = job.lifecycle_token
    return _with_tasks(store, [result], detail=True)[0]


def _plan_version(store, plan, items):
    # Timestamps have second precision. Include content and the event cursor
    # so even a change followed by a revert invalidates an open form.
    latest = plans.events(store, plan, limit=1)
    snapshot = [store.workspace_id, vars(plan), [vars(s) for s in items], latest[-1]["id"] if latest else None]
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _local_key(store, key):
    return key if key and "/" not in key and key.strip() == key and _message(store, key) == key else ""


def _plan(store, plan, linked=None):
    items = plans.steps(store, plan)
    positions = plans._positions(store, plan, items)
    done, total = plans._counts(store, plan, items)
    overview = plans._overview(plan, items, positions)
    label = overview["plan_label"]
    result = dict(key=plan.key, version=_plan_version(store, plan, items),
                  title=_message(store, plan.title), label=_message(store, label),
                  status=text(plan.status),
                  goal=_message(store, plan.goal), rules=[_message(store, r) for r in plan.rules],
                  done=done, total=total, steps=[])
    indices = {s.id: i for i, s in enumerate(items)}

    def dependency(sid):
        step = plans._step_by_id(store, sid)
        home = plans._plan_by_id(store, step.plan_id) if step else None
        if not home or home.workspace_id != store.workspace_id:
            return dict(key="", label="Шаг недоступен", done=False)
        position = positions[sid] if sid in indices else plans.step_display(store, step.key, home)
        return dict(key=home.key, label=_message(store, position["plan_label"] + " · " + position["step_title"]),
                    done=step.status == "done")

    for step in items:
        jobs = []
        for num in step.links.get("jobs", []):
            uid = step.links.get("job_uids", {}).get(str(num))
            if uid and uid == store.job_uid(num):
                jobs.append(num)
                if linked is not None and num not in linked:
                    linked[num] = _brief(store, job_brief(store.get_job(num)))
        result["steps"].append(dict(
            key=_local_key(store, step.key),
            label=_message(store, positions[step.id]["plan_label"]), parent=indices.get(step.parent_id),
            position=positions[step.id]["step_position"], main_steps=positions[step.id]["main_steps"],
            title=_message(store, positions[step.id]["step_title"]), detail=_message(store, step.detail, 2000),
            state=plans.effective(store, step, plan), open=step.status in plans.OPEN, executor=text(step.executor),
            after=[dependency(i) for i in step.after], parallel=[dependency(i) for i in step.together_with],
            waiting=[_message(store, b) for b in plans.blockers(store, step, plan)],
            needs=[text(n) for n in dict.fromkeys(plan.needs + step.needs)], jobs=jobs,
            evidence=[dict(kind=text(e["kind"]), text=_message(store, e["text"]), url=url(e.get("ref", "")))
                      for e in step.evidence],
        ))
    if linked is not None:
        result["history"] = [dict(time=text(e["ts"]), text=_message(store, e["text"]))
                             for e in reversed(plans.events(store, plan))]
    return result


def view(store, ws, page, item, *, session, writable):
    _scope(store, ws)
    if page == "jobs" and item == "":
        return {"jobs": _cards(store)}
    if page == "job" and re.fullmatch(r"[1-9][0-9]{0,17}", item):
        return {"job": _job(store, int(item), writable), "provider": ws.provider}
    if page == "plans" and item == "":
        all_plans = plans.list_plans(store)
        return {"plans": [_plan(store, p) for p in all_plans if p.status != "dropped"],
                "archive": [{"key": p.key, "title": _message(store, p.title)}
                            for p in all_plans if p.status == "dropped"]}
    if page == "plan" and re.fullmatch(r"PLAN-[1-9][0-9]{0,17}", item):
        try:
            plan = plans.get_plan(store, item)
        except plans.PlanError:
            raise ValueError("План не найден") from None
        linked = {}
        return {"plan": _plan(store, plan, linked), "jobs": list(linked.values())}
    raise ValueError("Страница не найдена")


def reopen(store, ws, payload, *, session):
    _scope(store, ws)
    if payload.get("user_approved") is not True:
        raise ValueError("Подтвердите возобновление работы")
    num, token = payload.get("job_id"), payload.get("lifecycle_token")
    if type(num) is not int or not 0 < num < 10**18 or not isinstance(token, str) or not token:
        raise ValueError("Откройте карточку работы заново")
    job = store.get_job(num)
    if not job or job.status not in ("paused", "cancelled") or job.lifecycle_token != token:
        raise ValueError("Состояние работы изменилось. Обновите карточку.")
    if job.assigned_key:
        raise ValueError("Продолжите работу в назначенном чате OpenCode")
    # A non-None empty actor makes the core reject any concurrent assignment.
    store.reopen_job(num, lifecycle_token=token, session="", assign_current=False)
    return {"job_id": num, "status": "active"}
