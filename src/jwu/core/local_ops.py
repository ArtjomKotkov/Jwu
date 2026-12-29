"""Локальные операции работ и планов для клиентов Jwu."""

from contextlib import contextmanager
from datetime import date
from pathlib import Path

from . import plans, workspaces
from .config import ConfigError
from .maintenance import ensure_db_available
from .store import Store, operation as operation


def open_database(path, workspace_id=None, *, read_only=False):
    ensure_db_available(Path(path))
    return Store(path, workspace_id, read_only=read_only)


def workspace_id(store):
    return store.workspace_id


def current_workspace(store):
    return store.get_workspace(store.workspace_id)


def select_workspace(store, wid):
    store.use_workspace(wid)


def workspace(store, wid):
    return store.get_workspace(wid)


def by_slug(store, slug):
    return store.get_workspace_by_slug(slug)


def contexts(store, *, include_archived=False):
    return store.list_workspaces(include_archived=include_archived)


def context(store):
    return store.workspace_context()


def paths(store, wid, tag=None):
    return store.workspace_paths(wid, tag=tag)


def tags(store, wid):
    return store.all_tags(wid)


def tag_path(store, row, replace, add, remove):
    if replace is not None:
        return store.set_path_tags(row.id, list(replace))
    if add:
        store.add_path_tags(row.id, list(add))
    if remove:
        return store.remove_path_tags(row.id, list(remove))
    return store._path_tags([row.id]).get(row.id, [])


def remove_path(store, path, wid=None):
    return store.remove_workspace_path(path, wid or store.workspace_id)


def settings(store, wid=None):
    return store.workspace_settings(wid or store.workspace_id)


def update_settings(store, values, wid=None):
    store.set_workspace_settings(wid or store.workspace_id, values)


def clear_settings(store, keys):
    store.delete_workspace_settings(store.workspace_id, keys)


def delete_note(store, rid):
    return store.delete_note(rid)


def has_checkout(store, number):
    return bool(store.job_worktree(number) or store.workspace_paths(store.workspace_id))


def configured_slots(store, wid, *, reveal=False):
    return {k: v if reveal else "****" if v else "" for k, v in store.workspace_secrets(wid).items()}


def update_workspace(store, wid, **fields):
    store.update_workspace(wid, **fields)


def delete_workspace(store, wid, preview_token):
    store.delete_workspace(wid, preview_token=preview_token, user_approved=True)


def active_slug(store):
    return store.get_meta(workspaces.ACTIVE_META_KEY) or ""


def rename_workspace(store, ws, target, fields):
    store.update_workspace(ws.id, **fields)
    if active_slug(store) == ws.slug:
        store.set_meta(workspaces.ACTIVE_META_KEY, target)


def get_job(store, number):
    return store.get_job(number)


def resume_card(store, job):
    from .handoff import from_job, verified_head
    from .job_summary import safe_text, summary

    head = verified_head(from_job(job, store))
    return {"id": job.id, "status": job.status, "lifecycle_token": job.lifecycle_token,
            "assignment": job.assignment, "content_verified": False,
            "title": safe_text(job.title), "resume": summary(job, head=head)}


def link_pr(store, number, pr, *, project, repo):
    from .job_access import require_write

    with store.job_write():
        require_write(store, number)
        store._link_job_pr(store._require_own_job(number), pr, project, repo)


def transition(store, number, status, *, lifecycle_token, session=""):
    return store.transition_job(number, status, lifecycle_token=lifecycle_token, session=session)


def close_job(store, number, **options):
    return store.close_job(number, **options)


def reopen_job(store, number, *, lifecycle_token, session="", assign_current=False, expected_scope=""):
    return store.reopen_job(number, lifecycle_token=lifecycle_token, session=session, assign_current=assign_current,
                            expected_scope=expected_scope)


def delete_job(store, number, *, expected_uid):
    return store.delete_job_without_resources(number, expected_uid=expected_uid)


def features(store, status=None):
    return store.list_features(status=status)


def feature(store, ref):
    return store.get_feature(ref)


