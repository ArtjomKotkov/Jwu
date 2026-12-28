"""Удаление только локальных строк одного workspace. Файлы и Docker не затрагиваются."""

import hashlib
import platform
from pathlib import Path

from . import daemon, voice, workspaces
from ..builtin.claude_workers import requires_review


# Порядок: зависимые строки до владельцев. Не расширять список миграции старых схем.
_SCOPED = (
    "job_cleanup_previews", "job_cleanup_reservations", "job_resources", "jobs",
    "local_features", "plans", "review_rounds", "git_audit", "git_grants",
    "git_rules", "git_repos", "git_policy", "ssh_grants", "notes", "mentions", "mention_scans",
    "workspace_rules", "pending_changes", "issue_snapshots", "issue_versions", "pr_snapshots", "sync_runs",
    "workspace_paths", "workspace_settings", "workspace_secrets",
)
_CHILDREN = {
    "job_records": ("job_id", "jobs"), "job_prs": ("job_id", "jobs"),
    "job_assignments": ("job_id", "jobs"), "job_worktree_reservations": ("job_id", "jobs"),
    "plan_events": ("plan_id", "plans"), "plan_steps": ("plan_id", "plans"),
    "review_findings": ("round_id", "review_rounds"), "workspace_path_tags": ("path_id", "workspace_paths"),
}


def profile_present(slug):
    if not slug or slug in (".", "..") or Path(slug).name != slug:
        raise ValueError("Некорректное имя workspace")
    path = voice.voice_dir(slug)
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return path.is_symlink() or not path.is_dir() or any(path.iterdir())


def _targets(ws):
    for table, (key, parent) in _CHILDREN.items():
        yield table, f"{key} IN (SELECT id FROM {parent} WHERE workspace_id=?)", (ws.id,)
    for table in _SCOPED:
        yield table, "workspace_id=?", (ws.id,)
    yield "tool_usage", "workspace=?", (ws.slug,)
    yield "meta", "key GLOB ? OR (key=? AND value=?)", (f"w{ws.id}:*", workspaces.ACTIVE_META_KEY, ws.slug)
    yield "workspaces", "id=?", (ws.id,)


def _inspect(store, wid):
    ws = store.get_workspace(wid)
    if ws is None or wid <= 0:
        raise ValueError("Воркспейс не найден")
    conn = store.conn
    blocked = []
    if not conn.execute("SELECT 1 FROM workspaces WHERE archived=0 AND id!=?", (wid,)).fetchone():
        blocked.append("это последний активный воркспейс")
    if profile_present(ws.slug):
        blocked.append("сначала отдельно разберите файлы профиля голоса")
    if daemon.pass_in_progress(store):
        blocked.append("идёт фоновая синхронизация")
    if requires_review(store, ws):
        blocked.append("сверьте внешние запуски вручную: процесс, назначения и ресурсы")
    if conn.execute("SELECT 1 FROM worktree_removals LIMIT 1").fetchone():
        blocked.append("не завершено удаление рабочей копии")
    active = [r[0] for r in conn.execute(
        "SELECT num FROM jobs WHERE workspace_id=? AND status NOT IN ('done','cancelled') ORDER BY num", (wid,))]
    resources = [dict(r) for r in conn.execute(
        "SELECT r.id,r.kind,j.num AS job FROM job_resources r LEFT JOIN jobs j "
        "ON j.id=r.job_id AND j.workspace_id=r.workspace_id WHERE r.workspace_id=? AND r.removed_at='' "
        "ORDER BY r.id", (wid,))]
    if active:
        blocked.append("есть незавершённые работы")
    if resources:
        blocked.append("сначала отдельно сверьте и очистите ресурсы")
    if conn.execute("SELECT 1 FROM git_grants WHERE workspace_id=? AND status IN ('requested','granted') "
                    "AND (expires_at='' OR datetime(expires_at) IS NULL OR datetime(expires_at)>datetime('now'))",
                    (wid,)).fetchone():
        blocked.append("есть незавершённые Git-допуски")
    if conn.execute("SELECT 1 FROM ssh_grants WHERE workspace_id=? AND status IN ('requested','granted') "
                    "AND expires_at>strftime('%s','now')", (wid,)).fetchone():
        blocked.append("есть незавершённые SSH-допуски")
    counts = {}
    digest = hashlib.sha256(repr((platform.node(), str(Path(store.path).resolve()))).encode())
    for table, where, args in _targets(ws):
        count = 0
        digest.update(table.encode())
        for row in conn.execute(f"SELECT * FROM {table} WHERE {where} ORDER BY rowid", args):
            digest.update(repr(tuple(row)).encode())
            count += 1
        if count:
            counts[table] = count
    if "job_worktree_reservations" in counts or "job_cleanup_reservations" in counts:
        blocked.append("есть незавершённые операции с ресурсами")
    return {"workspace": ws.slug, "workspace_id": wid, "rows": counts, "blocked": blocked,
            "open_jobs": active, "resources": resources, "preview_token": None if blocked else digest.hexdigest(),
            "effect": "Удаление записей, включая секреты, правила, историю и аудит. Файлы и резервные копии останутся."}


def preview(store, wid):
    if store.conn.in_transaction:
        return _inspect(store, wid)
    with store.conn:
        store.conn.execute("BEGIN")
        return _inspect(store, wid)


def remove(store, wid, *, preview_token, user_approved):
    if not user_approved or not preview_token:
        raise ValueError("Нужны превью и подтверждение удаления")
    with store.job_write():
        plan = _inspect(store, wid)
        if plan["blocked"]:
            raise ValueError("; ".join(plan["blocked"]))
        if preview_token != plan["preview_token"]:
            raise ValueError("Данные изменились — повторите превью удаления")
        ws = store.get_workspace(wid)
        for table, where, args in _targets(ws):
            cur = store.conn.execute(f"DELETE FROM {table} WHERE {where}", args)
            if cur.rowcount != plan["rows"].get(table, 0):
                raise ValueError("Состав удаления изменился")
        if profile_present(ws.slug):
            raise ValueError("Появился профиль — удаление отменено")
    return plan
