"""CLI (Typer). Каждая команда — тонкая обёртка над Service. Везде есть --json для Claude."""

from __future__ import annotations

import json
import os
import sys
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import click
import typer
from rich.console import Console, Group
from rich.markup import escape
from rich.table import Table

from .parameters import ClickException, UsageError, explicit_workspace
from ..core.bitbucket import BitbucketError, validate_basic_login
from ..core.github import GitHubError
from ..core import secrets
from ..core.gitpolicy import OPS as GIT_POLICY_OPS
from ..core.config import ConfigError, db_path, get_slot, load_config, save_config, set_slot, telegram_token
from ..core import notify
from ..core.dates import fmt_dt
from . import format_size as _size_human
from .chat_targets import register as register_chat_targets
from .recovery import register as register_recovery
from ..core import daemon, gitinfo, handoff, local_ops, memory
from ..core.maintenance import (
    AUTO_PRUNE_DAYS, ensure_db_available, run_daily_maintenance, run_daily_prune,
    warn_if_cloud_path,
)
from ..core.jira import JiraError
from ..core import models
from ..core.models import (
    JOB_RECORD_BADGES, JOB_RECORD_KINDS, LOCAL_FEATURE_BADGES, LOCAL_FEATURE_STATUSES,
    WORKSPACE_RULE_BADGES, WORKSPACE_RULE_KINDS,
    Delta, Issue, Job, LocalFeature, PR, Workspace,
)
from ..core.service import DashboardData, Service, dashboard_from_memory
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from ..core.store import Store
from ..core import workspaces

app = typer.Typer(
    add_completion=False,
    help="Jira + Bitbucket CLI с памятью, для интеграции с Claude Code.",
    no_args_is_help=True,
)
auth_app = typer.Typer(help="Проверка доступа.")
app.add_typer(auth_app, name="auth")
action_app = typer.Typer(help="Действия для Claude Code (контекст + промпт).")
app.add_typer(action_app, name="action")
job_app = typer.Typer(help="Работы (jobs): цикл работы над задачей, прогресс и связи с PR.")
app.add_typer(job_app, name="job")
register_recovery(job_app)
workspace_app = typer.Typer(
    help="Воркспейсы: контуры работы (папки + свои интеграции и данные)."
)
app.add_typer(workspace_app, name="workspace")
register_chat_targets(workspace_app)
db_app = typer.Typer(help="Файл БД: сколько занимает, чистка старых снапшотов, VACUUM.")
app.add_typer(db_app, name="db")
feature_app = typer.Typer(help="Локальные фичи: мини-трекер воркспейса, когда Jira нет.")
app.add_typer(feature_app, name="feature")
statusline_app = typer.Typer(
    help="Строка статуса Claude Code: воркспейс, работа, очередь, демон под строкой ввода.",
    invoke_without_command=True,
)
app.add_typer(statusline_app, name="statusline")
zephyr_app = typer.Typer(help="Zephyr Scale: тест-кейсы в Jira — чтение; запись только с подтверждением.")
app.add_typer(zephyr_app, name="zephyr")
guide_app = typer.Typer(
    help="Инструкции: полные пошаговые тексты (запуск стенда и т.п.), на которые ссылаются правила.",
    invoke_without_command=True,
)
app.add_typer(guide_app, name="guide")
issue_app = typer.Typer(
    help="Задачи: создание и связи (ВНЕШНЯЯ запись в Jira)."
)
app.add_typer(issue_app, name="issue")
rule_app = typer.Typer(
    help="Правила воркспейса: запреты, инструкции и общая инфа для агента."
)
app.add_typer(rule_app, name="rule")

console = Console()
err = Console(stderr=True)

# Значение глобального флага --workspace/-W: заполняется корневым колбэком ДО команды
# и читается фабриками _store()/_service(). Через параметр не пробросить — команд много.
_WORKSPACE_ARG: Optional[str] = None


@app.callback()
def _root(
    ctx: typer.Context,
    workspace: Optional[str] = typer.Option(
        None, "--workspace", "-W", envvar=workspaces.ENV_VAR,
        help="Воркспейс (slug или id). По умолчанию определяется по текущей папке.",
    ),
) -> None:
    """jwu — Jira + Bitbucket с памятью, разложенной по воркспейсам."""
    global _WORKSPACE_ARG
    _WORKSPACE_ARG = workspace
    from ..core.job_access import actor

    ctx.with_resource(actor(_job_session(), os.environ.get("JWU_LIFECYCLE_TOKEN", "")))


def _prepare_db() -> None:
    """Защита от iCloud-плейсхолдера + ежедневный локальный бэкап. Сообщения — в stderr
    (чтобы не ломать JSON на stdout). Бросает ConfigError, если БД выгружена из iCloud."""
    path = db_path()
    ensure_db_available(path)
    for msg in run_daily_maintenance(path):
        err.print(f"[dim]{msg}[/dim]")


def _open_store() -> Store:
    """Store без скоупа воркспейса — для команд про сами воркспейсы."""
    try:
        _prepare_db()
    except ConfigError as exc:
        err.print(f"[red]Ошибка БД:[/red] {exc}")
        raise typer.Exit(code=1)
    store = local_ops.open_database(db_path())
    # Чистка снапшотов — строго ПОСЛЕ бэкапа из _prepare_db (она необратима) и только
    # раз в день на разросшейся базе; на обычной молча возвращает пустой список.
    for msg in run_daily_prune(store, db_path()):
        err.print(f"[dim]{msg}[/dim]")
    return store


def _resolve_workspace(store: Store) -> Workspace:
    """Активный воркспейс для текущего вызова (или внятный отказ).

    Здесь же однократно доезжает legacy-конфиг: старый config.toml + секреты из keyring
    переносятся в воркспейс «Работа», чтобы обновление jwu не потребовало ручных действий.
    """
    _migrate_legacy_once(store)
    try:
        return workspaces.resolve_workspace(store, explicit=_WORKSPACE_ARG)
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)


def _migrate_legacy_once(store: Store) -> None:
    try:
        fields, moved = workspaces.migrate_legacy_config(store)
    except Exception as exc:  # noqa: BLE001 — недоступный keyring не должен ломать команду
        err.print(f"[yellow]⚠ не удалось перенести старый конфиг в БД: {exc}[/yellow]")
        return
    if fields or moved:
        err.print(f"[dim]Старый конфиг перенесён в воркспейс «work» "
                  f"(секретов: {moved}). Keyring не тронут.[/dim]")


def _service() -> Service:
    """Сервис активного воркспейса. Клиенты создаются только для его интеграций."""
    try:
        _prepare_db()
        with local_ops.open_database(db_path()) as probe:
            ws = _resolve_workspace(probe)
        return Service.for_workspace(ws)
    except ConfigError as exc:
        err.print(f"[red]Ошибка конфига:[/red] {exc}")
        raise typer.Exit(code=1)
    except (JiraError, BitbucketError, GitHubError) as exc:
        err.print(f"[red]Ошибка авторизации:[/red] {exc}")
        raise typer.Exit(code=1)


def _builds_service() -> Service:
    """Сервис для команд сборок: хостинг + CI, без зависимости от трекера задач."""
    try:
        _prepare_db()
        with local_ops.open_database(db_path()) as probe:
            ws = _resolve_workspace(probe)
        _require_prs(ws)
        return Service.builds_for_workspace(ws)
    except ConfigError as exc:
        err.print(f"[red]Ошибка конфига:[/red] {exc}")
        raise typer.Exit(code=1)
    except (JiraError, BitbucketError, GitHubError) as exc:
        err.print(f"[red]Ошибка авторизации:[/red] {exc}")
        raise typer.Exit(code=1)


def _require_tasks(svc: Service) -> None:
    """Отказать внятно, если команда требует трекер задач, а контур локальный."""
    if svc.tasks_client is not None:
        return
    slug = svc.workspace.slug if svc.workspace else "?"
    err.print(
        f"[red]В воркспейсе «{slug}» нет провайдера задач[/red] (контур локальный).\n"
        f"Подключить: [cyan]jwu workspace provider -W {slug} jira|github[/cyan]\n"
        f"Локальные фичи: [cyan]jwu feature list[/cyan]   ·   "
        f"работа без задачи: [cyan]jwu job start --title \"…\"[/cyan]"
    )
    svc.close()
    raise typer.Exit(code=1)


# Историческое имя: команды «требуют Jira» ровно в том смысле, что им нужен трекер задач.
_require_jira = _require_tasks


def _require_prs(ws: Workspace) -> None:
    """Отказать внятно, если команда требует PR, а брать их в воркспейсе неоткуда."""
    if ws.prs_enabled:
        return
    if ws.provider == "jira":
        hint = f"jwu -W {ws.slug} configure --bitbucket-user LOGIN --bitbucket-password '?' или --bitbucket-token …"
    else:
        hint = f"jwu workspace provider -W {ws.slug} github"
    err.print(
        f"[red]В воркспейсе «{ws.slug}» не подключён хостинг репозиториев[/red] "
        f"(провайдер: {ws.provider_label}).\nПодключить: [cyan]{hint}[/cyan]"
    )
    raise typer.Exit(code=1)


def _service_with_jira() -> Service:
    """Сервис для команд, которым обязателен трекер задач."""
    svc = _service()
    _require_tasks(svc)
    return svc


def _service_with_prs() -> Service:
    """Сервис для команд, которым обязателен хостинг репозиториев (PR)."""
    svc = _service()
    if svc.pr_client is None:
        ws = svc.workspace
        svc.close()
        _require_prs(ws or Workspace(slug="?"))
    return svc


@contextmanager
def _read_store():
    try:
        with local_ops.read_workspace(db_path(), _WORKSPACE_ARG) as (store, _):
            yield store
    except (ConfigError, workspaces.WorkspaceError, ValueError) as exc:
        err.print(str(exc), markup=False)
        raise typer.Exit(code=1)


def _store() -> Store:
    """Только память — без токенов/сети (для note/notes/changes), в скоупе воркспейса."""
    store = _open_store()
    local_ops.select_workspace(store, _resolve_workspace(store).id)
    return store


def _emit_json(payload: object) -> None:
    typer.echo(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


_ATTACH_ICON = {"image": "🖼", "log": "📄", "doc": "📕", "archive": "🗜", "video": "🎬", "other": "📎"}
_ATTACH_RU = {"image": "изображения", "log": "логи/текст", "doc": "документы",
              "archive": "архивы", "video": "видео", "other": "прочие"}


def _attach_counts(attachments: list) -> dict[str, int]:
    """Сводка количества вложений по видам (image/log/doc/archive/video/other)."""
    counts: dict[str, int] = {}
    for a in attachments:
        counts[a.kind] = counts.get(a.kind, 0) + 1
    return counts


def _render_attachments(attachments: list) -> None:
    """Секция «Вложения» в выводе jwu task / jwu attachments."""
    if not attachments:
        return
    counts = _attach_counts(attachments)
    summary = ", ".join(f"{_ATTACH_RU.get(k, k)}: {n}" for k, n in sorted(counts.items()))
    console.print(f"\n[bold]Вложения ({len(attachments)})[/bold]  [dim]{summary}[/dim]")
    for a in attachments:
        icon = _ATTACH_ICON.get(a.kind, "📎")
        refs = getattr(a, "referenced_by", None) or []
        where = ""
        if refs:
            spots = ["описание" if r == "description" else f"коммент #{r}" for r in refs]
            where = f" [dim]· вставлено в: {', '.join(spots)}[/dim]"
        console.print(f"  {icon} {a.filename} [dim]{_size_human(a.size)} · {a.kind}"
                      f" · {a.author} · {fmt_dt(a.created)}[/dim]{where}")


_BUILD_ICON = {"SUCCESSFUL": "[green]✅[/green]", "FAILED": "[red]❌[/red]",
               "INPROGRESS": "[yellow]🔄[/yellow]"}


def _build_icon(state: str) -> str:
    return _BUILD_ICON.get(state, "[dim]•[/dim]")


def _render_builds(builds: list, autotests=None) -> None:
    """Секция «Сборки» в выводе jwu pr / jwu builds: статусы CI по head-коммиту и автотесты."""
    if autotests is not None and autotests.state != "unknown":
        link = f"  [dim]{autotests.url}[/dim]" if autotests.url else ""
        console.print(f"\n[bold]Автотесты:[/bold] {autotests.summary()}{link}", highlight=False)
    if not builds:
        return
    console.print(f"\n[bold]Сборки ({len(builds)})[/bold]")
    for b in builds:
        desc = f" [dim]{b.description}[/dim]" if b.description else ""
        other = " [dim](не тесты)[/dim]" if b.kind == "other" else ""
        console.print(f"  {_build_icon(b.state)} {b.name or b.key}{other}{desc}")
        if b.url:
            console.print(f"      [dim]{b.url}[/dim]")


# --------------------------------------------------------------------------- #
# auth
# --------------------------------------------------------------------------- #


@auth_app.command("check")
def auth_check(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Проверить доступы контура (какие именно — зависит от его провайдера)."""
    with _service() as svc:
        result = svc.auth_check()
    if json_out:
        _emit_json(result)
        # Jenkins опционален и на вердикт не влияет: сборки видны и без него.
        required = [r for name, r in result.items() if name != "jenkins"]
        raise typer.Exit(code=0 if all(r["ok"] for r in required) else 1)
    if not result:
        console.print("[dim]Локальный контур: внешних доступов нет — проверять нечего.[/dim]")
        raise typer.Exit(code=0)
    ok = True
    # Jenkins опционален — печатаем, если настроен, но на код выхода не влияет. Confluence и
    # Zephyr — только если настроены в контуре, и тогда их сбой — сбой проверки.
    for name in ("jira", "support", "bitbucket", "github", "jenkins", "confluence", "zephyr"):
        r = result.get(name)
        if r is None:
            continue
        if r["ok"]:
            extra = f" ({r.get('name')})" if r.get("name") else ""
            console.print(f"[green]✓[/green] {name}{extra}")
        else:
            if name != "jenkins":
                ok = False
            console.print(f"[red]✗[/red] {name}: {r.get('error')}")
    raise typer.Exit(code=0 if ok else 1)


def _prompt_default(label: str, current: str, *, secret: bool = False) -> str:
    """Спросить значение с дефолтом из текущего. Для секретов ввод скрыт.
    Пустой ввод => оставить текущее (для секрета — не менять)."""
    if secret:
        shown = "задан" if current else "не задан"
        return typer.prompt(f"{label} ({shown}, Enter — оставить)",
                            default="", hide_input=True, show_default=False)
    return typer.prompt(label, default=current)


configure_app = typer.Typer(
    invoke_without_command=True,
    help="Настройка jwu: хосты/логины в config.toml, секреты в keyring. "
         "Без подкоманды — интерактивный визард. export/import — перенос между машинами.",
)
app.add_typer(configure_app, name="configure")


def _enable_configured_integrations(store: Store, ws: Workspace, cfg) -> None:
    """Включить то, что пользователь реально настроил, — в рамках провайдера контура.

    Признак «настроил» — непустой секрет плюс хост, отличный от заглушки в дефолтах
    Config (jira.example.com/git.example.com): иначе `jwu configure` без единого флага
    включал бы интеграции всем подряд. Провайдера здесь НЕ переключаем: это осознанный
    выбор (`jwu workspace provider`), а не побочный эффект того, что ввели токен.
    """
    from ..core.config import BitbucketConfig, JiraConfig

    stored = local_ops.configured_slots(store, ws.id)
    if ws.provider != "jira":
        return
    updates: dict[str, bool] = {}
    bb_slot = "bitbucket.password" if cfg.bitbucket.username else "bitbucket.token"
    bb_ready = (cfg.bitbucket.base_url and cfg.bitbucket.base_url != BitbucketConfig().base_url
                and stored.get(bb_slot))
    if bb_ready and not ws.bitbucket_enabled:
        updates["bitbucket_enabled"] = True
    jira_ready = (cfg.jira.base_url and cfg.jira.base_url != JiraConfig().base_url
                  and (stored.get("jira.token") or stored.get("jira.password")))
    if updates:
        local_ops.update_workspace(store, ws.id, **updates)
        console.print(f"[green]Подключено к воркспейсу «{ws.label}»:[/green] Bitbucket")
    elif jira_ready and not bb_ready:
        console.print("[dim]Bitbucket не настроен — вкладки PR останутся пустыми.[/dim]")


def _enable_provider_if_configured(store: Store, ws: Workspace, cfg) -> Workspace:
    """Поднять провайдера у ЛОКАЛЬНОГО контура, если для него завезли креды.

    Локальный контур — это «ещё не выбрали»; если человек в нём настроил GitHub или Jira,
    молчать и оставлять контур локальным было бы издевательством. У контура с уже
    выбранным провайдером ничего не меняем.
    """
    from ..core.config import JiraConfig

    if ws.provider != "local":
        return ws
    stored = local_ops.configured_slots(store, ws.id)
    if cfg.github.owner and stored.get("github.token"):
        provider = "github"
    elif (cfg.jira.base_url and cfg.jira.base_url != JiraConfig().base_url
          and (stored.get("jira.token") or stored.get("jira.password"))):
        provider = "jira"
    else:
        return ws
    updated = workspaces.set_provider(store, ws, provider)
    console.print(f"[green]Провайдер воркспейса «{ws.label}»:[/green] {updated.provider_label}")
    return updated


def _auth_check_report() -> None:
    """Проверить связь по текущему конфигу и напечатать ✓/✗ по системам провайдера."""
    try:
        with _open_store() as store:
            ws = _resolve_workspace(store)
        if ws.provider == "local":
            return  # локальному контуру проверять нечего
        with Service.for_workspace(ws) as svc:
            res = svc.auth_check()
        for name in ("jira", "support", "bitbucket", "github", "jenkins", "confluence", "zephyr"):
            r = res.get(name)
            if r is None:
                continue
            mark = "[green]✓[/green]" if r["ok"] else "[red]✗[/red]"
            extra = f" {r.get('error')}" if not r["ok"] else (
                f" ({r.get('name')})" if r.get("name") else "")
            console.print(f"{mark} {name}{extra}")
    except Exception as exc:  # noqa: BLE001
        err.print(f"[yellow]Проверка связи не удалась:[/yellow] {exc}")


@configure_app.callback(invoke_without_command=True)
def configure_main(
    ctx: typer.Context,
    non_interactive: bool = typer.Option(False, "--non-interactive",
        help="Не спрашивать; брать значения только из флагов."),
    jira_host: Optional[str] = typer.Option(None, "--jira-host"),
    jira_user: Optional[str] = typer.Option(None, "--jira-user"),
    jira_project: Optional[str] = typer.Option(None, "--jira-project"),
    jira_token_opt: Optional[str] = typer.Option(None, "--jira-token"),
    jira_password: Optional[str] = typer.Option(None, "--jira-password",
        help="Пароль сессионного логина Jira: «-» — прочитать из stdin, «?» — спросить скрыто; значением пароль НЕ передаётся (виден в ps и истории). Без флага — из переменной JIRA_PASSWORD."),
    gate_user: Optional[str] = typer.Option(None, "--gate-user",
        help="Логин nginx Basic-гейта перед Jira (если есть)."),
    gate_password: Optional[str] = typer.Option(None, "--gate-password",
        help="Пароль nginx-гейта Jira: «-» — прочитать из stdin, «?» — спросить скрыто; значением пароль НЕ передаётся (виден в ps и истории). Без флага — из переменной JIRA_GATE_PASSWORD."),
    support_host: Optional[str] = typer.Option(None, "--support-host",
        help="Хост второго Jira-инстанса Support (Enter/пусто — без Support)."),
    support_project: Optional[str] = typer.Option(None, "--support-project",
        help="Префикс ключей Support (напр. Support)."),
    support_user: Optional[str] = typer.Option(None, "--support-user"),
    support_token_opt: Optional[str] = typer.Option(None, "--support-token"),
    support_password: Optional[str] = typer.Option(None, "--support-password",
        help="Пароль сессионного логина Support: «-» — прочитать из stdin, «?» — спросить скрыто; значением пароль НЕ передаётся (виден в ps и истории). Без флага — из переменной SUPPORT_PASSWORD."),
    support_gate_password: Optional[str] = typer.Option(None, "--support-gate-password",
        help="Пароль nginx-гейта Support: «-» — прочитать из stdin, «?» — спросить скрыто; значением пароль НЕ передаётся (виден в ps и истории). Без флага — из переменной SUPPORT_GATE_PASSWORD."),
    support_gate_user: Optional[str] = typer.Option(None, "--support-gate-user"),
    bitbucket_host: Optional[str] = typer.Option(None, "--bitbucket-host"),
    bitbucket_project: Optional[str] = typer.Option(None, "--bitbucket-project"),
    bitbucket_repo: Optional[str] = typer.Option(None, "--bitbucket-repo"),
    bitbucket_token_opt: Optional[str] = typer.Option(None, "--bitbucket-token"),
    bitbucket_user: Optional[str] = typer.Option(None, "--bitbucket-user",
        help="Логин Bitbucket (Basic по HTTPS); пустая строка — вернуться к PAT."),
    bitbucket_password: Optional[str] = typer.Option(None, "--bitbucket-password",
        help="Пароль Bitbucket: '?' — скрытый ввод, '-' — stdin. Не передавай пароль аргументом."),
    github_owner: Optional[str] = typer.Option(None, "--github-owner",
        help="Организация или пользователь GitHub, чьи репозитории ведём."),
    github_repos: Optional[str] = typer.Option(None, "--github-repos",
        help="Репозитории через запятую (пусто — все репозитории owner'а)."),
    github_user: Optional[str] = typer.Option(None, "--github-user",
        help="Мой логин на GitHub (пусто — узнаем сами)."),
    github_token_opt: Optional[str] = typer.Option(None, "--github-token",
        help="PAT GitHub (classic со scope repo — покрывает Issues, PR и Actions)."),
    github_api: Optional[str] = typer.Option(None, "--github-api",
        help="API-хост для GitHub Enterprise (напр. https://ghe.example.com/api/v3)."),
    github_web: Optional[str] = typer.Option(None, "--github-web",
        help="Веб-хост GitHub Enterprise (напр. https://ghe.example.com)."),
    jenkins_host: Optional[str] = typer.Option(None, "--jenkins-host"),
    jenkins_user: Optional[str] = typer.Option(None, "--jenkins-user"),
    jenkins_token_opt: Optional[str] = typer.Option(None, "--jenkins-token",
        help="API-токен Jenkins (профиль → Security → API Token)."),
    telegram_chat: Optional[str] = typer.Option(None, "--telegram-chat",
        help="chat_id Telegram для уведомлений после синка (пусто — выключить)."),
    telegram_token_opt: Optional[str] = typer.Option(None, "--telegram-token",
        help="Токен бота Telegram (от @BotFather)."),
    telegram_backup_opt: Optional[str] = typer.Option(None, "--telegram-backup-token",
        help="Токен резервного бота: основной не отвечает — уведомления и кнопки идут через него "
             "(тот же chat_id; резервному боту один раз напиши /start). Пусто — убрать резерв."),
    db_path_opt: Optional[str] = typer.Option(None, "--db-path"),
    force: bool = typer.Option(False, "--force",
        help="Разрешить путь до БД в облачной папке (iCloud/Dropbox) — там токены уедут в облако."),
) -> None:
    """Визард настройки (когда вызвано без подкоманды export/import)."""
    if ctx.invoked_subcommand is not None:
        return  # вызвана подкоманда (export/import) — визард не запускаем
    if db_path_opt and not force:
        cloud = warn_if_cloud_path(Path(db_path_opt).expanduser())
        if cloud:
            err.print(f"[red]Отказ:[/red] {cloud[0]}\nЕсли всё равно надо — добавь --force.")
            raise typer.Exit(code=1)

    # За основу берём УЖЕ СОХРАНЁННЫЙ конфиг воркспейса, а не глобальный config.toml:
    # ниже он целиком перезаписывается, поэтому запуск с одним флагом (скажем, только
    # --github-token) иначе обнулял бы все остальные поля контура. Заодно интерактивный
    # визард показывает в дефолтах то, что реально настроено здесь.
    # Что спрашивать, диктует провайдер контура: у GitHub-контура вопросов про Jira,
    # Bitbucket и Jenkins просто не существует.
    with _open_store() as probe:
        ws0 = _resolve_workspace(probe)
        provider = ws0.provider
        cfg = workspaces.config_for_workspace(probe, ws0)
        previous_bb = (cfg.bitbucket.base_url, cfg.bitbucket.username)
        has_bb_password = bool(cfg.bitbucket.username and get_slot(cfg, "bitbucket.password"))
    if bitbucket_token_opt and (bitbucket_user or bitbucket_password is not None):
        raise typer.BadParameter("Выбери для Bitbucket либо PAT, либо логин и пароль")
    if bitbucket_token_opt:
        bitbucket_user = ""
    if bitbucket_password is not None:
        bitbucket_password = _password_opt("--bitbucket-password", bitbucket_password,
                                           "BITBUCKET_PASSWORD", non_interactive)
        if not bitbucket_password:
            raise typer.BadParameter("Пароль Bitbucket не должен быть пустым")
    # Пароли — не значением аргумента: «-» (stdin), «?» (скрытый ввод) или переменная окружения.
    jira_password = _password_opt("--jira-password", jira_password, "JIRA_PASSWORD", non_interactive)
    gate_password = _password_opt("--gate-password", gate_password, "JIRA_GATE_PASSWORD", non_interactive)
    support_password = _password_opt("--support-password", support_password, "SUPPORT_PASSWORD", non_interactive)
    support_gate_password = _password_opt("--support-gate-password", support_gate_password,
                                        "SUPPORT_GATE_PASSWORD", non_interactive)
    if not non_interactive and provider == "local":
        provider = _prompt_default(
            "Провайдер задач и PR (local / jira / github)", provider
        ).strip().lower()
        if provider not in ("local", "jira", "github"):
            err.print(f"[red]Неизвестный провайдер: {provider}[/red]")
            raise typer.Exit(code=1)

    if non_interactive:
        if jira_host is not None: cfg.jira.base_url = jira_host.rstrip("/")
        if jira_user is not None: cfg.jira.username = jira_user
        if jira_project is not None: cfg.jira.project = jira_project
        if bitbucket_host is not None: cfg.bitbucket.base_url = bitbucket_host.rstrip("/")
        if bitbucket_user is not None: cfg.bitbucket.username = bitbucket_user.strip()
        if bitbucket_project is not None: cfg.bitbucket.project = bitbucket_project
        if bitbucket_repo is not None: cfg.bitbucket.repo = bitbucket_repo
        if jenkins_host is not None: cfg.jenkins.base_url = jenkins_host.rstrip("/")
        if jenkins_user is not None: cfg.jenkins.username = jenkins_user
        if gate_user is not None: cfg.jira.proxy_basic_user = gate_user
        if support_host is not None: cfg.support.base_url = support_host.rstrip("/")
        if support_project is not None: cfg.support.project = support_project
        if support_user is not None: cfg.support.username = support_user
        # логин гейта Support: явный --support-gate-user, иначе тот же, что у Jira-гейта
        if support_gate_user is not None: cfg.support.proxy_basic_user = support_gate_user
        elif gate_user is not None and not cfg.support.proxy_basic_user:
            cfg.support.proxy_basic_user = gate_user
        if github_owner is not None: cfg.github.owner = github_owner
        if github_repos is not None: cfg.github.repos = github_repos
        if github_user is not None: cfg.github.username = github_user
        if github_api is not None: cfg.github.api_url = github_api.rstrip("/")
        if github_web is not None: cfg.github.web_url = github_web.rstrip("/")
        if db_path_opt is not None: cfg.storage.db_path = db_path_opt
        if telegram_chat is not None: cfg.telegram.chat_id = telegram_chat.strip()
        new_secrets = {
            "telegram.token": telegram_token_opt,
            "telegram.backup_token": telegram_backup_opt,
            "jira.token": jira_token_opt,
            "jira.password": jira_password,
            "jira.gate_password": gate_password,
            "support.token": support_token_opt,
            "support.password": support_password,
            "support.gate_password": support_gate_password,
            "bitbucket.token": bitbucket_token_opt,
            "bitbucket.password": bitbucket_password,
            "github.token": github_token_opt,
            "jenkins.token": jenkins_token_opt,
        }
    elif provider == "github":
        cfg.github.owner = github_owner or _prompt_default(
            "GitHub owner (организация или пользователь)", cfg.github.owner)
        cfg.github.repos = github_repos if github_repos is not None else _prompt_default(
            "Репозитории через запятую (Enter — все)", cfg.github.repos)
        cfg.github.username = github_user if github_user is not None else _prompt_default(
            "Мой логин на GitHub (Enter — узнаем сами)", cfg.github.username)
        gtok = github_token_opt if github_token_opt is not None else _prompt_default(
            "GitHub PAT-токен", "", secret=True)
        # GitHub Enterprise: спрашиваем, только если человек сам поменял хост
        cfg.github.api_url = (github_api or _prompt_default(
            "API-хост GitHub", cfg.github.api_url)).rstrip("/")
        cfg.github.web_url = (github_web or _prompt_default(
            "Веб-хост GitHub", cfg.github.web_url)).rstrip("/")
        cur_db = cfg.storage.db_path or str(db_path(cfg))
        cfg.storage.db_path = db_path_opt or _prompt_default("Путь до БД", cur_db)
        tg_tok = _prompt_telegram(cfg, telegram_chat, telegram_token_opt)
        new_secrets = {"github.token": gtok, "telegram.token": tg_tok}
    elif provider == "local":
        cur_db = cfg.storage.db_path or str(db_path(cfg))
        cfg.storage.db_path = db_path_opt or _prompt_default("Путь до БД", cur_db)
        new_secrets = {}
        console.print("[dim]Локальный контур: внешних доступов не требуется. "
                      "Задачи ведутся фичами (jwu feature add).[/dim]")
    else:
        cfg.jira.base_url = (jira_host or _prompt_default("Jira host", cfg.jira.base_url)).rstrip("/")
        cfg.jira.username = jira_user or _prompt_default("Jira username", cfg.jira.username)
        cfg.jira.project = jira_project or _prompt_default("Jira project", cfg.jira.project)
        jtok = jira_token_opt if jira_token_opt is not None else _prompt_default(
            "Jira PAT-токен", "", secret=True)
        jpw = jira_password if jira_password is not None else _prompt_default(
            "Jira пароль (сессия)", "", secret=True)
        # nginx Basic-гейт перед Jira (опционально): логин в config, пароль в keyring
        cfg.jira.proxy_basic_user = gate_user or _prompt_default(
            "Логин nginx-гейта (Enter — без гейта)", cfg.jira.proxy_basic_user)
        gpw = gate_password if gate_password is not None else (
            _prompt_default("Пароль nginx-гейта", "", secret=True)
            if cfg.jira.proxy_basic_user else "")
        # Support — второй Jira-инстанс (опционально). Enter на хосте — пропустить целиком.
        cfg.support.base_url = (support_host or _prompt_default(
            "Support host (Enter — без Support)", cfg.support.base_url)).rstrip("/")
        if cfg.support.base_url:
            cfg.support.project = support_project or _prompt_default(
                "Support project (префикс ключей)", cfg.support.project or "SUP")
            cfg.support.username = support_user or _prompt_default(
                "Support username", cfg.support.username or cfg.jira.username)
            sdtok = support_token_opt if support_token_opt is not None else _prompt_default(
                "Support PAT-токен", "", secret=True)
            sdpw = support_password if support_password is not None else _prompt_default(
                "Support пароль (сессия)", "", secret=True)
            cfg.support.proxy_basic_user = support_gate_user or _prompt_default(
                "Логин nginx-гейта Support (Enter — как у Jira/без гейта)",
                cfg.support.proxy_basic_user or cfg.jira.proxy_basic_user)
            sdgpw = support_gate_password if support_gate_password is not None else (
                _prompt_default("Пароль nginx-гейта Support", "", secret=True)
                if cfg.support.proxy_basic_user else "")
        else:
            sdtok = sdpw = sdgpw = ""
        cfg.bitbucket.base_url = (bitbucket_host or _prompt_default(
            "Bitbucket host", cfg.bitbucket.base_url)).rstrip("/")
        cfg.bitbucket.project = bitbucket_project or _prompt_default(
            "Bitbucket project", cfg.bitbucket.project)
        cfg.bitbucket.repo = bitbucket_repo or _prompt_default(
            "Bitbucket repo", cfg.bitbucket.repo)
        if bitbucket_user is None:
            bitbucket_user = _prompt_default("Bitbucket логин (для PAT введи -)", cfg.bitbucket.username or "-")
        cfg.bitbucket.username = "" if bitbucket_user == "-" else bitbucket_user.strip()
        btok = bitbucket_token_opt
        if cfg.bitbucket.username:
            if bitbucket_password is None:
                bitbucket_password = _prompt_default("Bitbucket пароль (Basic по HTTPS)",
                                                     "*" if has_bb_password else "", secret=True)
        elif btok is None:
            btok = _prompt_default("Bitbucket PAT-токен", "", secret=True)
        # Jenkins опционален (детализация причин падения сборок). Enter — пропустить.
        cfg.jenkins.base_url = (jenkins_host or _prompt_default(
            "Jenkins host (Enter — без Jenkins)", cfg.jenkins.base_url)).rstrip("/")
        cfg.jenkins.username = jenkins_user or _prompt_default(
            "Jenkins username", cfg.jenkins.username)
        ktok = jenkins_token_opt if jenkins_token_opt is not None else (
            _prompt_default("Jenkins API-токен", "", secret=True)
            if cfg.jenkins.username else "")
        cur_db = cfg.storage.db_path or str(db_path(cfg))
        cfg.storage.db_path = db_path_opt or _prompt_default("Путь до БД", cur_db)
        tg_tok = _prompt_telegram(cfg, telegram_chat, telegram_token_opt)
        new_secrets = {
            "telegram.token": tg_tok,
            "jira.token": jtok,
            "jira.password": jpw,
            "jira.gate_password": gpw,
            "support.token": sdtok,
            "support.password": sdpw,
            "support.gate_password": sdgpw,
            "bitbucket.token": btok,
            "bitbucket.password": bitbucket_password,
            "jenkins.token": ktok,
        }

    if new_secrets.get("bitbucket.password") and not cfg.bitbucket.username:
        raise typer.BadParameter("Для пароля Bitbucket нужен --bitbucket-user")
    if cfg.bitbucket.username:
        try:
            validate_basic_login(cfg.bitbucket.base_url, cfg.bitbucket.username)
        except BitbucketError as exc:
            raise typer.BadParameter(str(exc)) from None
        unchanged = previous_bb == (cfg.bitbucket.base_url, cfg.bitbucket.username)
        if not new_secrets.get("bitbucket.password") and not (unchanged and has_bb_password):
            raise typer.BadParameter("Укажи пароль Bitbucket для этого хоста и логина: --bitbucket-password '?'")

    # Путь до БД — единственное, что остаётся глобальным: БД надо найти ДО того,
    # как известен воркспейс (в ней же лежат конфиги воркспейсов).
    global_cfg = load_config()
    if cfg.storage.db_path != global_cfg.storage.db_path:
        global_cfg.storage.db_path = cfg.storage.db_path
        save_config(global_cfg)

    with _open_store() as store:
        ws = _resolve_workspace(store)
        # cfg приехал из ПРЕДЫДУЩЕГО соединения (см. начало функции) — источник секретов
        # в нём смотрит в уже закрытый Store; перевешиваем на живое.
        cfg.secrets = secrets.DbSecrets(store, ws.id)
        workspaces.save_workspace_config(store, ws, cfg)
        saved = 0
        for slot, value in new_secrets.items():
            if value:  # пусто/None => не трогаем, старое значение остаётся
                set_slot(cfg, slot, value)
                saved += 1
        ws = _enable_provider_if_configured(store, ws, cfg)
        _enable_configured_integrations(store, ws, cfg)
        for warn in warn_if_cloud_path(db_path()):
            err.print(f"[yellow]⚠ {warn}[/yellow]")

    console.print(f"[green]Конфиг воркспейса «{ws.label}» сохранён[/green] "
                  f"(секретов записано: {saved})")
    _auth_check_report()


@configure_app.command("export")
def configure_export(
    path: str = typer.Argument(..., help="Куда записать бандл (.toml)."),
) -> None:
    """Выгрузить настройки воркспейса + СЕКРЕТЫ в файл (плайнтекст — храните безопасно)."""
    from ..core.config import export_bundle

    with _open_store() as store:
        ws = _resolve_workspace(store)
        cfg = workspaces.config_for_workspace(store, ws)
        n = export_bundle(cfg, Path(path))
    console.print(f"[green]Бандл записан[/green]: {path}  "
                  f"(воркспейс «{ws.label}», секретов: {n})")
    err.print("[yellow]Внимание:[/yellow] файл содержит пароли в открытом виде — "
              "не коммить и храни безопасно.")


@configure_app.command("import")
def configure_import(
    path: str = typer.Argument(..., help="Файл бандла (.toml) из `configure export`."),
) -> None:
    """Применить бандл к активному воркспейсу: настройки и секреты, затем проверить связь."""
    from ..core.config import read_bundle

    try:
        cfg, values = read_bundle(Path(path))
    except ConfigError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    with _open_store() as store:
        ws = _resolve_workspace(store)
        cfg.secrets = secrets.DbSecrets(store, ws.id)
        workspaces.save_workspace_config(store, ws, cfg)
        for slot, value in values.items():
            set_slot(cfg, slot, value)
        _enable_configured_integrations(store, ws, cfg)

    console.print(f"[green]Импортировано[/green] в воркспейс «{ws.label}»: "
                  f"настройки + секретов {len(values)}")
    _auth_check_report()


def _install_client(target, *, preview, remove_retired, **options):
    from ..core import addons
    from ..skills_install import prepare

    try:
        for addon in (() if options.get("core_only") else addons.load()):
            if addon.state in (addons.BROKEN, addons.BLOCKED):
                typer.echo(f"Пропущен аддон {addon.name}: {addons.STATE_RU[addon.state]}. Проверьте jwu doctor.", err=True)
        plan, retired = prepare(target, **options)
        for notice in plan.notices:
            typer.echo(notice)
        changes, obsolete = plan.changes(), retired.changes()
        for item in changes:
            typer.echo(f"{item.action} ({item.source}): {item.path}")
        if not changes:
            typer.echo("Комплект Jwu без изменений.")
        if obsolete:
            typer.echo("Устаревшие файлы (отдельное подтверждение с --remove-retired):")
            for item in obsolete:
                typer.echo(f"  {item.path}")
        if preview:
            return
        if any(item.before[0] is not None for item in changes):
            if not typer.confirm("Точно заменить перечисленные файлы Jwu? Старые версии будут в бэкапе. "
                                 "Автоматической отмены нет.", default=False):
                raise typer.Exit(1)
        if changes:
            backup = plan.apply(confirmed=True)
            if backup:
                typer.echo(f"Резервная копия: {backup}")
            typer.echo(f"Готово. Установлено файлов: {len(changes)}.")
        if obsolete and remove_retired and typer.confirm(
                "Удалить только перечисленные устаревшие SKILL.md с бэкапом?", default=False):
            typer.echo(f"Резервная копия: {retired.apply(confirmed=True)}")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        typer.echo(f"Установка остановлена: {exc}", err=True)
        raise typer.Exit(1) from exc


@app.command("install")
def install(
    target: str = typer.Option(..., "--for",
                               click_type=click.Choice(["claude", "cursor", "codex", "opencode", "both", "all"]),
                               help="Выберите клиент, например jwu install --for opencode. "
                                    "both — Claude Code и Cursor, all — все четыре клиента."),
    preview: bool = typer.Option(False, "--preview", help="Показать список без записи."),
    remove_retired: bool = typer.Option(False, "--remove-retired", help="Отдельно предложить удаление устаревших SKILL.md."),
    skip_mcp: bool = typer.Option(False, "--skip-mcp", help="Не регистрировать MCP-сервер jwu."),
    dashboard: bool = typer.Option(False, "--dashboard", help="OpenCode: подготовить серверный плагин и клиент Dashboard."),
    goal: bool = typer.Option(False, "--goal", help="OpenCode: установить плагин согласования цели Build."),
    local_progress: bool = typer.Option(False, "--local-progress", help="OpenCode: разрешить первичное ведение согласованных шагов Build без формы MCP."),
    replace_custom: bool = typer.Option(False, "--replace-custom", help="OpenCode: включить изменённые вручную файлы в список замен с бэкапом."),
    core_only: bool = typer.Option(False, "--core-only", help="OpenCode: установить только общий комплект, не подключая файлы аддонов."),
    git_guard: bool = typer.Option(True, "--git-guard/--no-git-guard",
                                   help="Хук Claude Code: для команд Git используйте jwu_git."),
) -> None:
    """Поставить скиллы, субагентов и MCP-сервер jwu в выбранный клиент."""
    _install_client(target, preview=preview, remove_retired=remove_retired,
                    skip_mcp=skip_mcp, git_guard=git_guard, dashboard=dashboard, goal=goal,
                    local_progress=local_progress, replace_custom=replace_custom, core_only=core_only)


@app.command("install-claude-skills")
def install_claude_skills(
    dest: Optional[str] = typer.Option(
        None, "--dest", help="Каталог скиллов (по умолчанию ~/.claude/skills)."),
    agents_dest: Optional[str] = typer.Option(
        None, "--agents-dest", help="Каталог субагентов (по умолчанию ~/.claude/agents)."),
    skip_agents: bool = typer.Option(
        False, "--skip-agents", help="Не ставить забандленных субагентов."),
) -> None:
    """Развернуть скиллы и агентов Claude Code, подтвердив замену после просмотра."""
    _install_client("claude", preview=False, remove_retired=False, skip_mcp=True,
                    dest=Path(dest).expanduser() if dest else None,
                    agents_dest=Path(agents_dest).expanduser() if agents_dest else None,
                    skip_agents=skip_agents)


# --------------------------------------------------------------------------- #
# tasks / task
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Воркспейсы
# --------------------------------------------------------------------------- #


def _ws_json(store: Store, ws: Workspace) -> dict:
    """Воркспейс для --json. Счётчики считаются в его же скоупе (store переключается)."""
    local_ops.select_workspace(store, ws.id)
    return {
        **local_ops.workspace_summary(store, ws),
        "archived": ws.archived,
        # Тот же контекст и в той же форме, что отдаёт MCP: скиллы ходят сюда фолбэком,
        # когда MCP-сервера нет, и видеть они должны ровно то же самое.
        **local_ops.context(store),
        "created_at": ws.created_at,
        "updated_at": ws.updated_at,
    }


def _yes_no(flag: bool) -> str:
    return "[green]да[/green]" if flag else "[dim]нет[/dim]"


def _provider_cell(ws: Workspace) -> str:
    """Провайдер контура в таблицах: у Jira отдельно отмечаем, есть ли Bitbucket."""
    if ws.provider == "local":
        return "[dim]локальный[/dim]"
    if ws.provider == "jira":
        return "[cyan]Jira[/cyan]" + ("" if ws.bitbucket_enabled else " [dim](без Bitbucket)[/dim]")
    return f"[cyan]{ws.provider_label}[/cyan]"


@workspace_app.command("list")
def workspace_list(
    all_ws: bool = typer.Option(False, "--all", help="Показать и архивные."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Список воркспейсов."""
    with local_ops.read_database(db_path()) as store:
        _show_workspaces(store, all_ws, json_out)


def _show_workspaces(store, all_ws, json_out):
    items = local_ops.contexts(store, include_archived=all_ws)
    active = local_ops.active_slug(store)
    if json_out:
        _emit_json({"active": active, "workspaces": [_ws_json(store, w) for w in items]})
        return
    if not items:
        console.print("[dim]Воркспейсов нет. Создать: jwu workspace create <slug>[/dim]")
        return
    table = Table(box=None, pad_edge=False)
    for col in ("", "Slug", "Название", "Провайдер", "PR", "Папок", "Работ"):
        table.add_column(col)
    for ws in items:
        local_ops.select_workspace(store, ws.id)
        table.add_row(
            "→" if ws.slug == active else " ",
            ws.slug, ws.name,
            _provider_cell(ws), _yes_no(ws.prs_enabled),
            str(len(ws.paths)), str(local_ops.workspace_summary(store, ws)["jobs"]),
        )
    console.print(table)


@workspace_app.command("create")
def workspace_create(
    slug: str = typer.Argument(..., help="Короткое имя (латиница): work, home-jwu."),
    name: str = typer.Option("", "--name", help="Человекочитаемое название."),
    paths: list[str] = typer.Option([], "--path", help="Папка воркспейса (можно несколько)."),
    tag: list[str] = typer.Option(
        [], "--tag", "-t", help="Теги для указанных папок: legacy-бэкенд, новая-версия…"),
    provider: str = typer.Option(
        "local", "--provider", "-p",
        help="Откуда задачи и PR: local (свои фичи) | jira (+Bitbucket) | github."),
    bitbucket: bool = typer.Option(
        False, "--bitbucket/--no-bitbucket", help="Для jira-контура: подключён ли Bitbucket."
    ),
    use: bool = typer.Option(True, "--use/--no-use", help="Сделать активным."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Создать воркспейс. Провайдер объявляется явно — по умолчанию контур локальный."""
    store = _open_store()
    try:
        ws = workspaces.create(
            store, slug, name=name, provider=provider, bitbucket=bitbucket,
            paths=list(paths), tags=list(tag),
        )
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if use:
        workspaces.set_active(store, ws)
    if json_out:
        _emit_json(_ws_json(store, ws))
        return
    console.print(f"[green]Воркспейс «{ws.label}» создан.[/green] "
                  f"Провайдер: {ws.provider_label}")
    for p in ws.paths:
        console.print(f"  📁 {p.path}")
    if ws.provider != "local":
        console.print(f"Настроить доступы: [cyan]jwu configure -W {ws.slug}[/cyan]")


@workspace_app.command("provider")
def workspace_provider(
    provider: Optional[str] = typer.Argument(
        None, help="local | jira | github. Без аргумента — показать текущий."),
    bitbucket: Optional[bool] = typer.Option(
        None, "--bitbucket/--no-bitbucket", help="Для jira-контура: подключён ли Bitbucket."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Показать или сменить провайдера контура (задачи и PR у него один источник).

    Локальные данные — работы, фичи, заметки, правила — остаются на месте: провайдер
    отвечает только за то, откуда приезжают задачи и PR.
    """
    store = _open_store()
    ws = _resolve_workspace(store)
    if provider is None:
        if json_out:
            _emit_json(_ws_json(store, ws))
            return
        console.print(f"[b]{ws.label}[/b]   провайдер: {_provider_cell(ws)}")
        for name, (label, what) in models.PROVIDER_LABELS.items():
            mark = "→" if name == ws.provider else " "
            console.print(f" {mark} [cyan]{name}[/cyan] — {label}: [dim]{what}[/dim]")
        console.print("\nСменить: [cyan]jwu workspace provider <local|jira|github>[/cyan]")
        return
    try:
        updated = workspaces.set_provider(store, ws, provider, bitbucket=bitbucket)
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if json_out:
        _emit_json(_ws_json(store, updated))
        return
    console.print(f"[green]Провайдер воркспейса «{updated.label}»:[/green] "
                  f"{updated.provider_label}")
    if updated.provider != "local":
        console.print(f"Доступы: [cyan]jwu configure -W {updated.slug}[/cyan]")


@app.command("init")
def init_workspace(
    path: str = typer.Argument(".", help="Папка проекта (по умолчанию — текущая)."),
    slug: Optional[str] = typer.Option(None, "--slug", help="Имя воркспейса (иначе — по папке)."),
    name: str = typer.Option("", "--name", help="Человекочитаемое название."),
    provider: str = typer.Option(
        "local", "--provider", "-p",
        help="Откуда задачи и PR: local | jira (+Bitbucket) | github."),
    bitbucket: bool = typer.Option(
        False, "--bitbucket/--no-bitbucket", help="Для jira-контура: подключить Bitbucket."),
    attach: Optional[str] = typer.Option(
        None, "--attach", help="Привязать папку к СУЩЕСТВУЮЩЕМУ воркспейсу вместо создания."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать, применить предложение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON (для агентов)."),
) -> None:
    """Подключить проект к jwu: завести воркспейс для папки, привязать репозитории, дать теги.

    Сначала показывает, ЧТО собирается сделать (найденные репозитории и предлагаемые теги),
    и только потом спрашивает подтверждение. Провайдер по умолчанию локальный — для
    личного проекта внешние системы не нужны, а для рабочего есть `--provider` и
    `jwu configure`.
    """
    store = _open_store()
    sg = workspaces.suggest(store, path)

    # ГЛАВНОЕ: если папка уже резолвится в воркспейс — НИЧЕГО не создаём.
    # Повторный init обязан быть безопасным: он подтверждает, что проект уже подключён.
    if sg.already_bound and sg.workspace is not None:
        ws = sg.workspace
        local_ops.select_workspace(store, ws.id)
        if json_out:
            payload = _ws_json(store, ws)
            payload.update({"ok": True, "already_initialized": True, "path": sg.path})
            _emit_json(payload)
            return
        console.print(f"[green]Проект уже подключён[/green] к воркспейсу «{ws.label}» "
                      f"[dim](папка резолвится сюда)[/dim]")
        for p_ in ws.paths:
            chips = f"   [cyan]{' '.join('#' + t for t in p_.tags)}[/cyan]" if p_.tags else ""
            console.print(f"  📁 {p_.path}{chips}")
        console.print("Добавить репозиторий: [cyan]jwu workspace add-path <DIR> --tag <тег>[/cyan]"
                      "   ·   теги: [cyan]jwu workspace tag <DIR> --add <тег>[/cyan]")
        return

    # Папка не привязана, но воркспейсы уже есть — возможно, её надо привязать к одному
    # из них, а не плодить новый. Молча не решаем.
    existing = local_ops.contexts(store)
    if attach:
        target = workspaces.find_workspace(store, attach)
        if target is None:
            err.print(f"[red]Воркспейс «{attach}» не найден.[/red] Список: jwu workspace list")
            raise typer.Exit(code=1)
        for folder in sg.suggested_paths:
            workspaces.add_path(store, target, folder, tags=sg.suggested_tags.get(folder, []))
        workspaces.set_active(store, target)
        target = local_ops.workspace(store, target.id) or target
        if json_out:
            _emit_json(_ws_json(store, target))
            return
        console.print(f"[green]Папки привязаны[/green] к воркспейсу «{target.label}» "
                      f"(папок теперь {len(target.paths)})")
        return

    target_slug = slug or sg.slug
    if json_out and not yes:
        _emit_json({
            "ok": False, "reason": "confirm_required", "path": sg.path,
            "suggested": {"slug": target_slug, "name": name or sg.name,
                          "paths": sg.suggested_paths, "tags": sg.suggested_tags,
                          "provider": provider, "bitbucket": bitbucket},
            "repos": [{"root": r.root, "name": r.name, "branch": r.branch} for r in sg.repos],
            # альтернатива созданию: привязать папку к уже существующему контуру
            "existing_workspaces": [{"slug": w.slug, "name": w.name,
                                     "paths": len(w.paths)} for w in existing],
        })
        raise typer.Exit(code=0)

    # Превью — только для человека: при --json на stdout должен быть ТОЛЬКО JSON.
    if not json_out:
        console.print(f"[b]Подключаю проект[/b] {sg.path}")
        console.print(f"  воркспейс: [cyan]{target_slug}[/cyan]"
                      f"   провайдер: [cyan]{provider}[/cyan]"
                      + (f"   Bitbucket: {_yes_no(bitbucket)}" if provider == "jira" else ""))
        if sg.repos:
            console.print(f"  найдено репозиториев: {len(sg.repos)}")
        for folder in sg.suggested_paths:
            tags = sg.suggested_tags.get(folder, [])
            chips = f"   [cyan]{' '.join('#' + t for t in tags)}[/cyan]" if tags else ""
            console.print(f"  📁 {folder}{chips}")
        if not sg.repos:
            console.print("  [dim]git-репозиториев не нашлось — привяжу папку как есть[/dim]")
        if existing:
            console.print(f"[dim]уже есть воркспейсы: {', '.join(w.slug for w in existing)}. "
                          f"Привязать папку к одному из них: jwu init --attach <slug>[/dim]")

    if not yes and not typer.confirm("Всё верно?", default=True):
        console.print("[dim]Отменено. Можно задать своё: jwu init --slug … --name …[/dim]")
        raise typer.Exit(code=1)

    try:
        ws = workspaces.create(store, target_slug, name=name or sg.name,
                               provider=provider, bitbucket=bitbucket)
        for folder in sg.suggested_paths:
            workspaces.add_path(store, ws, folder, tags=sg.suggested_tags.get(folder, []))
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    workspaces.set_active(store, ws)
    ws = local_ops.workspace(store, ws.id) or ws

    if json_out:
        _emit_json(_ws_json(store, ws))
        return
    console.print(f"\n[green]Готово:[/green] воркспейс «{ws.label}», папок {len(ws.paths)}")
    console.print("Дальше: [cyan]jwu dashboard[/cyan]   ·   "
                  "фичи: [cyan]jwu feature add \"…\"[/cyan]")
    if ws.provider != "local":
        console.print(f"Доступы: [cyan]jwu configure -W {ws.slug}[/cyan]")


@workspace_app.command("use")
def workspace_use(
    slug: str = typer.Argument(..., help="Slug или id воркспейса."),
) -> None:
    """Сделать воркспейс активным (для команд вне зарегистрированных папок)."""
    store = _open_store()
    ws = workspaces.find_workspace(store, slug)
    if ws is None:
        err.print(f"[red]Воркспейс «{slug}» не найден.[/red] Список: jwu workspace list")
        raise typer.Exit(code=1)
    workspaces.set_active(store, ws)
    console.print(f"[green]Активный воркспейс: {ws.label}[/green]")


@workspace_app.command("current")
def workspace_current(
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Какой воркспейс сейчас активен и почему."""
    with local_ops.read_database(db_path()) as store:
        _show_current_workspace(store, json_out)


def _show_current_workspace(store, json_out):
    try:
        res = workspaces.resolve(store, explicit=_WORKSPACE_ARG)
    except workspaces.WorkspaceError as exc:
        if json_out:
            _emit_json({"workspace": None, "error": str(exc), "cwd": str(Path.cwd())})
            raise typer.Exit(code=1)
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    local_ops.select_workspace(store, res.workspace.id)
    if json_out:
        payload = _ws_json(store, res.workspace)
        payload.update({"source": res.source, "matched_path": res.matched_path,
                        "cwd": str(Path.cwd())})
        _emit_json(payload)
        return
    ws = res.workspace
    console.print(f"[b]{ws.label}[/b]   [dim]({res.source_human})[/dim]")
    console.print(f"Провайдер: {_provider_cell(ws)}   ·   PR: {_yes_no(ws.prs_enabled)}")


@workspace_app.command("migrate")
def workspace_migrate() -> None:
    """Перенести старый config.toml и секреты из keyring в БД (обычно происходит само)."""
    store = _open_store()
    ws = local_ops.by_slug(store, "work") or _resolve_workspace(store)
    fields, moved = workspaces.migrate_legacy_config(store, ws)
    if not fields and not moved:
        console.print("[dim]Переносить нечего — это уже сделано ранее.[/dim]")
        return
    console.print(f"[green]Перенесено в «{ws.label}»[/green]: настроек {fields}, "
                  f"секретов {moved}. Keyring не тронут (остаётся как фолбэк).")
    for warn in warn_if_cloud_path(db_path()):
        err.print(f"[yellow]⚠ {warn}[/yellow]")


@workspace_app.command("show")
def workspace_show(
    slug: Optional[str] = typer.Argument(None, help="Slug/id; без него — активный."),
    component: Optional[Path] = typer.Option(None, "--component", help="Исходная папка для проверки назначения чата."),
    client: str = typer.Option("", "--client", help="Клиент назначения."),
    server: str = typer.Option("", "--server", help="Сервер назначения."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    show_secrets: bool = typer.Option(
        False, "--show-secrets", help="Показать секреты в открытом виде."
    ),
) -> None:
    """Карточка воркспейса: папки, интеграции, счётчики, настройки."""
    store = _open_store()
    ws = workspaces.find_workspace(store, slug) if slug else _resolve_workspace(store)
    if ws is None:
        err.print(f"[red]Воркспейс «{slug}» не найден.[/red]")
        raise typer.Exit(code=1)
    local_ops.select_workspace(store, ws.id)
    target = None
    if component or client or server:
        from ..core.chat_targets import inspect_target

        if not (_owner_terminal() and component and client and server):
            raise typer.BadParameter("Для просмотра назначения нужны терминал владельца и --component, --client, --server")
        try:
            selected = inspect_target(store, component, client=client, server=server)
        except (ValueError, OSError) as exc:
            raise typer.BadParameter(str(exc)) from exc
        if selected.workspace != ws.slug:
            raise typer.BadParameter("Компонент относится к другому workspace")
        if selected.session_id:
            target = {"client": client, "server": server, "session_id": selected.session_id}
    if json_out:
        payload = _ws_json(store, ws)
        if target:
            payload["chat_target"] = target
        payload["settings"] = local_ops.settings(store, ws.id)
        payload["secrets"] = local_ops.configured_slots(store, ws.id, reveal=show_secrets)
        _emit_json(payload)
        return
    console.print(f"[b]{ws.label}[/b]")
    if target:
        typer.echo(f"Целевой чат: {client} · {server} · {selected.session_id}")
    console.print(f"Провайдер: {_provider_cell(ws)}   ·   PR: {_yes_no(ws.prs_enabled)}")
    jobs_all = local_ops.jobs(store)
    active_jobs = [j for j in jobs_all if j.status == "active"]
    console.print(f"Работ: {len(jobs_all)} (активных {len(active_jobs)})")
    if ws.paths:
        console.print("\n[b]Папки[/b]")
        for p in ws.paths:
            mark = "" if Path(p.path).exists() else "  [yellow](нет на диске)[/yellow]"
            label = f"  [dim]{p.label}[/dim]" if p.label else ""
            tags = f"  [cyan]{' '.join('#' + t for t in p.tags)}[/cyan]" if p.tags else ""
            console.print(f"  📁 {p.path}{tags}{label}{mark}")
    else:
        console.print("\n[dim]Папок нет. Привязать текущую: jwu workspace add-path .[/dim]")
    _print_ssh_section(store, ws)

    # Показываем настройки ТОЛЬКО текущего провайдера: хост Jira в github-контуре
    # ничего не значит (он мог достаться от глобального конфига) и лишь путает.
    own = {"jira": ("jira.", "support.", "bitbucket.", "jenkins."),
           "github": ("github.",)}.get(ws.provider, ())
    settings = {k: v for k, v in local_ops.settings(store, ws.id).items()
                if not k.startswith("features.") and v and k.startswith(own)}
    if settings:
        console.print(f"\n[b]Настройки[/b] [dim](провайдер: {ws.provider})[/dim]")
        for key in sorted(settings):
            if ".views." in key:
                continue  # JQL/поисковый запрос длинный и шумный — виден в --json
            console.print(f"  [dim]{key}[/dim] = {settings[key]}")
    stored = local_ops.configured_slots(store, ws.id, reveal=show_secrets)
    if stored:
        console.print("\n[b]Секреты[/b] [dim](в БД, открытым текстом)[/dim]")
        for slot in sorted(stored):
            value = stored[slot] if show_secrets else "****"
            console.print(f"  [dim]{slot}[/dim] = {value}")


def _print_ssh_section(store: Store, ws: Workspace) -> None:
    """Секция «SSH-стенды» карточки воркспейса: адрес, вход, политика, списки команд."""
    from ..core import ssh as ssh_mod

    servers = ssh_mod.list_servers(store, ws.id)
    if not servers:
        return
    console.print(f"\n[b]SSH-стенды[/b] [dim](MCP {ssh_mod.mcp_name(ws.slug)})[/dim]")
    for s in servers:
        tag = f"  [cyan]#{s.tag}[/cyan]" if s.tag else ""
        console.print(f"  🖥  [b]{s.name}[/b]{tag}")
        if s.description:
            console.print(f"     {escape(s.description)}")
        for label, values in ssh_mod.detail_rows(s, ssh_mod.has_password(store, ws.id, s.name)):
            console.print(f"     [dim]{label + ':':<17}[/dim]{escape(values[0])}")
            for value in values[1:]:
                console.print(f"     {'':<17}{escape(value)}")


@workspace_app.command("add-path")
def workspace_add_path(
    path: str = typer.Argument(".", help="Папка (по умолчанию — текущая)."),
    label: str = typer.Option("", "--label", help="Пометка (например «бэкенд»)."),
    tag: list[str] = typer.Option(
        [], "--tag", "-t",
        help="Тег для поиска (можно несколько): legacy-бэкенд, новая-версия, фронт."),
) -> None:
    """Привязать папку к воркспейсу — по ней он и будет определяться автоматически."""
    store = _open_store()
    ws = _resolve_workspace(store)
    try:
        norm, warn = workspaces.add_path(store, ws, path, label, tags=list(tag))
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    tags_note = f"   [cyan]{' '.join('#' + t for t in tag)}[/cyan]" if tag else ""
    console.print(f"[green]{norm}[/green] → воркспейс «{ws.label}»{tags_note}")
    if warn:
        err.print(f"[yellow]⚠ {warn}[/yellow]")


@workspace_app.command("tag")
def workspace_tag(
    path: str = typer.Argument(".", help="Папка (по умолчанию — текущая)."),
    add: list[str] = typer.Option([], "--add", "-a", help="Добавить тег (можно несколько)."),
    remove: list[str] = typer.Option([], "--remove", "-r", help="Убрать тег."),
    set_: list[str] = typer.Option([], "--set", help="Заменить весь набор тегов."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Теги папки: по ним потом искать, где что лежит (legacy-бэкенд, новая-версия…)."""
    store = _open_store()
    ws = _resolve_workspace(store)
    norm = workspaces.normalize_path(path)
    row = next((p for p in local_ops.paths(store, ws.id) if p.path == norm), None)
    if row is None:
        err.print(f"[red]Папка {norm} не привязана к воркспейсу «{ws.label}».[/red]\n"
                  f"Привязать: [cyan]jwu workspace add-path {path}[/cyan]")
        raise typer.Exit(code=1)
    tags = local_ops.tag_path(store, row, set_ or None, add, remove)
    if json_out:
        _emit_json({"path": norm, "tags": tags})
        return
    console.print(f"{norm}   [cyan]{' '.join('#' + t for t in tags) or '— без тегов'}[/cyan]")


@workspace_app.command("paths")
def workspace_paths(
    tag: Optional[str] = typer.Option(None, "--tag", "-t", help="Только папки с этим тегом."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Папки воркспейса (с тегами). С --tag — поиск: где лежит legacy-бэкенд и т.п."""
    store = _open_store()
    ws = _resolve_workspace(store)
    rows = local_ops.paths(store, ws.id, tag=tag)
    if json_out:
        _emit_json({"workspace": ws.slug, "tag": tag,
                    "paths": [p.model_dump() for p in rows],
                    "known_tags": local_ops.tags(store, ws.id)})
        return
    if not rows:
        what = f" с тегом «{tag}»" if tag else ""
        console.print(f"[dim]Папок{what} нет.[/dim]")
        raise typer.Exit(code=1 if tag else 0)
    table = Table(box=None, pad_edge=False)
    for col in ("Папка", "Теги", "Метка"):
        table.add_column(col)
    for row in rows:
        table.add_row(row.path,
                      " ".join(f"#{t}" for t in row.tags) or "—",
                      row.label or "—")
    console.print(table)
    known = local_ops.tags(store, ws.id)
    if known and not tag:
        console.print("[dim]теги: " + "  ".join(f"#{t}({n})" for t, n in known.items()) + "[/dim]")


@workspace_app.command("remove-path")
def workspace_remove_path(
    path: str = typer.Argument(".", help="Папка (по умолчанию — текущая)."),
) -> None:
    """Отвязать папку от воркспейса."""
    store = _open_store()
    norm = workspaces.normalize_path(path)
    if not local_ops.remove_path(store, norm):
        err.print(f"[yellow]Папка {norm} ни к одному воркспейсу не привязана.[/yellow]")
        raise typer.Exit(code=1)
    console.print(f"[green]Отвязано:[/green] {norm}")


@workspace_app.command("rename")
def workspace_rename(
    slug: str = typer.Argument(..., help="Текущий slug/id."),
    new_slug: str = typer.Argument(..., help="Новый slug."),
    name: Optional[str] = typer.Option(None, "--name", help="Новое название."),
) -> None:
    """Переименовать воркспейс."""
    store = _open_store()
    ws = workspaces.find_workspace(store, slug)
    if ws is None:
        err.print(f"[red]Воркспейс «{slug}» не найден.[/red]")
        raise typer.Exit(code=1)
    try:
        target = workspaces.normalize_slug(new_slug)
    except workspaces.WorkspaceError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if target != ws.slug and local_ops.by_slug(store, target) is not None:
        err.print(f"[red]Воркспейс «{target}» уже есть.[/red]")
        raise typer.Exit(code=1)
    fields = {"slug": target}
    if name is not None:
        fields["name"] = name
    local_ops.rename_workspace(store, ws, target, fields)
    console.print(f"[green]«{ws.slug}» → «{target}»[/green]")


@workspace_app.command("delete")
def workspace_delete(
    slug: str = typer.Argument(..., help="Slug/id воркспейса."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Подтвердить показанный снимок."),
    preview_token: str = typer.Option("", "--preview-token"),
    as_json: bool = typer.Option(False, "--json", help="Только показать состав удаления."),
    keep_data: bool = typer.Option(False, "--keep-data", hidden=True),
) -> None:
    """Удалить данные workspace из БД. Отдельная очистка файлов и ресурсов обязательна."""
    from ..core import workspace_removal

    if keep_data:
        raise typer.BadParameter("--keep-data больше не поддерживается: данные потеряют владельца")
    try:
        with local_ops.read_workspace(db_path(), slug) as (store, ws):
            plan = workspace_removal.preview(store, ws.id)
        if as_json:
            _emit_json(plan)
            return
        if plan["blocked"]:
            raise ValueError("; ".join(plan["blocked"]))
        if not yes:
            _emit_json(plan)
            if not typer.confirm(f"Удалить записи «{ws.slug}» без архива?", default=False):
                raise typer.Exit(code=1)
            preview_token = plan["preview_token"]
        if not preview_token:
            raise ValueError("Для --yes нужен --preview-token из --json")
        with local_ops.open_database(db_path()) as store:
            local_ops.delete_workspace(store, ws.id, preview_token)
    except (ValueError, ConfigError, workspaces.WorkspaceError) as exc:
        err.print(str(exc), markup=False)
        raise typer.Exit(code=1)
    console.print(f"Воркспейс «{ws.slug}» удалён.", markup=False)


def _render_issues(issues: list[Issue]) -> None:
    table = Table(show_header=True, header_style="bold")
    table.add_column("Key", style="cyan", no_wrap=True)
    table.add_column("Статус")
    table.add_column("Приоритет")
    table.add_column("Summary")
    for it in issues:
        table.add_row(it.key, it.status, it.priority, it.summary)
    console.print(table)
    console.print(f"[dim]Всего: {len(issues)}[/dim]")


@app.command()
def tasks(
    view: str = typer.Option("mine", "--view", "-v", help="mine | review | mentions"),
    jql: Optional[str] = typer.Option(None, "--jql", help="Произвольный JQL (игнорирует --view)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    offset: Optional[int] = typer.Option(None, "--offset", min=0, help="Страница Jira с позиции N (с 0)."),
    limit: Optional[int] = typer.Option(None, "--limit", min=1, help="Размер страницы Jira (обычно 50)."),
) -> None:
    """Список задач по вью или произвольному JQL."""
    with _service_with_jira() as svc:
        try:
            if offset is not None or limit is not None:
                page = svc.tasks(view, jql=jql, offset=offset, limit=limit)
                if json_out:
                    _emit_json(page)
                else:
                    _render_issues([Issue(**item) for item in page["items"]])
                    _render_task_page(page, "--offset")
                return
            issues = svc.tasks(view, jql=jql)
        except (ValueError, JiraError, GitHubError) as exc:
            err.print(str(exc), style="red", markup=False)
            raise typer.Exit(code=1)
    if json_out:
        _emit_json([i.task_payload() for i in issues])
    else:
        _render_issues(issues)


def _render_task_page(page: dict, option: str) -> None:
    noun = "кандидатов до фильтра" if page.get("pagination") == "candidates" else "записей"
    more = f"далее: {option} {page['next']}" if page["next"] is not None else "конец"
    console.print(f"С позиции {page['offset']}, всего {noun}: {page['total']}; {more}")


# Сколько веток показывать в строке отчёта: в живом репозитории релизных веток
# десятки, а спрашивают про свежие — они и стоят первыми. Полный список даёт --json.
_BRANCH_LIST_LIMIT = 8


def _branch_list(names: list[str]) -> str:
    head = ", ".join(names[:_BRANCH_LIST_LIMIT])
    tail = len(names) - _BRANCH_LIST_LIMIT
    return f"{head} [dim]… и ещё {tail}[/dim]" if tail > 0 else head


def _render_branch_reach(data: dict) -> None:
    """Отчёт «куда доехал фикс»: по репозиториям — ветки с фиксом и без него."""
    console.print(f"[bold cyan]{data['key']}[/bold cyan]  [{data['status']}]  {data['summary']}")
    if not data["dev_ok"]:
        console.print("[yellow]⚠ dev-панель Jira ответила не полностью — "
                      "список коммитов может быть неполным.[/yellow]")
    if not data["commits"]:
        console.print("[dim]В dev-панели задачи нет коммитов: смотреть нечего "
                      "(фикс мог уехать без ссылки на задачу).[/dim]")
    for pr in data["prs"]:
        target = f" → [cyan]{pr['target_branch']}[/cyan]" if pr["target_branch"] else ""
        console.print(f"  PR {pr['id']} [{pr['status']}]{target} [dim]{pr['name']}[/dim]")
    if not data["repos"]:
        console.print(f"[dim]Ни в одном из репозиториев воркспейса "
                      f"({data['searched_repos']}) коммитов задачи не нашлось. "
                      f"Проверь, что нужный репозиторий привязан: jwu workspace paths[/dim]")
        return
    for repo in data["repos"]:
        console.print(f"\n[bold]{repo['name']}[/bold] [dim]{repo['root']}[/dim]")
        if repo["error"]:
            console.print(f"  [red]git недоступен:[/red] {repo['error']}")
            continue
        found = [c for c in repo["commits"] if c["found"]]
        console.print(f"  коммитов задачи в клоне: {len(found)} из {len(repo['commits'])}")
        if repo["reached"]:
            console.print(f"  [green]✓ доехало:[/green] {_branch_list(repo['reached'])}")
        if repo["partial"]:
            console.print(f"  [yellow]~ частично (не все коммиты):[/yellow] "
                          f"{_branch_list(repo['partial'])}")
        if repo["missing"]:
            console.print(f"  [red]✗ нет:[/red] {_branch_list(repo['missing'])}")
        if not any((repo["reached"], repo["partial"], repo["missing"])):
            console.print("  [dim]релизных веток по шаблону не нашлось "
                          "(шаблон задаётся --branch-pattern)[/dim]")


@app.command()
def task(
    key: str = typer.Argument(..., help="Ключ задачи, напр. DEMO-1."),
    branches: bool = typer.Option(
        False, "--branches",
        help="Показать, в какие релизные ветки доехал фикс задачи (по локальным клонам)."
    ),
    branch_pattern: list[str] = typer.Option(
        [], "--branch-pattern",
        help="Шаблон релизных веток (можно несколько): release/*, v1.*. "
             "По умолчанию release/*, hotfix/*, master, main, develop."
    ),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    brief: bool = typer.Option(False, "--brief", help="Только основные поля Jira/Support."),
    comments_offset: Optional[int] = typer.Option(None, "--comments-offset", min=0,
                                                 help="Только комментарии с позиции N (с 0)."),
    comments_limit: Optional[int] = typer.Option(None, "--comments-limit", min=1,
                                                help="Только страница комментариев (обычно 10)."),
) -> None:
    """Полная карточка задачи: описание, все комменты, статус, links, dev-панель."""
    if brief or comments_offset is not None or comments_limit is not None:
        if branches:
            raise typer.BadParameter("--branches несовместим с краткой карточкой и страницей комментариев")
        try:
            with _service_with_jira() as svc:
                data = svc.task_slice(key, brief=brief, comments_offset=comments_offset,
                                      comments_limit=comments_limit)
        except (ValueError, JiraError) as exc:
            err.print(str(exc), style="red", markup=False)
            raise typer.Exit(code=1)
        if json_out:
            _emit_json(data)
        elif brief:
            _render_issues([Issue(**data)])
            console.print(f"Исполнитель: {data['assignee']} · Обновлено: {data['updated']}", markup=False)
        else:
            for item in data["items"]:
                console.print(f"#{item['id']} · {item['created']} · {item['author']}", markup=False)
                console.print(item["body"], markup=False)
            _render_task_page(data, "--comments-offset")
        return
    if branches:
        with _service_with_jira() as svc:
            data = svc.task_branch_reach(key, patterns=list(branch_pattern) or None)
        if json_out:
            _emit_json(data)
        else:
            _render_branch_reach(data)
        return
    with _service_with_jira() as svc:
        issue = svc.issue(key)
        notes = svc.get_notes(key)
        jobs_list = svc.jobs_for_task(key)
        # Статусы CI-сборок по OPEN-PR из dev-панели (best-effort, не валим карточку).
        pr_builds, pr_builds_status = svc.task_builds(issue) if issue.pull_requests else ({}, {})
    if json_out:
        payload = issue.task_payload()
        payload["notes"] = [n.model_dump() for n in notes]
        payload["jobs"] = [j.model_dump() for j in jobs_list]
        payload["pr_builds"] = {pid: [b.model_dump() for b in bs] for pid, bs in pr_builds.items()}
        payload["pr_builds_status"] = pr_builds_status
        _emit_json(payload)
        return
    from .dashboard import render_jira_text
    console.print(f"[bold cyan]{issue.key}[/bold cyan]  [{issue.status}]  {issue.summary}")
    console.print(f"[dim]assignee:[/dim] {issue.assignee or '—'}   [dim]priority:[/dim] {issue.priority or '—'}")
    if issue.description:
        console.print("\n[bold]Описание[/bold]")
        console.print(Group(*render_jira_text(issue.description)))
    if issue.comments_incomplete:
        console.print(f"Комментарии загружены не полностью: {len(issue.comments)}; "
                      f"повторить с --comments-offset {issue.comments_incomplete['next']}", style="yellow")
    if issue.comments:
        console.print(f"\n[bold]Комментарии ({len(issue.comments)})[/bold]")
        for c in issue.comments:
            console.print(f"[dim]{fmt_dt(c.created)} · {c.author}[/dim]")
            console.print(Group(*render_jira_text(c.body or "")))
            console.print()
    _render_attachments(issue.attachments)
    if issue.pull_requests or issue.branches:
        console.print("[bold]Development[/bold]")
        for b in issue.branches:
            console.print(f"  ветка: {b.name} [dim]{b.repository}[/dim]")
        by_index = {s["index"]: pid for pid, s in pr_builds_status.items()}
        for index, pr in enumerate(issue.pull_requests):
            pid = by_index.get(index)
            console.print(f"  PR {pid or pr.id} [{pr.status}] {pr.name}")
            if pid is None:
                continue
            if pr_builds_status[pid]["ci_unavailable"]:
                console.print(f"      [yellow]{pr_builds_status[pid]['ci_warning']}[/yellow]")
                continue
            if not pr_builds[pid]:
                console.print("      [dim]Сборок на последнем коммите нет.[/dim]")
            for b in pr_builds[pid]:
                desc = f" [dim]{b.description}[/dim]" if b.description else ""
                console.print(f"      {_build_icon(b.state)} {b.name or b.key}{desc}")
    if jobs_list:
        console.print(f"\n[bold]Работы ({len(jobs_list)})[/bold]")
        for j in jobs_list:
            prs = ", ".join(f"#{p.pr_id}" for p in j.prs) or "—"
            console.print(f"  #{j.id} [{j.status}] {j.title or '—'} "
                          f"[dim]записей: {len(j.records)}; PR: {prs}[/dim]")
    if notes:
        console.print(f"\n[bold]Заметки ({len(notes)})[/bold]")
        _render_notes(notes, indent="  ")


@app.command()
def attachments(
    key: str = typer.Argument(..., help="Ключ задачи, напр. DEMO-1."),
    download: bool = typer.Option(False, "--download", "-d", help="Скачать вложения в tmp."),
    kind: Optional[list[str]] = typer.Option(
        None, "--kind", "-k",
        help="Какие виды качать (повторяй -k): image|log|doc|archive|video. По умолчанию все, кроме видео (его — только явно: -k video)."),
    dest: Optional[str] = typer.Option(
        None, "--dest", help="Каталог для скачивания (по умолчанию отдельно для workspace и задачи)."),
    extract: bool = typer.Option(False, "--extract/--no-extract", help="С --download распаковать ZIP/TAR: до 10 000 элементов и 1 ГиБ."),
    low_disk_ok: bool = typer.Option(False, "--low-disk-ok", help="Согласовано использование мягкого резерва места."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Вложения задачи: список с видами/счётчиками; с --download — скачать в tmp для анализа.

    Видео качается только явно (-k video); нарезать на кадры — jwu video-frames. Для Claude: --download качает файлы,
    печатает локальные пути — изображения/логи/pdf затем читаются через Read.
    """
    from ..core import attachments as storage

    if extract and not download:
        raise typer.BadParameter("--extract требует --download")
    with _service_with_jira() as svc:
        issue = svc.issue(key)
        dest_dir = Path(dest) if dest else svc.attachments_dir(key)
        downloaded: list[tuple] = []
        if download:
            try:
                downloaded = svc.download_attachments(
                    key, kinds=kind or None, dest=dest_dir, issue=issue, low_disk_ok=low_disk_ok)
                reserve = svc.attachment_reserve(low_disk_ok)
                saved = [svc.downloaded_file(att, p, key=key) for att, p in downloaded]
            except (OSError, ValueError, JiraError, GitHubError) as exc:
                err.print(str(exc), markup=False)
                raise typer.Exit(1) from exc
    atts = issue.attachments

    extracted_map: dict[str, list[str]] = {}
    if download and extract:
        for att, path in downloaded:
            if att.kind == "archive":
                try:
                    ex = storage.extract(path, reserve=reserve)
                except (OSError, ValueError) as exc:
                    err.print(f"Архив сохранён: {path}. Распаковка не выполнена: {exc}", markup=False)
                    raise typer.Exit(1) from exc
                if ex:
                    extracted_map[str(path)] = [str(p) for p in ex]

    if json_out:
        payload: dict = {
            "key": key,
            "counts": _attach_counts(atts),
            "attachments": [a.model_dump() for a in atts],
        }
        if download:
            payload["dest"] = str(dest_dir)
            payload["downloaded"] = [{**item, "extracted": extracted_map.get(item["path"], [])}
                                     for item in saved]
        _emit_json(payload)
        return

    if not atts:
        console.print(f"[dim]У {key} вложений нет.[/dim]")
        return
    _render_attachments(atts)
    if download:
        console.print(f"\n[bold]Скачано ({len(downloaded)})[/bold] → [cyan]{dest_dir}[/cyan]")
        for att, path in downloaded:
            console.print(f"  {path}")
            for ex in extracted_map.get(str(path), []):
                console.print(f"      [dim]↳ {ex}[/dim]")
        if not downloaded:
            console.print("  [dim]нет вложений выбранных видов[/dim]")


# --------------------------------------------------------------------------- #
# prs / pr
# --------------------------------------------------------------------------- #


def _render_prs(prs: list[PR]) -> None:
    mine = any(p.my_review_status for p in prs)
    table = Table(show_header=True, header_style="bold")
    table.add_column("PR", style="cyan", no_wrap=True)
    table.add_column("Repo")
    if mine:
        table.add_column("Моё ревью")
    else:
        table.add_column("Состояние")
        table.add_column("Конфликт")
        table.add_column("Сборка")
    table.add_column("Title")
    with _store() as store:
        status = local_ops.status_notes(store, [models.pr_note_key(p.project, p.repository, p.id) for p in prs])
    for pr in prs:
        if mine:
            mark = "[green]галка[/green]" if pr.my_review_status == "APPROVED" else "[yellow]needs work[/yellow]"
            when = f" {fmt_dt(pr.my_review_at)}" if pr.my_review_at else ""
            table.add_row(str(pr.id), f"{pr.project}/{pr.repository}", f"{mark}{when}", pr.title)
        else:
            conflict = "—" if pr.conflicted is None else ("[red]да[/red]" if pr.conflicted else "нет")
            build = _build_icon(pr.build_state) if pr.build_state else ""
            if pr.ci_warning:
                build = f"{build} {escape(pr.ci_warning)}".strip()
            build = build or "—"
            note = status.get(models.pr_note_key(pr.project, pr.repository, pr.id), "")
            title = f"{pr.title}\n[green]📍 {note}[/green]" if note else pr.title
            table.add_row(str(pr.id), f"{pr.project}/{pr.repository}", pr.state, conflict, build, title)
    console.print(table)
    console.print(f"[dim]Всего: {len(prs)}[/dim]")


@app.command()
def prs(
    view: str = typer.Option("review", "--view", "-v", help="mine | review"),
    no_conflicts: bool = typer.Option(False, "--no-conflicts", help="Не запрашивать статус конфликтов (быстрее)."),
    mine_reviews: bool = typer.Option(False, "--mine-reviews", help="Только PR, где я апрувнул / поставил needs work; добавляет дату моего ревью (из activities, медленнее)."),
    on: Optional[str] = typer.Option(None, "--on", help="Фильтр ревью по дате моего апрува/needs work (YYYY-MM-DD или 'today'). Включает --mine-reviews."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """PR из Bitbucket по роли (мои / на ревью) со статусом merge-конфликта."""
    with _service_with_prs() as svc:
        if mine_reviews or on is not None:
            day = datetime.now().date().isoformat() if (on or "").lower() == "today" else on
            prs_list = svc.my_reviews(on=day)
        else:
            prs_list = svc.prs(view, with_conflicts=not no_conflicts)
    if json_out:
        _emit_json([p.model_dump() for p in prs_list])
    else:
        _render_prs(prs_list)


@app.command("pr-diff")
def pr_diff(
    pr_id: int = typer.Argument(...),
    project: Optional[str] = typer.Option(None, "--project"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    diff_path: Optional[str] = typer.Option(None, "--path"),
    numbered: bool = typer.Option(False, "--numbered", "-n"),
    include: list[str] = typer.Option([], "--include", help="Glob по полному пути (* включает /), повторяемый."),
    exclude: list[str] = typer.Option([], "--exclude", help="Исключить glob, важнее --include."),
    context: Optional[int] = typer.Option(None, "--context", min=0, help="Строки контекста (Bitbucket)."),
    ignore_whitespace: bool = typer.Option(False, "--ignore-whitespace", help="Bitbucket: ignore-all."),
    max_chars: Optional[int] = typer.Option(None, "--max-chars", min=0),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Дифф PR; фильтры применяются к обоим путям переименованного файла до обрезки."""
    with _service_with_prs() as svc:
        try:
            result = svc.pr_diff_view(project, repo, pr_id, path=diff_path, numbered=numbered,
                                      include=include, exclude=exclude, context=context,
                                      ignore_whitespace=ignore_whitespace, max_chars=max_chars)
        except (BitbucketError, GitHubError, ValueError) as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(result)
    else:
        typer.echo(result["diff"], nl=False)


@app.command()
def pr(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта Bitbucket."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug репозитория."),
    download: bool = typer.Option(False, "--download", "-d",
        help="Скачать вложения из описания PR и комментов (скриншоты) в tmp."),
    dest: Optional[str] = typer.Option(None, "--dest", help="Каталог для скачивания."),
    low_disk_ok: bool = typer.Option(False, "--low-disk-ok", help="Согласовано использование мягкого резерва места."),
    diff: bool = typer.Option(False, "--diff", help="Напечатать unified diff PR (и ничего больше)."),
    diff_path: Optional[str] = typer.Option(None, "--path", help="Только этот файл в диффе."),
    numbered: bool = typer.Option(False, "--numbered", "-n",
        help="С --diff: номера строк слева (правый — строка для inline-коммента)."),
    include: list[str] = typer.Option([], "--include", help="С --diff: включить glob (можно несколько)."),
    exclude: list[str] = typer.Option([], "--exclude", help="С --diff: исключить glob (можно несколько)."),
    context: Optional[int] = typer.Option(None, "--context", min=0, help="С --diff: контекст Bitbucket."),
    ignore_whitespace: bool = typer.Option(False, "--ignore-whitespace", help="С --diff: Bitbucket ignore-all."),
    max_chars: Optional[int] = typer.Option(None, "--max-chars", min=0, help="С --diff: лимит вывода."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    brief: bool = typer.Option(False, "--brief", help="Bitbucket: краткая карточка PR (JSON)."),
    page: Optional[str] = typer.Option(None, "--page", help="Bitbucket: threads или commits (JSON)."),
    start: int = typer.Option(0, "--start", help="Курсор next_start из предыдущей страницы."),
    limit: Optional[int] = typer.Option(None, "--limit", help="1–100 записей: по умолчанию 5 событий или 25 коммитов."),
) -> None:
    """Детали одного PR + статус merge-конфликта + комментарии ревью."""
    downloaded: list[tuple] = []
    if not diff and (include or exclude or context is not None or ignore_whitespace or max_chars is not None):
        raise typer.BadParameter("Фильтры диффа требуют --diff")
    if brief or page is not None or start or limit is not None:
        if diff or diff_path or numbered or download or dest or low_disk_ok:
            raise typer.BadParameter("Выборка PR несовместима с диффом и скачиванием")
        with _service_with_prs() as svc:
            try:
                selected = svc.pr_selection(project, repo, pr_id, brief=brief, page=page,
                                            start=start, limit=limit)
            except ValueError as exc:
                raise typer.BadParameter(str(exc)) from exc
        _emit_json(selected)
        return
    if diff:
        return pr_diff(pr_id, project, repo, diff_path, numbered, include, exclude, context,
                       ignore_whitespace, max_chars, json_out)
    with _service_with_prs() as svc:
        detail = svc.pr_detail(project, repo, pr_id)
        pull = detail.pr
        jobs_list = svc.jobs_for_pr(pr_id, project or "", repo or "")
        if download:
            try:
                downloaded = svc.download_pr_attachments(
                    project, repo, pr_id, dest=Path(dest) if dest else None, detail=detail, low_disk_ok=low_disk_ok)
                saved = [svc.downloaded_file(a, p, pr=pull) for a, p in downloaded]
            except (OSError, ValueError, BitbucketError) as exc:
                err.print(f"[red]{exc}[/red]")
                raise typer.Exit(code=1)
    attachments = list(pull.attachments) + [a for c in detail.comments for a in c.attachments]
    if json_out:
        payload = pull.model_dump()
        if detail.pages:
            payload["pages"] = detail.pages
        payload["comments"] = [c.model_dump() for c in detail.comments]
        payload["commits"] = detail.commits
        payload["jobs"] = [j.model_dump() for j in jobs_list]
        payload["attachments"] = [a.model_dump() for a in attachments]
        payload["notes"] = [n.model_dump() for n in detail.notes]
        payload["task_key"] = detail.task_key
        if download:
            payload["downloaded"] = saved
        _emit_json(payload)
        return
    console.print(f"[bold cyan]PR {pull.id}[/bold cyan] [{pull.state}] {pull.title}")
    for section, meta in detail.pages.items():
        if not meta["complete"]:
            cursor = meta.get("retry_start", meta["next_start"])
            console.print(f"Неполные данные {section}: {meta['error']}. "
                          f"Повторите с --page {section} --start {cursor} --limit {meta['limit']}",
                          style="yellow", markup=False)
    console.print(f"{pull.source_branch} → {pull.target_branch}  [dim]{pull.project}/{pull.repository}[/dim]")
    if pull.conflicted is not None:
        console.print(f"конфликт: {'[red]да[/red]' if pull.conflicted else 'нет'}  can_merge: {pull.can_merge}")
    if pull.ci_warning:
        console.print(pull.ci_warning, markup=False, style="yellow")
    _render_builds(pull.builds, pull.autotests)
    if pull.reviewers:
        console.print("[bold]Ревьюеры[/bold]")
        for r in pull.reviewers:
            mark = "[green]✓[/green]" if r.approved else r.status or "—"
            console.print(f"  {mark} {r.display_name or r.name}")
    console.print(f"\n[bold]Комментарии ({len(detail.comments)})[/bold]")
    if not detail.comments:
        console.print("  [dim]нет[/dim]")
    for c in detail.comments:
        loc = f"[dim]{c.file}:{c.line}[/dim] " if c.file else ""
        indent = "  " + "    " * c.depth
        ts = f"[dim]{fmt_dt(c.created)}[/dim] " if c.created else ""
        console.print(f"{indent}{ts}{loc}[bold]{c.author}[/bold]: {(c.text or '').strip()}")
        for t in c.tasks:
            mark = "[green]☑[/green]" if t.resolved else "[yellow]☐[/yellow]"
            console.print(f"{indent}    {mark} [dim]#{t.id}[/dim] {t.text}")
        for a in c.attachments:
            console.print(f"{indent}    {_ATTACH_ICON.get(a.kind, '📎')} [dim]{a.name}[/dim]")
    if attachments:
        console.print(f"[bold]Вложения в тексте PR:[/bold] {len(attachments)} "
                      f"[dim](из описания {len(pull.attachments)}, в комментах "
                      f"{len(attachments) - len(pull.attachments)}; jwu pr {pull.id} --download)[/dim]")
    if downloaded:
        console.print(f"[bold]Скачано ({len(downloaded)})[/bold]")
        for a, path in downloaded:
            where = f" [dim]коммент #{a.comment_id}[/dim]" if a.comment_id else " [dim]описание[/dim]"
            console.print(f"  {path}{where}")
    if pull.tasks_open or pull.tasks_resolved:
        console.print(f"[bold]Задачи в PR:[/bold] открытых {pull.tasks_open}, закрытых {pull.tasks_resolved}"
                      f"  [dim](jwu pr-task list {pull.id})[/dim]")
    if detail.notes:
        console.print(f"[bold]Заметки ({len(detail.notes)})[/bold]"
                      + (f" [dim]PR и задача {detail.task_key}[/dim]" if detail.task_key else ""))
        _render_notes(detail.notes, indent="  ")
    if jobs_list:
        console.print(f"[bold]Работы ({len(jobs_list)})[/bold]")
        for j in jobs_list:
            console.print(f"  #{j.id} [{j.status}] {j.title or '—'} [dim]{j.task_key}[/dim]")


@app.command()
def builds(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта Bitbucket."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug репозитория."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """CI PR: сборки по head-коммиту, очередь CI и автотесты (если их сообщает аддон)."""
    from ..core.models import Autotests, BuildStatus

    with _builds_service() as svc:
        default_project, default_repo = svc.default_pr_ref()
        ci = svc.pr_ci(project or default_project, repo or default_repo, pr_id)
    if json_out:
        _emit_json(ci)
        return
    tests = Autotests.model_validate(ci["autotests"]) if ci["autotests"] else None
    statuses = [BuildStatus.model_validate(b) for b in ci["builds"]]
    if ci.get("ci_warning"):
        err.print(ci["ci_warning"], markup=False, style="yellow")
    elif ci.get("ci_unavailable"):
        err.print("[yellow]Статусы сборок недоступны.[/yellow]")
    elif not statuses and not tests:
        console.print("[dim]Сборок по head-коммиту PR нет.[/dim]")
    if ci.get("queue_unavailable") and not ci["queue_error"] and not ci.get("ci_warning"):
        err.print("[yellow]Состояние очереди Jenkins неизвестно.[/yellow]")
    if ci["build_queued"]:
        console.print("⏳ сборка ветки в очереди Jenkins")
    _render_builds(statuses, tests)
    if ci["queue_error"]:
        err.print(f"[yellow]{ci['queue_error']}[/yellow]")


@app.command("pr-autotests-run")
def pr_autotests_run(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    expected_head: str = typer.Option(..., "--expected-head", help="Полный SHA показанной ревизии PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Проект (по умолчанию из конфига)."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Репозиторий (по умолчанию из конфига)."),
    option: list[str] = typer.Option([], "--option", "-o", help="Параметр источника key=value (напр. maxfail=10)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
) -> None:
    """Запустить автотесты PR через аддон (кнопка «Run autotests» и т.п.)."""
    opts: dict = {}
    for item in option:
        key, _, value = item.partition("=")
        if not key or not _:
            err.print(f"[red]--option ждёт key=value: {item}[/red]")
            raise typer.Exit(code=2)
        opts[key.strip()] = int(value) if value.strip().lstrip("-").isdigit() else value.strip()
    with _builds_service() as svc:
        default_project, default_repo = svc.default_pr_ref()
        project, repo = project or default_project, repo or default_repo
        if not yes and not typer.confirm(f"Запустить автотесты {project}/{repo}#{pr_id} на {expected_head} с {opts}?"):
            raise typer.Exit(code=1)
        try:
            result = svc.run_autotests(project, repo, pr_id, opts, expected_head=expected_head)
        except ValueError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    console.print(f"🧪 {result.get('message') or 'Автотесты запущены'} [dim]({result['source']})[/dim]", highlight=False)


@app.command()
def build(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта Bitbucket."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug репозитория."),
    url: Optional[str] = typer.Option(None, "--url", help="URL конкретной сборки Jenkins."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON (для субагента-аналитика)."),
) -> None:
    """Детальный разбор сборки: статус из Bitbucket + причина падения из Jenkins.

    По умолчанию берётся упавшая сборка по head-коммиту PR. Без Jenkins-токена выводит
    только статус из Bitbucket. ``--json`` отдаёт структурированный отчёт для анализа.
    """
    with _builds_service() as svc:
        report = svc.build_report(project, repo, pr_id, build_url=url)
    if json_out:
        _emit_json(report.model_dump() if report is not None else None)
        return
    if report is None:
        console.print("[dim]Сборок по head-коммиту PR нет.[/dim]")
        return
    console.print(f"{_build_icon(report.state)} [bold]{report.name}[/bold]  "
                  f"[dim]{report.description}[/dim]")
    if report.url:
        console.print(f"[dim]{report.url}[/dim]")
    if report.jenkins_available:
        res = report.result or ("идёт" if report.building else "—")
        line = f"результат: {res}"
        if report.branch:
            line += f"  ветка: {report.branch}"
        if report.sha:
            line += f"  commit: {report.sha[:10]}"
        console.print(line)
        if report.summary is not None:
            s = report.summary
            console.print(f"тесты: [red]fail={s['fail']}[/red] pass={s['passed']} skip={s['skip']}")
        if report.failures:
            console.print(f"\n[bold red]Упавшие тесты ({len(report.failures)})[/bold red]")
            for f in report.failures:
                console.print(f"  [red]✗[/red] {f.class_name}::{f.name} [dim]({f.status})[/dim]")
                if f.error_details:
                    console.print(f"      [yellow]{f.error_details.strip().splitlines()[0][:200]}[/yellow]")
    if report.note:
        console.print(f"[yellow]{report.note}[/yellow]")


# --------------------------------------------------------------------------- #
# sync / changes
# --------------------------------------------------------------------------- #


def _render_deltas(deltas: list[Delta]) -> None:
    if not deltas:
        console.print("[dim]Изменений с прошлого синка нет.[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("Тип", style="yellow", no_wrap=True)
    table.add_column("Ключ", style="cyan", no_wrap=True)
    table.add_column("Детали")
    table.add_column("Summary")
    for d in deltas:
        table.add_row(d.kind, d.key, d.detail, d.summary)
    console.print(table)


@app.command()
def sync(
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Синк по команде: тянет вью + PR, пишет снапшот в память, считает дельты.

    Секции, которых у провайдера нет, пропускаются: локальному контуру синкать
    задачи неоткуда, и это не ошибка.
    """
    with _service() as svc:
        if svc.tasks_client is None and svc.pr_client is None:
            slug = svc.workspace.slug if svc.workspace else "?"
            err.print(f"[yellow]В воркспейсе «{slug}» нет внешнего провайдера — синкать нечего.[/yellow]")
            raise typer.Exit(code=1)
        result = svc.sync()
    if json_out:
        _emit_json({
            "run_id": result.run_id,
            "counts": result.counts,
            "ok": not result.failed_sections,
            "failed_sections": result.failed_sections,
            "deltas": [d.model_dump() for d in result.deltas],
        })
        if result.failed_sections:
            raise typer.Exit(code=1)
        return
    console.print(f"[green]Синк #{result.run_id}[/green]  " + "  ".join(
        f"{k}={v}" for k, v in result.counts.items()
    ))
    _render_deltas(result.deltas)
    if result.failed_sections:
        err.print("Не обновились: " + ", ".join(result.failed_sections))
        raise typer.Exit(code=1)


@app.command()
def changes(
    clear: bool = typer.Option(False, "--clear", help="Закрыть (очистить) накопленные изменения."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Накопленные изменения (копятся между синками, пока не закрыты). --clear очищает."""
    with _store() if clear else _read_store() as store:
        if clear:
            local_ops.acknowledge(store)
            console.print("[green]Изменения закрыты.[/green]")
            return
        deltas = local_ops.changes(store)
    if json_out:
        _emit_json([d.model_dump() for d in deltas])
    else:
        _render_deltas(deltas)


def _password_opt(flag: str, value: Optional[str], env: str, non_interactive: bool) -> Optional[str]:
    """Пароль из флага configure: «-» — stdin, «?» — скрытый ввод; значение в аргументе — отказ.

    Без флага: в неинтерактивном режиме берётся переменная окружения (если задана), в
    интерактивном — визард спросит сам, как раньше.
    """
    if value is None:
        return (os.environ.get(env) or None) if non_interactive else None
    if value == "-":
        return sys.stdin.readline().rstrip("\n") or None
    if value == "?":
        return typer.prompt(f"{flag.lstrip('-')}", hide_input=True, default="", show_default=False) or None
    err.print(f"[red]{flag}: пароль значением аргумента не принимаю[/red] — он виден в ps и истории "
              f"шелла. Передай «{flag} -» (из stdin), «{flag} ?» (спрошу скрыто) или переменную {env}.")
    raise typer.Exit(code=2)


def _prompt_telegram(cfg, chat_opt: Optional[str], token_opt: Optional[str]) -> str:
    """Уведомления в Telegram в интерактивном визарде: chat_id (Enter — без них) и токен."""
    cfg.telegram.chat_id = (chat_opt if chat_opt is not None else _prompt_default(
        "Telegram chat_id для уведомлений (Enter — без уведомлений)", cfg.telegram.chat_id
    )).strip()
    if not cfg.telegram.chat_id:
        return ""
    if token_opt is not None:
        return token_opt
    return _prompt_default("Токен Telegram-бота (Enter — оставить прежний)", "", secret=True)


# --------------------------------------------------------------------------- #
# branches: реестр локальных веток по задаче — где лежит код, без работ
# --------------------------------------------------------------------------- #


@app.command()
def branches(
    key: Optional[str] = typer.Argument(None, help="Ключ задачи (PROJ-1) или кусок имени ветки."),
    all_branches: bool = typer.Option(False, "--all", "-a", help="Все ветки, а не только «задачные»."),
    limit: int = typer.Option(60, "--limit", "-n", help="Сколько самых свежих показать."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Локальные ветки по задаче во всех репозиториях воркспейса: коммит, апстрим, ahead/behind,
    где checkout'нута (клон / worktree), незакоммиченные файлы. Только чтение git."""
    from ..core import branches as br

    with _store() as store:
        roots = br.workspace_roots(store)
        items = br.collect(roots, key=key, all_branches=all_branches)
        total = len(items)
        items = items[: max(1, limit)]
        status = local_ops.status_notes(store, [b.branch for b in items])
    if json_out:
        _emit_json([{**b.as_dict(), "note": status.get(b.branch, "")} for b in items])
        return
    if not roots:
        console.print("[dim]В папках воркспейса нет git-репозиториев.[/dim]")
        return
    if not items:
        console.print(f"[dim]Веток {'по ' + key if key else 'с ключом задачи'} не найдено "
                      f"(репозиториев: {len(roots)}; все ветки — --all).[/dim]")
        return
    for b in items:
        mark = "[green]●[/green]" if b.current or b.worktree else "[dim]○[/dim]"
        console.print(f"{mark} {br.summary_line(b)}")
        if status.get(b.branch):
            console.print(f"    [green]📍 {status[b.branch]}[/green]")
    more = f" (показано {len(items)} из {total}, --limit)" if total > len(items) else ""
    console.print(f"[dim]веток: {total}, репозиториев: {len(roots)}{more}[/dim]")


# --------------------------------------------------------------------------- #
# pr-comment / pr-review: ответить в PR и поставить статус ревью (ВНЕШНЯЯ запись)
# --------------------------------------------------------------------------- #


@app.command("pr-comment")
def pr_comment(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    text: Optional[str] = typer.Option(None, "--text", "-m", help="Текст комментария."),
    text_file: Optional[str] = typer.Option(None, "--file", "-F", help="Файл с текстом; «-» — stdin."),
    reply_to: Optional[int] = typer.Option(None, "--reply-to", "-r", help="id комментария, в тред которого отвечаем."),
    path: Optional[str] = typer.Option(None, "--path", help="Файл для нового inline-коммента."),
    line: Optional[int] = typer.Option(None, "--line", help="Строка новой версии файла для inline-коммента."),
    line_type: Optional[str] = typer.Option(
        None, "--line-type", click_type=click.Choice(["ADDED", "CONTEXT", "REMOVED"], case_sensitive=False),
        help="Тип строки вручную (по умолчанию — из диффа PR)."),
    side: Optional[str] = typer.Option(
        None, "--side", click_type=click.Choice(["TO", "FROM"], case_sensitive=False),
        help="FROM — удалённая строка (номер старой версии)."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта / owner."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug / имя репозитория."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать текст, ничего не отправляя."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Комментарий в PR: общий, ответ на замечание ревьювера (--reply-to) или на строку файла.

    ВНЕШНЯЯ запись в Bitbucket/GitHub — только после подтверждения (или --yes).
    """
    body = _read_description(text, text_file)
    if not (body or "").strip():
        err.print("[red]Пустой комментарий:[/red] задай --text или --file.")
        raise typer.Exit(code=1)
    where = (f"ответ в тред #{reply_to}" if reply_to is not None
             else f"inline {path}:{line}" if path else "общий комментарий")
    if dry_run or not yes:
        if json_out:
            _emit_json({"ok": False, "reason": "confirm_required" if not dry_run else "dry_run",
                        "pr": pr_id, "where": where, "text": body,
                        "hint": "Показать текст пользователю целиком и повторить с --yes"})
            raise typer.Exit(code=0)
        console.print(f"[bold]PR #{pr_id} · {where}[/bold]\n{body}")
        if dry_run:
            console.print("[dim]--dry-run: ничего не отправлено.[/dim]")
            raise typer.Exit(code=0)
        if not typer.confirm(f"Отправить в PR #{pr_id}?", default=False):
            console.print("[dim]Отменено.[/dim]")
            raise typer.Exit(code=1)
    with _service_with_prs() as svc:
        try:
            result = svc.pr_comment_add(project, repo, pr_id, body, parent_id=reply_to,
                                        path=path, line=line, line_type=line_type, side=side)
        except (BitbucketError, GitHubError, ValueError) as exc:
            if json_out:
                _emit_json({"ok": False, "pr": pr_id, "error": str(exc)})
            else:
                err.print(f"[red]✗[/red] PR #{pr_id}: комментарий не отправлен — {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json({"ok": True, "pr": pr_id, "id": result.get("id", ""), "where": where,
                    **{k: result[k] for k in ("line_type", "file_type", "anchored", "warning") if k in result}})
    else:
        kind = f", {result['line_type']}" if result.get("line_type") else ""
        console.print(f"[green]✓[/green] PR #{pr_id}: комментарий #{result.get('id', '?')} добавлен ({where}{kind})")
        if result.get("warning"):
            err.print(f"[yellow]⚠ {result['warning']}[/yellow]")


@app.command("pr-comment-delete")
def pr_comment_delete(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    comment_id: int = typer.Argument(..., help="id своего комментария."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта / owner."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug / имя репозитория."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Удалить СВОЙ комментарий в PR (чужие — отказ). ВНЕШНЯЯ запись — после подтверждения."""
    if not yes:
        if json_out:
            _emit_json({"ok": False, "reason": "confirm_required", "pr": pr_id, "id": comment_id,
                        "hint": "Показать пользователю, какой коммент удаляем, и повторить с --yes"})
            raise typer.Exit(code=0)
        if not typer.confirm(f"Удалить комментарий #{comment_id} в PR #{pr_id}?", default=False):
            console.print("[dim]Отменено.[/dim]")
            raise typer.Exit(code=1)
    with _service_with_prs() as svc:
        try:
            result = svc.pr_comment_delete(project, repo, pr_id, comment_id)
        except (BitbucketError, GitHubError, ValueError) as exc:
            if json_out:
                _emit_json({"ok": False, "pr": pr_id, "error": str(exc)})
            else:
                err.print(f"[red]✗[/red] PR #{pr_id}: не удалено — {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json({"ok": True, "pr": pr_id, **result})
    else:
        console.print(f"[green]✓[/green] PR #{pr_id}: комментарий #{comment_id} удалён")


@app.command("pr-create")
def pr_create(
    source: Optional[str] = typer.Option(None, "--from", "-f", help="Ветка-источник (по умолчанию текущая ветка в этой папке)."),
    target: str = typer.Option(..., "--to", "-t", help="Целевая ветка (develop, release/…)."),
    title: Optional[str] = typer.Option(None, "--title", help="Заголовок (по умолчанию из работы: «KEY: название»)."),
    text: Optional[str] = typer.Option(None, "--text", "-m", help="Описание."),
    text_file: Optional[str] = typer.Option(None, "--file", "-F", help="Файл с описанием; «-» — stdin."),
    from_job: Optional[int] = typer.Option(None, "--from-job", help="Заголовок и описание из журнала работы."),
    reviewers: Optional[list[str]] = typer.Option(None, "--reviewer", "-r", help="Логин ревьювера (повторяй)."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта / owner."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug / имя репозитория."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, что будет создано."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Создать. Без флага — превью."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Создать PR (ВНЕШНЯЯ запись, только с --yes). Ветка должна быть уже запушена."""
    body = _read_description(text, text_file) or ""
    with _service_with_prs() as svc:
        try:
            result = svc.create_pr_for_job(project, repo, source=source, target=target, title=title,
                                           description=body, reviewers=list(reviewers or []),
                                           from_job=from_job, dry_run=dry_run or not yes)
        except (BitbucketError, GitHubError, ValueError) as exc:
            if json_out:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                err.print(str(exc), markup=False)
            raise typer.Exit(code=1) from exc
        if dry_run or not yes:
            preview = result
            branch, title, body = preview["from"], preview["title"], preview["description"]
            if json_out:
                _emit_json({"ok": False, "reason": "dry_run" if dry_run else "confirm_required", **preview,
                            "hint": "Показать пользователю и повторить с --yes"})
                raise typer.Exit(code=0)
            console.print(f"[bold]PR {branch} → {target}[/bold]\n[cyan]{title}[/cyan]"
                          + (f"\nревьюверы: {', '.join(preview['reviewers'])}" if reviewers else "")
                          + (f"\n\n{body}" if body else ""))
            console.print("[dim]--dry-run: ничего не создано.[/dim]" if dry_run else
                          "[yellow]Превью[/yellow] — добавь --yes, чтобы создать.")
            raise typer.Exit(code=0 if dry_run else 1)
    if json_out:
        _emit_json({"ok": True, **result})
    else:
        console.print(f"✓ PR #{result['id']} создан: {result.get('url') or result['title']}", markup=False)
        if result.get("warning"):
            err.print(result["warning"], markup=False)


@app.command("pr-review")
def pr_review(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    status: str = typer.Argument(..., help="approve | needs-work | unapprove"),
    text: Optional[str] = typer.Option(None, "--text", "-m",
        help="Текст отзыва (у GitHub обязателен для needs-work; у Bitbucket уходит отдельным комментом)."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта / owner."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug / имя репозитория."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Поставить статус. Без флага — превью."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Мой статус ревью на PR (ВНЕШНЯЯ запись — только с --yes)."""
    mapping = {"approve": "APPROVED", "approved": "APPROVED", "needs-work": "NEEDS_WORK",
               "needs_work": "NEEDS_WORK", "unapprove": "UNAPPROVED", "unapproved": "UNAPPROVED"}
    st = mapping.get(status.lower())
    if st is None:
        err.print("[red]Статус: approve | needs-work | unapprove[/red]")
        raise typer.Exit(code=1)
    if not yes:
        console.print(f"[yellow]Превью[/yellow] (ничего не изменено, добавь --yes): PR #{pr_id} → {st}"
                      + (f"\n{text}" if text else ""))
        raise typer.Exit(code=1)
    with _service_with_prs() as svc:
        try:
            result = svc.pr_review(project, repo, pr_id, st, body=text or "")
            if text and svc.bitbucket is not None:
                # у Bitbucket статус без текста; замечание — отдельным общим комментом
                svc.pr_comment_add(project, repo, pr_id, text)
        except (BitbucketError, GitHubError, ValueError) as exc:
            if json_out:
                _emit_json({"ok": False, "pr": pr_id, "error": str(exc)})
            else:
                err.print(f"[red]✗[/red] PR #{pr_id}: статус не поставлен — {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json({"ok": True, "pr": pr_id, "status": st, "result": result})
    else:
        console.print(f"[green]✓[/green] PR #{pr_id}: мой статус ревью — {st}")


# --------------------------------------------------------------------------- #
# pr-task: задачи на комментах PR (Bitbucket tasks) — чек-лист правок
# --------------------------------------------------------------------------- #

pr_task_app = typer.Typer(
    help="Задачи на комментах PR (ВНЕШНЯЯ запись в Bitbucket): чек-лист «что поправить»."
)
app.add_typer(pr_task_app, name="pr-task")


def _render_pr_tasks(tasks: list) -> None:
    if not tasks:
        console.print("[dim]Задач в PR нет.[/dim]")
        return
    for t in tasks:
        mark = "[green]☑[/green]" if t.resolved else "[yellow]☐[/yellow]"
        anchor = f" [dim]коммент #{t.comment_id}[/dim]" if t.comment_id else ""
        console.print(f"  {mark} [dim]#{t.id}[/dim] {t.text}{anchor}  [dim]{t.author}[/dim]")
    open_n = sum(1 for t in tasks if not t.resolved)
    console.print(f"[dim]открытых {open_n}, закрытых {len(tasks) - open_n}[/dim]")


@pr_task_app.command("list")
def pr_task_list(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта Bitbucket."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug репозитория."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Все задачи PR: открытые и закрытые, с комментом-якорем."""
    with _service_with_prs() as svc:
        try:
            tasks = svc.pr_tasks(project, repo, pr_id)
        except ValueError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json([t.model_dump() for t in tasks])
    else:
        _render_pr_tasks(tasks)


@pr_task_app.command("add")
def pr_task_add(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    text: str = typer.Argument(..., help=f"Текст задачи — до {models.PR_TASK_MAX_WORDS} слов, формулирует пользователь."),
    comment: Optional[int] = typer.Option(None, "--comment", "-c",
        help="id комментария-якоря (любого, включая свой). Без него jwu оставит свой коммент."),
    comment_text: Optional[str] = typer.Option(None, "--comment-text",
        help="Текст своего коммента-якоря (по умолчанию — текст задачи)."),
    path: Optional[str] = typer.Option(None, "--file", help="Файл для inline-коммента (без --comment)."),
    line: Optional[int] = typer.Option(None, "--line", help="Строка файла для inline-коммента."),
    project: Optional[str] = typer.Option(None, "--project", help="Ключ проекта Bitbucket."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Slug репозитория."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Создать. Без флага — только показать, что будет создано."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Повесить задачу на коммент PR (ВНЕШНЯЯ запись — только с --yes)."""
    try:
        text = models.check_task_text(text)
    except ValueError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    where = (f"коммент #{comment}" if comment is not None
             else f"свой inline-коммент {path}:{line}" if path
             else "свой общий коммент")
    if not yes:
        console.print("[yellow]Превью[/yellow] (ничего не создано, добавь --yes):")
        console.print(f"  PR #{pr_id} · {where} · задача: «{text}»")
        raise typer.Exit(code=1)
    with _service_with_prs() as svc:
        try:
            task = svc.pr_task_add(project, repo, pr_id, text, comment_id=comment,
                                   comment_text=comment_text, path=path, line=line)
        except (ValueError, BitbucketError) as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(task.model_dump())
    else:
        console.print(f"[green]Задача #{task.id} создана[/green] на комменте #{task.comment_id}: {task.text}")


def _pr_task_state(task_ids: list[int], state: str, yes: bool, json_out: bool) -> None:
    verb = "закрыть" if state == "RESOLVED" else "снова открыть"
    if not yes:
        console.print(f"[yellow]Превью[/yellow] (ничего не изменено, добавь --yes): "
                      f"{verb} задачи {', '.join(f'#{t}' for t in task_ids)}")
        raise typer.Exit(code=1)
    with _service_with_prs() as svc:
        try:
            tasks = svc.pr_task_set_state(task_ids, state)
        except (ValueError, BitbucketError) as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json([t.model_dump() for t in tasks])
    else:
        for t in tasks:
            mark = "[green]☑[/green]" if t.resolved else "[yellow]☐[/yellow]"
            console.print(f"  {mark} #{t.id} {t.text}")


@pr_task_app.command("done")
def pr_task_done(
    task_ids: list[int] = typer.Argument(..., help="id задач (одна или несколько)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Закрыть. Без флага — превью."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Пометить задачи сделанными (RESOLVED). Одно подтверждение на всю пачку."""
    _pr_task_state(task_ids, "RESOLVED", yes, json_out)


@pr_task_app.command("reopen")
def pr_task_reopen(
    task_ids: list[int] = typer.Argument(..., help="id задач."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Открыть заново. Без флага — превью."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Снова открыть закрытые задачи."""
    _pr_task_state(task_ids, "OPEN", yes, json_out)


# --------------------------------------------------------------------------- #
# notify: уведомления после синка (Telegram)
# --------------------------------------------------------------------------- #

notify_app = typer.Typer(
    help="Уведомления после синка в Telegram: проверка настройки и тестовое сообщение."
)
app.add_typer(notify_app, name="notify")


@notify_app.command("settings")
def notify_settings(
    off: list[str] = typer.Option([], "--off", help="Выключить группу: builds, my_prs, review, tasks, qa, mentions, participate."),
    on: list[str] = typer.Option([], "--on", help="Включить группу обратно."),
    kind_off: list[str] = typer.Option([], "--kind-off", help="Выключить отдельный вид события (new_pr_commit и т.п.)."),
    kind_on: list[str] = typer.Option([], "--kind-on", help="Включить вид события обратно."),
    quiet: Optional[str] = typer.Option(None, "--quiet", help="Не беспокоить: «10-16, 22-08» (сколько угодно диапазонов) или off."),
    quiet_days: Optional[str] = typer.Option(None, "--quiet-days", help="Дни тишины целиком: sat,sun или off."),
    global_: bool = typer.Option(False, "--global", help="Тихие часы — общие для всех воркспейсов."),
    inherit: bool = typer.Option(False, "--inherit", help="Тихие часы воркспейса — как в общих."),
    as_json: bool = typer.Option(False, "--json"),
) -> None:
    """Какие уведомления слать в этом воркспейсе и когда не беспокоить (в тишину — копятся, потом сводкой)."""
    from ..core import notify, notifyprefs as np

    def days_of(raw: str) -> set:
        days = set() if raw.strip().lower() in ("off", "-", "") else {d.strip().lower() for d in raw.split(",")}
        if days - set(np.DAYS):
            raise np.PrefsError(f"Дни: {', '.join(np.DAYS)}")
        return days

    with _store() as store:
        p = np.load(store)
        try:
            for name in off:
                if p.on(name):
                    np.toggle(p, name)
            for name in on:
                if not p.on(name):
                    np.toggle(p, name)
            bad = [k for k in kind_off + kind_on if k not in notify.NOTABLE_KINDS]
            if bad:
                raise np.PrefsError(f"Нет таких видов: {', '.join(bad)}. Есть: {', '.join(notify.DEFAULT_KINDS)}")
            p.kinds_off = (p.kinds_off | set(kind_off)) - set(kind_on)
            if global_:
                g = np.load_global(store)
                if quiet is not None:
                    g.ranges = np.parse_ranges(quiet)
                if quiet_days is not None:
                    g.days = days_of(quiet_days)
                np.save_global(store, g)
            elif quiet is not None or quiet_days is not None:
                if quiet is not None:
                    p.quiet.ranges = np.parse_ranges(quiet)
                if quiet_days is not None:
                    p.quiet.days = days_of(quiet_days)
                p.own_quiet = True
            if inherit:
                p.own_quiet = False
        except np.PrefsError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=2)
        if off or on or kind_off or kind_on or inherit or (not global_ and (quiet is not None or quiet_days is not None)):
            np.save(store, p)
        p = np.load(store)
        g = np.load_global(store)
        held = len(np.held(store))
    if as_json:
        _emit_json({"groups": {x: p.on(x) for x in list(np.GROUPS) + list(np.TOGGLES)},
                    "kinds": p.kinds(), "kinds_off": sorted(p.kinds_off), "quiet": p.quiet_label(),
                    "quiet_own": p.own_quiet, "quiet_global": g.label(), "quiet_now": p.is_quiet(), "held": held})
        return
    for x, (title, _) in np.GROUPS.items():
        console.print(f"{'✅' if p.on(x) else '🔕'} {title} [dim]({x})[/dim]", highlight=False)
    for x, title in np.TOGGLES.items():
        console.print(f"{'✅' if p.on(x) else '🔕'} {title} [dim]({x})[/dim]", highlight=False)
    if p.kinds_off:
        console.print(f"Выключены события: {', '.join(sorted(p.kinds_off))}", highlight=False)
    console.print(f"🌙 Не беспокоить: {p.quiet_label()}" + ("" if p.own_quiet else " (как в общих)")
                  + (" · сейчас тихо" if p.is_quiet() else "") + (f" · отложено {held}" if held else ""), highlight=False)
    console.print(f"🌐 Общие: {g.label()}", highlight=False)


@notify_app.command("status")
def notify_status(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Настроены ли уведомления в этом воркспейсе и какие события уходят."""
    from ..core import notifyprefs

    with _open_store() as store:
        ws = _resolve_workspace(store)
        local_ops.select_workspace(store, ws.id)
        cfg = workspaces.config_for_workspace(store, ws)
        token = bool(telegram_token(cfg))
        chat = cfg.telegram.chat_id
        sender = notify.notifier_from_config(cfg)
        try:
            held, unrouted = notifyprefs.queue_counts(store, sender)
        finally:
            if sender is not None:
                sender.close()
    info = {
        "workspace": ws.slug, "chat_id": chat, "token": token,
        "enabled": bool(chat and token),
        "held": held, "unrouted": unrouted,
        "kinds": list(notify.DEFAULT_KINDS) + ["new_mention"],
    }
    if json_out:
        _emit_json(info)
        return
    if info["enabled"]:
        console.print(f"[green]Уведомления включены[/green] · чат {chat}")
    else:
        missing = [n for n, ok in (("chat_id", bool(chat)), ("токен бота", token)) if not ok]
        console.print(f"[yellow]Уведомления выключены[/yellow] — не задано: {', '.join(missing)}. "
                      f"Настроить: [cyan]jwu configure --non-interactive --telegram-chat <id> "
                      f"--telegram-token <token>[/cyan]")
    if held:
        console.print(f"Отложено уведомлений: {held}. Без подтверждённого получателя: {unrouted}.")
    console.print("События: " + ", ".join(
        notify.NOTABLE_KINDS.get(k, k) for k in notify.DEFAULT_KINDS) + ", 📣 упоминание")


@notify_app.command("poll")
def notify_poll(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Забрать ответы боту в Telegram и записать их заметками-контекстом (демон делает это сам)."""
    with _service() as svc:
        try:
            written = svc.poll_telegram_replies()
        except notify.NotifyError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(written)
        return
    if not written:
        console.print("[dim]Новых сообщений боту нет (или уведомления не настроены).[/dim]")
    for w in written:
        if w["kind"] == "note":
            console.print(f"[green]📝 {w['key']}[/green] {w['text']}")
        elif w["kind"] == "command":
            console.print(f"[cyan]{w['text']}[/cyan] → ответ отправлен")
        else:
            console.print(f"[dim]пропущено: {w.get('text', '')[:60]}[/dim]")


@notify_app.command("test")
def notify_test(
    text: str = typer.Option("jwu: тестовое уведомление ✅", "--text", help="Текст сообщения."),
) -> None:
    """Отправить тестовое сообщение в настроенный чат (проверка токена и chat_id)."""
    with _open_store() as store:
        ws = _resolve_workspace(store)
        cfg = workspaces.config_for_workspace(store, ws)
        sender = notify.notifier_from_config(cfg)
        if sender is None:
            err.print("[red]Уведомления не настроены[/red] — см. jwu notify status")
            raise typer.Exit(code=1)
        try:
            me = sender.get_me()
            sender.send(f"<b>jwu · {ws.slug}</b>\n{text}")
        except notify.NotifyError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
        finally:
            sender.close()
    console.print(f"[green]Отправлено[/green] ботом @{me.get('username', '?')} в чат {cfg.telegram.chat_id}")


@workspace_app.command("thresholds")
def workspace_thresholds(
    stale_pr: Optional[int] = typer.Option(None, "--stale-pr", help="Дней без движения, после которых мой PR застрял."),
    approval_wait: Optional[int] = typer.Option(None, "--approval-wait", help="Дней ожидания апрувов до «пнуть»."),
    review_wait: Optional[int] = typer.Option(None, "--review-wait", help="Дней, сколько чужой PR может ждать моего ревью."),
    testing: Optional[int] = typer.Option(None, "--testing", help="Дней задачи на тестах без движения."),
    mention: Optional[int] = typer.Option(None, "--mention-days", help="Давность упоминаний в кратком дневном анализе."),
    reset: bool = typer.Option(False, "--reset", help="Вернуть дефолты."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Пороги «давно» для дневного анализа: показать или задать (настройка воркспейса)."""
    from ..core import thresholds as th_mod

    with _store() as store:
        wid = local_ops.workspace_id(store)
        if reset:
            th = th_mod.reset(store, wid)
        else:
            th = th_mod.save(store, wid, stale_pr_days=stale_pr, approval_wait_days=approval_wait,
                             review_wait_days=review_wait, testing_days=testing, mention_days=mention)
    if json_out:
        _emit_json(th.as_dict())
        return
    labels = {
        "stale_pr_days": "мой PR без движения", "approval_wait_days": "мой PR ждёт апрувов",
        "review_wait_days": "чужой PR ждёт моего ревью", "testing_days": "задача на тестах",
        "mention_days": "упоминания в кратком анализе",
    }
    for name, value in th.as_dict().items():
        console.print(f"  {labels[name]:<32} {value} дн   [dim]--{name.replace('_days', '').replace('_', '-')}[/dim]")


# --------------------------------------------------------------------------- #
# mentions: упоминания меня — список, прочитано, архив (без дашборда)
# --------------------------------------------------------------------------- #

mentions_app = typer.Typer(help="Упоминания меня в комментариях: список, пометить прочитанными, архив.")
app.add_typer(mentions_app, name="mentions")


def _render_mentions(items: list) -> None:
    if not items:
        console.print("[dim]Упоминаний нет.[/dim]")
        return
    for m in items:
        mark = "[yellow]●[/yellow]" if not m.seen else "[dim]○[/dim]"
        what = m.summary or (m.source if m.from_chat else "")
        console.print(f"{mark} [dim]#{m.id}[/dim] [cyan]{escape(m.where)}[/cyan] [dim]{fmt_dt(m.created)} · {m.author}[/dim] — {escape(what)}")
        console.print(f"    {' '.join((m.text or '').split())[:240]}")


@mentions_app.command("list")
def mentions_list(
    unseen: bool = typer.Option(False, "--unseen", "-u", help="Только непрочитанные."),
    limit: int = typer.Option(50, "--limit", "-n", help="Сколько показать."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Упоминания меня, свежие сверху. Без сети — из памяти последнего синка."""
    with _read_store() as store:
        items = local_ops.mentions(store, unseen=unseen, limit=limit)
    items = items[:limit]
    if json_out:
        _emit_json([m.model_dump() for m in items])
    else:
        _render_mentions(items)


@mentions_app.command("read")
def mentions_read(
    ids: Optional[list[int]] = typer.Argument(None, help="id упоминаний (пусто с --all — все)."),
    all_: bool = typer.Option(False, "--all", help="Пометить прочитанными все."),
) -> None:
    """Пометить упоминания прочитанными (снять точку в дашборде и «· новое» в анализе)."""
    if not ids and not all_:
        err.print("[red]Укажи id упоминаний или --all.[/red]")
        raise typer.Exit(code=1)
    with _store() as store:
        local_ops.mark_seen(store, None if all_ else list(ids or []))
    console.print("[green]Готово.[/green]")


@mentions_app.command("archive")
def mentions_archive(
    older_than: int = typer.Option(30, "--older-than", help="Удалить упоминания старше N дней."),
    include_unseen: bool = typer.Option(False, "--include-unseen", help="Удалять и непрочитанные."),
) -> None:
    """Убрать старые упоминания из памяти (по умолчанию — только прочитанные)."""
    with _store() as store:
        n = local_ops.archive_mentions(store, older_than_days=older_than, seen_only=not include_unseen)
    console.print(f"[green]Удалено упоминаний: {n}[/green]")


# --------------------------------------------------------------------------- #
# doctor: что не так с окружением и доступами — одной командой
# --------------------------------------------------------------------------- #


@app.command()
def doctor(
    offline: bool = typer.Option(False, "--offline", help="Не ходить в сеть (без проверки доступов и Telegram)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Диагностика: БД, воркспейс и его папки, конфиг, доступы, демон, MCP, скиллы, версия."""
    from ..core import doctor as doc

    try:
        _prepare_db()
    except ConfigError as exc:
        err.print(f"[red]Ошибка БД:[/red] {exc}")
        raise typer.Exit(code=1)
    with local_ops.open_database(db_path()) as store:
        checks = doc.run(store, explicit_workspace=_WORKSPACE_ARG, network=not offline)
    bad = sum(1 for c in checks if c.status == "fail")
    if json_out:
        _emit_json([c.__dict__ for c in checks])
        if bad:
            raise typer.Exit(code=1)
        return
    icon = {"ok": "[green]✓[/green]", "warn": "[yellow]![/yellow]", "fail": "[red]✗[/red]", "skip": "[dim]·[/dim]"}
    for c in checks:
        console.print(f"{icon.get(c.status, '?')} [bold]{c.name}[/bold]: {c.detail}")
        if c.hint and c.status in ("warn", "fail"):
            console.print(f"    [dim]→ {c.hint}[/dim]")
    warn = sum(1 for c in checks if c.status == "warn")
    console.print(f"\n[dim]проверок {len(checks)}: ошибок {bad}, предупреждений {warn}[/dim]")
    if bad:
        raise typer.Exit(code=1)


# --------------------------------------------------------------------------- #
# backup / restore: переезд между машинами одной командой в обе стороны
# --------------------------------------------------------------------------- #


@app.command()
def backup(
    out: Optional[str] = typer.Option(None, "--out", "-o",
        help="Файл или каталог для архива (по умолчанию jwu-backup-<дата>.tar.gz в каталоге данных jwu: backups/)."),
    no_secrets: bool = typer.Option(False, "--no-secrets", help="Без таблицы секретов, конфига и дополнений. Содержит личные данные."),
    no_extras: bool = typer.Option(False, "--no-extras", help="Не класть проектные субагенты/скиллы из ~/.claude."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Собрать архив: БД (консистентная копия), config.toml, проектные субагенты и скиллы, RESTORE.md."""
    from ..core import backup as bk

    try:
        _prepare_db()
        report = bk.create_backup(Path(out) if out else None, with_secrets=not no_secrets,
                                  extras=not no_extras)
    except (bk.BackupError, ConfigError) as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if json_out:
        _emit_json({"archive": str(report.archive), "files": report.files,
                    "with_secrets": report.with_secrets, "size": report.size, "notes": report.notes})
        return
    console.print(f"[green]Бэкап собран:[/green] {report.archive} ({_size_human(report.size)})")
    console.print("  " + ", ".join(report.files))
    if report.with_secrets:
        console.print("[yellow]В архиве токены в открытом виде[/yellow] — передавать только по "
                      "защищённому каналу, после переноса удалить.")
    for note in report.notes:
        console.print(note, style="yellow", markup=False)


@app.command()
def restore(
    archive: str = typer.Argument(..., help="Архив jwu-backup-*.tar.gz."),
    db_only: bool = typer.Option(False, "--db-only", help="Только БД, без конфига и ~/.claude."),
    force: bool = typer.Option(False, "--force", help="Заменить существующие файлы, сохранив копию каждого."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Показать, что будет сделано."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Разложить архив по местам: БД, config.toml (путь к БД под эту машину), субагенты и скиллы."""
    from ..core import backup as bk

    try:
        report = bk.restore_backup(Path(archive), db_only=db_only, force=force, dry_run=dry_run)
    except bk.BackupError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if json_out:
        _emit_json(report.__dict__)
        return
    head = "[yellow]Сухой прогон[/yellow]" if dry_run else "[green]Восстановлено[/green]"
    console.print(f"{head} из {report.archive}")
    console.print(f"  БД → {report.db}" + (f"  [dim](старая: {report.db_backup})[/dim]" if report.db_backup else ""))
    if report.config:
        console.print(f"  конфиг → {report.config}")
    for target, previous in report.backups.items():
        if target != report.db:
            console.print(f"  копия {target} → {previous}", markup=False)
    for e in report.extras:
        console.print(f"  ~/.claude/{e}")
    for n in report.notes:
        console.print(f"  [dim]{n}[/dim]")


# --------------------------------------------------------------------------- #
# memory: память отдельно от кэша — экспорт / импорт / синк через git
# --------------------------------------------------------------------------- #

memory_app = typer.Typer(
    help="Память (работы, заметки, правила, фичи, воркспейсы) как JSON: экспорт, импорт, синк через git."
)
app.add_typer(memory_app, name="memory")


@memory_app.command("export")
def memory_export(
    dest: Optional[str] = typer.Option(None, "--dir", "-d",
        help="Каталог (по умолчанию ~/.local/share/jwu/memory)."),
    summary_only: bool = typer.Option(False, "--summary-only", help="Только общие счётчики в JSON, без записи файлов."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Приватная память всех контуров, включая архивные, с путями и текстами."""
    if summary_only:
        if dest:
            raise typer.BadParameter("--summary-only нельзя сочетать с --dir")
        with _read_store() as store:
            _emit_json(memory.summary_counts(store))
        return
    with _open_store() as store:
        try:
            report = memory.export_memory(store, Path(dest) if dest else None)
        except (memory.MemoryError, OSError) as exc:
            typer.echo(f"Экспорт остановлен: {exc}", err=True)
            raise typer.Exit(1) from exc
    if json_out:
        _emit_json(report.__dict__)
    else:
        console.print(f"[green]Экспорт:[/green] {report.summary()}")


@memory_app.command("import")
def memory_import(
    src: Optional[str] = typer.Argument(None, help="Каталог памяти (по умолчанию ~/.local/share/jwu/memory)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Только посчитать, что изменится."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Слить память из каталога в БД: по естественным ключам, без дублей, ничего не удаляя."""
    with _open_store() as store:
        try:
            report = memory.import_memory(store, Path(src) if src else None, dry_run=dry_run)
        except memory.MemoryError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(report.__dict__)
    else:
        console.print(f"[green]Импорт:[/green] {report.summary()}")


@memory_app.command("sync")
def memory_sync(
    repo: Optional[str] = typer.Option(None, "--repo", "-r",
        help="Git-каталог памяти (запоминается; по умолчанию — прошлый или ~/.local/share/jwu/memory)."),
    push: bool = typer.Option(False, "--push", help="Отправить память всех workspace, включая архивные, в upstream."),
    no_push: bool = typer.Option(False, "--no-push", help="Оставить коммиты локально (по умолчанию)."),
    message: Optional[str] = typer.Option(None, "--message", "-m", help="Текст коммита."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Синхронизировать все workspace, включая архивные. Отправка только с --push."""
    if push and no_push:
        raise typer.BadParameter("--push и --no-push несовместимы")
    with _open_store() as store:
        try:
            result = memory.sync_memory(store, Path(repo) if repo else None, push=push,
                                        message=message)
        except memory.MemoryError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(result)
    else:
        console.print(f"[green]Память синхронизирована[/green] · {result['repo']}")
        for k in ("import", "export"):
            if result.get(k):
                console.print(f"  {k}: {result[k]}")
        console.print(f"  pull: {'да' if result['pulled'] else '—'} · commit: {'да' if result['committed'] else 'нечего'}"
                      f" · push: {'да' if result['pushed'] else '—'}")


# --------------------------------------------------------------------------- #
# daemon: фоновый синк без дашборда
# --------------------------------------------------------------------------- #

daemon_app = typer.Typer(
    help="Фоновый синк всех контуров без открытого дашборда: цикл и установка службой."
)
app.add_typer(daemon_app, name="daemon")


def _daemon_open_store() -> Store:
    return _open_store()


@daemon_app.command("run")
def daemon_run(
    interval: int = typer.Option(
        daemon.DEFAULT_INTERVAL, "--interval", "-i",
        help=f"Пауза между проходами, сек (минимум {daemon.MIN_INTERVAL}); отсчёт от конца прохода.",
    ),
    once: bool = typer.Option(False, "--once", help="Один проход и выход (для cron/проверки)."),
    quiet: bool = typer.Option(False, "--quiet", help="Не слать стартовое сообщение в Telegram."),
    poll_interval: int = typer.Option(daemon.DEFAULT_POLL_INTERVAL, "--poll-interval",
        help="Long polling бота Telegram между проходами: сколько секунд запрос ждёт сообщение "
             "(реакция мгновенная; 0 — обычный опрос раз в секунду)."),
) -> None:
    """Цикл: синк каждого контура с внешним провайдером → хуки после синка → пауза.

    Один экземпляр на машину (файловый лок). Обычно запускается службой
    (`jwu daemon install`), руками — для проверки: `jwu daemon run --once`.
    При старте пишет в настроенные чаты Telegram, что поднялся; `jwu daemon kick` —
    внеплановый проход прямо сейчас.
    """
    for warn in warn_if_cloud_path(db_path()):
        daemon.log(f"⚠ {warn}")
    try:
        daemon.run_loop(_daemon_open_store, interval=interval, once=once, announce=not quiet,
                        poll_interval=poll_interval)
    except daemon.DaemonError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    except KeyboardInterrupt:
        daemon.log("остановлен пользователем")


@daemon_app.command("install")
def daemon_install(
    interval: int = typer.Option(daemon.DEFAULT_INTERVAL, "--interval", "-i",
                                 help="Пауза между проходами, сек."),
    jwu_bin: Optional[str] = typer.Option(None, "--jwu-bin", help="Путь до исполняемого jwu (по умолчанию — текущий)."),
) -> None:
    """Поставить демон службой: launchd (macOS) или systemd --user (Linux), автозапуск при входе."""
    try:
        for msg in daemon.install(interval, jwu_bin=jwu_bin):
            console.print(msg)
    except daemon.DaemonError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)


@daemon_app.command("kick")
def daemon_kick() -> None:
    """Разбудить демон: проход по всем контурам прямо сейчас, не дожидаясь интервала."""
    try:
        pid = daemon.kick()
    except daemon.DaemonError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if pid is None:
        err.print("[yellow]Демон не запущен.[/yellow] Разовый проход: jwu daemon run --once; "
                  "службой: jwu daemon install")
        raise typer.Exit(code=1)
    console.print(f"[green]Сигнал отправлен[/green] демону (pid {pid}) — проход начнётся сейчас, "
                  f"итог: jwu daemon status / лог {daemon.log_path()}")


@daemon_app.command("uninstall")
def daemon_uninstall() -> None:
    """Снять службу и удалить её файл."""
    for msg in daemon.uninstall():
        console.print(msg)


@daemon_app.command("status")
def daemon_status(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Установлена ли служба, жив ли процесс, когда был последний проход."""
    with _open_store() as store:
        info = daemon.status(store)
    if json_out:
        _emit_json(info)
        return
    yes = lambda v: "[green]да[/green]" if v else "[dim]нет[/dim]"  # noqa: E731
    console.print(f"служба установлена: {yes(info['installed'])}  ({info['service_file']})")
    console.print(f"служба загружена:   {yes(info['service_loaded'])}")
    pid = f" (pid {info['pid']})" if info["pid"] else ""
    console.print(f"процесс работает:   {yes(info['running'])}{pid}")
    console.print(f"последний проход:   {info['last_pass'] or '—'}  {info['last_summary'] or ''}")
    queue = info["sync_queue"]
    console.print(f"запросы /sync: {queue['requests']}, ожидают доставки: {queue['awaiting_delivery']}, "
                  f"исход неизвестен: {queue['delivery_unknown']}")
    if queue["notifications_unknown"]:
        console.print(f"уведомления синка без подтверждения: {queue['notifications_unknown']}")
    for slug, state in info["workspaces"].items():
        failed = ", ".join(state.get("failed", []))
        console.print(f"  {slug}: последний успех {state.get('success') or '—'}"
                      + (f"; не обновились: {failed}" if failed else ""), markup=False)
    for name, task in info["tasks"].items():
        console.print(f"  {name}: {task['duration_ms']} мс, успех {task['success'] or '—'}, "
                      f"ошибок подряд {task['consecutive_errors']} {task['error'] or ''}", markup=False)
    if info.get("pass_in_progress"):
        console.print(f"[yellow]идёт синк:[/yellow]          начат {info['pass_in_progress']}")
    console.print(f"лог: [dim]{info['log']}[/dim]")


# --------------------------------------------------------------------------- #
# dashboard
# --------------------------------------------------------------------------- #


def _full_sync_dashboard() -> DashboardData:
    """Полный синк всех секций + снимок из памяти (для --sync и авто-синка дашборда).

    В отличие от _service(), ошибки доступа (JiraError/BitbucketError) НЕ гасятся в
    typer.Exit, а пробрасываются: дашборд показывает их в статусе/уведомлении сам,
    а не печатает в stderr поверх TUI (иначе в уведомление прилетала пустая строка).
    """
    _prepare_db()
    with local_ops.open_database(db_path()) as probe:
        ws = workspaces.resolve_workspace(probe, explicit=_WORKSPACE_ARG)
    with Service.for_workspace(ws) as svc:
        svc.sync()
        return svc.dashboard()


def _memory_dashboard() -> DashboardData:
    """Снимок из памяти без сети (для быстрого авто-обновления локальных вкладок)."""
    with _store() as store:
        return dashboard_from_memory(store)


def _ack_changes() -> DashboardData:
    """Очистить ВСЕ накопленные изменения и вернуть свежий снимок (клавиша C в TUI)."""
    with _store() as store:
        local_ops.acknowledge(store)
        return dashboard_from_memory(store)


def _clear_changes(pairs: list[tuple[str, str]]) -> DashboardData:
    """Очистить изменения активной секции (клавиша c / кнопка ✕ очистить)."""
    with _store() as store:
        local_ops.acknowledge(store, pairs)
        return dashboard_from_memory(store)


def _mentions_seen(mention_ids: Optional[list[int]]) -> DashboardData:
    """Пометить упоминания прочитанными: перечисленные либо все (None)."""
    with _store() as store:
        local_ops.mark_seen(store, mention_ids)
        return dashboard_from_memory(store)


@app.command()
def web(
    allow: list[str] = typer.Option(..., "--allow", help="Разрешённый slug. Можно повторять."),
    port: int = typer.Option(0, min=0, max=65535),
    admin: bool = typer.Option(False, "--admin", help="Разрешить подтверждаемые действия владельца."),
    component: str = typer.Option("", "--component", help="Исходный компонент назначенного чата OpenCode."),
    server: str = typer.Option("", "--server", help="Профиль сервера назначенного чата."),
    bind: str = typer.Option("127.0.0.1", help="Адрес интерфейса. Для частной сети обязателен mTLS."),
    hostname: str = typer.Option("", help="DNS-имя Dashboard из сертификата шлюза."),
    cert: Optional[Path] = typer.Option(None, help="Цепочка сертификатов шлюза в PEM."),
    key: Optional[Path] = typer.Option(None, help="Закрытый ключ шлюза в PEM."),
    client_ca: Optional[Path] = typer.Option(None, help="Выделенный CA сертификатов устройств владельца."),
    opencode: bool = typer.Option(False, "--opencode", help="Предоставить выбранные контуры клиентам локального сервера OpenCode."),
):
    """Открыть локальный Dashboard из терминала владельца. По умолчанию только чтение."""
    from ..web.server import serve

    if not _owner_terminal():
        raise typer.BadParameter("Запустите из отдельного терминала владельца.")
    if _WORKSPACE_ARG and set(allow) != {_WORKSPACE_ARG}:
        raise typer.BadParameter("--workspace ограничивает список --allow одним воркспейсом.")
    try:
        if opencode and admin and not typer.confirm(
            "Все клиенты и плагины этого сервера OpenCode получат действия владельца в выбранных контурах, "
            "а также выбор чата очистки, чтение и изменение общей памятки всей установки. "
            "Запуск чата и запрос инвентаризации расходуют лимит модели. Разрешить?",
            default=False,
        ):
            raise typer.Exit(1)
        serve(db_path(), allow, admin, port, component, server, opencode=opencode, bind=bind, hostname=hostname,
              cert=cert, key=key, client_ca=client_ca)
    except (ValueError, OSError) as exc:
        raise typer.BadParameter(str(exc)) from exc


@app.command()
def dashboard(
    do_sync: bool = typer.Option(False, "--sync", help="Сначала синхронизировать все секции."),
    auto_update: bool = typer.Option(
        False, "--auto-update", "-a",
        help="Авто-обновление: локальные вкладки (Работы/Фичи) — раз в 5с, "
             "сетевые таблицы — раз в 10 мин, открытая задача/PR — раз в минуту.",
    ),
    fast_interval: float = typer.Option(
        5.0, "--fast-interval", help="Интервал авто-обновления локальных вкладок (Работы/Фичи), сек."),
    slow_interval: float = typer.Option(
        900.0, "--slow-interval", help="Интервал авто-синка сетевых таблиц (задачи/PR), сек. Отсчёт ведётся от ОКОНЧАНИЯ предыдущего синка."),
    detail_interval: float = typer.Option(
        60.0, "--detail-interval", help="Интервал авто-дотягивания открытой задачи/PR из сети, сек."),
    index_interval: float = typer.Option(
        120.0, "--index-interval",
        help="Интервал переиндексации папок воркспейса (git-ветки в «Структуре»), сек. "
             "0 — только при открытии дашборда. Работает и без -a: индексация локальная."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON вместо TUI (для Claude)."),
) -> None:
    """Дашборд: задачи на мне, упоминания, PR и изменения. По умолчанию — из памяти."""
    # _full_sync_dashboard пробрасывает ошибки доступа (для авто-синка TUI); в
    # синхронных ветках команды показываем их так же чисто, как остальные команды.
    def _initial_sync() -> DashboardData:
        try:
            return _full_sync_dashboard()
        except (JiraError, BitbucketError, GitHubError) as exc:
            err.print(f"[red]Ошибка авторизации:[/red] {exc}")
            raise typer.Exit(code=1)

    if json_out:
        data = _initial_sync() if do_sync else dashboard_from_memory(_store())
        _emit_json(data.to_json_dict())
        return

    # TUI: начальные данные — из памяти (без токенов); refresh активной вкладки — по сети, лениво.
    # Если воркспейс определить не удалось (папка ни к одному не привязана и активного нет) —
    # не падаем, а стартуем с экрана выбора: дашборд без контура показывать нечего.
    needs_picker = False
    try:
        with _open_store() as store:
            # Дашборд открывается там, где его закрыли (prefer_active): его держат одним
            # окном и переключают воркспейс руками — папка запуска тут не указ. Выбор
            # сразу и закрепляем, чтобы следующий запуск был предсказуем без «W».
            global _WORKSPACE_ARG
            ws = workspaces.resolve_workspace(
                store, explicit=_WORKSPACE_ARG, prefer_active=True)
            workspaces.set_active(store, ws)
            _WORKSPACE_ARG = ws.slug
            local_ops.select_workspace(store, ws.id)
            data = _initial_sync() if do_sync else dashboard_from_memory(store)
            cfg = workspaces.config_for_workspace(store, ws)
    except workspaces.WorkspaceNotSelected:
        needs_picker = True
        data = DashboardData()
        cfg = load_config()

    from .dashboard import JwuDashboard  # ленивый импорт textual

    env_label = ""
    if cfg.jira.base_url:
        env_label = (f"{cfg.jira.project} @ "
                     f"{urlparse(cfg.jira.base_url).netloc or cfg.jira.base_url}")

    JwuDashboard(
        data,
        memory_fn=_memory_dashboard,
        full_sync_fn=_full_sync_dashboard,
        pr_detail_fn=_pr_detail,
        issue_get_fn=_issue_detail,
        job_get_fn=_job_get,
        job_delete_fn=_job_delete,
        job_status_fn=_job_set_status,
        ack_changes_fn=_ack_changes,
        clear_changes_fn=_clear_changes,
        mentions_seen_fn=_mentions_seen,
        workspaces_fn=_tui_workspaces,
        workspace_switch_fn=_tui_switch_workspace,
        workspace_create_fn=_tui_create_workspace,
        workspace_delete_fn=_tui_delete_workspace,
        workspace_delete_preview_fn=_tui_delete_preview,
        path_add_fn=_tui_add_path,
        path_remove_fn=_tui_remove_path,
        feature_get_fn=_feature_get,
        feature_jobs_fn=_feature_jobs,
        feature_create_fn=_feature_create,
        feature_status_fn=_feature_set_status,
        feature_edit_fn=_feature_set_title,
        rule_get_fn=_rule_get,
        rule_create_fn=_rule_create,
        rule_edit_fn=_rule_apply_edit,
        rule_delete_fn=_rule_delete,
        tags_fn=_workspace_tags,
        cwd=str(Path.cwd()),
        start_with_picker=needs_picker,
        jira_base=cfg.jira.base_url,
        env_label=env_label,
        auto_update=auto_update,
        fast_interval=fast_interval,
        slow_interval=slow_interval,
        detail_interval=detail_interval,
        index_interval=index_interval,
    ).run()


def _pr_detail(project: str, repo: str, pr_id: int):
    """Лениво подтянуть детали PR для экрана PR."""
    with _service_with_prs() as svc:
        return svc.pr_detail(project, repo, pr_id)


def _issue_detail(key: str) -> Issue:
    """Дотянуть свежую карточку задачи из сети (для авто-рефреша открытого экрана)."""
    with _service_with_jira() as svc:
        return svc.issue(key)


def _job_get(job_id: int):
    """Прочитать работу из памяти (для экрана работы в TUI)."""
    with _store() as store:
        return local_ops.get_job(store, job_id)


def _job_delete(workspace_id: int, snapshot: Job) -> bool:
    """Удалить только работу, показанную в подтверждении TUI."""
    from ..core.job_history import delete_confirmed

    selected = _WORKSPACE_ARG
    if not selected or snapshot.uid <= 0:
        return False
    with _open_store() as store:
        ws = local_ops.by_slug(store, selected)
        if ws is None or ws.id != workspace_id or _WORKSPACE_ARG != selected:
            return False
        local_ops.select_workspace(store, workspace_id)
        return delete_confirmed(store, snapshot)


def _job_session() -> str:
    return os.environ.get("JWU_SESSION_NAME", "").strip()


def _job_set_status(job_id: int, status: str, lifecycle_token: str) -> bool:
    """Сменить статус работы из TUI; вернуть False, если записи не было."""
    with _store() as store:
        written, _ = local_ops.transition(store, job_id, status, lifecycle_token=lifecycle_token, session=_job_session())
        return written


# --- колбэки TUI по воркспейсам и фичам ------------------------------------- #
# Смена воркспейса в TUI = подмена глобального выбора для последующих вызовов:
# все остальные колбэки ходят через _store(), который читает _WORKSPACE_ARG.


def _tui_workspaces() -> list[Workspace]:
    """Список воркспейсов со счётчиком работ (для экрана выбора)."""
    with _open_store() as store:
        items = local_ops.contexts(store)
        for ws in items:
            ws.jobs_count = local_ops.workspace_summary(store, ws)["jobs"]
        return items


def _tui_switch_workspace(workspace_id: int) -> DashboardData:
    global _WORKSPACE_ARG
    with _open_store() as store:
        ws = local_ops.workspace(store, workspace_id)
        if ws is None:
            raise ValueError(f"воркспейс #{workspace_id} не найден")
        _WORKSPACE_ARG = ws.slug
        workspaces.set_active(store, ws)
        local_ops.select_workspace(store, ws.id)
        return dashboard_from_memory(store)


def _tui_create_workspace(slug: str) -> None:
    with _open_store() as store:
        workspaces.create(store, slug)


def _tui_delete_preview(workspace_id: int) -> dict:
    from ..core import workspace_removal

    with local_ops.open_database(db_path(), read_only=True) as store:
        return workspace_removal.preview(store, workspace_id)


def _tui_delete_workspace(workspace_id: int, preview_token: str) -> DashboardData:
    """Удалить воркспейс из TUI и вернуть снимок уже другого (активного) контура."""
    global _WORKSPACE_ARG
    with local_ops.open_database(db_path()) as store:
        ws = local_ops.workspace(store, workspace_id)
        if ws is None:
            raise ValueError(f"воркспейс #{workspace_id} не найден")
        if len(local_ops.contexts(store, include_archived=True)) <= 1:
            raise ValueError("это единственный воркспейс — удалять нечего")
        local_ops.delete_workspace(store, workspace_id, preview_token)
        if _WORKSPACE_ARG == ws.slug:
            _WORKSPACE_ARG = None
        # переезжаем в первый оставшийся, иначе дашборду нечего показывать
        rest = local_ops.contexts(store)
        target = rest[0] if rest else None
        if target is not None:
            _WORKSPACE_ARG = target.slug
            workspaces.set_active(store, target)
            local_ops.select_workspace(store, target.id)
        return dashboard_from_memory(store)


def _tui_add_path(workspace_id: int, path: str) -> DashboardData:
    with _open_store() as store:
        ws = local_ops.workspace(store, workspace_id)
        if ws is None:
            raise ValueError(f"воркспейс #{workspace_id} не найден")
        workspaces.add_path(store, ws, path)
        local_ops.select_workspace(store, ws.id)
        return dashboard_from_memory(store)


def _tui_remove_path(workspace_id: int, path: str) -> DashboardData:
    with _open_store() as store:
        local_ops.remove_path(store, path, workspace_id)
        local_ops.select_workspace(store, workspace_id)
        return dashboard_from_memory(store)


def _feature_get(feature_id: int):
    with _store() as store:
        return local_ops.feature(store, feature_id)


def _feature_jobs(feature_id: int) -> list[Job]:
    with _store() as store:
        return local_ops.feature_jobs(store, feature_id)


def _feature_create(title: str) -> None:
    with _store() as store:
        local_ops.create_feature(store, title)


def _feature_set_status(feature_id: int, status: str) -> None:
    with _store() as store:
        local_ops.update_feature(store, feature_id, status=status)


def _feature_set_title(feature_id: int, title: str) -> None:
    with _store() as store:
        local_ops.update_feature(store, feature_id, title=title)


def _rule_get(rule_id: int):
    with _store() as store:
        return local_ops.rule(store, rule_id)


def _rule_create(values: dict) -> None:
    with _store() as store:
        local_ops.add_rule(store, values.get("title", ""), text=values.get("text", ""),
                       kind=values.get("kind", "info"), tag=values.get("tag", ""))


def _rule_apply_edit(rule_id: int, values: dict) -> None:
    with _store() as store:
        local_ops.update_rule(store, rule_id, **values)


def _rule_delete(rule_id: int) -> None:
    with _store() as store:
        local_ops.delete_rule(store, rule_id)


def _workspace_tags() -> list[str]:
    """Теги папок контура — подсказка при выборе области действия правила."""
    with _open_store() as store:
        ws = _resolve_workspace(store)
        return list(local_ops.tags(store, ws.id))


# --------------------------------------------------------------------------- #
# action: day-analyze (контекст + промпт для Claude Code)
# --------------------------------------------------------------------------- #

from ..core.daycontext import (  # noqa: E402 — рендер дневного контекста живёт в core
    _DAY_PROMPT, _day_context_json, _pr_line, _pr_state, _render_day_context_md,
)


@action_app.command("day-analyze")
def day_analyze(
    brief: bool = typer.Option(False, "--brief", "-b",
        help="Кратко: только требующее действия — без дельт об исчезновении и чужих "
             "апрувов на PR, где я ревьювер; PR на ревью — только ждущие меня; упоминания — "
             "непрочитанные за две недели."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON-контекст."),
) -> None:
    """Фулл-синк + расширенный контекст и промпт для дневного анализа (для Claude Code)."""
    with _service_with_jira() as svc:
        ctx = svc.collect_day_context(brief=brief)
    if json_out:
        _emit_json(_day_context_json(ctx))
    else:
        typer.echo(_render_day_context_md(ctx))


# --------------------------------------------------------------------------- #
# db: размер файла, чистка снапшотов, VACUUM
# --------------------------------------------------------------------------- #


plan_app = typer.Typer(help="Планы: шаги с зависимостями, доказательствами и ожиданиями.", no_args_is_help=True)
app.add_typer(plan_app, name="plan")


def _plan_run(fn, *args, **kwargs):
    from ..core import plans

    try:
        return fn(*args, **kwargs)
    except plans.PlanError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)


@plan_app.command("list")
def plan_list(as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Планы воркспейса."""
    from ..core import plans

    with _read_store() as store:
        rows = plans.summaries(store)
    if as_json:
        _emit_json(rows)
        return
    if not rows:
        console.print("[dim]Планов нет: jwu plan create «заголовок».[/dim]")
    for r in rows:
        star = " ⭐" if r["focus"] else ""
        typer.echo(f"{r['plan_label']} · {r['status']}{star} · завершено основных шагов: {r['main_done']} из {r['main_steps']}")


@plan_app.command("show")
def plan_show(key: str = typer.Argument(..., help="PLAN-3."),
              as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """План целиком: дерево шагов, правила, последние события."""
    from rich.markdown import Markdown

    from ..core import plans

    with _read_store() as store:
        data = _plan_run(plans.view, store, key)
    if as_json:
        _emit_json(data)
    else:
        console.print(Markdown(data["markdown"]))


@plan_app.command("now")
def plan_now(key: Optional[str] = typer.Argument(None, help="PLAN-3; без него — все активные."),
             as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Что идёт, что ждёт тебя, что стоит и почему, что можно брать."""
    from rich.markdown import Markdown

    from ..core import plans

    with _read_store() as store:
        data = _plan_run(plans.now, store, key)
    if as_json:
        _emit_json(data)
    else:
        console.print(Markdown(data["markdown"]))


@plan_app.command("next")
def plan_next(key: Optional[str] = typer.Argument(None, help="PLAN-3."),
              slots: int = typer.Option(3, "--slots", "-n", help="Сколько шагов."),
              as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Какие шаги можно брать прямо сейчас."""
    from ..core import plans

    with _read_store() as store:
        rows = _plan_run(plans.next_steps, store, key, slots)
    if as_json:
        _emit_json(rows)
        return
    for r in rows:
        typer.echo(f"{r['plan_label']}\n{r['step_title']} ({r['executor']})")
    if not rows:
        console.print("[dim]Брать нечего: всё идёт, ждёт или сделано.[/dim]")


@plan_app.command("create")
def plan_create(title: str = typer.Argument(..., help="Заголовок."),
                goal: str = typer.Option("", "--goal", "-g", help="Цель одной фразой."),
                rule: list[str] = typer.Option([], "--rule", "-r", help="Правило для всех шагов."),
                need: list[str] = typer.Option([], "--need", help="Доказательство для «готово»: tests, code, ui …"),
                focus: bool = typer.Option(False, "--focus", help="План в фокусе.")) -> None:
    """Новый план."""
    from ..core import plans

    with _store() as store:
        p = _plan_run(plans.create_plan, store, title, goal, rules=rule, needs=need, focus=focus, by="cli")
    typer.echo(f"Создан план «{p.title}»")


def _confirm_cancellation(store, ref):
    from ..core import plans

    preview = _plan_run(plans.cancellation_preview, store, ref)
    if not preview["affected"]:
        return {}
    for line in preview["affected_labels"]:
        typer.echo(line, err=True)
    label = plans.describe_step(store, ref) if "/" in ref else f"план «{plans.get_plan(store, ref).title}»"
    if not typer.confirm(f"Отменить {label} и оставить перечисленные зависимости заблокированными?", err=True):
        raise typer.Exit(1)
    return {"user_approved": True, "preview_token": preview["preview_token"]}


@plan_app.command("edit")
def plan_edit(key: str = typer.Argument(..., help="PLAN-3."),
              status: Optional[str] = typer.Option(None, "--status", help="active | paused | done | dropped."),
              focus: Optional[bool] = typer.Option(None, "--focus/--no-focus", help="В фокусе."),
              priority: Optional[int] = typer.Option(None, "--priority", help="Приоритет."),
              title: Optional[str] = typer.Option(None, "--title"), goal: Optional[str] = typer.Option(None, "--goal")) -> None:
    """Изменить план."""
    from ..core import plans

    with _store() as store:
        p = _plan_run(plans.edit_plan, store, key, status=status, focus=focus, priority=priority, title=title,
                      goal=goal, by="cli", **(_confirm_cancellation(store, key) if status == "dropped" else {}))
    typer.echo(f"План: {p.title} · {p.status}{' ⭐' if p.focus else ''}")


@plan_app.command("add")
def plan_add(plan: str = typer.Argument(..., help="PLAN-3."), title: str = typer.Argument(..., help="Шаг."),
             detail: str = typer.Option("", "--detail", "-d", help="Что сделать."),
             key: str = typer.Option("", "--key", "-k", help="Свой ключ шага (4а)."),
             parent: str = typer.Option("", "--parent", help="Подшаг чего."),
             after: list[str] = typer.Option([], "--after", "-a", help="После какого шага (4б, PLAN-2/5)."),
             executor: str = typer.Option("main", "--executor", "-e", help="main | owner | agent:<имя>."),
             need: list[str] = typer.Option([], "--need", help="Доказательство для «готово».")) -> None:
    """Добавить шаг."""
    from ..core import plans

    with _store() as store:
        st = _plan_run(plans.add_step, store, plan, title, detail=detail, key=key, parent=parent, after=after,
                       executor=executor, needs=need, by="cli")
        typer.echo(plans.describe_step(store, f"{plan}/{st.key}"))


@plan_app.command("review-link")
def plan_review_link(step: str, job_id: int, decision: str,
                     preview_token: str = typer.Option("", "--preview-token"),
                     yes: bool = typer.Option(False, "--yes")) -> None:
    """Сверить связь с работой (confirm/reject). JSON-превью; запись по --yes --preview-token."""
    from ..core import link_review, plans

    try:
        with link_review.link_review_store(_WORKSPACE_ARG, apply=yes) as store:
            _emit_json(plans.review_link(store, step, job_id, decision, apply=yes,
                                         preview_token=preview_token, user_approved=yes, by="cli"))
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from exc


@plan_app.command("step")
def plan_step(step: str = typer.Argument(..., help="PLAN-3/4а."),
              status: Optional[str] = typer.Option(None, "--status", "-s", help="todo | doing | review | done | dropped."),
              add_after: list[str] = typer.Option([], "--add-after", help="Добавить зависимость от шага (4а, PLAN-2/5)."),
              remove_after: list[str] = typer.Option([], "--remove-after", help="Снять зависимость от шага."),
              evidence: list[str] = typer.Option([], "--evidence", help="вид:текст[@ссылка], напр. tests:pytest ok@job:61"),
              job: list[int] = typer.Option([], "--job", "-j", help="Привязать работу."),
              where: Optional[str] = typer.Option(None, "--where", help="none | branch | main | stand | prod."),
              force: bool = typer.Option(False, "--force", help="Откат сделанного, на котором строят."),
              expected_scope: Optional[str] = typer.Option(None, "--expected-scope", help="scope_digest согласованного плана; только продвижение и доказательства."),
              as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Показать или изменить шаг (с проверкой правил плана)."""
    from ..core import plans

    evs = []
    for item in evidence:
        kind, _, rest = item.partition(":")
        text, _, ref = rest.partition("@")
        evs.append({"kind": kind.strip(), "text": text.strip(), "ref": ref.strip()})
    reading = status is None and not evs and not job and where is None and not add_after and not remove_after
    with _read_store() if reading else _store() as store:
        if reading:
            p, st = _plan_run(plans.get_step, store, step)
        else:
            res = _plan_run(plans.update_step, store, step, status=status, evidence=evs or None,
                            add_after=add_after or None, remove_after=remove_after or None,
                            links={"jobs": job} if job else None, where=where, force=force, by="cli",
                            expected_scope=expected_scope,
                            **(_confirm_cancellation(store, step)
                               if status == "dropped" and expected_scope is None else {}))
            p, st = res.plan, res.step
            if res.freed and not as_json:
                typer.echo("Освободилось: " + "; ".join(plans.describe_step(store, ref, p) for ref in res.freed))
            if res.hanging and not as_json:
                typer.echo("На отменённом шаге держатся: " + "; ".join(plans.describe_step(store, ref, p) for ref in res.hanging))
        data = plans.step_dict(store, p, st)
        if not as_json:
            data["after"] = [plans.describe_step(store, ref, p) for ref in data["after"]]
        if not reading:
            data["freed"] = res.freed
            if res.hanging:
                data["hanging"] = res.hanging
    if as_json:
        _emit_json(data)
        return
    typer.echo(f"{data['plan_label']}\n{data['step_title']} ({data['state']})")
    for k in ("detail", "waiting_for", "after", "evidence", "unverified_evidence", "links", "where", "leftovers"):
        if data.get(k) and data[k] != "none":
            console.print(f"  {k}: {data[k]}", highlight=False)


stats_app = typer.Typer(help="Метрики: как агент пользуется инструментами jwu.", no_args_is_help=True)
app.add_typer(stats_app, name="stats")


@stats_app.command("tools")
def stats_tools(
    days: int = typer.Option(7, "--days", "-d", help="За сколько дней."),
    workspace: str = typer.Option("", "--workspace", "-w", help="Только этот воркспейс (slug)."),
    limit: int = typer.Option(15, "--limit", "-n", help="Сколько инструментов в топе."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
    reset: bool = typer.Option(False, "--reset", help="Удалить накопленное и начать замер с нуля."),
) -> None:
    """MCP-инструменты за N дней: вызовы, вес ответов, jwu_query и его экономия, упущенные цепочки."""
    from rich.markdown import Markdown

    from ..core import toolstats

    _prepare_db()
    with local_ops.open_database(db_path()) as store:
        if reset:
            console.print(f"Удалено записей: {toolstats.clear(store)}. Замер начат заново.")
            return
        rep = toolstats.report(store, days=days, workspace=workspace)
    if as_json:
        _emit_json(rep)
        return
    console.print(Markdown(toolstats.render(rep, limit=limit)))


@db_app.command("stats")
def db_stats(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Сколько занимает БД и из чего она состоит (по воркспейсам)."""
    with local_ops.read_database(db_path()) as store:
        rows = local_ops.snapshot_counts(store)
        payload = {
            "path": str(db_path()),
            "size": local_ops.db_size(store),
            "free_ratio": round(local_ops.free_ratio(store), 4),
            "workspaces": {slug: counts for slug, counts in rows},
        }
    if json_out:
        _emit_json(payload)
        return
    console.print(f"[b]{payload['path']}[/b]")
    console.print(f"Размер: {_size_human(payload['size'])}   ·   "
                  f"свободно внутри файла: {payload['free_ratio'] * 100:.1f}% "
                  f"[dim](вернёт jwu db vacuum)[/dim]")
    table = Table(show_header=True, header_style="bold")
    table.add_column("Воркспейс", style="cyan")
    table.add_column("Снапшотов задач", justify="right")
    table.add_column("Задач", justify="right")
    table.add_column("Снапшотов PR", justify="right")
    table.add_column("PR", justify="right")
    table.add_column("Прогонов", justify="right")
    for slug, c in rows:
        table.add_row(slug, str(c["issue_snapshots"]), str(c["issue_keys"]),
                      str(c["pr_snapshots"]), str(c["pr_ids"]), str(c["sync_runs"]))
    console.print(table)


@db_app.command("prune")
def db_prune(
    days: int = typer.Option(AUTO_PRUNE_DAYS, "--days",
                             help="Удалять снапшоты старше стольких дней."),
    apply: bool = typer.Option(False, "--apply",
                               help="Выполнить удаление. Без флага — только показать."),
    vacuum: bool = typer.Option(False, "--vacuum",
                                help="После удаления пересобрать файл (долго на большой БД)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Снести старые снапшоты во ВСЕХ воркспейсах. По умолчанию — сухой прогон.

    Сохраняется всё, на чём держатся дельты: свежайший снапшот каждой задачи и PR и
    последние надёжные прогоны каждой вкладки. Остальное старше `--days` — под нож.
    """
    if apply:
        _prepare_db()
    with (local_ops.open_database(db_path()) if apply else local_ops.read_database(db_path())) as store:
        before = local_ops.db_size(store)
        try:
            reports, freed = local_ops.prune(store, days, apply, vacuum)
        except ValueError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(1) from exc
        payload = {
            "dry_run": not apply,
            "days": days,
            "size_before": before,
            "size_after": local_ops.db_size(store),
            "freed": freed,
            "workspaces": {
                slug: {"issue_snapshots": r.issue_snapshots, "pr_snapshots": r.pr_snapshots,
                       "sync_runs": r.sync_runs, "protected_runs": r.protected_runs}
                for slug, r in reports.items()
            },
        }
    if json_out:
        _emit_json(payload)
        return
    total = sum(r.total for r in reports.values())
    head = ("[yellow]Сухой прогон[/yellow]" if not apply else "[green]Удалено[/green]")
    console.print(f"{head}: {total} записей старше {days} дн.")
    table = Table(show_header=True, header_style="bold")
    table.add_column("Воркспейс", style="cyan")
    table.add_column("Снапшотов задач", justify="right")
    table.add_column("Снапшотов PR", justify="right")
    table.add_column("Прогонов", justify="right")
    table.add_column("Защищено прогонов", justify="right")
    for slug, r in reports.items():
        table.add_row(slug, str(r.issue_snapshots), str(r.pr_snapshots),
                      str(r.sync_runs), str(r.protected_runs))
    console.print(table)
    if not apply:
        console.print("[dim]Ничего не удалено. Повтори с [/dim][cyan]--apply[/cyan]"
                      "[dim]; место вернёт [/dim][cyan]--vacuum[/cyan][dim] "
                      "(или jwu db vacuum).[/dim]")
    elif freed:
        console.print(f"VACUUM: файл похудел на {_size_human(freed)}")
    elif vacuum:
        console.print("[dim]VACUUM ничего не вернул.[/dim]")


@db_app.command("vacuum")
def db_vacuum() -> None:
    """Пересобрать файл БД, вернув освободившееся место ОС (долго на большой базе)."""
    with _open_store() as store:
        before, ratio = local_ops.db_size(store), local_ops.free_ratio(store)
        console.print(f"Пересобираю {_size_human(before)} "
                      f"[dim](свободно внутри: {ratio * 100:.1f}%)[/dim]…")
        freed = local_ops.compact(store)
        console.print(f"[green]Готово[/green]: {_size_human(local_ops.db_size(store))} "
                      f"(освободилось {_size_human(freed)})")


# --------------------------------------------------------------------------- #
# notes
# --------------------------------------------------------------------------- #


def _render_notes(items: list, *, indent: str = "") -> None:
    for n in items:
        badge = models.NOTE_BADGES.get(n.kind)
        head = f"[bold {badge[1]}]{badge[0]}[/bold {badge[1]}] " if badge else ""
        pin = "[green]📌[/green] " if n.pinned and n.kind != "status" else ""
        console.print(f"{indent}[dim]#{n.id} {fmt_dt(n.ts)} · {n.author}[/dim] {pin}{head}{n.text}")


@app.command()
def note(
    key: str = typer.Argument(..., help="Ключ: задача PROJ-1, PR PROJ/repo#42 или ветка."),
    text: str = typer.Argument(..., help="Текст заметки."),
    kind: str = typer.Option("context", "--kind", "-k",
        help=" | ".join(models.NOTE_KINDS) + " (status — одна строка «почему висит», закреплена и видна в таблицах).",
        click_type=click.Choice(models.NOTE_KINDS)),
    pin: bool = typer.Option(False, "--pin", help="Закрепить (показывать первой)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Заметка-контекст по задаче, PR или ветке: читается везде, где сущность открывают."""
    with _store() as store:
        try:
            saved = local_ops.add_note(store, key, text, kind=kind, pinned=pin)
        except ValueError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(saved.model_dump())
    else:
        console.print(f"[green]Заметка #{saved.id} сохранена[/green] для {key} ({kind})")


@app.command()
def notes(
    key: str = typer.Argument(..., help="Ключ: задача, PR PROJ/repo#42 или ветка."),
    rm: Optional[int] = typer.Option(None, "--rm", help="Удалить заметку по id."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Заметки-контекст по ключу (задача, PR, ветка)."""
    with _store() if rm is not None else _read_store() as store:
        if rm is not None:
            ok = local_ops.delete_note(store, rm)
            console.print("[green]Удалено.[/green]" if ok else "[yellow]Такой заметки нет.[/yellow]")
            return
        items = local_ops.notes(store, key)
    if json_out:
        _emit_json([n.model_dump() for n in items])
        return
    if not items:
        console.print(f"[dim]Заметок по {key} нет.[/dim]")
        return
    _render_notes(items)


@app.command()
def worklog(
    key: str = typer.Argument(..., help="Ключ задачи, напр. DEMO-1."),
    time: str = typer.Argument(..., help="Время в формате Jira: «2h 30m», «45m», «1d 4h»."),
    comment: Optional[str] = typer.Option(None, "--comment", "-m", help="Описание работы."),
    started: Optional[str] = typer.Option(
        None, "--started", help="Начало работы, ISO 8601 (по умолчанию — текущий момент)."
    ),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Залогировать время по задаче в таймтрекер Jira (worklog)."""
    try:
        with _service_with_jira() as svc:
            result = svc.add_worklog(key, time, comment=comment, started=started)
    except (JiraError, GitHubError) as exc:
        if json_out:
            _emit_json({"ok": False, "key": key, "error": str(exc)})
        else:
            console.print(f"[red]✗[/red] {key}: не залогировано — {exc}")
        raise typer.Exit(1)
    if json_out:
        _emit_json({"ok": True, "key": key, "timeSpent": time, "worklog": result})
    else:
        console.print(f"[green]✓[/green] {key}: затрекано {time}")


@app.command("worklog-tz")
def worklog_tz(
    tz: Optional[str] = typer.Argument(None, help="Пояс: Europe/Moscow или МСК. Без него — показать."),
) -> None:
    """Часовой пояс для трекинга времени (настройка воркспейса)."""
    from ..core import timechain

    store, ws = _store_and_ws()
    with store:
        try:
            value = timechain.set_timezone(store, ws.id, tz) if tz else timechain.get_timezone(store, ws.id)
        except timechain.ChainError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
    console.print(f"Пояс трекинга: [cyan]{value or 'не задан'}[/cyan]")


@app.command("worklog-chain")
def worklog_chain(
    start: str = typer.Option(..., "--start", "-s", help="Начало первого ворклога, напр. 10:00."),
    items: list[str] = typer.Option(..., "--item", "-i",
        help="«KEY|1h 30m|описание» — по порядку, можно несколько."),
    on: str = typer.Option("today", "--on", help="Дата (YYYY-MM-DD или 'today')."),
    tz: Optional[str] = typer.Option(None, "--tz", help="Пояс (по умолчанию — из jwu worklog-tz)."),
    reconcile_id: Optional[str] = typer.Option(None, "--reconcile-id", help="Подтвердить ID одной неизвестной записи без отправки в Jira."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Записать без вопроса."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Затрекать задачи ЦЕПОЧКОЙ: каждая начинается там, где закончилась предыдущая."""
    from ..core import timechain

    parsed = []
    for raw in items:
        parts = [p.strip() for p in raw.split("|")]
        if len(parts) < 2:
            err.print(f"[red]Строка «{raw}»: нужно «KEY|время|описание».[/red]")
            raise typer.Exit(1)
        parsed.append({"key": parts[0], "time": parts[1], "comment": "|".join(parts[2:])})
    day = datetime.now().date().isoformat() if on.lower() == "today" else on
    with _service_with_jira() as svc:
        from ..core import http as _http

        try:
            with _http.deadline(60, "План ворклогов: Jira"):
                plan = svc.worklog_chain(parsed, start=start, day=day, tz=tz or "", dry_run=True,
                                         reconcile_id=reconcile_id)
        except (timechain.ChainError, _http.DeadlineExceeded) as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(1)
        if not json_out:
            table = Table(show_header=True, header_style="bold")
            for col in ("Задача", "С", "По", "Время", "Описание"):
                table.add_column(col)
            for it in plan["items"]:
                table.add_row(it["key"], it["start_local"], it["end_local"], it["time"],
                              escape(it["comment"] or "—"))
            console.print(f"{day}, пояс {plan['timezone']}")
            console.print(table)
            console.print(f"Итого: {plan['total']}")
            if plan.get("checked_sources"):
                console.print("Проверены трекеры цепочки: " + ", ".join(plan["checked_sources"]))
            for o in plan["overlaps"]:
                err.print(f"[yellow]⚠ пересекается с уже затреканным: {o['key']} {o['from']}–{o['to']} ({o['time']})[/yellow]")
            for check in plan.get("checks", []):
                if check["status"] != "new":
                    label = "уже записано" if check["status"] == "confirmed" else "требуется сверка"
                    ids = ", ".join(check["matches"]) or check.get("worklog_id") or "—"
                    console.print(f"{check['key']} с {check['from']}: {label}, ID: {ids}")
        if plan["failed"]:
            if json_out:
                _emit_json({"ok": False, "reason": "verification_required", **plan})
            else:
                err.print(plan["failed"]["error"])
            raise typer.Exit(1)
        if plan.get("checks") and all(c["status"] == "confirmed" for c in plan["checks"]):
            if json_out:
                _emit_json(plan)
            return
        if not yes:
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required", **plan})
                raise typer.Exit(0)
            question = f"Подтвердить локально ID {reconcile_id} без отправки в Jira?" if reconcile_id else "Трекаем?"
            if not typer.confirm(question, default=False):
                console.print("[dim]Отменено.[/dim]")
                raise typer.Exit(1)
        try:
            result = svc.worklog_chain(parsed, start=start, day=day, tz=tz or "", dry_run=False,
                                       reconcile_id=reconcile_id)
        except timechain.ChainError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(1) from exc
    if json_out:
        _emit_json(result)
        raise typer.Exit(1 if result["failed"] else 0)
    for w in result["written"]:
        console.print(f"[green]✓[/green] {w['key']} {w['from']}–{w['to']}")
    if reconcile_id and not result["failed"]:
        typer.echo(f"Подтверждён ворклог {reconcile_id}. Новых записей в Jira нет.")
    if result["failed"]:
        f = result["failed"]
        prefix = f"{f['key']} с {f['from']}: " if f.get("key") else ""
        err.print(f"[red]✗[/red] {prefix}{escape(f['error'])} — дальше не трекал")
        raise typer.Exit(1)


@app.command()
def worklogs(
    keys: Optional[list[str]] = typer.Argument(
        None, help="Ключи задач: PROJ-1 PROJ-2 … Без них — все мои задачи за дату."
    ),
    on: str = typer.Option("today", "--on", help="Дата (YYYY-MM-DD или 'today')."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Мои уже залогированные worklog'и за день (проверка двойного трека).

    Без ключей отвечает на вопрос «что вообще затрекано за такой-то день»: задачи
    находятся сами (JQL по worklogAuthor/worklogDate в Jira и Support). Ключи, если они
    известны, ограничивают выборку ими.
    """
    day = datetime.now().date().isoformat() if on.lower() == "today" else on
    with _service_with_jira() as svc:
        data = svc.worklog_day(list(keys or []), day)
    if json_out:
        _emit_json(data)
        return
    warnings = data.pop("_warnings", [])
    for warning in warnings:
        err.print(warning, markup=False)
    if not data and warnings:
        raise typer.Exit(1)
    if not data:
        where = "по этим задачам" if keys else "нигде"
        console.print(f"[dim]За {day} {where} ничего не затрекано.[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("Задача", style="cyan", no_wrap=True)
    table.add_column("Время")
    table.add_column("Описание")
    for key, entries in data.items():
        for e in entries:
            table.add_row(key, e["time"], (e["comment"] or "—").splitlines()[0][:60])
    console.print(table)
    total = sum(e["seconds"] for entries in data.values() for e in entries)
    label = "По доступным данным" if warnings else "Итого"
    console.print(f"[dim]{label} за {day}: {total // 3600}h {(total % 3600) // 60}m[/dim]")


@app.command()
def comment(
    key: str = typer.Argument(..., help="Ключ задачи, напр. DEMO-1 или SUP-1."),
    text: Optional[str] = typer.Option(None, "--text", "-m", help="Текст комментария."),
    text_file: Optional[str] = typer.Option(
        None, "--file", "-F", help="Файл с текстом; «-» — читать из stdin."
    ),
    to_client: bool = typer.Option(
        False, "--to-client",
        help="Согласие отправить комментарий КЛИЕНТУ (обязательно для задач Support)."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Показать текст целиком, ничего не отправляя."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Написать комментарий в задачу. ВНЕШНЯЯ запись — в отличие от `jwu note`.

    `jwu note` пишет в локальную память jwu, эта команда — в саму Jira. Комментарий во
    внутренней задаче читает команда, а комментарий в Support читает КЛИЕНТ, поэтому для
    ключей Support обязателен флаг `--to-client`: случайно отправить клиенту черновик
    так нельзя. Текст длиннее пары строк передавай файлом или через stdin (`-F -`).
    """
    body = _read_description(text, text_file)
    if not (body or "").strip():
        err.print("[red]Пустой комментарий:[/red] задай --text или --file.")
        raise typer.Exit(code=1)
    svc = _service_with_jira()
    try:
        client_facing = svc.key_is_client_facing(key)
        if client_facing and not to_client:
            message = (f"{key} — задача Support, её комментарии читает КЛИЕНТ. "
                       f"Подтверди это флагом --to-client.")
            if json_out:
                _emit_json({"ok": False, "reason": "client_facing_confirmation_required",
                            "key": key, "error": message})
            else:
                err.print(f"[red]{message}[/red]")
            raise typer.Exit(code=1)

        if dry_run:
            if json_out:
                _emit_json({"ok": True, "dry_run": True, "key": key, "text": body,
                            "client_facing": client_facing})
            else:
                _render_comment_preview(key, body, client_facing)
                console.print("[dim]--dry-run: в Jira ничего не отправлено.[/dim]")
            raise typer.Exit(code=0)

        if not yes:
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required", "key": key,
                            "text": body, "client_facing": client_facing,
                            "hint": "Показать текст пользователю целиком и повторить с --yes"})
                raise typer.Exit(code=0)
            _render_comment_preview(key, body, client_facing)
            question = (f"Отправить этот текст КЛИЕНТУ в {key}?" if client_facing
                        else f"Отправить комментарий в {key}?")
            if not typer.confirm(question, default=False):
                console.print("[dim]Отменено, в Jira ничего не отправлено.[/dim]")
                raise typer.Exit(code=1)

        result = svc.add_comment(key, body, client_facing=to_client)
    except (JiraError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "key": key, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] {key}: комментарий не отправлен — {exc}")
        raise typer.Exit(code=1)
    finally:
        svc.close()
    if json_out:
        _emit_json({"ok": True, "key": key, "id": result.get("id", ""),
                    "client_facing": client_facing})
    else:
        console.print(f"[green]✓[/green] {key}: комментарий добавлен")


def _render_comment_preview(key: str, body: str, client_facing: bool) -> None:
    """Показать текст комментария целиком — до отправки, а не после."""
    if client_facing:
        console.print(f"[red bold]⚠ {key} — Support: этот текст увидит КЛИЕНТ[/red bold]")
    else:
        console.print(f"[b]Комментарий в {key}[/b] [dim](читает команда)[/dim]")
    console.print("[dim]--- текст ---[/dim]")
    console.print(body)
    console.print("[dim]--- конец текста ---[/dim]")


# --------------------------------------------------------------------------- #
# issue: создание задач и связей (внешняя запись)
# --------------------------------------------------------------------------- #


def _read_description(text: Optional[str], from_file: Optional[str]) -> Optional[str]:
    """Описание задачи: строкой, из файла или из stdin (``--description-file -``).

    Файл/stdin — основной способ: описания длинные, многострочные, с блоками кода;
    одним аргументом командной строки они ломаются на кавычках и переносах.
    """
    if text is not None and from_file is not None:
        err.print("[red]--description и --description-file вместе не работают[/red] — "
                  "выбери что-то одно.")
        raise typer.Exit(code=1)
    if from_file is None:
        return text
    if from_file == "-":
        return sys.stdin.read()
    path = Path(from_file).expanduser()
    if not path.is_file():
        err.print(f"[red]Файл с описанием не найден:[/red] {path}")
        raise typer.Exit(code=1)
    return path.read_text(encoding="utf-8")


def _render_similar(similar: list[dict]) -> None:
    """Похожие задачи проекта — чтобы не завести дубль годичной давности."""
    if not similar:
        return
    console.print(f"[yellow]Похожие задачи в проекте ({len(similar)}):[/yellow]")
    for item in similar:
        state = item["resolution"] or item["status"]
        console.print(f"  [cyan]{item['key']}[/cyan] [{state}] {item['summary'][:90]}")
    console.print("[dim]Проверь, не дубль ли — часть задач после этого не заводится.[/dim]")


def _render_create_preview(fields: dict, check: dict, similar: list[dict] | None = None) -> None:
    """Показать человеку, ЧТО именно уедет в Jira, и что об этом думает createmeta."""
    console.print("[b]Будет создана задача[/b]")
    console.print(f"Сервер: {check.get('server')} · план: {check.get('plan_id')}", markup=False)
    console.print(check.get("scope", ""), markup=False)
    type_name = check.get("issuetype") or (fields.get("issuetype") or {}).get("name", "?")
    console.print(f"  проект: [cyan]{(fields.get('project') or {}).get('key', '?')}[/cyan]"
                  f"   тип: [cyan]{type_name}[/cyan]")
    console.print(f"  summary: {fields.get('summary', '')}")
    # Payload печатаем как есть: значения в нём — идентификаторы из createmeta, и
    # пользователь должен видеть ровно то, что уедет, а не причёсанный пересказ.
    payload = {k: v for k, v in fields.items() if k != "description"}
    console.print("[dim]--- payload ---[/dim]")
    console.print(json.dumps(payload, ensure_ascii=False, indent=2), markup=False)
    description = fields.get("description") or ""
    if description:
        console.print("[dim]--- описание ---[/dim]")
        console.print(description, markup=False)
        console.print("[dim]--- конец описания ---[/dim]")
    else:
        console.print("  [dim]описание пустое[/dim]")
    _render_similar(similar or [])
    if check.get("problems"):
        console.print("[red]Проверка по createmeta не прошла:[/red]")
        for problem in check["problems"]:
            console.print(f"  [red]•[/red] {problem}")
    else:
        console.print("[green]Проверка по createmeta пройдена[/green] "
                      f"[dim](обязательные поля: {', '.join(check.get('required') or []) or '—'})[/dim]")


@issue_app.command("create")
def issue_create(
    project: str = typer.Option(..., "--project", "-p", help="Ключ проекта, напр. PROJ."),
    summary: str = typer.Option(..., "--summary", "-s", help="Заголовок задачи."),
    description: Optional[str] = typer.Option(
        None, "--description", "-d", help="Описание строкой (для длинных — --description-file)."
    ),
    description_file: Optional[str] = typer.Option(
        None, "--description-file", "-F",
        help="Файл с описанием; «-» — читать из stdin. Основной способ."
    ),
    type_: str = typer.Option("Task", "--type", "-t", help="Тип задачи по имени."),
    custom_fields: str = typer.Option("{}", "--custom-fields", help="JSON: customfield_N → строка."),
    expected_plan: str = typer.Option("", "--expected-plan", help="check.plan_id из подтверждённого превью."),
    priority: Optional[str] = typer.Option(None, "--priority", help="Приоритет по имени."),
    assignee: Optional[str] = typer.Option(None, "--assignee", help="Исполнитель по логину."),
    label: list[str] = typer.Option([], "--label", help="Метка (можно несколько раз)."),
    component: list[str] = typer.Option([], "--component", help="Компонент (можно несколько)."),
    fix_version: list[str] = typer.Option(
        [], "--fix-version", help="Версия исправления (можно несколько)."
    ),
    parent: Optional[str] = typer.Option(
        None, "--parent", help="Родительская задача (для подзадач), напр. PROJ-100."
    ),
    from_job: Optional[int] = typer.Option(
        None, "--from-job",
        help="Собрать описание из лога работы jwu (фазы, баги, ревью, прогоны тестов)."
    ),
    no_dupe_check: bool = typer.Option(
        False, "--no-dupe-check", help="Не искать похожие задачи перед созданием."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Показать payload и проверку по createmeta, ничего не создавая."
    ),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Создать задачу в Jira. ВНЕШНЯЯ запись — без подтверждения не создаётся.

    Поля сверяются с `createmeta` проекта ДО отправки: вместо сырой 400-й от Jira видно,
    какого обязательного поля не хватает и какие значения допустимы. `--dry-run`
    показывает итоговый payload и результат проверки, ничего не отправляя, и
    подтверждения не требует. Инстанс (Jira/Support) выбирается по префиксу проекта.
    """
    text = _read_description(description, description_file)
    if text is not None and from_job is not None:
        err.print("[red]--from-job вместе с --description/--description-file не работает[/red] — "
                  "черновик из работы либо свой текст.")
        raise typer.Exit(code=1)
    svc = _service_with_jira()
    try:
        custom = json.loads(custom_fields)
        if not isinstance(custom, dict):
            raise ValueError("--custom-fields: нужен JSON-объект")
        preview = svc.create_issue(
            project, summary,
            description=text, issuetype=type_, priority=priority, assignee=assignee,
            labels=list(label), components=list(component), fix_versions=list(fix_version),
            parent=parent, from_job=from_job, check_duplicates=not no_dupe_check,
            dry_run=True, custom_fields=custom,
        )
        fields, check = preview["fields"], preview["check"]
        similar = preview.get("similar") or []

        if dry_run:
            if json_out:
                _emit_json({"ok": bool(check["ok"]), "dry_run": True,
                            "fields": fields, "check": check, "similar": similar})
            else:
                _render_create_preview(fields, check, similar)
                console.print("[dim]--dry-run: в Jira ничего не отправлено.[/dim]")
            raise typer.Exit(code=0 if check["ok"] else 1)

        if not check["ok"]:
            if json_out:
                _emit_json({"ok": False, "reason": "invalid_fields",
                            "fields": fields, "check": check, "similar": similar})
            else:
                _render_create_preview(fields, check, similar)
                console.print("[dim]Задача не создана: сначала поправь поля.[/dim]")
            raise typer.Exit(code=1)

        # Подтверждение. Для агента (--json) это отдельный шаг: он обязан показать
        # payload пользователю и вернуться с --yes, а не создавать задачу молча.
        if not yes:
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required",
                            "fields": fields, "check": check, "similar": similar,
                            "hint": "Показать payload и повторить с --yes --expected-plan CHECK_PLAN_ID"})
                raise typer.Exit(code=0)
            _render_create_preview(fields, check, similar)
            if not typer.confirm("Создавать задачу в Jira?", default=False):
                console.print("[dim]Отменено, в Jira ничего не отправлено.[/dim]")
                raise typer.Exit(code=1)

        result = svc.create_issue(
            project, summary,
            description=text, issuetype=type_, priority=priority, assignee=assignee,
            labels=list(label), components=list(component), fix_versions=list(fix_version),
            parent=parent, from_job=from_job, dry_run=False, custom_fields=custom,
            expected_plan=expected_plan if yes else check["plan_id"],
        )
        if not result["ok"]:
            raise ValueError("; ".join(result["check"]["problems"]))
    except (JiraError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "project": project, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] задача не создана — {exc}")
        raise typer.Exit(code=1)
    finally:
        svc.close()

    issue = result["issue"]
    if json_out:
        _emit_json({"ok": True, "key": issue["key"], "url": issue["url"],
                    "fields": result["fields"]})
    else:
        console.print(f"[green]✓[/green] создана {issue['key']} — {issue['url']}")


@issue_app.command("link")
def issue_link(
    inward: str = typer.Argument(..., help="Первая задача (к ней применяется inward-описание)."),
    outward: str = typer.Argument(..., help="Вторая задача (outward-описание)."),
    type_: str = typer.Option("Relates", "--type", "-t", help="Тип связи, напр. Relates, Blocks."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Связать две задачи. ВНЕШНЯЯ запись — без подтверждения связь не создаётся.

    Направление как в Jira: `jwu issue link PROJ-2 PROJ-1 --type Blocks` читается
    «PROJ-2 blocks PROJ-1». Тип связи сверяется со списком инстанса: неизвестное имя
    даёт список доступных, а не 400-ю. Обе задачи должны жить в одном инстансе.
    """
    svc = _service_with_jira()
    try:
        if not yes:
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required", "inward": inward,
                            "outward": outward, "type": type_,
                            "link_types": svc.link_types(inward)})
                raise typer.Exit(code=0)
            if not typer.confirm(f"Связать {inward} ↔ {outward} как «{type_}»?", default=False):
                console.print("[dim]Отменено.[/dim]")
                raise typer.Exit(code=1)
        result = svc.link_issues(inward, outward, type_)
    except (JiraError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] связь не создана — {exc}")
        raise typer.Exit(code=1)
    finally:
        svc.close()
    if json_out:
        _emit_json({"ok": True, **result})
    else:
        console.print(f"[green]✓[/green] {inward} ↔ {outward}: «{result['type']}»")


@issue_app.command("transitions")
def issue_transitions(
    key: str = typer.Argument(..., help="Ключ задачи."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Какие переходы по процессу доступны задаче ПРЯМО СЕЙЧАС.

    Набор зависит от текущего статуса и схемы проекта, поэтому смотреть его нужно
    перед каждым переводом, а не помнить.
    """
    with _service_with_jira() as svc:
        try:
            items = svc.transitions(key)
        except (JiraError, GitHubError) as exc:
            err.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(items)
        return
    if not items:
        console.print(f"[dim]У {key} сейчас нет доступных переходов.[/dim]")
        return
    for item in items:
        console.print(f"  [cyan]{item['name']}[/cyan] → {item['to']} [dim]id={item['id']}[/dim]")


@issue_app.command("transition")
def issue_transition(
    key: str = typer.Argument(..., help="Ключ задачи."),
    target: str = typer.Argument(..., help="Имя перехода (или его id), напр. «In Progress»."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Перевести задачу по процессу. ВНЕШНЯЯ запись — без подтверждения не выполняется.

    Неизвестное имя перехода даёт список доступных из текущего статуса, а не 400-ю.
    """
    svc = _service_with_jira()
    try:
        if not yes:
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required", "key": key,
                            "target": target, "available": svc.transitions(key)})
                raise typer.Exit(code=0)
            if not typer.confirm(f"Перевести {key}: «{target}»?", default=False):
                console.print("[dim]Отменено.[/dim]")
                raise typer.Exit(code=1)
        result = svc.transition(key, target)
    except (JiraError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "key": key, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] {key}: не переведено — {exc}")
        raise typer.Exit(code=1)
    finally:
        svc.close()
    if json_out:
        _emit_json({"ok": True, **result})
    else:
        console.print(f"[green]✓[/green] {key}: «{result['transition']}» → {result['status']}")


@issue_app.command("attach")
def issue_attach(
    key: str = typer.Argument(..., help="Ключ задачи."),
    files: list[str] = typer.Argument(..., help="Файлы: har, скриншот, выгрузка…"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Приложить файлы к задаче. ВНЕШНЯЯ запись — без подтверждения не выполняется.

    Обратная операция к `jwu attachments --download`: то, что собрано локально при
    разборе (har, скриншот, лог), уезжает в карточку задачи.
    """
    svc = _service_with_jira()
    try:
        if not yes:
            sizes = []
            for name in files:
                path = Path(name).expanduser()
                sizes.append(f"{path.name} ({_size_human(path.stat().st_size)})"
                             if path.is_file() else f"{name} [нет файла]")
            if json_out:
                _emit_json({"ok": False, "reason": "confirm_required", "key": key,
                            "files": sizes})
                raise typer.Exit(code=0)
            console.print(f"[b]В {key} уедут файлы:[/b] {', '.join(sizes)}")
            if not typer.confirm("Приложить?", default=False):
                console.print("[dim]Отменено.[/dim]")
                raise typer.Exit(code=1)
        created = svc.add_attachment(key, list(files))
    except (JiraError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "key": key, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] {key}: не приложено — {exc}")
        raise typer.Exit(code=1)
    finally:
        svc.close()
    if json_out:
        _emit_json({"ok": True, "key": key, "attachments": created})
    else:
        for item in created:
            console.print(f"[green]✓[/green] {key}: {item['filename']} "
                          f"[dim]{_size_human(item['size'])}[/dim]")


@issue_app.command("similar")
def issue_similar(
    project: str = typer.Option(..., "--project", "-p", help="Ключ проекта."),
    summary: str = typer.Option(..., "--summary", "-s", help="Заголовок будущей задачи."),
    months: int = typer.Option(12, "--months", help="За сколько месяцев искать."),
    limit: int = typer.Option(5, "--limit", help="Сколько показать."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Похожие по тексту задачи проекта — проверка на дубль до создания.

    Тот же поиск, что `jwu issue create` делает сам на превью; отдельной командой
    удобно проверить идею задачи, ещё не собрав её текст.
    """
    with _service_with_jira() as svc:
        try:
            found = svc.find_similar_issues(project, summary, months=months, limit=limit)
        except (JiraError, GitHubError) as exc:
            err.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(found)
    elif found:
        _render_similar(found)
    else:
        console.print(f"[dim]Похожих задач в {project} за {months} мес. не нашлось.[/dim]")


@issue_app.command("link-types")
def issue_link_types(
    key: str = typer.Option("", "--key", help="Ключ задачи — выбрать инстанс (Jira/Support)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Какие типы связей знает инстанс (имена для `jwu issue link --type`)."""
    with _service_with_jira() as svc:
        try:
            names = svc.link_types(key)
        except (JiraError, GitHubError) as exc:
            err.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(code=1)
    if json_out:
        _emit_json(names)
    else:
        console.print(", ".join(names) or "[dim]типов связей нет[/dim]")


# --------------------------------------------------------------------------- #
# jobs / job
# --------------------------------------------------------------------------- #


def _render_jobs_table(jobs: list[dict]) -> None:
    if not jobs:
        console.print("[dim]Работ нет.[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Статус")
    table.add_column("Якорь")
    table.add_column("Записей", justify="right")
    table.add_column("PR")
    table.add_column("Title")
    for j in jobs:
        prs = ", ".join(str(p["pr_id"]) for p in j["prs"]) or "—"
        anchor = j["task_key"] or j["feature_key"] or f"#{j['id']}"
        table.add_row(str(j["id"]), j["status"], anchor, str(j["records_count"]), prs, j["title"])
    console.print(table)
    console.print(f"[dim]Всего: {len(jobs)}[/dim]")


@job_app.command("start")
def job_start(
    task_key: Optional[str] = typer.Argument(
        None, help="Ключ задачи Jira, напр. DEMO-2. Без него — работа по фиче или без якоря."
    ),
    feature: Optional[str] = typer.Option(
        None, "--feature", "-f", help="Локальная фича как якорь (id или ключ DEMO-1)."
    ),
    title: str = typer.Option("", "--title", "-t", help="Короткий заголовок работы."),
    step: str = typer.Option("", "--step", help="Привязать к доступному шагу плана, например PLAN-3/1."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Начать новую работу: по задаче Jira, по локальной фиче либо вовсе без якоря."""
    with _store() as store:
        try:
            job, existing, display = local_ops.start_job(store, task_key=task_key, title=title, feature=feature,
                                                        step=step, by="cli")
        except ValueError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1)
    if json_out:
        payload = job.model_dump()
        if step:
            payload["plan_step"] = step
            payload.update(display)
        _emit_json(payload)
        return
    where = f" по {job.anchor}" if job.anchor else ""
    if step:
        typer.echo(f"{display['plan_label']}\n{display['step_title']}")
    console.print(f"[green]Работа #{job.id}[/green] начата{where}")
    if existing:
        console.print(f"[dim]Уже есть работы: "
                      + ", ".join("#{id}[{status}]".format(**j) for j in existing) + "[/dim]")


@job_app.command("add")
def job_add(
    job_id: int = typer.Argument(..., help="ID работы."),
    text: str = typer.Argument(..., help="Текст записи."),
    kind: str = typer.Option("note", "--kind", "-k", help=" | ".join(JOB_RECORD_KINDS) + " (decision — решение с обоснованием, constraint — запрет, bug/bug-resolved — баг/исправлен, test-pass/test-fail — прогон тестов, todo — отложенное, summary — итог шага простыми словами для сводки дня).", click_type=click.Choice(JOB_RECORD_KINDS)),
    status: Optional[str] = typer.Option(None, "--status", help="Статус фазы или bug:ID исходной записи для bug-resolved."),
    suite_id: str = typer.Option("", "--suite-id", help="Идентификатор набора для test-pass/test-fail."),
    resolves_id: Optional[int] = typer.Option(None, "--resolves-id", min=1, help="Номер записи, которую закрываем."),
    supersedes_id: Optional[int] = typer.Option(None, "--supersedes-id", min=1, help="Номер заменяемой записи."),
    lifecycle_token: str = typer.Option("", "--lifecycle-token", envvar="JWU_LIFECYCLE_TOKEN",
                                        help="Исходная версия назначенной работы из job inspect."),
    git_state: bool = typer.Option(True, "--git/--no-git",
        help="Запомнить ветку и коммит HEAD текущей папки (читается из .git, в git не пишется)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Добавить запись в работу (фаза/пункт/замечание)."""
    from ..core.todo import SESSION_MARK

    if kind == "note" and text.startswith(SESSION_MARK):
        err.print("Метка владельца записывается только при штатном взятии работы.")
        raise typer.Exit(code=1)
    from ..core.jobgit import add_record
    from ..core.job_access import actor

    with _store() as store, actor(_job_session(), lifecycle_token):
        try:
            cwd = None
            if git_state and local_ops.get_job(store, job_id) is not None:
                if local_ops.has_checkout(store, job_id):
                    cwd = str(gitinfo.find_repo_root(Path.cwd()) or Path.cwd())
            rec = add_record(store, job_id, text, kind=kind, status=status, cwd=cwd, suite_id=suite_id,
                             resolves_id=resolves_id, supersedes_id=supersedes_id)
        except ValueError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1) from exc
    branch, commit = rec.branch, rec.commit
    if json_out:
        _emit_json(rec.model_dump())
    else:
        where = f" · {branch}@{commit}" if branch or commit else ""
        console.print(f"[green]Запись #{rec.id} добавлена[/green] в работу #{job_id} (kind={kind}){where}")


@job_app.command("link")
def job_link(
    job_id: int = typer.Argument(..., help="ID работы."),
    pr: int = typer.Option(..., "--pr", help="Числовой id PR."),
    project: str = typer.Option("", "--project", help="Ключ проекта Bitbucket."),
    repo: str = typer.Option("", "--repo", help="Slug репозитория."),
) -> None:
    """Привязать PR к работе."""
    with _store() as store:
        if local_ops.get_job(store, job_id) is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            local_ops.link_pr(store, job_id, pr, project=project, repo=repo)
        except ValueError as exc:
            raise ClickException(str(exc)) from exc
    console.print(f"[green]PR {pr} привязан[/green] к работе #{job_id}")


@job_app.command("status")
def job_status(
    job_id: int = typer.Argument(..., help="ID работы."),
    status: str = typer.Argument(..., help=" | ".join(models.JOB_STATUSES), click_type=click.Choice(models.JOB_STATUSES)),
    lifecycle_token: str = typer.Option("", "--lifecycle-token", help="Токен из job show ID --json, обязателен для всех статусов."),
) -> None:
    """Сменить статус. done сохраняет заметки на задачу и PR; отменить завершение нельзя."""
    with _store() as store:
        if local_ops.get_job(store, job_id) is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            written, _ = local_ops.transition(store, job_id, status, lifecycle_token=lifecycle_token, session=_job_session())
        except ValueError as exc:
            err.print(str(exc), markup=False, highlight=False)
            raise typer.Exit(code=1) from exc
    result = "уже завершена (done)" if status == "done" and not written else f"→ {status}"
    console.print(f"[green]Работа #{job_id}[/green] {result}")


@job_app.command("done")
def job_done(
    job_id: int = typer.Argument(..., help="ID работы."),
    summary: Optional[str] = typer.Option(None, "--summary", "-s",
        help="Итог простыми словами — что сделано (для трекинга времени). Пишется записью summary."),
    no_note: bool = typer.Option(False, "--no-note", help="Не писать заметку-контекст на задачу и PR."),
    lifecycle_token: str = typer.Option("", "--lifecycle-token", help="Токен из job show ID --json до согласования."),
) -> None:
    """Пометить работу завершённой; выжимка уезжает заметкой-контекстом на задачу и её PR."""
    from ..core.jobspace import JobSpaceError

    summary = (summary or "").strip() or None
    with _store() as store:
        try:
            already_closed, keys = local_ops.close_job(store, job_id, summary=summary, save_context=not no_note,
                                                  lifecycle_token=lifecycle_token, session=_job_session())
        except (ValueError, JobSpaceError) as exc:
            err.print(str(exc), markup=False, highlight=False)
            raise typer.Exit(code=1) from exc
    status = "уже завершена" if already_closed else "завершена"
    console.print(f"[green]Работа #{job_id}[/green] {status}"
                  + (f" · контекст записан: {', '.join(keys)}" if keys else ""))


@job_app.command("cancel")
def job_cancel(job_id: int = typer.Argument(..., help="ID работы."),
               lifecycle_token: str = typer.Option("", "--lifecycle-token", help="Токен из job show ID --json.")) -> None:
    """Закрыть работу как неактуальную (статус cancelled)."""
    with _store() as store:
        if local_ops.get_job(store, job_id) is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            local_ops.transition(store, job_id, "cancelled", lifecycle_token=lifecycle_token, session=_job_session())
        except ValueError as exc:
            err.print(str(exc), markup=False, highlight=False)
            raise typer.Exit(code=1) from exc
    console.print(f"[yellow]Работа #{job_id}[/yellow] закрыта (неактуальна)")


@job_app.command("delete")
def job_delete(
    job_id: int = typer.Argument(..., help="ID работы."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
    force: bool = typer.Option(False, "--force", hidden=True),
) -> None:
    """Удалить только запись работы без зарегистрированных ресурсов. Не запускает уборку."""
    from ..core.job_history import delete_confirmed

    with _store() as store:
        job = local_ops.get_job(store, job_id)
        if job is None or force:
            err.print("Работа не найдена или запрошено принудительное удаление; ничего не удалено.")
            raise typer.Exit(code=1)
        if not yes and not typer.confirm(f"Безвозвратно удалить работу #{job_id} и её журнал?"):
            raise typer.Exit(code=1)
        if not delete_confirmed(store, job):
            err.print("Проверьте версию работы, исполнителя, ресурсы и бронь копии. Запись сохранена.")
            raise typer.Exit(code=1)
    console.print(f"Запись работы #{job_id} удалена. Уборка не запускалась.")


@job_app.command("reopen")
def job_reopen(
    job_id: int = typer.Argument(..., help="ID работы."),
    lifecycle_token: str = typer.Option("", "--lifecycle-token", help="Токен из job show ID --json до согласования."),
    assign_current: bool = typer.Option(False, "--assign-current", help="Продолжить здесь с исполнителем JWU_SESSION_NAME. Для done — только уборка."),
) -> None:
    """Продолжить работу. Для done с --assign-current меняется только исполнитель уборки."""
    with _store() as store:
        try:
            was = local_ops.reopen_job(store, job_id, lifecycle_token=lifecycle_token,
                                       session=_job_session(), assign_current=assign_current)
        except ValueError as exc:
            err.print(str(exc), markup=False, highlight=False)
            raise typer.Exit(code=1) from exc
    status = ("завершена, можно продолжить уборку" if was == "done" else
              "уже активна" if was == "active" else "снова активна")
    console.print(f"[green]Работа #{job_id}[/green] {status}")


@job_app.command("worktree")
def job_worktree(
    job_id: int = typer.Argument(..., help="ID работы."),
    repo: str = typer.Argument(".", help="Основной репозиторий (папка воркспейса)."),
    branch: str = typer.Option("", "--branch", "-b", help="Ветка копии: есть — берётся, нет — создаётся."),
    base: str = typer.Option("", "--base", help="От чего создавать новую ветку (по умолчанию HEAD репозитория)."),
    low_disk_ok: bool = typer.Option(False, "--low-disk-ok",
                                     help="Создать, даже если места меньше мягкого порога (но больше жёсткого)."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Пользователь подтвердил точное создание (для политики ask)."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Не более одной копии на работу. Точный повтор возвращает существующую копию."""
    from ..core import gitops, jobspace

    with _store() as store:
        job = local_ops.get_job(store, job_id)
        if job is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            res = jobspace.add_worktree(store, job, repo, branch=branch, base=base, low_disk_ok=low_disk_ok,
                                        user_approved=yes, session=_job_session())
        except gitops.Blocked as exc:
            blocked = exc.to_dict()
            if exc.level == "ask":
                blocked["retry"] = "после «да» повторите тот же вызов с --yes"
            if as_json:
                _emit_json(blocked)
            else:
                err.print(f"{exc.reason}\n{exc.ask_user}\n{blocked['retry']}", markup=False, highlight=False)
            raise typer.Exit(code=1) from exc
        except jobspace.JobSpaceError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if as_json:
        _emit_json(res)
        return
    console.print(f"{'Создана' if res.get('created') else 'Уже есть'} копия: [bold]{res['ref']}[/bold] · ветка {res['meta'].get('branch', '')}")


@job_app.command("worktree-rebind")
def job_worktree_rebind(
    job_id: int = typer.Argument(...),
    path: str = typer.Option(..., "--path", help="Абсолютный путь к корню копии."),
    branch: str = typer.Option(..., "--branch", help="Уже открытая ветка копии."),
    apply: bool = typer.Option(False, "--apply", help="Применить подтверждённое превью."),
    expected_branch: str = typer.Option("", "--expected-branch", help="Старая ветка из превью."),
    expected_head: str = typer.Option("", "--expected-head", help="Полный HEAD из превью."),
    expected_state: str = typer.Option("", "--expected-state", help="Снимок состояния из превью."),
    pr_id: Optional[int] = typer.Option(None, "--pr-id", help="Связанный открытый Bitbucket PR (обязателен для грязной копии)."),
    pr_project: str = typer.Option("", "--pr-project", help="Проект целевого репозитория связанного PR."),
    pr_repo: str = typer.Option("", "--pr-repo", help="Целевой репозиторий связанного PR."),
) -> None:
    """Обновить только привязку в Jwu; без --apply только превью."""
    from contextlib import ExitStack

    from ..core import gitops

    with _store() as store, ExitStack() as services:
        svc = None

        def pr_client():
            nonlocal svc
            ws = local_ops.current_workspace(store)
            if ws is None or ws.provider != "jira" or not ws.prs_enabled:
                return None
            if svc is None:
                svc = services.enter_context(Service.builds_for_workspace(ws))
            return svc.bitbucket

        try:
            ctx = gitops.context(store, path, register_policy=False)
            result = gitops.rebind_worktree(ctx, job_id, branch, dry_run=not apply,
                                           expected_branch=expected_branch, expected_head=expected_head,
                                           expected_state=expected_state, user_approved=apply, pr_id=pr_id,
                                           pr_project=pr_project, pr_repo=pr_repo, pr_client=pr_client)
        except gitops.Blocked as exc:
            _emit_json(exc.to_dict())
            raise typer.Exit(code=1) from exc
        except gitops.GitOpError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1) from exc
    _emit_json(result)


@job_app.command("resource")
def job_resource(
    ctx: typer.Context,
    job_id: int = typer.Argument(..., help="ID работы."),
    kind: str = typer.Option(..., "--kind", "-k", help="container | volume | network | image | compose | path | worktree.",
                             click_type=click.Choice(["container", "volume", "network", "image", "compose", "path", "worktree"])),
    ref: str = typer.Option(..., "--ref", "-r", help="Имя/id ресурса, имя compose-проекта или путь каталога."),
    relation: Optional[str] = typer.Option(None, "--relation", help="owned (свой) или attached (подключённый)."),
    scratch: str = typer.Option("", "--scratch", help="allocate: общая папка прогонов; create: отдельная; extend: добавить файлы; seal: сверить SHA-256."),
    generated: str = typer.Option("", "--generated", help="Зависимости или сборка: prepare, seal, preview, remove."),
    preview_token: str = typer.Option("", "--preview-token", help="Точное превью для --generated remove."),
    files: Optional[list[str]] = typer.Option(None, "--file", help="Имя нового файла; можно повторять."),
    hashes: Optional[str] = typer.Option(None, "--hashes", help="JSON: имя каждого временного файла → SHA-256."),
    lifecycle_token: str = typer.Option("", "--lifecycle-token", envvar="JWU_LIFECYCLE_TOKEN"),
) -> None:
    """Записать ресурс в реестр работы. Закрытие не удаляет ресурсы."""
    from ..core import jobspace, path_purge

    managed = scratch or files or hashes is not None or generated or preview_token
    if managed and (not explicit_workspace(ctx) or not lifecycle_token):
        raise typer.BadParameter("Для временных файлов нужны явный --workspace и версия работы.")
    with _store() as store:
        job = local_ops.get_job(store, job_id)
        if job is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            if managed:
                from ..core import job_access
                from ..core.scratch import manage
                from ..install_files import read_json
                session = _job_session()
                with job_access.actor(session, lifecycle_token):
                    if generated or preview_token:
                        from ..core import generated_cleanup
                        if kind != "path" or relation != "owned" or scratch or files or hashes is not None:
                            raise ValueError("Для generated нужны kind=path и relation=owned без scratch.")
                        _emit_json(generated_cleanup.manage(store, job_id, session, ref, generated,
                                                            preview_token=preview_token))
                        return
                    rid = manage(store, job_id, session, kind, relation, ref, scratch, files or None,
                                 read_json(hashes) if hashes is not None else None)
                result = rid if isinstance(rid, dict) else {"id": rid, "ref": ref}
                _emit_json({**result, "scratch": scratch})
                return
            jobspace.register_resource(store, job_id, kind, ref, relation=relation, session=_job_session())
        except (ValueError, jobspace.JobSpaceError) as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1) from exc
    console.print(f"Запомнил за работой #{job_id}: {kind} {ref}")
    if warning := path_purge.registration_warning(job, kind, ref, relation):
        err.print(warning, markup=False)


@job_app.command("reconcile")
def job_reconcile_cmd(
    job_id: int = typer.Argument(..., help="ID работы."),
    resource_ids: list[int] = typer.Option(..., "--resource-id", help="Точные ID записей; можно повторять."),
    apply: bool = typer.Option(False, "--apply", help="Снять записи только после успешной сверки."),
    preview_token: str = typer.Option("", "--preview-token", help="Точный токен согласованного превью."),
    owner: bool = typer.Option(False, "--owner", help="Разовая сверка одной записи в отдельном терминале владельца."),
    finish_attempt: str = typer.Option("", "--finish-attempt", help="Завершить прерванную попытку по её ID."),
    detach: bool = typer.Option(False, "--detach", help="Только отсоединить подключённый ресурс."),
    confirm_owned: bool = typer.Option(False, "--confirm-owned", help="Разово подтвердить принадлежность старой записи."),
    verify_host: bool = typer.Option(False, "--verify-host", help="Повторно проверить прежний daemon при смене сокета."),
) -> None:
    """Сверить записи после внешней уборки. Без --apply только предпросмотр; ничего не удаляет с диска."""
    from ..core import resource_inventory
    from ..core.jobspace import JobSpaceError

    try:
        if not _WORKSPACE_ARG:
            raise JobSpaceError('Укажите контур явно через --workspace')
        if owner and not _owner_terminal():
            raise JobSpaceError("Нужен отдельный терминал владельца")
        options = dict(owner=owner, finish_attempt=finish_attempt, detach=detach,
                       confirm_owned=confirm_owned, verify_host=verify_host)
        with (_store() if apply else _read_store()) as store:
            if owner and apply:
                proposal = resource_inventory.reconcile(store, job_id, resource_ids, **options)
                if not proposal["can_apply"] or proposal["preview_token"] != preview_token:
                    raise JobSpaceError(proposal["reason"] or "Повторите превью и сверку снимка")
                typer.echo(json.dumps(proposal["planned"], ensure_ascii=False), err=True)
                typer.confirm(f"{_WORKSPACE_ARG} · работа #{job_id}. Все исполнители остановлены. "
                              "Подтвердить только показанное изменение реестра?", abort=True, err=True)
            _emit_json(resource_inventory.reconcile(store, job_id, resource_ids, apply=apply,
                                                     preview_token=preview_token, **options))
    except JobSpaceError as exc:
        err.print(str(exc), markup=False)
        raise typer.Exit(code=1) from exc


@job_app.command("resources")
def job_resources_cmd(
    job_id: int = typer.Argument(..., help="ID работы."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Что создала работа и ещё не убрано (плюс метка для docker)."""
    from ..core import resource_inventory

    with _read_store() as store:
        job = local_ops.get_job(store, job_id)
        if job is None:
            err.print(f"[red]Работа #{job_id} не найдена[/red]")
            raise typer.Exit(code=1)
        names = resource_inventory.inventory(store, job)
    items = names['items']
    if as_json:
        _emit_json(names)
        return
    console.print(f"[dim]docker: метка {names['label']}, compose-проект {names['compose_project']}[/dim]")
    for r in items:
        shared = (', есть в другой работе' if r['shared'] is True else
                  ', совместное использование Docker не подтверждено' if r['shared'] is None else '')
        console.print(f"  #{r['id']} {r['kind']:<9} {r['ref']} ({r['relation']}{shared})", markup=False, highlight=False)
    for orphan in names.get("orphans", []):
        console.print(f"#{orphan['resource_id']} {orphan['kind']}: нет записи, требуется сверка подтверждения.",
                      markup=False)
    if not items and not names.get("orphans"):
        console.print("[dim]Записанных ресурсов нет.[/dim]")


@job_app.command("ports")
def job_ports(
    job_id: int = typer.Argument(..., help="ID работы."),
    names: list[str] = typer.Argument(..., help="Роли портов: db redis web …"),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Свободные порты для стенда работы (записываются за ней, освобождаются при закрытии)."""
    from ..core import jobspace

    with _store() as store:
        if local_ops.get_job(store, job_id) is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        try:
            ports = jobspace.allocate_ports(store, job_id, names, session=_job_session())
        except jobspace.JobSpaceError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    if as_json:
        _emit_json(ports)
        return
    for name, port in ports.items():
        console.print(f"{name}: {port}")


def _local_report_command(action, job_id: int, *args) -> None:
    from ..core import jobspace
    from ..core.jobremoval import Keep
    from ..core.store import JobWorktreeConflict

    if not _WORKSPACE_ARG:
        err.print("Укажите точный контур: jwu --workspace SLUG job report-start (или report-ready)")
        raise typer.Exit(code=1)
    try:
        with _store() as store:
            if local_ops.current_workspace(store).slug != _WORKSPACE_ARG:
                raise jobspace.JobSpaceError("Укажите точный slug в --workspace")
            session = os.environ.get("JWU_SESSION_NAME", "").strip()
            report = action(store, job_id, session, *args)
    except (Keep, jobspace.JobSpaceError, JobWorktreeConflict, OSError) as exc:
        err.print(str(exc), markup=False, highlight=False)
        raise typer.Exit(code=1) from exc
    _emit_json(report)


@job_app.command("report-start")
def job_report_start(
    job_id: int,
    purpose: str = typer.Option(..., "--kind", click_type=click.Choice(["test", "migration", "review", "stand"])),
) -> None:
    """Выделить новый приватный временный файл для отчёта этой работы (JSON)."""
    from ..core import jobreports

    _local_report_command(jobreports.start, job_id, purpose)


@job_app.command("report-ready")
def job_report_ready(
    job_id: int,
    resource_id: int,
    record_id: list[int] = typer.Option(..., "--record-id", help="ID записи результата или доказательства; повторяется."),
    finished: bool = typer.Option(False, "--finished", help="Отчёт больше не используется; нужные результаты и доказательства уже в журнале без секретов."),
) -> None:
    """Проверить записи работы и зафиксировать отчёт для точного превью уборки (JSON)."""
    from ..core import jobreports

    if not finished:
        err.print("Зафиксируйте --finished только после завершения использования и сохранения результата в журнале.")
        raise typer.Exit(code=1)
    _local_report_command(jobreports.ready, job_id, resource_id, record_id)


@app.command("disk")
def disk_cmd(
    path: Optional[str] = typer.Argument(None, help="Где проверять (по умолчанию — папка рабочих копий)."),
    details: bool = typer.Option(False, "--details", help="Измерить копии, БД, WAL, бэкапы, логи, патчи, Graphify и вложения."),
    min_gb: Optional[float] = typer.Option(None, "--min", help="Задать мягкий порог свободного места, ГБ: ниже — "
                                           "копия только с разрешения (настройка воркспейса)."),
    hard_gb: Optional[float] = typer.Option(None, "--hard", help="Задать жёсткий порог, ГБ: ниже — отказ всегда."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Свободное место: диск, docker и неубранное у закрытых работ. Код 3 — места мало."""
    from ..core import disk_usage, jobspace

    changing = min_gb is not None or hard_gb is not None
    with _store() if changing else _read_store() as store:
        ws_id = local_ops.workspace_id(store)
        if min_gb is not None:
            jobspace.set_min_free_gb(store, ws_id, min_gb)
        if hard_gb is not None:
            jobspace.set_hard_min_free_gb(store, ws_id, hard_gb)
        report = jobspace.check_space(store, ws_id, path)
        usage = disk_usage.breakdown(store) if details else None
    if as_json:
        _emit_json({**report.to_dict(), **({"usage": usage} if usage else {})})
    else:
        color = "green" if report.ok else "red"
        console.print(f"[{color}]Диск {report.path}:[/{color}] {report.summary()}")
        for kind, size in report.docker.items():
            console.print(f"  docker {kind}: {size}", highlight=False)
        jobs = sorted({r["job_id"] for r in report.leftovers})
        if jobs:
            console.print(f"[yellow]Сохранённые ресурсы закрытых работ:[/yellow] {', '.join(f'#{j}' for j in jobs)}")
        if usage:
            console.print(f"{usage['workspace']}: копии и отчёты {_size_human(usage['job_bytes'])}, "
                          f"из них у закрытых работ {_size_human(usage['closed_job_bytes'])}")
            for item in usage["jobs"]:
                console.print(f"  №{item['job_id']} {item['status']}: {_size_human(item['bytes'])}, "
                              f"не измерено ресурсов: {len(item['unmeasured'])}")
            for kind, data in usage["snapshots"].items():
                console.print(f"  {kind}: {_size_human(data['payload_bytes'])}, по сроку можно убрать "
                              f"{data['eligible_rows']} строк ({_size_human(data['eligible_payload_bytes'])})")
            for kind, label in (("database_bytes", "База"), ("backup_bytes", "Резервные копии"),
                                ("reusable_db_bytes", "Свободно внутри базы")):
                size = usage["installation"][kind]
                console.print(f"  {label}: {_size_human(size) if size is not None else 'не измерено'}")
            installation = usage["installation"]
            console.print("  Общие данные, выделено на диске (включая БД и копии выше):")
            for kind, size in sorted(installation["allocated_bytes"].items()):
                console.print(f"    {kind}: {_size_human(size)}")
            old = installation["legacy_patches"]
            if old["count"]:
                console.print(f"  Патчи без привязки: {old['count']}, возраст {old['newest_days']}–"
                              f"{old['oldest_days']} дн. Только отчёт.")
            if installation["unmeasured"]:
                console.print("  Неполный замер: " + ", ".join(installation["unmeasured"]))
            console.print(usage["note"])
    if not report.ok:
        raise typer.Exit(code=3)


# Настройки потока работы, которые задаются руками (остальные — своими командами).
EDITABLE_SETTINGS = {
    "job.review.max_iterations": "сколько кругов ревью подряд до вопроса пользователю (по умолчанию 3)",
    "builds.not_tests": "какие сборки не тесты (ИИ-ревью, боты): маски ключа или имени через запятую — "
                        "видны, но не красят PR и не считаются сборкой (по умолчанию — все тесты)",
    "todo.review.check_key": "ключ CI-проверки нейроревью для доски; без настройки доска не ждёт её результата",
    "todo.groups": "группы Dashboard и jwu-todo (JSON-массив групп с name и rules)",
    "todo.statuses.qa_failed": "статусы возврата с QA через запятую",
    "todo.build.required": "где без зелёной сборки на последнем коммите PR не двигать: репозитории "
                           "через запятую, * — все, - — нигде (по умолчанию — где CI присылает сборки)",
}


@workspace_app.command("setting")
def workspace_setting(key: Optional[str] = typer.Argument(None, help="Имя настройки; без него — список."),
                      value: Optional[str] = typer.Argument(None, help="Новое значение; без него — показать."),
                      unset: bool = typer.Option(False, "--unset", help="Вернуть значение по умолчанию.")) -> None:
    """Настройки потока работы воркспейса: кругов ревью, защищённые ветки."""
    with _store() as store:
        current = local_ops.settings(store)
        if key is None:
            for k, about in EDITABLE_SETTINGS.items():
                console.print(f"[b]{k}[/b] = {escape(current.get(k) or '—')}  [dim]{about}[/dim]", highlight=False)
            return
        if key not in EDITABLE_SETTINGS:
            err.print(f"[red]Не знаю настройку {key}.[/red] Можно: {', '.join(EDITABLE_SETTINGS)}")
            raise typer.Exit(code=2)
        if key == "job.review.max_iterations" and value is not None and not (value.isdigit() and int(value) > 0):
            err.print("[red]Нужно целое число больше нуля[/red]")
            raise typer.Exit(code=2)
        if key == "todo.groups" and not unset and value is not None:
            from ..core import board_groups
            try:
                value = json.dumps(board_groups.validate(json.loads(value)), ensure_ascii=False)
            except ValueError as exc:
                raise typer.BadParameter(str(exc)) from exc
        if unset:
            local_ops.clear_settings(store, [key])
        elif value is not None:
            local_ops.update_settings(store, {key: value.strip()})
        now = local_ops.settings(store).get(key)
    console.print(f"{key} = {now or '— (по умолчанию)'}", highlight=False, markup=False)


_SWEEP_TITLES = {"closed_jobs": "Неубранное у закрытых работ", "orphan_docker": "Docker без живой работы",
                 "orphan_worktrees": "Рабочие копии без живой работы", "temp": "Старые скачанные вложения (только отчёт)",
                 "dead_workers": "Упавшие воркеры"}


# --------------------------------------------------------------------------- #
# jwu git — политика git воркспейса, допуски, журнал, хук
# --------------------------------------------------------------------------- #

git_app = typer.Typer(help="Локальное слияние, политика git, допуски и хук.")
app.add_typer(git_app, name="git")
git_policy_app = typer.Typer(help="Политика git воркспейса: показать, править, проверить.")
git_app.add_typer(git_policy_app, name="policy")
git_repo_app = typer.Typer(help="Репозитории в политике: настройки поверх воркспейса.")
git_app.add_typer(git_repo_app, name="repo")
git_rule_app = typer.Typer(help="Правила политики: по веткам, префиксам задач, месту (копия работы / основная папка).")
git_app.add_typer(git_rule_app, name="rule")
git_hook_app = typer.Typer(help="Хук Claude Code: для команд Git используйте jwu_git.")
git_app.add_typer(git_hook_app, name="hook")

@git_app.command("patches")
def git_patches(
    preview_token: str = typer.Option("", "--preview-token"),
    yes: bool = typer.Option(False, "--yes", help="Удалить только согласованный список из превью."),
) -> None:
    """Показать просроченные патчи выбранного workspace. Старые без привязки исключены."""
    from ..core.gitops import patch_cleanup

    if not _WORKSPACE_ARG or yes != bool(preview_token):
        raise typer.BadParameter("Укажите --workspace; для удаления нужны --yes и --preview-token вместе")
    try:
        with local_ops.scoped_workspace(db_path(), _WORKSPACE_ARG, write=yes) as (store, _):
            _emit_json(patch_cleanup(store, preview_token=preview_token, user_approved=yes))
    except (OSError, ValueError) as exc:
        err.print(str(exc), markup=False)
        raise typer.Exit(1) from exc


@git_app.command("commit-push")
def git_commit_push(
    ctx: typer.Context,
    job_id: int = typer.Option(..., "--job-id"),
    path: str = typer.Option(..., "--path"),
    files: list[str] = typer.Option(..., "--file"),
    message: str = typer.Option(..., "--message"),
    pr_id: int = typer.Option(..., "--pr-id"),
    pr_project: str = typer.Option(..., "--pr-project"),
    pr_repo: str = typer.Option(..., "--pr-repo"),
    apply: bool = typer.Option(False, "--apply"),
    expected_plan: str = typer.Option("", "--expected-plan"),
    approve_both: bool = typer.Option(False, "--approve-commit-and-push"),
) -> None:
    """Превью коммита и FF-пуша в свой связанный Bitbucket PR. Применение — только по точному выбору обоих действий."""
    from ..core import commitpush

    root = ctx.find_root()
    if not explicit_workspace(root):
        raise UsageError("Нужен явный -W <slug> перед git.", ctx)
    req = commitpush.Request(root.params["workspace"], job_id, path, tuple(files), message, pr_id, pr_project, pr_repo)
    try:
        result = commitpush.run(req, dry_run=not apply, expected_plan=expected_plan,
                                approval="commit_and_push" if approve_both else "")
    except (ConfigError, BitbucketError, ValueError) as exc:
        raise ClickException(str(exc)) from None
    _emit_json(result)
    if not result["ok"]:
        raise typer.Exit(code=1)


@git_app.command("local-merge")
def git_local_merge(
    ctx: typer.Context,
    path: str = typer.Option(..., "--path", help="Абсолютный путь к основному репозиторию или зарегистрированной копии задачи."),
    source: str = typer.Option(..., "--source", help="Локальная ветка-источник."),
    target: str = typer.Option(..., "--target", help="Локальная целевая ветка."),
    apply: bool = typer.Option(False, "--apply", help="Применить показанное превью вместо нового предпросмотра."),
    expected_source: str = typer.Option("", "--expected-source", help="Полный SHA источника из превью."),
    expected_target: str = typer.Option("", "--expected-target", help="Полный SHA цели из превью."),
    expected_plan: str = typer.Option("", "--expected-plan", help="Точное значение plan_id из превью."),
    resolutions: Optional[str] = typer.Option(None, "--resolutions", help="JSON: конфликтный путь → итоговый текст UTF-8."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Пользователь подтвердил именно это превью."),
) -> None:
    """Влить одну локальную ветку в другую без переключения, fetch и push. Ответ — JSON."""
    root = ctx.find_root()
    workspace = root.params.get("workspace")
    if not explicit_workspace(root) or not (
        workspace and workspace.strip()
    ):
        raise UsageError("Перед git явно укажите --workspace <slug или id>.", ctx)
    if not path.strip() or not Path(path).is_absolute() or not source.strip() or not target.strip():
        raise UsageError("Нужны абсолютный --path и непустые --source и --target.", ctx)
    if apply and not (expected_source.strip() and expected_target.strip() and expected_plan.strip()):
        raise UsageError("Для --apply нужны --expected-source, --expected-target и --expected-plan из превью.", ctx)

    from ..core import gitops, localmerge

    try:
        choices = json.loads(resolutions) if resolutions is not None else None
        if resolutions is not None and not isinstance(choices, dict):
            raise ValueError("--resolutions: нужен JSON-объект с путями и итоговым текстом")
        db = db_path()
        ensure_db_available(db)
        with local_ops.open_database(db) as store:
            ws = workspaces.resolve_workspace(store, explicit=workspace)
            local_ops.select_workspace(store, ws.id)
            try:
                result = localmerge.local_merge(
                    store, path, source, target, dry_run=not apply,
                    expected_source=expected_source, expected_target=expected_target,
                    expected_plan=expected_plan, user_approved=apply and yes,
                    resolutions=choices,
                )
            except gitops.Blocked as exc:
                result = exc.to_dict()
    except (ConfigError, workspaces.WorkspaceError, gitops.GitOpError, ValueError) as exc:
        err.print(str(exc), markup=False, highlight=False)
        raise typer.Exit(code=1) from exc

    _emit_json({**result, "workspace": ws.slug})
    if result.get("ok") is not True or result.get("blocked"):
        raise typer.Exit(code=1)


_LEVEL_STYLE = {"allow": "green", "ask": "yellow", "grant": "magenta", "deny": "red"}


def _level(level: str) -> str:
    return f"[{_LEVEL_STYLE.get(level, 'white')}]{level}[/]"


def _parse_ops(values: list[str]) -> dict:
    out = {}
    for v in values or []:
        op, sep, level = v.partition("=")
        if not sep:
            err.print(f"[red]--op {v}: нужен вид операция=уровень (push=grant)[/red]")
            raise typer.Exit(code=2)
        out[op.strip()] = level.strip()
    return out


def _policy_fail(exc: Exception) -> None:
    err.print(f"[red]{exc}[/red]")
    raise typer.Exit(code=2)


@git_policy_app.command("show")
def git_policy_show(as_toml: bool = typer.Option(False, "--toml", help="В виде TOML (как для правки).")) -> None:
    """Итоговая политика: уровни операций, правила воркспейса и репозиториев."""
    from ..core import gitpolicy as gp

    with _store() as store:
        known = gp.has_policy(store, local_ops.workspace_id(store))
        pol = gp.load(store)
    if as_toml:
        typer.echo(gp.to_toml(pol))
        return
    console.print(f"[b]Политика git[/b]{'' if known else ' [dim](встроенная — ещё не записана)[/dim]'}: "
                  f"guard={'вкл' if pol.guard else 'выкл'}, sync={pol.sync}, допуск {pol.grant_ttl // 60} мин через "
                  f"{', '.join(pol.grant_via)}, запрос ждёт ответа {pol.request_ttl // 60} мин", highlight=False)
    console.print("Операции: " + ", ".join(f"{op} {_level(lv)}" for op, lv in pol.ops.items()))
    if "local_merge" not in pol.ops:
        console.print("Без явной настройки local_merge наследует sync для целевой ветки.")
    if "add" not in pol.ops:
        console.print("Без явной настройки add наследует commit для той же ветки и копии.")

    def rules(title: str, items) -> None:
        for i, r in enumerate(items, 1):
            console.print(f"  {title}{i}. {r.label()}: " + ", ".join(f"{op} {_level(lv)}" for op, lv in r.ops.items())
                          + ("" if r.enabled else " [dim](выкл)[/dim]"), highlight=False)

    rules("", pol.rules)
    for repo in pol.repos:
        extra = [f"target {repo.target}"] if repo.target else []
        extra += [f"sync {repo.sync}"] if repo.sync else []
        extra += [f"guard {'вкл' if repo.guard else 'выкл'}"] if repo.guard is not None else []
        extra += [f"{op} {_level(lv)}" for op, lv in repo.ops.items()]
        console.print(f"[b]{repo.remote}[/b]" + (f": {', '.join(extra)}" if extra else ""), highlight=False)
        rules("  ", repo.rules)


@git_policy_app.command("init")
def git_policy_init(discover: bool = typer.Option(True, "--discover/--no-discover",
                                                  help="Найти репозитории по папкам воркспейса.")) -> None:
    """Записать встроенную политику (если её нет) и завести репозитории папок воркспейса."""
    from ..core import gitpolicy as gp

    with _store() as store:
        was = gp.has_policy(store, local_ops.workspace_id(store))
        gp.ensure(store)
        added = gp.discover(store) if discover else []
    console.print(("Политика уже была." if was else "Политика записана (встроенные значения).")
                  + (f" Репозитории: {', '.join(r.remote for r in added)}." if added else ""))


@git_policy_app.command("edit")
def git_policy_edit() -> None:
    """Открыть политику как TOML в $EDITOR; при сохранении — проверка и запись."""
    from ..core import gitpolicy as gp

    with _store() as store:
        text = gp.to_toml(gp.ensure(store))
        while True:
            new = click.edit(text, extension=".toml")
            if new is None or new == text:
                console.print("Без изменений.")
                return
            try:
                gp.save(store, gp.from_toml(new))
            except gp.PolicyError as exc:
                err.print(f"[red]{exc}[/red]")
                if not typer.confirm("Поправить ещё раз?", default=True):
                    raise typer.Exit(code=2)
                text = new
                continue
            break
    console.print("Политика сохранена.")


@git_policy_app.command("export")
def git_policy_export(path: Optional[Path] = typer.Argument(None, help="Файл; без него — в stdout.")) -> None:
    """Выгрузить политику в TOML (перенос, бэкап)."""
    from ..core import gitpolicy as gp

    with _store() as store:
        text = gp.to_toml(gp.load(store))
    if path:
        path.write_text(text, encoding="utf-8")
        console.print(f"→ {path}")
    else:
        typer.echo(text)


@git_policy_app.command("import")
def git_policy_import(path: Path = typer.Argument(..., help="TOML-файл политики."),
                      yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения.")) -> None:
    """Заменить политику воркспейса политикой из TOML."""
    from ..core import gitpolicy as gp

    try:
        pol = gp.from_toml(path.read_text(encoding="utf-8"))
    except (OSError, gp.PolicyError) as exc:
        _policy_fail(exc)
    if not yes and not typer.confirm("Заменить текущую политику?"):
        raise typer.Exit(code=1)
    with _store() as store:
        gp.save(store, pol)
    console.print("Политика заменена.")


@git_policy_app.command("check")
def git_policy_check(op: str = typer.Argument(..., help="Операция: " + ", ".join(GIT_POLICY_OPS)),
                     branch: str = typer.Option("", "--branch", "-b", help="Ветка (по умолчанию — текущая в папке)."),
                     repo: str = typer.Option("", "--repo", "-r", help="project/repo (по умолчанию — из папки)."),
                     server: str = typer.Option("", "--server", help="Сервер назначения для правил отправки."),
                     where: str = typer.Option("", "--where", help="job | main (по умолчанию — по папке)."),
                     path: str = typer.Option(".", "--path", help="Папка репозитория.")) -> None:
    """Какой уровень у операции и каким правилом решено."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.load(store)
        info = gp.repo_of(path) if (not repo or not branch or not where) else {}
        repo = repo or info.get("remote", "")
        branch = branch or info.get("branch", "")
        where = where or (gp.where_of(store, info["root"]) if info.get("root") else "any")
        try:
            d = gp.decide(pol, op, remote=repo, branch=branch, where=where, server=server)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    console.print(f"{op} → {repo or '?'}:{branch or '?'} ({where}): {_level(d.level)} — {d.rule}", highlight=False)


@git_repo_app.command("list")
def git_repo_list() -> None:
    """Репозитории политики и их настройки поверх воркспейса."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.load(store)
    if not pol.repos:
        console.print("Репозиториев в политике нет — jwu git policy init заведёт их по папкам воркспейса.")
    for r in pol.repos:
        console.print(f"[b]{r.remote}[/b] target={r.target or '?'} sync={r.sync or pol.sync}"
                      f" guard={'вкл' if gp.guard_on(pol, r.remote) else 'выкл'} правил {len(r.rules)}"
                      + (" " + ", ".join(f"{op} {_level(lv)}" for op, lv in r.ops.items()) if r.ops else ""),
                      highlight=False)


@git_repo_app.command("set")
def git_repo_set(remote: str = typer.Argument(..., help="project/repo."),
                 target: Optional[str] = typer.Option(None, "--target", help="Главная ветка (develop/master)."),
                 sync: Optional[str] = typer.Option(None, "--sync", help="merge | rebase | - (как у воркспейса)."),
                 guard: Optional[str] = typer.Option(None, "--guard", help="on | off | - (как у воркспейса)."),
                 ops: list[str] = typer.Option([], "--op", help="операция=уровень; уровень «-» — снять."),
                 ) -> None:
    """Завести репозиторий в политике или поменять его настройки."""
    from ..core import gitpolicy as gp

    remote = remote.lower()
    with _store() as store:
        pol = gp.ensure(store)
        repo = pol.repo(remote)
        if repo is None:
            repo = gp.Repo(remote=remote, name=remote.split("/")[-1])
            pol.repos.append(repo)
        if target is not None:
            repo.target = target
        if sync is not None:
            repo.sync = "" if sync == "-" else sync
        if guard is not None:
            repo.guard = None if guard == "-" else guard in ("on", "1", "true", "да")
        for op, lv in _parse_ops(ops).items():
            if lv == "-":
                repo.ops.pop(op, None)
            else:
                repo.ops[op] = lv
        try:
            gp.save(store, pol)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    console.print(f"{remote}: сохранено.")


@git_repo_app.command("rm")
def git_repo_rm(remote: str = typer.Argument(...)) -> None:
    """Убрать репозиторий из политики (с его правилами) — дальше он живёт по правилам воркспейса."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.ensure(store)
        before = len(pol.repos)
        pol.repos = [r for r in pol.repos if r.remote != remote.lower()]
        if len(pol.repos) == before:
            _policy_fail(gp.PolicyError(f"{remote} в политике нет"))
        gp.save(store, pol)
    console.print(f"{remote}: убран.")


def _rules_of(pol, repo: str):
    from ..core import gitpolicy as gp

    if not repo:
        return pol.rules
    r = pol.repo(repo.lower())
    if r is None:
        raise gp.PolicyError(f"{repo} в политике нет — jwu git repo set {repo}")
    return r.rules


@git_rule_app.command("add")
def git_rule_add(ops: list[str] = typer.Option(..., "--op", help="операция=уровень (можно несколько)."),
                 repo: str = typer.Option("", "--repo", "-r", help="Правило репозитория; без — воркспейса."),
                 branch: list[str] = typer.Option([], "--branch", "-b", help="Маска ветки (можно несколько)."),
                 key: list[str] = typer.Option([], "--key", "-k", help="Префикс задачи в ветке; * — любой."),
                 where: str = typer.Option("any", "--where", help="any | job | main."),
                 name: str = typer.Option("", "--name", help="Имя правила."),
                 position: int = typer.Option(0, "--at", help="Номер (1 — первым); 0 — в конец.")) -> None:
    """Добавить правило (идут по порядку, первое совпадение выигрывает)."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.ensure(store)
        try:
            rules = _rules_of(pol, repo)
            rule = gp.Rule(name=name, branch=list(branch), key=list(key), where=where, ops=_parse_ops(ops)).validate()
            rules.insert(position - 1 if position > 0 else len(rules), rule)
            gp.save(store, pol)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    console.print("Правило добавлено. jwu git policy show — итог.")


@git_rule_app.command("rm")
def git_rule_rm(number: int = typer.Argument(..., help="Номер из jwu git policy show."),
                repo: str = typer.Option("", "--repo", "-r", help="Правило репозитория; без — воркспейса.")) -> None:
    """Удалить правило по номеру."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.ensure(store)
        try:
            rules = _rules_of(pol, repo)
            if not 1 <= number <= len(rules):
                raise gp.PolicyError(f"Правила №{number} нет (их {len(rules)})")
            rules.pop(number - 1)
            gp.save(store, pol)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    console.print("Правило удалено.")


@git_rule_app.command("move")
def git_rule_move(number: int = typer.Argument(...), to: int = typer.Argument(..., help="Новый номер."),
                  repo: str = typer.Option("", "--repo", "-r")) -> None:
    """Переставить правило: порядок решает, какое сработает первым."""
    from ..core import gitpolicy as gp

    with _store() as store:
        pol = gp.ensure(store)
        try:
            rules = _rules_of(pol, repo)
            if not (1 <= number <= len(rules) and 1 <= to <= len(rules)):
                raise gp.PolicyError(f"Номера — от 1 до {len(rules)}")
            rules.insert(to - 1, rules.pop(number - 1))
            gp.save(store, pol)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    console.print("Порядок сохранён.")


def _owner_terminal() -> bool:
    markers = ("OPENCODE_SESSION_ID", "OPENCODE", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE",
               "CODEX_THREAD_ID", "CODEX_SANDBOX", "JWU_WORKER", "JWU_MCP_SHARED", "CI")
    return (sys.stdin.isatty() and sys.stdout.isatty()
            and not any(os.environ.get(key) for key in markers))


def _answer_git_request(store, request, *, deny):
    from ..core import gitpolicy as gp

    if not _owner_terminal():
        raise gp.PolicyError("Нужен отдельный терминал владельца")
    row = gp._grant_row(store, request)
    current = gp.load(store)
    state = gp.grant_status(store, request)
    if state["status"] != "pending" or "cli" not in current.grant_via:
        raise gp.PolicyError(f"Запрос #{request} недоступен для ответа через CLI: {state['status']}")
    snapshot = gp.grant_snapshot(row, current)
    ws = local_ops.current_workspace(store)
    if not ws or ws.archived:
        raise gp.PolicyError("Нет активного воркспейса")
    _emit_json({"workspace": ws.slug, "request": request, "op": row["op"], "remote": row["remote"],
                "branch": row["branch"], "head": row["head_sha"], "detail": row["detail"],
                "where": row.get("where"), "server": row.get("server"),
                "job": row["job_id"], "grant_seconds": current.grant_ttl, "expires_in": state["expires_in"]})
    if not typer.confirm("Отказать?" if deny else "Выдать разовый допуск на показанный запрос?", default=False):
        raise typer.Exit(code=1)
    return gp.answer_grant(store, request, allow=not deny, via="cli", expected_snapshot=snapshot)


@git_app.command("channels")
def git_channels(ctx: typer.Context,
                 channels: Optional[str] = typer.Option(None, "--set", help="Заменить список: cli,dashboard,telegram."),
                 add: Optional[str] = typer.Option(None, "--add", help="Добавить каналы через запятую, сохранив остальные."),
                 telegram: Optional[str] = typer.Option(None, "--telegram", help="Включить через бота воркспейса SLUG или отключить (off)."),
                 all_active: bool = typer.Option(False, "--all-active", help="Показать все активные или добавить им каналы.")) -> None:
    """Каналы Git-запросов и получатель Telegram. Без параметров — просмотр."""
    from ..core import gitpolicy as gp

    single = explicit_workspace(ctx.find_root())
    if single == all_active or (all_active and (channels is not None or telegram is not None or _WORKSPACE_ARG)):
        raise typer.BadParameter("Для одного проекта укажите -W, для просмотра или добавления всем — --all-active.")
    if channels is not None and add is not None:
        raise typer.BadParameter("Выберите --set или --add.")
    value = channels if channels is not None else add
    if telegram is not None and (not telegram.strip() or value is not None):
        raise typer.BadParameter("Используйте --telegram SLUG или --telegram off отдельно от --set и --add.")
    if (value is not None or telegram is not None) and not _owner_terminal():
        _policy_fail(gp.PolicyError("Нужен отдельный терминал владельца"))
    selected = [item.strip() for item in value.split(",")] if value is not None else []
    if len(set(selected)) != len(selected) or any(c not in gp.GRANT_VIA for c in selected):
        _policy_fail(gp.PolicyError("Допустимы cli, dashboard, telegram без повторов."))
    options = dict(all_active=all_active, add=selected if add is not None else None,
                   replace=selected if channels is not None else None,
                   telegram="" if telegram == "off" else telegram)
    with (_open_store() if all_active else _store()) as store:
        try:
            preview = gp.channel_preview(store, **options)
            rows, _ = preview
            changes = []
            route_changed = False
            for wid, _, slug, before, after, (selection, _, target) in rows:
                line = f"{slug}: {', '.join(before)}"
                if set(before) != set(after):
                    line += f" → {', '.join(after)}"
                labels = {opt["slug"]: opt["label"] for opt in selection["options"]}
                current = selection["target"]
                state = {"off": "выключен", "missing": "получатель не настроен",
                         "changed": "получатель изменился или недоступен"}
                line += " · Telegram: " + (labels[current] if current else state[selection["state"]])
                if target is not None and target != current:
                    line += " → " + (labels[target] if target else "выключен")
                    route_changed = True
                elif target == "" and "telegram" in before:
                    line += " → выключен"
                if set(before) != set(after) or (target is not None and target != current):
                    changes.append((wid, after))
                typer.echo(line)
                if single and value is None and telegram is None:
                    for option, label in labels.items():
                        typer.echo(f"  --telegram {option} · {label}")
                    if not labels:
                        typer.echo("Нет настроенного Telegram-бота с личным чатом.")
                    typer.echo("  --telegram off · отключить Telegram")
            if not changes:
                return
            if any("dashboard" in after for _, after in changes):
                typer.echo("Решения доступны всем клиентам и плагинам сервера с правами владельца Dashboard.")
            if route_changed:
                typer.echo("Изменение получателя действует для новых запросов. Прежние кнопки Telegram отключатся.")
            if not typer.confirm("Сохранить каналы? Сами запросы не будут одобрены.", default=False):
                raise typer.Exit(code=1)
            gp.apply_channel_preview(store, preview, **options)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    typer.echo("Каналы согласования Git сохранены.")


@git_app.command("grant-route")
def git_grant_route(ctx: typer.Context,
                    target: Optional[str] = typer.Option(None, "--via", help="Воркспейс основного Telegram-бота"),
                    disable: bool = typer.Option(False, "--disable", help="Отключить Telegram для допусков")) -> None:
    """Только владелец: куда отправлять будущие запросы допуска из явного --workspace."""
    from ..core import gitgrant, gitpolicy as gp

    if not _owner_terminal():
        err.print("Нужен отдельный терминал владельца")
        raise typer.Exit(code=1)
    root = ctx.find_root()
    if not explicit_workspace(root) or bool(target) == disable:
        raise typer.BadParameter("Укажите --workspace и ровно один вариант: --via SLUG или --disable")

    def confirm(preview):
        _emit_json(preview)
        return typer.confirm("Отключить отправку допусков и прежние кнопки?" if disable else
                             "Проверили ID бота и личного чата? Направлять сюда только новые запросы допуска "
                             "и отключить прежние кнопки?", default=False)

    try:
        with _open_store() as store:
            gitgrant.configure_route(store, root.params["workspace"], target or "", confirm=confirm)
    except gp.PolicyError as exc:
        err.print(str(exc))
        raise typer.Exit(code=1)
    typer.echo("Маршрут допусков обновлён.")


@git_app.command("grant")
def git_grant(request: Optional[int] = typer.Argument(None, help="Номер запроса допуска (из ответа агенту или "
                                                                 "jwu git grants)."),
              deny: bool = typer.Option(False, "--deny", help="Отказать."),
              repo: str = typer.Option("", "--repo", "-r", help="Без запроса: project/repo."),
              branch: str = typer.Option("", "--branch", "-b", help="Без запроса: ветка."),
              op: str = typer.Option("push", "--op", help="Без запроса: операция.")) -> None:
    """Выдать допуск на git-операцию уровня grant (только ты, в своём терминале)."""
    from ..core import gitpolicy as gp

    if not _owner_terminal():
        err.print("[red]Допуск выдаётся только из отдельного терминала владельца.[/red]")
        raise typer.Exit(code=2)
    with _store() as store:
        try:
            if request is not None:
                row = _answer_git_request(store, request, deny=deny)
            elif repo and branch:
                if deny:
                    raise gp.PolicyError("Для отказа укажите номер запроса")
                if not typer.confirm(f"Допуск заранее без привязки к HEAD: {op} → {repo}:{branch}?", default=False):
                    raise typer.Exit(code=1)
                row = gp.grant_direct(store, remote=repo.lower(), branch=branch, op=op, via="cli")
            else:
                pending = gp.pending_grants(store)
                if len(pending) != 1:
                    raise gp.PolicyError("Укажи номер запроса (jwu git grants) или --repo и --branch"
                                         if pending else "Запросов нет — укажи --repo и --branch")
                row = _answer_git_request(store, pending[0]["id"], deny=deny)
        except gp.PolicyError as exc:
            _policy_fail(exc)
    if row["status"] == "granted":
        console.print(f"✅ Допуск #{row['id']}: {row['op']} → {row['remote']}:{row['branch']} до "
                      f"{row['expires_at'][11:16]} UTC, один раз.", highlight=False)
    else:
        console.print(f"⛔ Отказано #{row['id']}.")


@git_app.command("grants")
def git_grants() -> None:
    """Ожидающие запросы допуска."""
    from ..core import gitpolicy as gp

    with _store() as store:
        rows = gp.pending_grants(store)
    if not rows:
        console.print("Запросов допуска нет.")
    for r in rows:
        console.print(f"#{r['id']} {r['op']} → {r['remote']}:{r['branch']} — {r['detail']} ({r['created_at'][:16]})",
                      highlight=False)


@git_app.command("log")
def git_log(limit: int = typer.Option(30, "--limit", "-n")) -> None:
    """Журнал политики: разрешено, заблокировано, допуски."""
    from ..core import gitpolicy as gp

    with _store() as store:
        rows = gp.audit_log(store, limit)
    for r in reversed(rows):
        console.print(f"{r['ts'][:16]} {r['decision']:<16} {r['op']:<13} {r['remote']}:{r['branch']}"
                      + (f" #{r['job_id']}" if r["job_id"] else "") + (f" — {r['detail']}" if r["detail"] else ""),
                      highlight=False)


@git_hook_app.command("install")
def git_hook_install() -> None:
    """Поставить хук git-guard в settings.json Claude Code."""
    from ..core import gitguard

    console.print(gitguard.install())


@git_hook_app.command("uninstall")
def git_hook_uninstall() -> None:
    """Убрать хук git-guard."""
    from ..core import gitguard

    console.print(gitguard.uninstall())


@git_hook_app.command("status")
def git_hook_status() -> None:
    """Стоит ли хук git-guard."""
    from ..core import gitguard

    console.print("хук git-guard стоит" if gitguard.installed() else "хука git-guard нет — jwu git hook install")


@job_app.command("compose-review")
def job_compose_review(
    job_id: int = typer.Argument(...),
    container_id: str = typer.Option(..., "--container-id"),
    volume: str = typer.Option(..., "--volume"),
    preview_token: str = typer.Option(..., "--preview-token"),
) -> None:
    """Терминал владельца: повторно сверить пару из compose_data.proposals без удаления."""
    from ..core import compose_inventory

    if not _WORKSPACE_ARG or not _owner_terminal():
        raise typer.BadParameter("Нужны --workspace и отдельный терминал владельца")
    with _read_store() as store:
        _emit_json(compose_inventory.verify(store, job_id, container_id, volume, preview_token))


@app.command("sweep")
def sweep_cmd(only: Optional[str] = typer.Option(None, "--only", help="Группы через запятую: " + ", ".join(_SWEEP_TITLES)),
              yes: bool = typer.Option(False, "--yes", "-y", hidden=True),
              force: bool = typer.Option(False, "--force", hidden=True),
              json_out: bool = typer.Option(False, "--json", help="Только показать, JSON.")) -> None:
    """Глобальная инвентаризация. Ресурсы, копии и временные каталоги — только отчёт."""
    from ..core import sweep

    if force or yes:
        raise typer.BadParameter("Sweep — только отчёт. Уборка требует отдельного превью.")
    with _read_store() as store:
        plan = sweep.scan(store)
        if json_out:
            _emit_json(plan)
            return
        groups = [g.strip() for g in only.split(",")] if only else list(sweep.GROUPS)
        inventory = plan["docker_inventory"]
        if not inventory["complete"]:
            err.print("[yellow]Проверка Docker неполная. Отсутствие ресурсов не подтверждено.[/yellow]")
            for kind, reason in inventory["errors"].items():
                typer.echo(f"  {kind}: {reason}", err=True)
        total = 0
        for g in groups:
            items = plan.get(g) or []
            if not items:
                continue
            total += len(items)
            console.print(f"[b]{_SWEEP_TITLES.get(g, g)}[/b] · {len(items)}")
            for it in items:
                what = it.get("path") or it.get("session") or (
                    f"работа #{it['job_id']}" if it.get("job_id") else f"docker jwu-job{it.get('uid')} (работы нет)")
                extra = it.get("items") or it.get("jobs") or ""
                console.print(f"  {what}" + (f" — {extra}" if extra else ""), highlight=False)
        for k in plan["kept"]:
            console.print(f"[yellow]не трогаю[/yellow] {k.get('path') or '#' + str(k.get('job_id'))}: {k.get('why')}", highlight=False)
        if not total:
            if inventory["complete"] and not plan["kept"]:
                console.print("Убирать нечего.")
            return
        console.print("Sweep — только отчёт. Для внешнего процесса используйте worker stop, для паузы работы — job status.")


@workspace_app.command("jobs-dir")
def workspace_jobs_dir(path: Optional[str] = typer.Argument(None, help="Общая папка для рабочих копий работ.")) -> None:
    """Папка, где работы заводят свои рабочие копии (git worktree). Без аргумента — показать."""
    from ..core import jobspace

    with _store() as store:
        ws = _resolve_workspace(store)
        if path:
            target = jobspace.set_jobs_dir(store, ws.id, path)
            console.print(f"Рабочие копии работ воркспейса {ws.slug}: [bold]{target}[/bold]")
            return
        current = jobspace.jobs_dir(store, ws.id)
    console.print(str(current) if current else "[dim]не задана[/dim] — jwu workspace jobs-dir <путь>")


@job_app.command("show")
def job_show(
    job_id: int = typer.Argument(..., help="ID работы."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    summary: bool = typer.Option(False, "--summary", help="Результат, проверки, блокеры и продолжение без всего журнала."),
) -> None:
    """Показать работу: задача, статус, привязанные PR, все записи по времени."""
    with _read_store() as store:
        job = local_ops.get_job(store, job_id)
        if summary and job:
            data = local_ops.resume_card(store, job)
    if job is None:
        err.print(f"[red]Работа #{job_id} не найдена.[/red]")
        raise typer.Exit(code=1)
    if summary:
        if json_out:
            _emit_json(data)
        else:
            console.print(data["resume"])
        return
    if json_out:
        _emit_json(job.model_dump())
        return
    # \[ — иначе rich съедает [active] как разметку
    console.print(f"[bold cyan]Работа #{job.id}[/bold cyan] \\[{job.status}]  {job.title or '—'}")
    anchor_label = "задача" if job.task_key else ("фича" if job.feature_key else "якорь")
    anchor = job.task_key or job.feature_key or "— (работа без задачи)"
    console.print(f"[dim]{anchor_label}:[/dim] {anchor}   "
                  f"[dim]обновлена:[/dim] {fmt_dt(job.updated_at)}")
    if job.prs:
        prs = ", ".join(f"{p.project}/{p.repo}#{p.pr_id}" if p.project else f"#{p.pr_id}" for p in job.prs)
        console.print(f"[dim]PR:[/dim] {prs}")
    if job.records:
        console.print("\n[bold]Записи[/bold]")
        for r in job.records:
            st = f" [{r.status}]" if r.status else ""
            if r.resolves_id:
                st += f" · закрывает #{r.resolves_id}"
            if r.supersedes_id:
                st += f" · заменяет #{r.supersedes_id}"
            if r.suite_id:
                st += f" · {r.suite_id}"
            git = f" [dim]{r.branch}@{r.commit}[/dim]" if (r.branch or r.commit) else ""
            badge = JOB_RECORD_BADGES.get((r.kind or "").lower())
            if badge:
                label, color = badge
                console.print(
                    f"[dim]#{r.id} {fmt_dt(r.ts)}[/dim] [bold {color}]{label}[/bold {color}]{st} "
                    f"[{color}]{r.text}[/{color}]{git}")
            else:
                console.print(f"[dim]#{r.id} {fmt_dt(r.ts)} · {r.kind}{st}[/dim] {r.text}{git}")


@job_app.command("handoff")
def job_handoff(
    job_id: int = typer.Argument(..., help="ID работы."),
    offline: bool = typer.Option(False, "--offline",
        help="Не ходить в сеть: задача и PR — из снапшотов последнего синка."),
    save: bool = typer.Option(False, "--save",
        help="Записать выжимку заметкой-контекстом на задачу и PR (видно в jwu task / jwu pr)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON вместо markdown."),
) -> None:
    """Самодостаточный промпт для следующей сессии: задача, git, сделано/осталось, PR, правила."""
    with (_read_store() if offline and not save else _store()) as store:
        job = local_ops.get_job(store, job_id)
        if job is None:
            err.print(f"[red]Работа #{job_id} не найдена.[/red]")
            raise typer.Exit(code=1)
        svc = None
        if not offline:
            try:
                svc = _service()
            except typer.Exit:
                svc = None  # нет доступов — соберём из памяти
        try:
            data = handoff.collect(store, job, svc=svc, offline=offline or svc is None)
            saved = handoff.save_context_notes(store, data) if save else []
        finally:
            if svc is not None:
                svc.close()
    if saved and not json_out:
        err.print(f"[dim]контекст записан: {', '.join(saved)}[/dim]")
    if json_out:
        _emit_json({
            "job": job.model_dump(), "branch": data.branch, "commit": data.commit,
            "issue": data.issue.model_dump() if data.issue else None,
            "issue_source": data.issue_source,
            "prs": [{"ref": p.ref, "source": p.source,
                     "pr": p.pr.model_dump() if p.pr else None,
                     "open_tasks": [t.model_dump() for t in p.open_tasks],
                     "unresolved_remarks": [c.model_dump() for c in p.unresolved_remarks]}
                    for p in data.prs],
            "markdown": handoff.render(data),
        })
    else:
        typer.echo(handoff.render(data))


@app.command()
def jobs(
    task: Optional[str] = typer.Option(None, "--task", help="Фильтр по ключу задачи."),
    feature: Optional[str] = typer.Option(
        None, "--feature", "-f", help="Фильтр по локальной фиче (id или ключ)."
    ),
    pr: Optional[int] = typer.Option(None, "--pr", help="Фильтр по id PR."),
    status: Optional[str] = typer.Option(None, "--status", help="active | done | paused."),
    on: Optional[str] = typer.Option(None, "--on",
        help="YYYY-MM-DD или today: работы с записями за день по местному времени (итог и записи дня)."),
    tz: Optional[str] = typer.Option(None, "--tz", help="Пояс дня для --on (по умолчанию — компьютера), напр. МСК."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Список работ текущего воркспейса (по задаче / фиче / PR / статусу или за день)."""
    if on:
        from ..core import timechain

        with _read_store() as store:
            try:
                day, rows = local_ops.jobs_on(store, on, tz)
            except (ValueError, timechain.ChainError) as exc:
                err.print(str(exc), markup=False)
                raise typer.Exit(code=2)
        if json_out:
            _emit_json(rows)
            return
        for r in rows:
            console.print(f"[bold]#{r['id']}[/bold] {r['anchor'] or ''} [{r['status']}] {r['title']}", highlight=False)
            if r["summary"]:
                console.print(f"  итог: {r['summary']}", highlight=False)
            for line in r["today"]:
                console.print(f"  {line}", highlight=False)
        if not rows:
            console.print(f"[dim]За {day} записей в работах нет.[/dim]")
        return
    with _read_store() as store:
        read = local_ops.jobs if json_out else local_ops.job_briefs
        items = read(store, task=task, pr=pr, status=status, feature=feature)
    if json_out:
        _emit_json([j.model_dump() for j in items])
    else:
        _render_jobs_table(items)


# --------------------------------------------------------------------------- #
# Локальные фичи (мини-трекер воркспейса без Jira)
# --------------------------------------------------------------------------- #


def _render_features(items: list[LocalFeature]) -> None:
    if not items:
        console.print("[dim]Фич нет. Завести: jwu feature add \"название\"[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("Ключ", style="cyan", no_wrap=True)
    table.add_column("Статус")
    table.add_column("Приоритет")
    table.add_column("Название")
    for f in items:
        label, color = LOCAL_FEATURE_BADGES.get(f.status, (f.status, "white"))
        table.add_row(f.key, f"[{color}]{label}[/{color}]", f.priority or "—", f.title)
    console.print(table)
    console.print(f"[dim]Всего: {len(items)}[/dim]")


@feature_app.command("add")
def feature_add(
    title: str = typer.Argument(..., help="Название фичи."),
    desc: str = typer.Option("", "--desc", "-d", help="Описание / что нужно сделать."),
    priority: str = typer.Option("", "--priority", "-p", help="Приоритет (свободный текст)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Завести локальную фичу — якорь для работ там, где нет Jira."""
    with _store() as store:
        feature = local_ops.create_feature(store, title, description=desc, priority=priority)
    if json_out:
        _emit_json(feature.model_dump())
    else:
        console.print(f"[green]{feature.key}[/green] · {feature.title}")


@feature_app.command("list")
def feature_list(
    status: Optional[str] = typer.Option(
        None, "--status", "-s", help=" | ".join(LOCAL_FEATURE_STATUSES),
        click_type=click.Choice(LOCAL_FEATURE_STATUSES),
    ),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Список локальных фич воркспейса."""
    with _read_store() as store:
        items = local_ops.features(store, status=status)
    if json_out:
        _emit_json([f.model_dump() for f in items])
    else:
        _render_features(items)


@feature_app.command("show")
def feature_show(
    ref: str = typer.Argument(..., help="Ключ (DEMO-1) или id."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Карточка фичи вместе со связанными работами."""
    with _read_store() as store:
        feature = local_ops.feature(store, ref)
        if feature is None:
            err.print(f"[red]Фича «{ref}» не найдена.[/red]")
            raise typer.Exit(code=1)
        linked = local_ops.feature_jobs(store, feature.id)
    if json_out:
        payload = feature.model_dump()
        payload["jobs"] = [j.model_dump() for j in linked]
        _emit_json(payload)
        return
    label, color = LOCAL_FEATURE_BADGES.get(feature.status, (feature.status, "white"))
    console.print(f"[bold cyan]{feature.key}[/bold cyan] [{color}]{label}[/{color}]  {feature.title}")
    if feature.priority:
        console.print(f"[dim]приоритет:[/dim] {feature.priority}")
    console.print(f"[dim]обновлена:[/dim] {fmt_dt(feature.updated_at)}")
    if feature.description:
        console.print(f"\n{feature.description}")
    if linked:
        console.print("\n[bold]Работы[/bold]")
        for j in linked:
            console.print(f"  #{j.id} \\[{j.status}] {j.title or '—'} "
                          f"[dim]({len(j.records)} записей)[/dim]")


@feature_app.command("status")
def feature_status(
    ref: str = typer.Argument(..., help="Ключ или id фичи."),
    status: str = typer.Argument(
        ..., help=" | ".join(LOCAL_FEATURE_STATUSES),
        click_type=click.Choice(LOCAL_FEATURE_STATUSES),
    ),
) -> None:
    """Сменить статус фичи."""
    with _store() as store:
        feature = local_ops.feature(store, ref)
        if feature is None:
            err.print(f"[red]Фича «{ref}» не найдена.[/red]")
            raise typer.Exit(code=1)
        local_ops.update_feature(store, feature.id, status=status)
    console.print(f"[green]{feature.key}[/green]: {feature.status} → {status}")


@feature_app.command("edit")
def feature_edit(
    ref: str = typer.Argument(..., help="Ключ или id фичи."),
    title: Optional[str] = typer.Option(None, "--title", "-t", help="Новое название."),
    desc: Optional[str] = typer.Option(None, "--desc", "-d", help="Новое описание."),
    priority: Optional[str] = typer.Option(None, "--priority", "-p", help="Новый приоритет."),
) -> None:
    """Изменить название / описание / приоритет фичи."""
    with _store() as store:
        feature = local_ops.feature(store, ref)
        if feature is None:
            err.print(f"[red]Фича «{ref}» не найдена.[/red]")
            raise typer.Exit(code=1)
        local_ops.update_feature(store, feature.id, title=title, description=desc, priority=priority)
    console.print(f"[green]{feature.key} обновлена.[/green]")


@feature_app.command("rm")
def feature_rm(
    ref: str = typer.Argument(..., help="Ключ или id фичи."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
) -> None:
    """Удалить фичу. Работы по ней остаются, но теряют якорь."""
    with _store() as store:
        feature = local_ops.feature(store, ref)
        if feature is None:
            err.print(f"[red]Фича «{ref}» не найдена.[/red]")
            raise typer.Exit(code=1)
        linked = local_ops.feature_jobs(store, feature.id)
        if not yes and not typer.confirm(
            f"Удалить фичу {feature.key}? Работ по ней: {len(linked)}", default=False
        ):
            raise typer.Exit(code=1)
        try:
            local_ops.delete_feature(store, feature.id)
        except ValueError as exc:
            err.print(str(exc))
            raise typer.Exit(code=1) from exc
    console.print(f"[red]{feature.key}[/red] удалена")


@app.command()
def features(
    status: Optional[str] = typer.Option(
        None, "--status", "-s", help=" | ".join(LOCAL_FEATURE_STATUSES),
        click_type=click.Choice(LOCAL_FEATURE_STATUSES),
    ),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Список локальных фич (алиас `jwu feature list`)."""
    feature_list(status=status, json_out=json_out)


# --------------------------------------------------------------------------- #
# rules: правила установки и воркспейса
# --------------------------------------------------------------------------- #


def _read_rule_text(text: Optional[str], file: Optional[str]) -> Optional[str]:
    """Текст правила из --text либо из --file (`-` — stdin, для многострочного)."""
    if file is None:
        return text
    if file == "-":
        return sys.stdin.read().strip()
    return Path(file).read_text(encoding="utf-8").strip()


def _render_rules(items: list) -> None:
    if not items:
        console.print("[dim]Правил пока нет. Завести: jwu rule add \"…\" --kind constraint[/dim]")
        return
    table = Table(show_header=True, header_style="bold")
    table.add_column("ID", style="cyan", no_wrap=True)
    table.add_column("Тип", no_wrap=True)
    table.add_column("Тег", no_wrap=True)
    table.add_column("Правило")
    for r in items:
        label, color = WORKSPACE_RULE_BADGES.get(r.kind, (r.kind, "white"))
        title = r.title + (" [dim]…[/dim]" if r.text else "")
        area = "[dim]установка[/dim]" if r.scope == "global" else r.tag or "[dim]воркспейс[/dim]"
        table.add_row(str(r.id), f"[{color}]{label}[/{color}]", area, title)
    console.print(table)


def _confirm_global_rule(action: str, rule: dict, *, yes: bool, json_out: bool = False) -> None:
    if yes:
        return
    if json_out:
        _emit_json({"ok": False, "reason": "confirm_required", "scope": "global",
                    "action": action, "rule": rule})
        raise typer.Exit(1)
    console.print(f"{action} правило для всей установки Jwu:\n"
                  f"{json.dumps(rule, ensure_ascii=False, indent=2)}", markup=False)
    if not typer.confirm("Подтвердить?", default=False):
        raise typer.Exit(1)


@rule_app.command("add")
def rule_add(
    title: str = typer.Argument(..., help="Короткая суть правила (одной строкой)."),
    kind: str = typer.Option(
        "info", "--kind", "-k", help=" | ".join(WORKSPACE_RULE_KINDS),
        click_type=click.Choice(WORKSPACE_RULE_KINDS),
    ),
    tag: str = typer.Option("", "--tag", "-t",
                            help="Тег папки; без него правило общее для воркспейса."),
    text: Optional[str] = typer.Option(None, "--text", help="Подробности."),
    file: Optional[str] = typer.Option(
        None, "--file", "-f", help="Взять подробности из файла; `-` — из stdin."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    global_: bool = typer.Option(False, "--global", help="Общее для всех воркспейсов установки."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Подтверждена точная запись общего правила."),
) -> None:
    """Завести правило воркспейса или установки."""
    body = _read_rule_text(text, file) or ""
    if global_:
        if tag.strip():
            raise typer.BadParameter("Правило установки не может иметь тег", param_hint="--tag")
        _confirm_global_rule("Добавить", {"title": title, "text": body, "kind": kind},
                             yes=yes, json_out=json_out)
    with (_open_store() if global_ else _store()) as store:
        rule = local_ops.add_rule(store, title, text=body, kind=kind, tag=tag, global_=global_)
    if json_out:
        _emit_json(rule.model_dump())
        return
    label, color = WORKSPACE_RULE_BADGES.get(rule.kind, (rule.kind, "white"))
    scope = " [dim](установка)[/dim]" if global_ else f" [dim]({rule.tag})[/dim]" if rule.tag else ""
    console.print(f"[green]Правило #{rule.id}[/green] [{color}]{label}[/{color}]{scope}  {rule.title}")


@rule_app.command("list")
def rule_list(
    kind: Optional[str] = typer.Option(
        None, "--kind", "-k", help=" | ".join(WORKSPACE_RULE_KINDS),
        click_type=click.Choice(WORKSPACE_RULE_KINDS),
    ),
    tag: Optional[str] = typer.Option(
        None, "--tag", "-t", help="Правила этого тега И общие; пустая строка — только общие."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    global_: bool = typer.Option(False, "--global", help="Только правила всей установки."),
) -> None:
    """Правила установки и воркспейса."""
    with (local_ops.read_database(db_path()) if global_ else _read_store()) as store:
        items = local_ops.rules(store, kind=kind, tag=tag, include_global=True, global_only=global_)
    if json_out:
        _emit_json([r.model_dump() for r in items])
        return
    _render_rules(items)


@rule_app.command("show")
def rule_show(
    rule_id: int = typer.Argument(..., help="ID правила."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    global_: bool = typer.Option(False, "--global", help="Искать правило установки."),
) -> None:
    """Правило целиком, вместе с подробностями."""
    with (local_ops.read_database(db_path()) if global_ else _read_store()) as store:
        rule = local_ops.rule(store, rule_id, global_=global_)
        if not global_ and rule is None:
            rule = local_ops.rule(store, rule_id, global_=True)
    if rule is None:
        err.print(f"[red]Правило #{rule_id} не найдено.[/red]")
        raise typer.Exit(code=1)
    if json_out:
        _emit_json(rule.model_dump())
        return
    label, color = WORKSPACE_RULE_BADGES.get(rule.kind, (rule.kind, "white"))
    console.print(f"[bold cyan]#{rule.id}[/bold cyan] [{color}]{label}[/{color}]  {rule.title}")
    area = "вся установка" if rule.scope == "global" else rule.tag or "весь воркспейс"
    console.print(f"[dim]область:[/dim] {area}   "
                  f"[dim]обновлено:[/dim] {fmt_dt(rule.updated_at)}")
    if rule.text:
        console.print(f"\n{rule.text}")


@rule_app.command("edit")
def rule_edit(
    rule_id: int = typer.Argument(..., help="ID правила."),
    title: Optional[str] = typer.Option(None, "--title", help="Новая суть."),
    kind: Optional[str] = typer.Option(
        None, "--kind", "-k", help=" | ".join(WORKSPACE_RULE_KINDS),
        click_type=click.Choice(WORKSPACE_RULE_KINDS),
    ),
    tag: Optional[str] = typer.Option(None, "--tag", "-t", help="Новый тег («» — сделать общим)."),
    text: Optional[str] = typer.Option(None, "--text", help="Новые подробности."),
    file: Optional[str] = typer.Option(
        None, "--file", "-f", help="Взять подробности из файла; `-` — из stdin."),
    global_: bool = typer.Option(False, "--global", help="Изменить правило установки."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Подтверждена точная запись общего правила."),
) -> None:
    """Изменить правило."""
    if global_ and tag and tag.strip():
        raise typer.BadParameter("Правило установки не может иметь тег", param_hint="--tag")
    fields = {"title": title, "kind": kind, "tag": tag, "text": _read_rule_text(text, file)}
    with (_open_store() if global_ else _store()) as store:
        rule = local_ops.rule(store, rule_id, global_=global_)
        if rule is None:
            err.print(f"[red]Правило #{rule_id} не найдено.[/red]")
            raise typer.Exit(code=1)
        if global_:
            preview = rule.model_dump(include={"id", "title", "text", "kind"})
            preview.update({k: v for k, v in fields.items() if v is not None})
            _confirm_global_rule("Изменить", preview, yes=yes)
        local_ops.update_rule(store, rule_id, global_=global_, **fields)
    console.print(f"[green]Правило #{rule_id} обновлено.[/green]")


@rule_app.command("rm")
def rule_rm(
    rule_id: int = typer.Argument(..., help="ID правила."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
    global_: bool = typer.Option(False, "--global", help="Удалить правило установки."),
) -> None:
    """Удалить правило."""
    with (_open_store() if global_ else _store()) as store:
        rule = local_ops.rule(store, rule_id, global_=global_)
        if rule is None:
            err.print(f"[red]Правило #{rule_id} не найдено.[/red]")
            raise typer.Exit(code=1)
        if global_:
            _confirm_global_rule("Удалить", rule.model_dump(include={"id", "title", "text", "kind"}),
                                 yes=yes)
        elif not yes and not typer.confirm(f"Удалить правило «{rule.title}»?", default=False):
            raise typer.Exit(code=1)
        local_ops.delete_rule(store, rule_id, global_=global_)
    console.print(f"[red]Правило #{rule_id}[/red] удалено")


@app.command()
def rules(
    kind: Optional[str] = typer.Option(
        None, "--kind", "-k", help=" | ".join(WORKSPACE_RULE_KINDS),
        click_type=click.Choice(WORKSPACE_RULE_KINDS),
    ),
    tag: Optional[str] = typer.Option(None, "--tag", "-t", help="Правила тега И общие."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
    global_: bool = typer.Option(False, "--global", help="Только правила всей установки."),
) -> None:
    """Правила установки и воркспейса (алиас `jwu rule list`)."""
    rule_list(kind=kind, tag=tag, json_out=json_out, global_=global_)


# --------------------------------------------------------------------------- #
# ssh: стенды воркспейса и их выдача Claude Code через ssh-mcp
# --------------------------------------------------------------------------- #

ssh_app = typer.Typer(
    help="SSH-стенды воркспейса: описания, конфиг ssh-mcp и регистрация MCP в Claude Code.")
app.add_typer(ssh_app, name="ssh")


def _store_and_ws() -> tuple[Store, Workspace]:
    store = _open_store()
    ws = _resolve_workspace(store)
    local_ops.select_workspace(store, ws.id)
    return store, ws


def _ssh_refresh_config(store: Store, ws: Workspace) -> None:
    """Конфиг уже выдан ssh-mcp — переписать, он перечитает его сам."""
    from ..core import ssh as ssh_mod

    if ssh_mod.config_path(ws.slug).exists():
        path = ssh_mod.write_config(store, ws.id, ws.slug)
        console.print(f"[dim]конфиг ssh-mcp обновлён: {path}[/dim]")


@ssh_app.command("add")
def ssh_add(
    name: str = typer.Argument(..., help="Имя стенда (латиница): так его зовут в инструментах ssh-mcp."),
    host: str = typer.Option(..., "--host", help="Хост или IP."),
    user: str = typer.Option(..., "--user", "-u", help="SSH-пользователь."),
    port: int = typer.Option(22, "--port", "-p"),
    key: str = typer.Option("", "--key", "-i", help="Путь к приватному ключу."),
    agent: bool = typer.Option(False, "--agent", help="Входить через ssh-agent ($SSH_AUTH_SOCK)."),
    password: bool = typer.Option(False, "--password", help="Спросить пароль (ляжет в секреты воркспейса)."),
    passphrase: bool = typer.Option(False, "--passphrase", help="Спросить passphrase ключа."),
    policy: str = typer.Option("readonly", "--policy", click_type=click.Choice(["readonly", "none"]),
                               help="readonly — только просмотр логов и состояния; none — любые команды."),
    allow: list[str] = typer.Option([], "--allow", help="Regex разрешённой команды сверх пресета (можно несколько)."),
    deny: list[str] = typer.Option([], "--deny", help="Regex запрещённой команды (можно несколько)."),
    remote_path: list[str] = typer.Option([], "--remote-path", help="Каталог на сервере, доступный для SFTP."),
    local_path: list[str] = typer.Option([], "--local-path", help="Локальный каталог для скачанного."),
    transport: str = typer.Option("exec", "--transport", click_type=click.Choice(["exec", "shell"])),
    tag: str = typer.Option("", "--tag", "-t", help="Тег папки воркспейса, к которой относится стенд."),
    desc: str = typer.Option("", "--desc", help="Что за стенд, где там логи."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Добавить стенд воркспейса (или перезаписать одноимённый)."""
    from ..core import ssh as ssh_mod

    server = ssh_mod.SshServer(
        name=name, host=host, username=user, port=port,
        private_key=key, agent="env" if agent else "", policy=policy,
        whitelist=list(allow), blacklist=list(deny),
        allowed_remote_paths=list(remote_path), allowed_local_paths=list(local_path),
        transport=transport, tag=tag, description=desc,
    )
    pwd = typer.prompt("Пароль", hide_input=True) if password else None
    phrase = typer.prompt("Passphrase ключа", hide_input=True) if passphrase else None
    store, ws = _store_and_ws()
    with store:
        existed = any(s.name == name for s in ssh_mod.list_servers(store, ws.id))
        try:
            ssh_mod.save_server(store, ws.id, server, password=pwd, passphrase=phrase)
        except ssh_mod.SshError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
        _ssh_refresh_config(store, ws)
    if json_out:
        _emit_json(server.as_dict())
        return
    console.print(f"[green]Стенд {name}[/green] {'обновлён' if existed else 'добавлен'}: "
                  f"{user}@{host}:{port}, политика {policy}")
    if policy == "none":
        console.print("[yellow]⚠ Политика none: модель сможет выполнить на стенде любую команду.[/yellow]")
    if pwd:
        console.print("[yellow]Пароль в режиме конфига ssh-mcp пишется в файл (права 600). "
                      "Надёжнее ключ или --agent.[/yellow]")


@ssh_app.command("list")
def ssh_list(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Стенды воркспейса и состояние интеграции с ssh-mcp."""
    from ..core import ssh as ssh_mod

    store, ws = _store_and_ws()
    with store:
        info = ssh_mod.describe(store, ws.id, ws.slug)
    if json_out:
        _emit_json(info)
        return
    if not info["servers"]:
        console.print("[dim]Стендов нет. Добавить — jwu ssh add <имя> --host … --user … --key ….[/dim]")
        return
    for s in info["servers"]:
        tag = f" [dim]({s['tag']})[/dim]" if s["tag"] else ""
        console.print(f"[cyan]{s['name']}[/cyan]{tag}  {s['username']}@{s['host']}:{s['port']}  "
                      f"[dim]вход: {s['auth']} · политика: {s['policy']}[/dim]")
        if s["description"]:
            console.print(f"    {s['description']}")
        if s["allowed_remote_paths"]:
            console.print(f"    [dim]SFTP: {', '.join(s['allowed_remote_paths'])}[/dim]")
    console.print("[dim]Встроенный MCP: jwu_ssh · права: jwu ssh policy <стенд>[/dim]")
    console.print(f"[dim]Прежний MCP: {info['mcp_server']} · конфиг: "
                  f"{info['config'] if info['config_exists'] else 'ещё не выдан (jwu ssh install)'} · "
                  f"ssh-mcp: {info['binary'] or 'не найден'}[/dim]")


def _ssh_require_terminal() -> None:
    import sys

    if not sys.stdin.isatty():
        err.print("Политику SSH и допуски меняет пользователь из своего терминала.")
        raise typer.Exit(code=2)


@ssh_app.command("policy")
def ssh_policy(
    name: str = typer.Argument(..., help="Имя стенда."),
    action: Optional[str] = typer.Argument(None, help="logs или status."),
    kind: Optional[str] = typer.Argument(None, help="systemd или docker."),
    target: Optional[str] = typer.Argument(None, help="Точное имя юнита или контейнера."),
    level: Optional[str] = typer.Argument(None, help="allow, ask, grant или deny."),
) -> None:
    """Посмотреть или настроить доступ через встроенный jwu_ssh."""
    from ..core import ssh, sshops

    if level is not None:
        _ssh_require_terminal()
    store, ws = _store_and_ws()
    with store:
        try:
            server = ssh.get_server(store, ws.id, name)
            if action is not None and kind is not None and target is not None and level is not None:
                sshops.set_rule(store, server, action, kind, target, level)
            elif any(arg is not None for arg in (action, kind, target, level)):
                raise ssh.SshError("Укажи все аргументы: <стенд> <действие> <тип> <цель> <уровень>.")
            rows = sshops.describe_rules(store, server)
        except ssh.SshError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1)
    for row in rows:
        console.print(f"{row['action']} {row['kind']} {row['target']} → {row['level']}", markup=False)
    console.print("Остальные действия → deny")


@ssh_app.command("grant")
def ssh_grant(
    grant_id: int = typer.Argument(..., help="Номер запроса из jwu_ssh."),
    deny: bool = typer.Option(False, "--deny", help="Отклонить запрос."),
) -> None:
    """Выдать одноразовый SSH-допуск или отклонить запрос."""
    from ..core import ssh, sshops

    _ssh_require_terminal()
    store, _ = _store_and_ws()
    with store:
        try:
            console.print(sshops.grant_description(store, grant_id), markup=False)
            if not deny and not typer.confirm("Выдать одноразовый допуск на 10 минут?", default=False):
                raise typer.Exit(code=1)
            status = sshops.answer_grant(store, grant_id, allow=not deny)
        except ssh.SshError as exc:
            err.print(str(exc), markup=False)
            raise typer.Exit(code=1)
    console.print(f"SSH #{grant_id} → {status}")


@ssh_app.command("rm")
def ssh_rm(
    name: str = typer.Argument(..., help="Имя стенда."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
) -> None:
    """Удалить стенд вместе с его паролем/passphrase."""
    from ..core import ssh as ssh_mod

    store, ws = _store_and_ws()
    with store:
        try:
            ssh_mod.get_server(store, ws.id, name)
        except ssh_mod.SshError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
        if not yes and not typer.confirm(f"Удалить стенд «{name}»?", default=False):
            raise typer.Exit(code=1)
        ssh_mod.remove_server(store, ws.id, name)
        _ssh_refresh_config(store, ws)
    console.print(f"[red]Стенд {name}[/red] удалён")


@ssh_app.command("config")
def ssh_config(
    show: bool = typer.Option(False, "--print", help="Показать конфиг (пароли скрыты)."),
) -> None:
    """Пересобрать конфиг ssh-mcp контура из стендов воркспейса."""
    from ..core import ssh as ssh_mod

    store, ws = _store_and_ws()
    with store:
        path = ssh_mod.write_config(store, ws.id, ws.slug)
        if show:
            masked = {k: "***" for k, v in local_ops.configured_slots(store, ws.id).items() if k.startswith("ssh.") and v}
            console.print(ssh_mod.render_config(ssh_mod.list_servers(store, ws.id), masked),
                          markup=False, highlight=False)
    console.print(f"[green]Конфиг[/green] {path}")


@ssh_app.command("install")
def ssh_install(
    dry_run: bool = typer.Option(False, "--dry-run", help="Только показать команды."),
) -> None:
    """Выдать стенды Claude Code: конфиг ssh-mcp + MCP-сервер в каждой папке воркспейса.

    Регистрация в скоупе local (per-папка): стенды контура не видны в других проектах.
    Новые инструменты появятся после перезапуска сессии Claude Code.
    """
    from ..core import ssh as ssh_mod

    store, ws = _store_and_ws()
    with store:
        if not ssh_mod.list_servers(store, ws.id):
            err.print("[red]Стендов нет — сначала jwu ssh add.[/red]")
            raise typer.Exit(code=1)
        path = ssh_mod.config_path(ws.slug) if dry_run else ssh_mod.write_config(store, ws.id, ws.slug)
    try:
        results = ssh_mod.install_mcp(ws.slug, [p.path for p in ws.paths], path, dry_run=dry_run)
    except ssh_mod.SshError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    for r in results:
        mark = "[green]✓[/green]" if r.ok else "[red]✗[/red]"
        console.print(f"{mark} {r.path}  [dim]{r.message}[/dim]")
    if not dry_run and any(r.ok for r in results):
        console.print(f"MCP [cyan]{ssh_mod.mcp_name(ws.slug)}[/cyan] зарегистрирован — перезапусти сессию Claude Code.")
    if any(not r.ok for r in results):
        raise typer.Exit(code=1)


@ssh_app.command("uninstall")
def ssh_uninstall() -> None:
    """Убрать MCP ssh-mcp контура из папок воркспейса (стенды и конфиг остаются)."""
    from ..core import ssh as ssh_mod

    store, ws = _store_and_ws()
    local_ops.close(store)
    try:
        results = ssh_mod.uninstall_mcp(ws.slug, [p.path for p in ws.paths])
    except ssh_mod.SshError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    for r in results:
        mark = "[green]✓[/green]" if r.ok else "[dim]–[/dim]"
        console.print(f"{mark} {r.path}  [dim]{r.message}[/dim]")


# --------------------------------------------------------------------------- #
# voice: голос пользователя — профиль стиля и корпус его внешних текстов
# --------------------------------------------------------------------------- #

voice_app = typer.Typer(
    help="Голос: профиль стиля и корпус твоих внешних текстов для агента, который пишет от твоего имени.")
app.add_typer(voice_app, name="voice")


def _voice_ws() -> Workspace:
    with _open_store() as store:
        return _resolve_workspace(store)


@voice_app.command("show")
def voice_show(json_out: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Агент голоса, путь к профилю и сводка корпуса."""
    from ..core import voice as voice_mod

    with _read_store() as store:
        ws = local_ops.current_workspace(store)
        agent = voice_mod.agent_name(store, ws.id)
    path = voice_mod.profile_path(ws.slug)
    analysis = voice_mod.analysis_info(ws.slug)
    stats = voice_mod.corpus_stats(ws.slug)
    if json_out:
        _emit_json({"agent": agent, "profile": str(path), "corpus": stats, "analysis": analysis})
        return
    console.print(f"Агент голоса: [cyan]{agent}[/cyan]"
                  + ("" if agent != voice_mod.DEFAULT_AGENT else " [dim](дефолт jwu)[/dim]"))
    console.print(f"Профиль: {path}")
    by = ", ".join(f"{k} {v}" for k, v in sorted(stats["by_channel"].items())) or "пусто"
    console.print(f"Корпус: {stats['total']} текстов ({by})"
                  + (f" · обновлён {stats['updated']}" if stats["updated"] else " · собрать — jwu voice collect"))
    if analysis["present"]:
        mark = " [yellow](устарел — пересобрать скиллом /jwu-voice-profile)[/yellow]" if analysis["stale"] else ""
        console.print(f"Анализ: {analysis['at']}, по {analysis['corpus_total']} текстам, "
                      f"каналы: {', '.join(analysis['channels']) or '—'}{mark}")
    else:
        console.print("Анализ: нет — сделать скиллом /jwu-voice-profile")


@voice_app.command("agent")
def voice_agent(
    name: Optional[str] = typer.Argument(None, help="Имя субагента; «-» — вернуть дефолт jwu."),
) -> None:
    """Какой субагент пишет тексты от твоего имени в этом воркспейсе (настройка voice.agent)."""
    from ..core import voice as voice_mod

    with _store() if name else _read_store() as store:
        wid = local_ops.workspace_id(store)
        current = voice_mod.set_agent(store, wid, "" if name == "-" else name) if name else voice_mod.agent_name(store, wid)
    console.print(f"Агент голоса: [cyan]{current}[/cyan]")


@voice_app.command("collect")
def voice_collect(
    days: int = typer.Option(180, "--days", help="За сколько дней собирать."),
    max_prs: int = typer.Option(80, "--max-prs", help="Сколько PR просмотреть максимум."),
    max_issues: int = typer.Option(150, "--max-issues", help="Сколько задач просмотреть максимум."),
    reset: bool = typer.Option(False, "--reset", help="Стереть корпус и собрать заново (профиль не трогается)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Собрать корпус: твои комменты в PR и Jira/Support, описания PR, коммиты. Только чтение."""
    from ..core import voice as voice_mod

    ws = _voice_ws()
    if reset:
        voice_mod.reset_corpus(ws.slug)
    with _service() as svc:
        report = voice_mod.collect(svc, ws.slug, [p.path for p in ws.paths], days=days,
                                   max_prs=max_prs, max_issues=max_issues)
    if json_out:
        _emit_json({"added": report.added, "total": report.total, "by_source": report.by_source,
                    "errors": report.errors})
        return
    by = ", ".join(f"{k} {v}" for k, v in sorted(report.by_source.items())) or "ничего"
    console.print(f"[green]Корпус[/green]: +{report.added}, всего {report.total} ({by})")
    for e in report.errors[:10]:
        err.print(f"[yellow]⚠ {e}[/yellow]")


@voice_app.command("examples")
def voice_examples(
    channel: str = typer.Argument(..., help="Канал: " + " | ".join(("pr_comment", "pr_reply", "jira_comment", "support_client", "commit", "…"))),
    audience: Optional[str] = typer.Option(None, "--audience", help="colleague | qa | analyst | client"),
    limit: int = typer.Option(8, "--limit"),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Примеры твоих текстов для канала — то, что получит агент голоса."""
    from ..core import voice as voice_mod

    with _read_store() as store:
        slug = local_ops.current_workspace(store).slug
        items = voice_mod.examples(slug, channel, audience=audience, limit=limit)
    if json_out:
        _emit_json(items)
        return
    if not items:
        console.print("[dim]Примеров нет — собери корпус: jwu voice collect[/dim]")
    for it in items:
        console.print(f"[dim]{it['channel']} · {it['ref']} · {it['created'][:10]}[/dim]")
        console.print(escape(it["text"]) + "\n")


@voice_app.command("analysis")
def voice_analysis(
    file: Optional[str] = typer.Option(None, "--file", "-f", help="Сохранить анализ из файла (markdown); «-» — stdin."),
    channels: str = typer.Option("", "--channels", help="Каналы, которые покрывает анализ, через запятую."),
) -> None:
    """Раздел «Анализ корпуса» профиля: показать, либо сохранить из файла (заменит прежний)."""
    from ..core import voice as voice_mod

    slug = _voice_ws().slug
    if file is None:
        info = voice_mod.analysis_info(slug)
        console.print(json.dumps(info, ensure_ascii=False, indent=2))
        return
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    path = voice_mod.save_analysis(slug, text, channels=[c for c in channels.split(",") if c.strip()])
    console.print(f"[green]Анализ сохранён[/green] в {path}")


@voice_app.command("feedback")
def voice_feedback(
    channel: str = typer.Option(..., "--channel", help="Канал текста."),
    verdict: str = typer.Option(..., "--verdict", click_type=click.Choice(["edited", "rejected", "accepted"])),
    before: str = typer.Option(..., "--before", help="Черновик агента."),
    after: str = typer.Option("", "--after", help="Как стало после твоей правки."),
    reason: str = typer.Option("", "--reason", help="Почему."),
    audience: str = typer.Option("", "--audience"),
) -> None:
    """Дописать в профиль пару «было → стало» / «отклонено, почему» (локально)."""
    from ..core import voice as voice_mod

    path = voice_mod.add_feedback(_voice_ws().slug, channel=channel, verdict=verdict, before=before,
                                  after=after, reason=reason, audience=audience)
    console.print(f"[green]Записано[/green] в {path}")


# --------------------------------------------------------------------------- #
# review: очередь ревью чужих PR (для скилла jwu-review-queue)
# --------------------------------------------------------------------------- #

review_app = typer.Typer(help="Очередь ревью: какие PR на мне ревьюить, кем и куда класть сводку.")
app.add_typer(review_app, name="review")


@review_app.command("queue")
def review_queue(
    include_approved: bool = typer.Option(False, "--include-approved", help="Включить PR, где я уже APPROVED."),
    include_needs_work: bool = typer.Option(False, "--include-needs-work",
                                            help="Сразу включить PR, где я уже NEEDS_WORK (без вопроса)."),
    pr_ids: list[int] = typer.Option([], "--pr", help="Только эти PR (можно несколько)."),
    repos: list[str] = typer.Option([], "--repo", help="Только эти репозитории (можно несколько)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """PR на моём ревью: очередь с ревьюером по репозиторию и пропущенные с причиной."""
    from ..core import reviewq

    with _service_with_prs() as svc:
        ws = svc.workspace
        result = reviewq.queue(svc, ws, include_approved=include_approved,
                               include_needs_work=include_needs_work, ids=pr_ids, repos=repos)
    if json_out:
        _emit_json(result)
        return
    for q in result["queue"]:
        console.print(f"[cyan]#{q['pr']}[/cyan] {q['repo']}  {escape(q['title'])}  "
                      f"[dim]{q['task_key'] or '—'} · {q['my_status']} · {q['reviewer_agent']}[/dim]")
    for nw in result["needs_work"]:
        moved = ("новых коммитов нет" if nw.get("new_commits") == 0 else
                 f"новых коммитов: {nw['new_commits']}" if nw.get("new_commits") else "не знаю, были ли правки")
        console.print(f"[yellow]мой NEEDS_WORK[/yellow] [cyan]#{nw['pr']}[/cyan] {nw['repo']}  "
                      f"{escape(nw['title'])}  [dim]{moved} — проверять ли?[/dim]")
    for sk in result["skipped"]:
        console.print(f"[dim]пропущен #{sk['pr']} {sk['repo']}: {sk['reason']}[/dim]")
    console.print(f"[dim]сводка: {result['summary']} · фильтр: {result['filter_agent']}[/dim]")


@review_app.command("agents")
def review_agents(
    repo: Optional[str] = typer.Option(None, "--repo", help="Репозиторий, которому задать ревьювера."),
    reviewer: Optional[str] = typer.Option(None, "--reviewer", help="Субагент-ревьювер («-» — дефолт)."),
    filter_name: Optional[str] = typer.Option(None, "--filter", help="Субагент фильтра замечаний («-» — дефолт)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Ревьюеры по репозиториям и фильтр замечаний: показать или задать (настройки воркспейса)."""
    from ..core import reviewq

    if reviewer is not None and not repo:
        err.print("[red]--reviewer задаётся вместе с --repo.[/red]")
        raise typer.Exit(code=1)
    if reviewer is None and filter_name is None:
        with _read_store() as store:
            info = reviewq.agents(store, local_ops.workspace_id(store))
    else:
        with _store() as store:
            info = reviewq.set_agents(store, local_ops.workspace_id(store), repo=repo, reviewer=reviewer, filter_name=filter_name)
    if json_out:
        _emit_json(info)
        return
    console.print(f"Фильтр замечаний: [cyan]{info['filter_agent']}[/cyan]")
    console.print(f"Ревьювер по умолчанию: [cyan]{info['default_reviewer']}[/cyan]")
    for name, agent in info["reviewers"].items():
        console.print(f"  {name}: [cyan]{agent}[/cyan]")


@review_app.command("history")
def review_history(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Проект (по умолчанию из конфига)."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Репозиторий (по умолчанию из конфига)."),
    max_chars: int = typer.Option(5000, "--max-chars", help="Предел выжимки, символов."),
    offline: bool = typer.Option(False, "--offline", help="Только уже импортированная история."),
    refresh: bool = typer.Option(False, "--refresh", help="Импортировать журнал работ и комментарии PR."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """История ревью PR: отклонено и почему, исправлено (проверить регрессию), открыто."""
    from rich.markdown import Markdown

    import sqlite3
    from ..core.reviewhist import ReviewError, cached_history

    if refresh and offline:
        raise typer.BadParameter("--refresh и --offline несовместимы")
    try:
        if refresh:
            with _service_with_prs() as svc:
                out = svc.pr_review_history(project, repo, pr_id, fetch_comments=True, max_chars=max_chars)
        else:
            out = cached_history(db_path(), _WORKSPACE_ARG, project, repo, pr_id, max_chars)
    except (ReviewError, workspaces.WorkspaceError, sqlite3.Error, ConfigError) as exc:
        err.print(str(exc), markup=False)
        raise typer.Exit(code=1) from exc
    if json_out:
        _emit_json(out)
        return
    console.print(Markdown(out["markdown"]))
    if out.get("warning"):
        err.print(f"[yellow]{out['warning']}[/yellow]")


@review_app.command("compare")
def review_compare(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    project: Optional[str] = typer.Option(None, "--project", help="Проект (по умолчанию из конфига)."),
    repo: Optional[str] = typer.Option(None, "--repo", help="Репозиторий (по умолчанию из конфига)."),
    local_label: str = typer.Option("", "--local", help="Только этот наш ревьюер (подпись круга)."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Наше ревью против внешнего по каждому внешнему кругу PR: совпало, только наше, только внешнее."""
    from ..core import reviewhist

    with _service_with_prs() as svc:
        default_project, default_repo = svc.default_pr_ref()
        ref = reviewhist.PRRef(pr_id, project or default_project, repo or default_repo)
        rows = reviewhist.compare_service(svc, ref, local_label)
    if json_out:
        _emit_json(rows)
        return
    if not rows:
        console.print("[dim]Сравнивать не с чем: нужен внешний полный круг и наш круг до него.[/dim]")
    for row in rows:
        console.print(f"• {row['ref'] or row['external']} ({row['commit'] or 'коммит ?'}): {row['summary']}", highlight=False)


@review_app.command("misses")
def review_misses(
    days: int = typer.Option(30, "--days", help="За сколько дней."),
    examples: int = typer.Option(3, "--examples", help="Примеров на категорию."),
    json_out: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Пропуски нашего ревью: что нашло внешнее ревью, а наше на том же коде — нет, по категориям."""
    from rich.markdown import Markdown

    from ..core import reviewhist

    with _read_store() as store:
        rep = reviewhist.misses(store, days, examples=examples)
    if json_out:
        _emit_json(rep)
        return
    console.print(Markdown(rep["markdown"]))


@review_app.command("fate")
def review_fate(
    ids: list[str] = typer.Argument(..., help="Находки: F12 F13 …"),
    fate: str = typer.Option(..., "--fate", help="fixed | rejected | out_of_pr | fabricated | duplicate | '' — снять."),
    reason: str = typer.Option("", "--reason", help="Довод (обязателен для rejected / out_of_pr / fabricated)."),
    commit: str = typer.Option("", "--commit", help="Коммит фикса."),
    ref: str = typer.Option("", "--ref", help="Ссылка: ответ в треде, запись журнала."),
    same_as: Optional[str] = typer.Option(None, "--same-as", help="Для duplicate: находка-оригинал."),
) -> None:
    """Судьба находок ревью (локально): исправлено, отклонено, вне PR, не подтвердилось, дубль."""
    from ..core import reviewhist

    store, _ws = _store_and_ws()
    with store:
        try:
            done = reviewhist.set_fate(store, ids, fate, reason=reason, ref=ref, commit=commit, by="cli",
                                       same_as=same_as)
        except reviewhist.ReviewError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    console.print(f"[green]{', '.join(f'F{i}' for i in done)}[/green] → {fate or 'без судьбы'}")


# --------------------------------------------------------------------------- #
# правка и удаление (JWU-53): только своё, ВНЕШНЯЯ запись — после подтверждения
# --------------------------------------------------------------------------- #


def _confirm_external(summary: str, *, yes: bool, json_out: bool) -> None:
    """Показать, что уйдёт наружу, и спросить. Без --yes в --json — отказ с подсказкой."""
    if yes:
        return
    if json_out:
        _emit_json({"ok": False, "reason": "confirm_required", "what": summary,
                    "hint": "Показать пользователю и повторить с --yes"})
        raise typer.Exit(0)
    console.print(summary)
    if not typer.confirm("Выполнить?", default=False):
        console.print("[dim]Отменено.[/dim]")
        raise typer.Exit(1)


def _run_external(action, *, json_out: bool, done: str) -> None:
    try:
        result = action()
    except (JiraError, BitbucketError, GitHubError, ValueError) as exc:
        if json_out:
            _emit_json({"ok": False, "error": str(exc)})
        else:
            err.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)
    if json_out:
        _emit_json({"ok": True, **(result if isinstance(result, dict) else result.model_dump())})
    else:
        console.print(f"[green]✓[/green] {done}")


@app.command("comment-edit")
def comment_edit(
    key: str = typer.Argument(..., help="Ключ задачи."),
    comment_id: str = typer.Argument(..., help="id своего комментария (jwu task KEY --json → comments[].id)."),
    text: Optional[str] = typer.Option(None, "--text", "-m", help="Новый текст."),
    text_file: Optional[str] = typer.Option(None, "--file", "-F", help="Файл с текстом; «-» — stdin."),
    to_client: bool = typer.Option(False, "--to-client", help="Согласие: Support, текст видит КЛИЕНТ."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Заменить текст своего комментария в задаче Jira/Support."""
    body = _read_description(text, text_file) or ""
    _confirm_external(f"[bold]{key} · коммент {comment_id} → новый текст:[/bold]\n{body}", yes=yes, json_out=json_out)
    with _service_with_jira() as svc:
        _run_external(lambda: svc.issue_comment_update(key, comment_id, body, client_facing=to_client),
                      json_out=json_out, done=f"{key}: комментарий {comment_id} изменён")


@app.command("comment-delete")
def comment_delete(
    key: str = typer.Argument(..., help="Ключ задачи."),
    comment_id: str = typer.Argument(..., help="id своего комментария."),
    to_client: bool = typer.Option(False, "--to-client", help="Согласие для Support."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Удалить свой комментарий в задаче Jira/Support."""
    _confirm_external(f"[bold]Удалить комментарий {comment_id} в {key}?[/bold]", yes=yes, json_out=json_out)
    with _service_with_jira() as svc:
        _run_external(lambda: svc.issue_comment_delete(key, comment_id, client_facing=to_client),
                      json_out=json_out, done=f"{key}: комментарий {comment_id} удалён")


@app.command("worklog-edit")
def worklog_edit(
    key: str = typer.Argument(..., help="Ключ задачи."),
    worklog_id: str = typer.Argument(..., help="id своего ворклога (jwu worklogs --json)."),
    time: Optional[str] = typer.Option(None, "--time", help="Новое время: «1h 30m»."),
    started: Optional[str] = typer.Option(None, "--started", help="Новое начало: «2026-09-30 10:00» (пояс трекинга) или ISO."),
    comment: Optional[str] = typer.Option(None, "--comment", "-m", help="Новое описание."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Поправить свой ворклог: время, начало, описание."""
    parts = ", ".join(f"{k}={v}" for k, v in (("время", time), ("начало", started), ("описание", comment)) if v is not None)
    _confirm_external(f"[bold]{key} · ворклог {worklog_id}:[/bold] {parts or 'ничего'}", yes=yes, json_out=json_out)
    with _service_with_jira() as svc:
        _run_external(lambda: svc.worklog_update(key, worklog_id, time=time, started=started, comment=comment),
                      json_out=json_out, done=f"{key}: ворклог {worklog_id} изменён")


@app.command("worklog-delete")
def worklog_delete(
    key: str = typer.Argument(..., help="Ключ задачи."),
    worklog_id: str = typer.Argument(..., help="id своего ворклога."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Удалить свой ворклог."""
    _confirm_external(f"[bold]Удалить ворклог {worklog_id} в {key}?[/bold]", yes=yes, json_out=json_out)
    with _service_with_jira() as svc:
        _run_external(lambda: svc.worklog_delete(key, worklog_id), json_out=json_out,
                      done=f"{key}: ворклог {worklog_id} удалён")


@issue_app.command("edit")
def issue_edit(
    key: str = typer.Argument(..., help="Ключ задачи."),
    summary: Optional[str] = typer.Option(None, "--summary", help="Новый заголовок."),
    description: Optional[str] = typer.Option(None, "--description", help="Новое описание (wiki)."),
    description_file: Optional[str] = typer.Option(None, "--description-file", help="Описание из файла; «-» — stdin."),
    assignee: Optional[str] = typer.Option(None, "--assignee", help="Логин исполнителя; «-» — снять."),
    priority: Optional[str] = typer.Option(None, "--priority", help="Приоритет (имя)."),
    labels: Optional[list[str]] = typer.Option(None, "--label", help="Метки — список целиком (можно несколько)."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Поправить поля задачи Jira. Удаления задач в jwu нет."""
    desc = _read_description(description, description_file) if (description or description_file) else None
    who = "" if assignee == "-" else assignee
    parts = ", ".join(n for n, v in (("заголовок", summary), ("описание", desc), ("исполнитель", who),
                                     ("приоритет", priority), ("метки", labels)) if v is not None)
    _confirm_external(f"[bold]{key}: меняю {parts or 'ничего'}[/bold]", yes=yes, json_out=json_out)
    with _service_with_jira() as svc:
        _run_external(lambda: svc.issue_update(key, summary=summary, description=desc, assignee=who,
                                               priority=priority, labels=labels),
                      json_out=json_out, done=f"{key}: изменено ({parts})")


@app.command("pr-comment-edit")
def pr_comment_edit(
    pr_id: int = typer.Argument(..., help="Числовой id PR."),
    comment_id: int = typer.Argument(..., help="id своего коммента."),
    text: Optional[str] = typer.Option(None, "--text", "-m"),
    text_file: Optional[str] = typer.Option(None, "--file", "-F"),
    project: Optional[str] = typer.Option(None, "--project"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Заменить текст своего коммента в PR."""
    body = _read_description(text, text_file) or ""
    _confirm_external(f"[bold]PR #{pr_id} · коммент #{comment_id} → новый текст:[/bold]\n{body}", yes=yes, json_out=json_out)
    with _service_with_prs() as svc:
        _run_external(lambda: svc.pr_comment_update(project, repo, pr_id, comment_id, body),
                      json_out=json_out, done=f"PR #{pr_id}: комментарий #{comment_id} изменён")


@app.command("pr-reviewers")
def pr_reviewers(pr_id: int, project: str = typer.Option(..., "--project"),
                 repo: str = typer.Option(..., "--repo"), add: list[str] = typer.Option([], "--add"),
                 remove: list[str] = typer.Option([], "--remove"), expected_plan: str = typer.Option("", "--expected-plan"),
                 yes: bool = typer.Option(False, "--yes"), json_out: bool = typer.Option(False, "--json")) -> None:
    """Bitbucket: превью ревьюеров своего PR. Применение: --yes --expected-plan PLAN_ID."""
    with _service_with_prs() as svc:
        try:
            result = svc.pr_reviewers(project, repo, pr_id, add=add, remove=remove, dry_run=not yes,
                                      expected_plan=expected_plan, user_approved=yes)
        except (ValueError, BitbucketError) as exc:
            if json_out:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                err.print(str(exc), markup=False)
            raise typer.Exit(code=1) from exc
        if json_out:
            _emit_json(result)
        else:
            console.print(result)


@app.command("pr-edit")
def pr_edit(
    pr_id: int = typer.Argument(..., help="Числовой id своего PR."),
    title: Optional[str] = typer.Option(None, "--title"),
    text: Optional[str] = typer.Option(None, "--text", "-m", help="Новое описание."),
    text_file: Optional[str] = typer.Option(None, "--file", "-F", help="Описание из файла; «-» — stdin."),
    project: Optional[str] = typer.Option(None, "--project"),
    repo: Optional[str] = typer.Option(None, "--repo"),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Поправить заголовок и/или описание своего PR (ревьюеры сохраняются)."""
    desc = _read_description(text, text_file) if (text or text_file) else None
    _confirm_external(f"[bold]PR #{pr_id}:[/bold] " + ", ".join(
        n for n, v in (("заголовок → " + (title or ""), title), ("описание", desc)) if v is not None),
        yes=yes, json_out=json_out)
    with _service_with_prs() as svc:
        _run_external(lambda: svc.pr_update(project, repo, pr_id, title=title, description=desc),
                      json_out=json_out, done=f"PR #{pr_id}: изменён")


@pr_task_app.command("edit")
def pr_task_edit(
    task_id: int = typer.Argument(..., help="id своей задачи."),
    text: str = typer.Argument(..., help="Новый текст (до 10 слов)."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Поправить текст своей задачи на комменте PR."""
    _confirm_external(f"[bold]Задача #{task_id} → «{text}»[/bold]", yes=yes, json_out=json_out)
    with _service_with_prs() as svc:
        _run_external(lambda: svc.pr_task_update(task_id, text), json_out=json_out,
                      done=f"задача #{task_id} изменена")


@pr_task_app.command("delete")
def pr_task_delete(
    task_id: int = typer.Argument(..., help="id своей задачи."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Удалить свою задачу на комменте PR."""
    _confirm_external(f"[bold]Удалить задачу #{task_id}?[/bold]", yes=yes, json_out=json_out)
    with _service_with_prs() as svc:
        _run_external(lambda: svc.pr_task_delete(task_id), json_out=json_out, done=f"задача #{task_id} удалена")


# --------------------------------------------------------------------------- #
# confluence: чтение, создание и правка страниц (удаления нет)
# --------------------------------------------------------------------------- #

confluence_app = typer.Typer(help="Confluence: читать, создавать и править страницы. Удаления нет.")
app.add_typer(confluence_app, name="confluence")


def _conf_run(fn, json_out: bool):
    from ..core.confluence import ConfluenceError

    with _service() as svc:
        try:
            return fn(svc)
        except (ConfluenceError, ValueError) as exc:
            if json_out:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                err.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(1)


@confluence_app.command("setup")
def confluence_setup(
    url: Optional[str] = typer.Option(None, "--url", help="Адрес Confluence, напр. https://conf.example.com"),
    space: Optional[str] = typer.Option(None, "--space", help="Пространство по умолчанию (ключ)."),
) -> None:
    """Адрес Confluence и пространство по умолчанию (креды — как у Jira контура)."""
    from ..core import confluence as conf_mod

    store, ws = _store_and_ws()
    with store:
        updates = {k: v for k, v in ((conf_mod.BASE_URL_SETTING, (url or "").rstrip("/")),
                                     (conf_mod.SPACE_SETTING, space or "")) if v}
        if updates:
            local_ops.update_settings(store, updates, ws.id)
        settings = local_ops.settings(store, ws.id)
    console.print(f"Confluence: [cyan]{settings.get(conf_mod.BASE_URL_SETTING) or 'не задан'}[/cyan] · "
                  f"пространство: [cyan]{settings.get(conf_mod.SPACE_SETTING) or '—'}[/cyan]")


@confluence_app.command("page")
def confluence_page(
    page_id: str = typer.Argument(..., help="id страницы (pageId из адреса)."),
    body: bool = typer.Option(False, "--body", help="Напечатать текст (storage/XHTML)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Страница: заголовок, путь, версия, адрес (и текст с --body)."""
    page = _conf_run(lambda svc: svc.confluence().page(page_id, with_body=body or json_out), json_out)
    if json_out:
        _emit_json(page)
        return
    console.print(f"[b]{escape(page['title'])}[/b]  [dim]{page['space']} · v{page['version']} · {page['updated_by']}[/dim]")
    console.print(f"[dim]{' / '.join(page['path'])}[/dim]\n{page['url']}")
    if body:
        typer.echo(page.get("body", ""))


@confluence_app.command("children")
def confluence_children(page_id: str = typer.Argument(...), json_out: bool = typer.Option(False, "--json")) -> None:
    """Дочерние страницы."""
    items = _conf_run(lambda svc: svc.confluence().children(page_id), json_out)
    if json_out:
        _emit_json(items)
        return
    for it in items:
        console.print(f"[cyan]{it['id']}[/cyan]  {escape(it['title'])}  [dim]v{it['version']}[/dim]")


@confluence_app.command("search")
def confluence_search(cql: str = typer.Argument(..., help='CQL, напр. \'space = KEY and title ~ "LINE"\''),
                      limit: int = typer.Option(25, "--limit"), json_out: bool = typer.Option(False, "--json")) -> None:
    """Поиск страниц по CQL."""
    items = _conf_run(lambda svc: svc.confluence().search(cql, limit=limit), json_out)
    if json_out:
        _emit_json(items)
        return
    for it in items:
        console.print(f"[cyan]{it['id']}[/cyan]  {it['space']}  {escape(it['title'])}")


@confluence_app.command("create")
def confluence_create(
    title: str = typer.Option(..., "--title"),
    body_file: str = typer.Option(..., "--file", "-F", help="Текст страницы из файла; «-» — stdin."),
    parent: Optional[str] = typer.Option(None, "--parent", help="id родительской страницы."),
    space: Optional[str] = typer.Option(None, "--space", help="Пространство, если без родителя."),
    fmt: str = typer.Option("storage", "--format", click_type=click.Choice(["storage", "wiki"])),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Создать страницу (ВНЕШНЯЯ запись; без --yes — только превью)."""
    body = sys.stdin.read() if body_file == "-" else Path(body_file).read_text(encoding="utf-8")
    preview = _conf_run(lambda svc: svc.confluence_create(title=title, body=body, parent_id=parent, space=space,
                                                           fmt=fmt, dry_run=True), json_out)
    where = f"под «{preview['parent']['title']}»" if preview.get("parent") else f"в корень {preview['space']}"
    _confirm_external(f"[bold]Создать «{preview['title']}» {where}[/bold] ({preview['body_chars']} символов, {fmt})",
                      yes=yes, json_out=json_out)
    res = _conf_run(lambda svc: svc.confluence_create(title=title, body=body, parent_id=parent, space=space,
                                                       fmt=fmt, dry_run=False), json_out)
    if json_out:
        _emit_json({"ok": True, **res})
    else:
        console.print(f"[green]✓[/green] создана «{res['title']}» (id {res['id']})\n{res['url']}")


@confluence_app.command("update")
def confluence_update(
    page_id: str = typer.Argument(...),
    title: Optional[str] = typer.Option(None, "--title", help="Новый заголовок."),
    body_file: Optional[str] = typer.Option(None, "--file", "-F", help="Новый текст целиком; «-» — stdin."),
    fmt: str = typer.Option("storage", "--format", click_type=click.Choice(["storage", "wiki"])),
    message: str = typer.Option("", "--message", "-m", help="Комментарий к версии."),
    expected_version: Optional[int] = typer.Option(None, "--expected-version", min=1,
                                                  help="Версия из согласованного превью. Обязательна с --yes."),
    yes: bool = typer.Option(False, "--yes", "-y"),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Новая версия страницы: заголовок и/или текст (ВНЕШНЯЯ запись; без --yes — превью)."""
    if yes and expected_version is None:
        raise typer.BadParameter("С --yes укажите --expected-version из превью")
    body = None if body_file is None else (sys.stdin.read() if body_file == "-" else Path(body_file).read_text(encoding="utf-8"))
    preview = _conf_run(lambda svc: svc.confluence_update(page_id, title=title, body=body, fmt=fmt,
                                                           message=message, dry_run=True), json_out)
    if expected_version is not None and expected_version != preview["version"]:
        raise typer.BadParameter("Версия страницы изменилась. Повторите превью.")
    if json_out and not yes:
        _emit_json({"ok": False, "reason": "confirm_required", **preview,
                    "hint": "После согласия повторите с --yes --expected-version из поля version"})
        return
    _confirm_external(
        f"[bold]«{preview['title_before']}» v{preview['version']} → v{preview['version'] + 1}[/bold]"
        + (f"\nзаголовок → «{preview['title_after']}»" if preview["title_after"] != preview["title_before"] else "")
        + (f"\nтекст: {preview['body_chars_before']} → {preview['body_chars_after']} символов" if preview["body_changed"] else ""),
        yes=yes, json_out=json_out)
    res = _conf_run(lambda svc: svc.confluence_update(page_id, title=title, body=body, fmt=fmt,
                                                       message=message, dry_run=False,
                                                       expected_version=preview["version"]), json_out)
    if json_out:
        _emit_json({"ok": True, **res})
    else:
        console.print(f"[green]✓[/green] «{res['title']}» → v{res['version']}\n{res['url']}")


@app.command("video-frames")
def video_frames(
    path: str = typer.Argument(..., help="Локальное видео (напр. из jwu attachments KEY -d -k video)."),
    every: float = typer.Option(5, "--every", "-e", help="Шаг между кадрами, секунды (можно дробный)."),
    start: Optional[str] = typer.Option(None, "--from", help="С какого момента: 90, 1:30, 1m30s."),
    end: Optional[str] = typer.Option(None, "--to", help="До какого момента."),
    width: int = typer.Option(1280, "--width", help="Ширина кадра (меньше — не увеличиваем)."),
    max_frames: int = typer.Option(60, "--max", help="Предел числа кадров."),
    sheet: bool = typer.Option(True, "--sheet/--no-sheet", help="Контактный лист: сетка 4×4 миниатюр."),
    out: Optional[str] = typer.Option(None, "--out", help="Каталог кадров (по умолчанию <видео>.frames/)."),
    json_out: bool = typer.Option(False, "--json"),
) -> None:
    """Нарезать видео на кадры каждые N секунд (с отметкой времени) + контактный лист."""
    from ..core import frames as frames_mod

    try:
        res = frames_mod.extract(Path(path), every=every, start=frames_mod.parse_time(start),
                                 end=frames_mod.parse_time(end), width=width, max_frames=max_frames,
                                 sheet=sheet, out_dir=Path(out) if out else None)
    except frames_mod.FramesError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(1)
    if json_out:
        _emit_json(res.as_dict())
        return
    console.print(f"{len(res.frames)} кадров каждые {every:g} с · видео {frames_mod.fmt_time(res.duration)} → {res.out_dir}")
    for sh in res.sheets:
        console.print(f"  лист: {sh}")
    if not res.stamped:
        console.print("[yellow]ffmpeg собран без drawtext — время на кадрах не подписано: кадр N ↔ время — в frames.json (и в --json).[/yellow]")


# --------------------------------------------------------------------------- #
# Строка статуса Claude Code
# --------------------------------------------------------------------------- #


@statusline_app.callback()
def statusline_root(
    ctx: typer.Context,
    no_chain: bool = typer.Option(False, "--no-chain", help="Не запускать прежнюю команду, только своё."),
) -> None:
    """Напечатать строку статуса по JSON Claude Code со stdin (без подкоманды).

    Это команда для settings.json → statusLine; руками её звать незачем. Любая
    ошибка глушится: лучше пустая строка, чем сломанная.
    """
    if ctx.invoked_subcommand is not None:
        return
    from ..core import statusline as sl

    raw = "" if sys.stdin.isatty() else sys.stdin.read()
    stdin = sl.parse_stdin(raw)
    lines: list[str] = []
    try:
        with _open_store() as store:
            prev = "" if no_chain else sl.previous_command(store)
            if prev:
                lines.append(sl.run_previous(prev, raw, cwd=sl.session_cwd(stdin)))
            lines.append(sl.render(stdin, store, with_claude=not prev))
    except Exception as exc:  # noqa: BLE001 — строка статуса не должна падать
        lines.append(f"jwu: {exc}")
    # color=True: иначе click вырежет ANSI-коды — stdout тут не терминал, а труба Claude Code.
    typer.echo("\n".join(line for line in lines if line), color=True)


@statusline_app.command("install")
def statusline_install(
    no_chain: bool = typer.Option(False, "--no-chain", help="Не сохранять прежнюю команду: только строка jwu."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения."),
) -> None:
    """Прописать `jwu statusline` в settings.json Claude Code (прежняя команда — в цепочку)."""
    from ..core import statusline as sl

    path = sl.settings_path()
    prev = sl.current_command(path)
    if prev and not sl.is_installed(path) and not yes:
        what = "сохранить и печатать первой строкой" if not no_chain else "ЗАМЕНИТЬ"
        if not typer.confirm(f"В {path} уже есть statusLine. Прежнюю команду {what}?", default=True):
            raise typer.Exit(code=1)
    with _open_store() as store:
        note = sl.install(store, path, chain=not no_chain)
    console.print(f"[green]{note}[/green] · {path}")
    console.print("[dim]Claude Code перечитает настройки при следующем обновлении строки.[/dim]")


@statusline_app.command("uninstall")
def statusline_uninstall() -> None:
    """Вернуть прежнюю строку статуса (или убрать statusLine, если её не было)."""
    from ..core import statusline as sl

    path = sl.settings_path()
    if not sl.is_installed(path):
        console.print(f"[dim]jwu statusline не стоит в {path} — нечего убирать.[/dim]")
        return
    with _open_store() as store:
        note = sl.uninstall(store, path)
    console.print(f"[green]{note}[/green] · {path}")


@statusline_app.command("preview")
def statusline_preview() -> None:
    """Показать строку jwu для текущей папки без JSON от Claude Code."""
    from ..core import statusline as sl

    with _open_store() as store:
        typer.echo(sl.render({"cwd": str(Path.cwd())}, store, with_claude=False), color=True)


# --------------------------------------------------------------------------- #
# todo: доска «что делать» и раздача по сессиям
# --------------------------------------------------------------------------- #


@app.command("todo")
def todo_cmd(
    take_numbers: list[int] = typer.Argument(None, help="Необязательные номера только для подписи результата."),
    keys: list[str] = typer.Option(None, "--key", help="Точный ключ пункта из JSON доски."),
    revisions: list[str] = typer.Option(None, "--revision", help="revision из JSON доски в порядке ключей."),
    group: Optional[str] = typer.Option(None, "--group", "-g", help="Проверить раздел выбранных ключей.",
                                        click_type=click.Choice(["simple", "build", "fixes", "demo", "todo", "review"])),
    session: str = typer.Option("", "--session", "-s", help="Имя сессии — видно другим сессиям в «взято»."),
    refresh_opt: Optional[bool] = typer.Option(None, "--refresh/--no-refresh",
        help="Обновить данные перед показом (синк через демон). По умолчанию — если синку больше 30 мин."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON."),
) -> None:
    """Что делать: конфликты и сборки, правки ревью/QA, несделанные задачи, чужие PR на ревью.

    С --key и --revision — взять пункты в работу (заводит работы
    атомарно: уже взятое другой сессией пропускается).
    """
    from ..core import jobspace
    from ..core import todo as todo_mod
    from ..core.service import _read_identity

    if take_numbers or group or keys or revisions:
        try:
            todo_mod.validate_selection(take_numbers or [], keys or [], revisions or [], group or "")
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    with _store() as store:
        ws_id = local_ops.workspace_id(store)
        login = _read_identity(store).get("user", "")
        session = session or os.environ.get("JWU_SESSION_NAME", "").strip()
        if take_numbers or group or keys or revisions:
            try:
                result = todo_mod.take(store, ws_id, login, numbers=take_numbers or [], group=group or "",
                                       session=session, keys=keys or [], revisions=revisions or [])
            except ValueError as exc:
                err.print(str(exc), markup=False)
                raise typer.Exit(code=1) from exc
            if as_json:
                _emit_json(result)
                return
            for t_ in result["taken"]:
                console.print(f"[green]Взято[/green] {t_['n']}. {t_['key']} → работа #{t_['job_id']} «{t_['goal']}»", highlight=False)
            for s_ in result["skipped"]:
                err.print(f"[yellow]Пропущено[/yellow] {s_.get('n', '')} {s_.get('key', '')}: {s_['reason']}", highlight=False)
            return
        if refresh_opt is not False and todo_mod.dirty(store):
            # jwu сам менял PR/задачи — дотянуть только их, без синка
            try:
                svc = _service()
                try:
                    todo_mod.refresh_dirty(store, svc)
                finally:
                    svc.close()
            except Exception as exc:  # noqa: BLE001
                err.print(f"[dim]Точечно не обновилось: {exc}[/dim]")
        board = todo_mod.build(store, ws_id, login, session=session)
        if refresh_opt or (refresh_opt is None and board.stale and not board.syncing_since):
            err.print("[dim]Обновляю данные (синк через демон)…[/dim]")
            res = todo_mod.refresh(store)
            if not res.get("ok"):
                err.print(f"[yellow]Не обновилось:[/yellow] {res.get('error', '')}")
            board = todo_mod.build(store, ws_id, login, session=session)
        try:
            disk = jobspace.check_space(store, ws_id, with_docker=False)
            disk_line = f"Диск: {disk.summary()}"
        except OSError:
            disk_line = ""
    if as_json:
        _emit_json({**board.to_dict(), "disk": disk_line})
        return
    from rich.markdown import Markdown

    console.print(Markdown(todo_mod.render_md(board, disk=disk_line)))


# --------------------------------------------------------------------------- #
# guide: инструкции, на которые ссылаются правила
# --------------------------------------------------------------------------- #


@guide_app.callback()
def guide_root(ctx: typer.Context, as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Список инструкций воркспейса и общих (без подкоманды)."""
    if ctx.invoked_subcommand is not None:
        return
    from ..core import guides as g

    with _read_store() as store:
        items = g.list_guides(store, local_ops.workspace_id(store))
    if as_json:
        _emit_json([i.brief() for i in items])
        return
    if not items:
        console.print("[dim]Инструкций нет.[/dim] jwu guide add <имя> --title … --file <md>")
    for i in items:
        scope = " [dim]· общая[/dim]" if i.scope == "global" else ""
        tag = f" [cyan]#{i.tag}[/cyan]" if i.tag else ""
        console.print(f"[bold]{i.name}[/bold]{tag}{scope} — {i.title}")


@guide_app.command("show")
def guide_show(name: str = typer.Argument(..., help="Имя инструкции.")) -> None:
    """Показать инструкцию целиком."""
    from rich.markdown import Markdown

    from ..core import guides as g

    with _read_store() as store:
        try:
            item = g.get_guide(store, local_ops.workspace_id(store), name)
        except g.GuideError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    console.print(Markdown(f"## {item.title}\n\n{item.text}"))


@guide_app.command("add")
def guide_add(
    name: str = typer.Argument(..., help="Имя (латиница): по нему ссылаются правила."),
    title: str = typer.Option(..., "--title", help="Заголовок одной строкой."),
    file: str = typer.Option(..., "--file", "-f", help="Markdown с текстом; «-» — stdin."),
    tag: str = typer.Option("", "--tag", "-t", help="Тег папки, если инструкция про один репозиторий."),
    global_: bool = typer.Option(False, "--global", help="Общая для всех воркспейсов."),
) -> None:
    """Добавить или заменить инструкцию."""
    from ..core import guides as g

    text = sys.stdin.read() if file == "-" else Path(file).expanduser().read_text()
    with _store() as store:
        try:
            item = g.save_guide(store, local_ops.workspace_id(store), g.Guide(
                name=name, title=title, text=text, tag=tag, scope="global" if global_ else "workspace"))
        except g.GuideError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    console.print(f"Инструкция [bold]{item.name}[/bold] сохранена ({'общая' if item.scope == 'global' else 'воркспейса'})")


@guide_app.command("rm")
def guide_rm(name: str = typer.Argument(..., help="Имя инструкции."),
             yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения.")) -> None:
    """Удалить инструкцию."""
    from ..core import guides as g

    if not yes and not typer.confirm(f"Удалить инструкцию {name}?"):
        raise typer.Exit(code=1)
    with _store() as store:
        try:
            g.remove_guide(store, local_ops.workspace_id(store), name)
        except g.GuideError as exc:
            err.print(f"[red]{exc}[/red]")
            raise typer.Exit(code=1)
    console.print(f"Инструкция {name} удалена")



# --------------------------------------------------------------------------- #
# zephyr: тест-кейсы Zephyr Scale
# --------------------------------------------------------------------------- #


def _zephyr(svc, project: Optional[str] = None, *, require: bool = True):
    try:
        client = svc.zephyr(require_project=require and not project)
    except ValueError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    if project:
        client.project_key = project
    return client


def _zephyr_call(fn):
    from ..core.jira import JiraError
    from ..core.zephyr import ZephyrError

    try:
        return fn()
    except (ZephyrError, JiraError) as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)


def _json_arg(file: str) -> dict:
    text = sys.stdin.read() if file == "-" else Path(file).expanduser().read_text()
    try:
        return json.loads(text)
    except ValueError as exc:
        err.print(f"[red]Не JSON: {exc}[/red]")
        raise typer.Exit(code=1)


@zephyr_app.command("setup")
def zephyr_setup(project: str = typer.Option(..., "--project", "-p", help="Ключ проекта, где живут тест-кейсы."),
                 agent: Optional[str] = typer.Option(None, "--agent", help="Свой агент тестировщика (по умолчанию jwu-testing-agent).")) -> None:
    """Проект кейсов контура (и, по желанию, свой агент, который пишет кейсы)."""
    from ..core import zephyr as z

    with _store() as store:
        values = {z.PROJECT_SETTING: project.strip()}
        if agent is not None:
            values[z.AGENT_SETTING] = agent.strip()
        local_ops.update_settings(store, values)
    console.print(f"Zephyr: проект кейсов {project}" + (f", агент {agent}" if agent else ""))


@zephyr_app.command("rules")
def zephyr_rules(file: str = typer.Argument(..., help="Markdown регламента тест-кейсов.")) -> None:
    """Загрузить регламент тест-кейсов одной командой (инструкция zephyr-testcase-rules)."""
    from ..core import guides as g
    from ..core import zephyr as z

    with _store() as store:
        g.save_guide(store, local_ops.workspace_id(store), g.Guide(
            name=z.RULES_GUIDE, title="Регламент тест-кейсов Zephyr", text=Path(file).expanduser().read_text()))
    console.print(f"Регламент загружен — инструкция {z.RULES_GUIDE}; скилл и агент прочтут его сами.")


@zephyr_app.command("projects")
def zephyr_projects(as_json: bool = typer.Option(False, "--json")) -> None:
    """Проекты, где включён Zephyr Scale."""
    with _service() as svc:
        items = _zephyr_call(lambda: _zephyr(svc, require=False).projects())
    if as_json:
        _emit_json(items)
        return
    for p in items:
        console.print(f"{p['key']:<20} {p['name']}", highlight=False)


@zephyr_app.command("fields")
def zephyr_fields(project: Optional[str] = typer.Option(None, "--project", "-p")) -> None:
    """Статусы, приоритеты и свои поля кейсов проекта."""
    with _service() as svc:
        _emit_json(_zephyr_call(lambda: _zephyr(svc, project).fields()))


@zephyr_app.command("folders")
def zephyr_folders(project: Optional[str] = typer.Option(None, "--project", "-p")) -> None:
    """Дерево папок кейсов проекта (путь и число кейсов)."""
    with _service() as svc:
        for f in _zephyr_call(lambda: _zephyr(svc, project).folders()):
            console.print(f"{f['count']:>5}  {f['path']}", highlight=False)


@zephyr_app.command("case")
def zephyr_case(key: str = typer.Argument(...)) -> None:
    """Тест-кейс целиком (JSON)."""
    with _service() as svc:
        _emit_json(_zephyr_call(lambda: _zephyr(svc, require=False).case(key)))


@zephyr_app.command("search")
def zephyr_search(query: str = typer.Argument(..., help='TQL, напр. projectKey = "QA" AND folder = "/smoke"'),
                  limit: int = typer.Option(50, "--limit")) -> None:
    """Поиск кейсов (TQL Zephyr Scale)."""
    with _service() as svc:
        _emit_json(_zephyr_call(lambda: _zephyr(svc, require=False).search(query, limit)))


@zephyr_app.command("for-issue")
def zephyr_for_issue(issue: str = typer.Argument(...)) -> None:
    """Кейсы, привязанные к задаче, и куда класть новые (папки её кейсов)."""
    with _service() as svc:
        z = _zephyr(svc, require=False)
        cases = _zephyr_call(lambda: z.for_issue(issue))
        folders = _zephyr_call(lambda: z.suggest_folder(issue)) if z.project_key else []
    _emit_json({"cases": [{"key": c.get("key"), "name": c.get("name"), "folder": c.get("folder"),
                           "status": c.get("status")} for c in cases], "suggested_folders": folders})


@zephyr_app.command("create")
def zephyr_create(file: str = typer.Argument(..., help="JSON кейса: name, steps[], objective, precondition, folder, …; «-» — stdin."),
                  yes: bool = typer.Option(False, "--yes", "-y", help="Без подтверждения.")) -> None:
    """Создать тест-кейс (ВНЕШНЯЯ запись) — показывает и спрашивает перед записью."""
    data = _json_arg(file)
    _emit_json(data)
    if not yes and not typer.confirm("Создать этот кейс в Zephyr?"):
        raise typer.Exit(code=1)
    with _service() as svc:
        z = _zephyr(svc, data.pop("project", None))
        res = _zephyr_call(lambda: z.create(name=data.pop("name"), steps=data.pop("steps", []), **data))
        console.print(f"Создан {res.get('key')}: {z.case_url(res.get('key', ''))}")


@zephyr_app.command("update")
def zephyr_update(key: str = typer.Argument(...), file: str = typer.Argument(..., help="JSON с полями, которые меняем; «-» — stdin."),
                  yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Поправить тест-кейс (ВНЕШНЯЯ запись)."""
    data = _json_arg(file)
    _emit_json(data)
    if not yes and not typer.confirm(f"Поправить {key}?"):
        raise typer.Exit(code=1)
    with _service() as svc:
        z = _zephyr(svc, require=False)
        _emit_json(_zephyr_call(lambda: z.update(key, steps=data.pop("steps", None), **data)))


@zephyr_app.command("link")
def zephyr_link(key: str = typer.Argument(...), issues: list[str] = typer.Argument(...),
                yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Привязать кейс к задачам (добавляет к уже привязанным; ВНЕШНЯЯ запись)."""
    if not yes and not typer.confirm(f"Привязать {key} к {', '.join(issues)}?"):
        raise typer.Exit(code=1)
    with _service() as svc:
        _emit_json(_zephyr_call(lambda: _zephyr(svc, require=False).link(key, issues)))


@zephyr_app.command("folder-create")
def zephyr_folder_create(path: str = typer.Argument(..., help="Путь папки, напр. /Чат/Вложения"),
                         project: Optional[str] = typer.Option(None, "--project", "-p"),
                         yes: bool = typer.Option(False, "--yes", "-y")) -> None:
    """Завести папку кейсов (ВНЕШНЯЯ запись)."""
    if not yes and not typer.confirm(f"Создать папку {path}?"):
        raise typer.Exit(code=1)
    with _service() as svc:
        _emit_json(_zephyr_call(lambda: _zephyr(svc, project).create_folder(path)))


# --------------------------------------------------------------------------- #
# update: проверить релиз и обновить jwu вместе с аддонами (core/update.py)
# --------------------------------------------------------------------------- #


@app.command("update")
def update_cmd(
    check_only: bool = typer.Option(False, "--check", help="Только проверить, есть ли новая версия."),
    yes: bool = typer.Option(False, "--yes", "-y", help="Не спрашивать подтверждение."),
    force: bool = typer.Option(False, "--force", help="Переставить, даже если новее нет."),
    notify_bot: bool = typer.Option(False, "--notify", help="Итог — в чаты ботов (так зовёт кнопка в боте)."),
    as_json: bool = typer.Option(False, "--json", help="Вывести JSON (с --check)."),
) -> None:
    """Обновить пакеты и демон. Для клиентских файлов отдельно вызовите jwu install --for КЛИЕНТ."""
    import html

    from ..core import update as upd

    try:
        inst = upd.current_install()
        if inst.from_folder:
            if check_only:
                if as_json:
                    _emit_json({"current": upd.__version__, "source": "local", "checked": False,
                                "latest": None, "newer": None, "url": "", "tag": "", "notes": ""})
                else:
                    console.print("Локальная установка. Проверка релизов пропущена.")
                return
            info = None
        else:
            inst.release_repo()
            info = upd.check()
    except upd.UpdateError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1)
    if check_only:
        if as_json:
            _emit_json(info)
            return
        if info["newer"]:
            console.print(f"Есть новая версия: [bold]{info['latest']}[/bold] (у тебя {info['current']}). "
                          f"Обновиться: jwu update")
            if info["notes"]:
                console.print(escape(upd._notes_short(info["notes"])))
        else:
            console.print(f"У тебя последняя версия: {info['current']} (релиз — {info['latest'] or 'нет'}).")
        return
    target = upd.Release(info["latest"], info["tag"], info["url"], info["notes"]) if info else None
    if info is None:
        console.print("Локальная установка. Переустановлю jwu из исходной папки.")
    elif not info["newer"] and not force:
        console.print(f"У тебя последняя версия: {info['current']}. Переставить всё равно — --force.")
        return
    try:
        steps = upd.plan(target, inst)
    except upd.UpdateError as exc:
        err.print(f"[red]{escape(str(exc))}[/red]")
        raise typer.Exit(code=1)
    console.print("Шаги:\n" + "\n".join("  " + escape(" ".join(c)) for c in steps))
    if not yes and not typer.confirm("Обновляем?", default=True):
        raise typer.Exit(code=1)
    store = _open_store() if notify_bot else None
    try:
        res = upd.run(target, inst=inst, log=lambda m: console.print(escape(m)))
    except upd.UpdateError as exc:
        err.print(f"[red]Обновление не удалось:[/red] {escape(str(exc))}")
        if store is not None:
            upd.announce(store, f"⚠️ Обновление jwu не удалось: {html.escape(str(exc))[:800]}")
        raise typer.Exit(code=1)
    done = f"jwu обновлён ({res['from']} → {target.version if target else 'из папки'})"
    console.print(f"[green]{done}.[/green] В сессиях агента переподключи jwu: /mcp")
    if store is not None:
        upd.announce(store, f"✅ {html.escape(done)}. В сессиях агента переподключи jwu (/mcp).")


# --------------------------------------------------------------------------- #
# Аддоны: вкл/выкл и подмешиваемые команды из установленных рядом пакетов (core/addons.py)
# --------------------------------------------------------------------------- #

addons_app = typer.Typer(help="Аддоны: какие установлены, включить / выключить.")
app.add_typer(addons_app, name="addons")

_ADDON_RESTART = "Чтобы применилось: перезапусти демон (jwu daemon install) и переподключи jwu в сессиях (/mcp)."


@addons_app.command("list")
def addons_list(as_json: bool = typer.Option(False, "--json", help="Вывести JSON.")) -> None:
    """Установленные аддоны: версия, состояние, от каких зависят, что не так."""
    from ..core import addons

    rows = addons.describe()
    if as_json:
        _emit_json([{k: v for k, v in r.items() if k != "after"} for r in rows])
        return
    if not rows:
        typer.echo("Аддонов не установлено.")
        return
    table = Table(show_lines=False)
    for col in ("Аддон", "Версия", "Состояние", "Требует", "Причина"):
        table.add_column(col)
    for r in rows:
        label = r["name"] + (" (обязательный)" if r.get("mandatory") else "")
        table.add_row(label, r["version"], addons.STATE_RU.get(r["state"], r["state"]),
                      ", ".join(r["requires"]) or "—", r["error"] or "")
    console.print(table)


def _known_addon(name: str):
    from ..core import addons

    addon = addons.get(name)
    if addon is None:
        known = ", ".join(a.name for a in addons.load()) or "нет"
        typer.echo(f"Аддон «{name}» не установлен. Установлены: {known}", err=True)
        raise typer.Exit(code=1)
    return addon


@addons_app.command("enable")
def addons_enable(name: str = typer.Argument(..., help="Имя аддона (jwu addons list).")) -> None:
    """Включить аддон (и проверить, что есть всё, что он требует)."""
    from ..core import addons

    _known_addon(name)
    addons.set_enabled(name, True)
    addon = next(a for a in addons.load(refresh=True) if a.name == name)
    if addon.active:
        typer.echo(f"Аддон {name} включён. {_ADDON_RESTART}")
    else:
        typer.echo(f"Аддон {name} включён, но не подключится: {addon.error}")


@addons_app.command("disable")
def addons_disable(name: str = typer.Argument(..., help="Имя аддона (jwu addons list)."),
                   force: bool = typer.Option(False, "--force", help="Выключить, даже если от него зависят другие.")) -> None:
    """Выключить аддон, не удаляя: jwu перестанет его загружать."""
    from ..core import addons

    _known_addon(name)
    if name == addons.CLAUDE_WORKERS:
        raise ClickException("claude-workers — обязательный встроенный аддон Jwu")
    deps = addons.dependents(name)
    if deps and not force:
        typer.echo(f"От {name} зависят: {', '.join(deps)} — они тоже отключатся. "
                   f"Если так и надо — повтори с --force.", err=True)
        raise typer.Exit(code=1)
    addons.set_enabled(name, False)
    addons.load(refresh=True)
    typer.echo(f"Аддон {name} выключен{' (вместе с ним не подключатся: ' + ', '.join(deps) + ')' if deps else ''}. "
               f"{_ADDON_RESTART}")


def _load_addon_cli() -> None:
    """Команды аддонов. Аддон, чьи команды typer не может собрать, отключается целиком —
    сломанный аддон не должен ронять весь jwu (ошибка видна в `jwu doctor`)."""
    from typer.main import get_command

    from ..core import addons

    for addon in addons.registration_order():
        if not addon.has("register_cli"):
            continue
        probe = typer.Typer()
        addon.call("register_cli", probe)
        if not addon.active:
            continue
        try:
            get_command(probe)   # собрать заранее: тут вылезают кривые аннотации и пр.
        except Exception as exc:  # noqa: BLE001
            addon.registration_failed(f"команды CLI не собрались: {type(exc).__name__}: {exc}")
            continue
        app.registered_commands.extend(probe.registered_commands)
        app.registered_groups.extend(probe.registered_groups)


if not (sys.argv[1:2] == ["install"] and "--core-only" in sys.argv[2:]):
    _load_addon_cli()


if __name__ == "__main__":  # pragma: no cover
    app()
