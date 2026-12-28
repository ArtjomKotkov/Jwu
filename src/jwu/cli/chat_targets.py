"""Owner terminal only; no write tool is registered with MCP."""

import json
import sqlite3
from pathlib import Path

import typer

from ..core import chat_targets, config, local_ops


def register(workspace_app):
    workspace_app.command("chat-target")(chat_target)


def chat_target(
    component: Path = typer.Argument(..., help="Абсолютный component_path исходного компонента"),
    client: str = typer.Option(..., "--client"),
    server: str = typer.Option(..., "--server"),
    session: str = typer.Option("", "--session", help="Назначить точный ID чата"),
    clear: bool = typer.Option(False, "--clear", help="Снять назначение"),
):
    """Посмотреть, назначить или снять целевой чат компонента."""
    from .main import _WORKSPACE_ARG, _owner_terminal

    if not _owner_terminal():
        raise typer.BadParameter("Нужен отдельный терминал владельца")
    if session and clear:
        raise typer.BadParameter("Выберите --session или --clear")
    try:
        db = config.db_path()
        with local_ops.read_database(db) as store:
            preview = chat_targets.inspect_target(store, component, client=client, server=server)
            if _WORKSPACE_ARG and _WORKSPACE_ARG != preview.workspace:
                raise ValueError("Указанный workspace не совпадает с контуром компонента")
        typer.echo(json.dumps({"workspace": preview.workspace, "component": str(component),
                               "client": client, "server": server, "current": preview.session_id,
                               "requested": session or None}))
        if not session and not clear:
            return
        if clear and not preview.session_id:
            raise ValueError("Нет действующего назначения")
        question = "Снять назначение?" if clear else "Назначить показанный чат вместо прежнего?"
        if not typer.confirm(question, default=False):
            raise typer.Exit(code=1)
        chat_targets.save_target(db, preview, session or None)
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        typer.echo(f"Ошибка назначения: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    typer.echo("Назначение снято." if clear else "Назначение сохранено.")
