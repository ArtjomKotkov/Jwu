"""Owner-only recovery actions. Inspection is always a read-only operation."""
import json
import sqlite3

import typer

from .parameters import ClickException, explicit_workspace
from ..core import job_access, local_ops
from ..core.config import db_path


def register(app):
    app.command("inspect")(inspect_job)
    app.command("transfer")(transfer)
    app.command("recover-registration")(recover_registration)
    app.command("remove-closed-copy")(remove_closed_copy)
    app.command("copy-changes")(copy_changes)


def _workspace(ctx):
    root = ctx.find_root()
    if not explicit_workspace(root):
        raise typer.BadParameter("Укажите явно -W <slug> перед job")
    return root.params["workspace"]


def inspect_job(ctx: typer.Context, job_id: int = typer.Argument(..., min=1),
                as_json: bool = typer.Option(False, "--json")):
    """Проверить состояние работы и копии локально, без изменения прав и ресурсов."""
    from .main import _job_session
    from ..core.job_inspect import inspect_job as inspect

    try:
        with local_ops.read_workspace(db_path(), _workspace(ctx), exact=True) as (store, _):
            data = inspect(store, job_id, session=_job_session())
    except (ValueError, OSError, sqlite3.Error) as exc:
        raise ClickException(str(exc)) from exc
    if as_json:
        typer.echo(json.dumps(data, ensure_ascii=False))
        return
    typer.echo(f"Работа №{job_id} · {data['workspace']} · {data['status']}")
    typer.echo(f"Исполнитель: {data['executor_state']}. Причина прерывания неизвестна.")
    checkout = data["checkout"]
    typer.echo(f"Копия: {checkout['state']}. Изменения: {checkout.get('counts') or 'не установлены'}.")
    if checkout.get("operation"):
        typer.echo(f"Причина остановки проверки: {checkout['operation']}.")
    if data.get("recovery_hint"):
        typer.echo(data["recovery_hint"])
    typer.echo(f"Ресурсы: {data['resources']}. Доступность не проверялась.")
    labels = {"result": "Результат", "checks": "Проверки", "blocker": "Блокер", "next_action": "Далее"}
    for key, field in data["evidence"].items():
        refs = ", ".join(f"#{item['id']}" for item in field["items"])
        typer.echo(f"{labels[key]}: {field['state']} · {refs or 'нет записей'} · пропущено: {field['omitted']}")
    typer.echo("Актуальность тестов для текущего содержимого файлов не подтверждена.")
    typer.echo(f"Незавершённые операции: {data['pending']}. Следующая проверка: {data['next_check']}.")
    typer.echo("Осмотр не передаёт права. Для деталей журнала: job show --summary.")


def _check_owner(ctx):
    from .main import _owner_terminal

    if not _owner_terminal():
        raise typer.BadParameter("Нужен отдельный терминал владельца")
    return _workspace(ctx)


def _perform(workspace, fn, *args, apply, **kwargs):
    try:
        with local_ops.scoped_workspace(db_path(), workspace, write=False) as (store, _):
            preview = fn(store, *args, **kwargs)
        typer.echo(json.dumps(preview, ensure_ascii=False, indent=2))
        if not apply:
            return
        if not preview.get("preview_token"):
            raise typer.BadParameter("Нет подтверждаемого снимка")
        if not typer.confirm("Применить только показанное действие?"):
            raise typer.Abort()
        with local_ops.scoped_workspace(db_path(), workspace, write=True) as (store, _):
            result = fn(store, *args, **kwargs, apply=True, user_approved=True, preview_token=preview["preview_token"])
        typer.echo(json.dumps(result, ensure_ascii=False, indent=2))
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        raise ClickException(str(exc)) from exc


def recover_registration(ctx: typer.Context, job_id: int = typer.Argument(..., min=1),
                         lifecycle_token: str = typer.Option(..., "--lifecycle-token"),
                         writers_stopped: bool = typer.Option(False, "--writers-stopped"),
                         apply: bool = typer.Option(False, "--apply")):
    """Сверить бронь без старого чата. Файлы, ветки и назначение не изменятся."""
    from ..core.checkout_recovery import recover

    workspace = _check_owner(ctx)
    if apply and not writers_stopped:
        raise typer.BadParameter("Сначала остановите все записи и укажите --writers-stopped.")
    typer.echo("register — подтвердить принадлежность и записать копию; release_empty — снять пустую бронь.")
    _perform(workspace, recover, job_id, lifecycle_token=lifecycle_token, writers_stopped=writers_stopped, apply=apply)


