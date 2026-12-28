"""CLI for explicitly requested external Claude Remote Control launches."""
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

import typer

from ...cli.parameters import ClickException
from . import ICONS, STATES, WorkerError, launch, list_workers, report, stop, stop_preview, summary

worker_app = typer.Typer(help="Внешние запуски Claude Code через Remote Control.")


@contextmanager
def _writer():
    from ...cli.main import _store

    try:
        with _store() as store:
            yield store
    except WorkerError as exc:
        raise ClickException(str(exc)) from exc


@worker_app.command("start")
def worker_start(name: str = typer.Argument(..., help="Имя по делу: «PROJ-1 · выгрузка», «Сборки · PR 12–14»."),
                 task_file: Optional[Path] = typer.Option(None, "--task-file", help="Файл с заданием (иначе --task)."),
                 task: str = typer.Option("", "--task", help="Задание текстом."),
                 cwd: Optional[Path] = typer.Option(None, "--cwd", help="Папка, где работать (по умолчанию текущая)."),
                 job: list[int] = typer.Option([], "--job", help="Работы воркера (можно несколько)."),
                 permission_mode: str = typer.Option("", "--permission-mode", help="Режим прав из настроек Claude."),
                 json_out: bool = typer.Option(False, "--json")) -> None:
    """Запустить внешний процесс Claude Code с заданием."""
    from ...cli.main import _emit_json

    text = task_file.read_text() if task_file else task
    with _writer() as store:
        info = launch(store, name, text, cwd=str(cwd or Path.cwd()), jobs=job, permission_mode=permission_mode)
    if json_out:
        _emit_json(info)
        return
    typer.echo(f"Воркер «{info['name']}» запущен" + (f" → {info['url']}" if info["url"] else " (ссылка ещё не готова — jwu worker list)"))


@worker_app.command("list")
def worker_list(json_out: bool = typer.Option(False, "--json")) -> None:
    """Внешние запуски и их состояние."""
    from ...cli.main import _emit_json, _read_store

    with _read_store() as store:
        items = list_workers(store)
    if json_out:
        _emit_json({"workers": items, "summary": summary(items)})
        return
    if not items:
        typer.echo("Воркеров нет.")
    for w in items:
        jobs = " ".join(f"#{j}" for j in w.get("jobs", []))
        typer.echo(f"{w['icon']} {w['name']}  {w['state_text']}" + (f" · {w['note']}" if w.get("note") else "")
                   + (f"  {w['ago']}" if w.get("ago") else ""))
        if jobs or w.get("url"):
            typer.echo(f"   {jobs}  {w.get('url', '')}".rstrip())


@worker_app.command("report")
def worker_report(state: str = typer.Argument(..., help="working | waiting | stuck | done"),
                  note: str = typer.Option("", "--note", "-n", help="Что сейчас, одна строка."),
                  name: str = typer.Option("", "--name", help="Имя воркера; по умолчанию JWU_SESSION_NAME."),
                  job: list[int] = typer.Option([], "--job", help="Добавить работу к своим.")) -> None:
    """Отчёт воркера о себе."""
    who = name or os.environ.get("JWU_SESSION_NAME", "")
    if not who:
        raise ClickException("Не знаю, какой это воркер: нет JWU_SESSION_NAME — передай --name.")
    with _writer() as store:
        info = report(store, who, state, note, jobs=job)
    typer.echo(f"{ICONS[info['state']]} {info['name']}: {STATES[info['state']]}"
               + (f" · {info['note']}" if info["note"] else ""))


@worker_app.command("stop")
def worker_stop(name: str = typer.Argument(...),
                force: bool = typer.Option(False, "--force", help="Остановить и с открытыми работами (уйдут в паузу)."),
                preview_token: str = typer.Option("", "--preview-token"),
                json_out: bool = typer.Option(False, "--json", help="Только показать превью."),
                yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Остановить воркер. С открытыми работами — только с --force."""
    from ...cli.main import _emit_json

    with _writer() as store:
        plan = stop_preview(store, name, force=force)
        if json_out:
            _emit_json(plan)
            return
        if not yes:
            if not typer.confirm(f"Остановить {plan['workspace']} · {name} ({plan['launch_id']})? "
                                 f"Работы на паузу при --force: {plan['jobs']}"):
                raise typer.Exit(code=1)
            preview_token = plan["preview_token"]
        res = stop(store, name, force=force, preview_token=preview_token)
    paused = res["paused_jobs"]
    typer.echo(f"Воркер «{name}» остановлен" + (f"; на паузе: {', '.join(f'#{j}' for j in paused)}" if paused else ""))