def feature_jobs(store, feature_id):
    return store.list_jobs(feature_id=feature_id)


def create_feature(store, title, **fields):
    return store.create_feature(title, **fields)


def update_feature(store, fid, **fields):
    store.update_feature(fid, **fields)


def delete_feature(store, fid):
    store.delete_feature(fid)


def rules(store, **filters):
    return store.list_rules(**filters)


def rules_markdown(store, tag):
    return store.rules_markdown(tag=tag)


def pr_jobs(store, number, project, repo):
    return store.jobs_for_pr(number, project, repo)


def prs(store, view=None):
    items = store.latest_prs(view)
    store.attach_ci_history(items)
    return items


def issues(store, view=None):
    return store.latest_issues(view)


def handoff_data(store, job_id, svc):
    from . import handoff
    job = store.get_job(job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    return handoff.collect(store, job, svc=svc, offline=svc is None)


def save_handoff(store, data):
    return store.save_job_handoff(data)


def all_paths(store):
    return store.all_workspace_paths()


def binding(store):
    return store.path, store.workspace_id


def close(store):
    store.close()


def snapshot_counts(store):
    previous = store.workspace_id
    rows = []
    try:
        for ws in store.list_workspaces(include_archived=True):
            store.use_workspace(ws.id)
            rows.append((ws.slug, store.snapshot_counts()))
        return rows
    finally:
        store.use_workspace(previous)


def db_size(store):
    return store.db_size()


def free_ratio(store):
    return store.free_ratio()


def prune(store, days, apply, vacuum):
    if not apply:
        return store.prune_all_workspaces(days=days, dry_run=True), 0
    from .maintenance import can_prune, enough_space, _daily_lock
    from .config import data_dir

    path = Path(store.path)
    directory = data_dir() / "backups"
    if not directory.is_dir():
        raise ValueError("Для очистки требуется проверенная ежедневная копия БД")
    with _daily_lock(directory) as acquired:
        if not acquired:
            raise ValueError("Обслуживание БД уже выполняется")
        if not can_prune(store, directory):
            raise ValueError("Для очистки требуется проверенная ежедневная копия БД")
        if not enough_space(store, path, copies=2 if vacuum else 1):
            raise ValueError("Недостаточно места для обслуживания БД")
        reports = store.prune_all_workspaces(days=days, dry_run=False)
        return reports, store.vacuum() if vacuum else 0


def compact(store):
    return store.vacuum()


def rule(store, rid, *, global_=False):
    return store.get_rule(rid, global_=global_)


def add_rule(store, title, **fields):
    return store.add_rule(title, **fields)


def update_rule(store, rid, **fields):
    store.update_rule(rid, **fields)


def delete_rule(store, rid, *, global_=False):
    store.delete_rule(rid, global_=global_)


def notes(store, key):
    return store.get_notes(key)


def add_note(store, key, text, **fields):
    return store.add_note(key, text, **fields)


def status_notes(store, keys):
    return store.status_notes(keys)


def mentions(store, *, unseen=True, limit=50):
    return store.unseen_mentions() if unseen else store.list_mentions(limit=limit)


def mark_seen(store, ids):
    store.mark_mentions_seen(ids)


def notification_state(store, key):
    return store.get_workspace_meta(key)


def save_notification_state(store, key, value):
    store.set_workspace_meta(key, value)


def archive_mentions(store, **options):
    return store.archive_mentions(**options)


def changes(store):
    return store.pending_changes()


def acknowledge(store, pairs=None):
    store.clear_pending_changes(pairs)


@contextmanager
def read_database(path):
    """Один согласованный снимок. Подготовку схемы и обслуживание оставляем пути записи."""
    path = Path(path)
    ensure_db_available(path)
    exists = path.exists()
    # До первой записи пустая установка по-прежнему показывает пустые списки.
    with Store(path if exists else ":memory:", read_only=exists) as store:
        store.conn.execute("PRAGMA query_only=ON")
        store.conn.execute("BEGIN")
        if exists and store._needs_schema():
            raise ConfigError("Требуется подготовить схему Jwu перед чтением. База не изменена.")
        yield store


@contextmanager
def read_workspace(path, explicit=None, *, exact=False, expected_id=None):
    with read_database(path) as store:
        if exact:
            ws = store.get_workspace_by_slug(explicit) if explicit else None
            if not ws or ws.archived:
                raise ValueError("Укажите точный slug активного воркспейса")
        else:
            ws = workspaces.resolve_workspace(store, explicit=explicit)
        if expected_id is not None and ws.id != expected_id:
            raise ValueError("Во время запроса сменился workspace")
        store.use_workspace(ws.id)
        yield store, ws


@contextmanager
def scoped_workspace(path, slug, *, write, exact=True):
    if not write:
        with read_workspace(path, slug, exact=exact) as pair:
            yield pair
        return
    if not slug:
        raise ValueError("Укажите точный slug активного воркспейса")
    ensure_db_available(path)
    with Store(path) as store:
        ws = store.get_workspace_by_slug(slug)
        if not ws or ws.archived:
            raise ValueError("Укажите точный slug активного воркспейса")
        store.use_workspace(ws.id)
        yield store, ws


def workspace_summary(store, ws):
    total, active = store.conn.execute(
        "SELECT count(*), count(*) FILTER (WHERE status='active') FROM jobs WHERE workspace_id=?",
        (ws.id,)).fetchone()
    return {"id": ws.id, "slug": ws.slug, "name": ws.name, "provider": ws.provider,
            "jira_enabled": ws.jira_enabled, "github_enabled": ws.github_enabled,
            "bitbucket_enabled": ws.bitbucket_enabled, "prs_enabled": ws.prs_enabled,
            "jobs": total, "jobs_active": active}


def _feature(store, ref):
    if not ref:
        return None
    row = store.get_feature(ref)
    if row is None:
        raise ValueError(f"Фича {ref!r} не найдена в этом воркспейсе")
    return row.id


def jobs(store, *, task=None, feature=None, pr=None, status=None):
    return store.list_jobs(task_key=task, pr_id=pr, status=status, feature_id=_feature(store, feature))


def job_briefs(store, *, task=None, feature=None, pr=None, status=None):
    return store.job_briefs(task_key=task, pr_id=pr, status=status, feature_id=_feature(store, feature))


def jobs_on(store, on, tz=None):
    from . import timechain

    value = on.strip()
    try:
        day = date.today() if value in ("", "today", "сегодня") else date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"Дата {value!r}: нужна YYYY-MM-DD") from exc
    return day.isoformat(), store.jobs_on(day.isoformat(), timechain.resolve_tz(tz) if tz else None)