def remove_closed_copy(ctx: typer.Context, job_id: int = typer.Argument(..., min=1),
                       resource_id: int = typer.Option(..., "--resource-id", min=1),
                       lifecycle_token: str = typer.Option(..., "--lifecycle-token"),
                       apply: bool = typer.Option(False, "--apply")):
    """Владелец: сверить копию закрытой работы и при --apply отдельно подтвердить её удаление."""
    from ..core import checkout_recovery, gitops
    workspace = _check_owner(ctx)
    try:
        with local_ops.scoped_workspace(db_path(), workspace, write=True) as (store, _):
            args = (store, job_id, resource_id, lifecycle_token)
            preview = checkout_recovery.remove_closed(*args)
            typer.echo(json.dumps(preview, ensure_ascii=False, indent=2))
            if not apply:
                return
            if not preview.get("preview_token") or not typer.confirm(
                f"{workspace} №{job_id}: потребители остановлены. Удалить показанную копию со всеми "
                "перечисленными потерями без бэкапа, сохранив ветку?", default=False
            ):
                raise typer.Abort()
            result = checkout_recovery.remove_closed(*args, preview_token=preview["preview_token"])
            typer.echo(json.dumps(result, ensure_ascii=False))
    except gitops.Blocked as exc:
        typer.echo(json.dumps(exc.to_dict(), ensure_ascii=False))
        raise typer.Exit(code=1) from exc
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        raise ClickException(str(exc)) from exc


def transfer(ctx: typer.Context, job_id: int = typer.Argument(..., min=1),
             lifecycle_token: str = typer.Option("", "--lifecycle-token"),
             client: str = typer.Option("opencode", "--client"),
             target: str = typer.Option("", "--target-session"),
             choose: bool = typer.Option(False, "--choose", help="Выбрать чат OpenCode и подтвердить назначение в терминале."),
             writers_stopped: bool = typer.Option(False, "--writers-stopped"),
             apply: bool = typer.Option(False, "--apply")):
    """Назначить работу чату. --choose также позволяет возобновить ранее назначенную работу."""
    from ..core.job_transfer import transfer as perform

    workspace = _check_owner(ctx)
    if choose:
        from .chat_transfer import choose as select_chat
        if apply or writers_stopped or target or lifecycle_token or client != "opencode":
            raise typer.BadParameter("--choose используется отдельно.")
        try:
            return select_chat(db_path(), workspace, job_id)
        except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
            raise ClickException(str(exc)) from exc
    if not lifecycle_token or not target:
        raise typer.BadParameter("Нужны --target-session и --lifecycle-token либо --choose.")
    session = job_access.session_key(client, target)
    if apply and not writers_stopped:
        raise typer.BadParameter("Подтвердите прекращение всех прежних записей через --writers-stopped")
    typer.echo(f"{workspace} · работа №{job_id} → {client} · {target}")
    _perform(workspace, perform, job_id, session=session, lifecycle_token=lifecycle_token,
             writers_stopped=writers_stopped, apply=apply)


def copy_changes(ctx: typer.Context, source_id: int = typer.Argument(..., min=1),
                 target_id: int = typer.Argument(..., min=1),
                 paths: list[str] = typer.Option(..., "--file"),
                 lifecycle_token: str = typer.Option(..., "--lifecycle-token", envvar="JWU_LIFECYCLE_TOKEN"),
                 target: str = typer.Option("", "--target-session", help="ID чата OpenCode, которому назначена цель."),
                 writers_stopped: bool = typer.Option(False, "--writers-stopped"),
                 apply: bool = typer.Option(False, "--apply")):
    """Скопировать только выбранные файлы в отдельную чистую копию работы."""
    from ..core.recovery_copy import copy_changes as perform
    from .main import _job_session

    workspace = _check_owner(ctx)
    if apply and not writers_stopped:
        raise typer.BadParameter("Сначала остановите запись в цель и подтвердите --writers-stopped")
    if not lifecycle_token:
        raise typer.BadParameter("Укажите исходное поколение целевой работы")
    session = job_access.session_key("opencode", target) if target else _job_session()
    typer.echo(f"{workspace} · работа №{source_id} → №{target_id}")
    with job_access.actor(session, lifecycle_token):
        _perform(workspace, perform, source_id, target_id, paths, session=session, apply=apply)
