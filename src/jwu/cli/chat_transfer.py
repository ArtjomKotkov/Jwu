"""Interactive owner-only selection of an existing OpenCode session."""
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlencode

import typer

from ..core import job_access, local_ops, workspaces
from ..core.job_summary import safe_text
from ..core.job_transfer import transfer


def _api(path):
    try:
        return json.loads(subprocess.check_output(
            ["opencode", "api", "get", path], cwd=Path.home(), timeout=20, stderr=subprocess.DEVNULL,
        ))
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise ValueError("Не удалось прочитать чаты текущего сервера OpenCode.") from exc


def _candidate(store, row):
    sid = row.get("id")
    directory = (row.get("location") or {}).get("directory")
    if (row.get("parentID") or not isinstance(sid, str) or not re.fullmatch(r"ses_[a-zA-Z0-9_-]{1,128}", sid)
            or (row.get("time") or {}).get("archived") or not isinstance(directory, str)
            or not directory.isprintable() or not Path(directory).is_absolute() or not Path(directory).is_dir()):
        return None
    match = workspaces.workspace_for_path(store, directory)
    if not match or match[0].id != local_ops.workspace_id(store):
        return None
    title = safe_text(row.get("title") or "Без названия")
    return sid, directory, "".join(c for c in title if c.isprintable())[:100]


def _chats(store):
    cursor = None
    seen = set()
    while True:
        query = {"archived": "false", "parentID": "null"}
        if cursor:
            query["cursor"] = cursor
        page = _api("/api/session?" + urlencode(query))
        for row in page["data"]:
            if candidate := _candidate(store, row):
                yield candidate
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor:
            break
        if cursor in seen:
            raise ValueError("Не удалось получить полный список чатов.")
        seen.add(cursor)


def choose(path, workspace, job_id):
    with local_ops.read_workspace(path, workspace, exact=True) as (store, ws):
        job = local_ops.get_job(store, job_id)
        if job and job.status in ("paused", "cancelled") and job.assignment == "manual":
            raise ValueError("Сначала возобновите ручную работу через job reopen без назначения чата.")
        resume = job and job.status in ("paused", "cancelled") and job.assignment == "unassigned"
        if not job or (job.status != "active" and not resume):
            raise ValueError("Выберите активную работу.")
        chats = list(_chats(store))
        if not chats:
            raise ValueError("Нет доступных чатов OpenCode в папках этого воркспейса.")
        old = next((c for c in chats if job_access.session_key("opencode", c[0]) == job.assigned_session), None)
        choices = [c for c in chats if c != old]
        if not choices:
            raise ValueError("Других чатов в этом воркспейсе нет.")
        title = safe_text(job.title or job.task_key)
        typer.echo(f"{workspace} · работа №{job_id} · {''.join(c for c in title if c.isprintable())[:160]}")
        before = f"{old[2]} · {old[0]}" if old else "чат недоступен" if job.assigned_session else "без назначения"
        typer.echo(f"Сейчас: {before}")
        for i, (sid, folder, name) in enumerate(choices, 1):
            typer.echo(f"{i}. {name} · {folder} · {sid}")
        index = typer.prompt("Номер чата-получателя (0 — отмена)", type=int)
        if not 1 <= index <= len(choices):
            raise typer.Abort()
        target = choices[index-1]
        sid, folder, name = target
        args = dict(session=job_access.session_key("opencode", sid),
                    lifecycle_token=job.lifecycle_token, allow_initial=True)
        preview = transfer(store, job_id, **args)
    typer.echo(f"Работа №{job_id} → {name} · {folder} · {sid}")
    typer.echo(f"Ресурсов: {preview['resources']}. Копия: {preview['checkout']}. Журнал и файлы сохранятся.")
    typer.echo("Старый исполнитель потеряет доступ к записи через Jwu. Прямая запись файлов не блокируется.")
    action = f"Возобновить работу ({job.status}) и назначить выбранный чат?" if resume else "Назначить выбранный чат?"
    if not typer.confirm("Все прежние записи остановлены. " + action, default=False):
        raise typer.Abort()
    current = _api("/api/session/" + sid)["data"]
    with local_ops.scoped_workspace(path, workspace, write=True) as (store, fresh):
        if (fresh.id, fresh.created_at) != (ws.id, ws.created_at) or _candidate(store, current) != target:
            raise ValueError("Чат или воркспейс изменился. Назначение отменено.")
        transfer(store, job_id, **args, apply=True, preview_token=preview["preview_token"],
                 writers_stopped=True, user_approved=True)
    typer.echo(f"Назначение сохранено. В выбранном чате: «Продолжи работу №{job_id} в {workspace}».")