def start_job(store, *, task_key="", title="", feature=None, step="", by="", executor=""):
    """Create, assign a verified caller when provided and link the step atomically."""
    task_key = (task_key or "").strip()
    title = title.strip()
    if task_key and feature:
        raise ValueError("Нужно что-то одно: ключ задачи Jira ИЛИ feature")
    if not task_key and not feature and not title:
        raise ValueError("Работе без якоря нужен title (--title)")
    with store.job_write():
        feature_id = _feature(store, feature)
        existing = []
        if task_key or feature_id is not None:
            column, value = ("task_key", task_key) if task_key else ("feature_id", feature_id)
            existing = [dict(row) for row in store.conn.execute(
                f"SELECT num AS id, status, title FROM jobs WHERE workspace_id=? AND {column}=? "
                "ORDER BY updated_at DESC, jobs.id DESC", (store.workspace_id, value))]
        if task_key:
            from . import todo

            targets = (pr for pr in store.latest_prs("mine") if todo._issue_key(pr) == task_key
                       and (not pr.state or pr.state.upper() == "OPEN"))
            owner = todo.launch_owner(task_key, targets, *todo._taken_index(store))
            if owner:
                raise ValueError(f"{task_key}: продолжить работу №{owner.id} ({owner.status})")
        job = store._insert_job(task_key, title, feature_id)
        if executor:
            store.assign_new_job(job, executor, f"direct-job:{job.uid}")
        display = plans.link_new_job_locked(store, step, job, by) if step else {}
    return job, existing, display
