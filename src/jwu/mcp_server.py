"""MCP-сервер jwu: инструменты поверх сервисного слоя.

Даёт MCP-клиентам структурный доступ к тем же данным/действиям, что и CLI
(`jwu task/pr/job/...`), но без похода через shell: типизированные вызовы, JSON-ответы
и — главное — ПЕРЕИСПОЛЬЗУЕМАЯ сессия. Сервис создаётся лениво и живёт на процесс,
поэтому вход в Jira/Support (в т.ч. сессионный за гейтом) выполняется один раз.

Read: workspaces, workspace_current, workspace_paths, workspace_suggest, rules, tasks, task, changes,
prs, pr, builds, build, attachments, jobs, features, worklogs, task_branches, issue_create_meta,
issue_similar, issue_transitions, auth_refresh. Write: workspace_create, workspace_add_path, workspace_remove_path,
workspace_tag, workspace_use, rule_add, rule_edit, rule_rm, note, worklog, comment, issue_create,
issue_link, issue_transition, issue_attach, job_start, job_add,
job_link, job_status, feature_add, feature_status, feature_edit, feature_rm, plan_create, plan_edit,
plan_step_add, plan_step, plan_progress (планы; чтение — plan, plan_now, plan_next). Почти все записи — локальные (память работ/заметок/фич); ВНЕШНЯЯ запись
у `jwu_worklog` (таймтрекер), `jwu_comment` (комментарий — в Support его читает КЛИЕНТ),
`jwu_issue_create`, `jwu_issue_link`, `jwu_issue_transition`, `jwu_issue_attach`,
`jwu_pr_task_add` и `jwu_pr_task_done` (задачи на комментах PR в Bitbucket),
`jwu_pr_comment` (комментарий/ответ в PR), `jwu_pr_review` (мой статус ревью) и
`jwu_pr_create` (создание PR) — вызывать только по явному подтверждению пользователя. У пишущих инструментов с
`dry_run` порядок обязателен: сначала превью, показать его пользователю, потом запись.

Определи воркспейс через `jwu_resolve_workspace` по фактической папке чата.
Передавай `workspace=` там, где инструмент принимает этот параметр.
Сервисы кэшируются по воркспейсам, поэтому логин в
Jira/Support всё так же выполняется один раз на воркспейс.

Соединения живут вместе с процессом: протухшую СЕССИЮ Jira клиент переустанавливает
сам (см. JiraClient._send), а сменившиеся креды подхватываются только через
`jwu_auth_refresh` — после 401 зови его и повторяй вызов.

Транспорт — stdio. Инструменты объявлены async:
общие клиенты и SQLite-соединения используются только в потоке event-loop.
Перепривязка и локальное слияние выполняются в отдельных потоках со своими Store.
"""

from __future__ import annotations

import asyncio
import atexit
import functools
import inspect
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import TYPE_CHECKING, Literal, Optional

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from importlib.metadata import PackageNotFoundError, version as _pkg_version

from . import __version__
from . import addon_api
from .core import codemode, gitinfo, handoff
from .core import workspaces as ws_mod
from .core import local_ops
from .core.config import db_path
from .core.maintenance import ensure_db_available
from .core.models import (
    JOB_RECORD_KINDS, JOB_STATUSES, LOCAL_FEATURE_STATUSES, WORKSPACE_RULE_KINDS,
    Workspace, job_brief,
)
from .core.service import Service
if TYPE_CHECKING:
    from .core.store import Store

# Допустимые статусы работы (как в CLI `jwu job status`).

mcp = FastMCP("jwu", instructions=(
    "При продолжении начни с jwu_job_inspect(workspace, job_id). Для защищённых записей "
    "назначенной работы передавай исходный lifecycle_token до согласования. При неожиданной смене "
    "исполнителя или снимка сверь состояние, не подменяй токен свежим. "
    "В сообщениях, вопросах и сводках всех агентов используй «План: <точное название> N/M» "
    "из plan_label. Для названия шага бери step_title: в нём раскрыты ссылки на другие планы. "
    "N — позиция текущего основного шага, M — число основных шагов без отменённых. "
    "Подшаг наследует позицию родителя. Ниже при необходимости название шага. "
    "Без текущего шага — только название. Ключи планов оставляй в технических вызовах. "
    "Когда нужен ответ пользователя, используй доступное интерактивное меню клиента "
    "(в OpenCode — question). Если меню недоступно, задай вопрос текстом. Получи явное подтверждение "
    "перед записью наружу, коммитом или пушем. Предложи выбор следующего шага после разбора: «разобрался — "
    "делаем по плану, от какой базы, или иначе?». Варианты — 2–4 конкретных действия, рекомендуемый "
    "первым; так же — «закрыть работу?», только если решения ещё нет. "
    "Прямое поручение на локальные действия Jwu выполняй без повторных вопросов. "
    "Если поручены закрытие, уборка и архивирование, выполни их по порядку. Перед удалением выйди из копии. "
    "При закрытии зафиксируй порученные этапы request_cleanup и request_archive. "
    "При отмене сразу останови этап и запиши decision. Сверяй completion, перед архивом — archive_ready. "
    "По поручению продолжить здесь прими работу через jwu_job_reopen с assign_current=true, без формы и терминала. "
    "Для done это меняет только исполнителя уборки. Штатную уборку текущий чат ведёт сам через jwu_closed_cleanup_step без субагентов. "
    "При полной уборке после сверки реестра примени auto с expected_scope из cleanup_scope и dry_run=false. "
    "Если вернулся review, сам сверь потери и выполни точный follow в пределах поручения. "
    "Если штатная уборка встала, передай весь остаток jwu-job-cleaner до завершения. "
    "Текущий чат применяет его план через follow и next. Не вызывай помощника после успешных шагов. "
    "При новом препятствии продолжай с тем же помощником. "
    "Без промежуточных отчётов: один итог или конкретный блокер. Архивируй только после complete=true и сверки. "
    "Обычные команды Git — через jwu_git с исходными аргументами из проверенной копии. "
    "Для связанного PR используй jwu_git_push с job_id, pr_id и точным превью или jwu_git_commit_push "
    "после совместного превью и выбора «Закоммитить и запушить». Согласие на коммит не разрешает пуш. "
    "Для ресурсов работы используй штатные операции Jwu с проверкой привязки и потерь. "
    "Тесты, сборки и прочие долгие прогоны — "
    "в фоне с таймаутом и под наблюдением: 5 минут без нового вывода — зависание, останови и разбери. "
    + (
        "Используй только инструменты, доступные в каталоге харнесса. Для общего процесса "
        "определи воркспейс через jwu_resolve_workspace по фактической папке чата."
        if os.environ.get("JWU_MCP_SHARED") == "1"
        else "Если jwu_query и jwu_query_help доступны в каталоге харнесса, "
             "можно использовать их для объединения чтений и сокращения вывода."
    )))

_mcp_tool = mcp.tool
_resolved = ContextVar("resolved_workspace", default=None)
_query_workspace = ContextVar("query_workspace", default=None)
_read_services = ContextVar("read_services", default=None)
_query_tools = {method.tool for method in codemode.API}
_REMOTE_READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)

_SNAPSHOT_TOOLS = {
    "jwu_pr_head", "jwu_pr_reviewers_preview", "jwu_pr_create_preview", "jwu_pr_comment_preview",
    "jwu_confluence_create_preview", "jwu_confluence_update_preview",
    "jwu_comment_preview", "jwu_issue_create_preview", "jwu_issue_attach_preview",
    "jwu_cleanup_instructions",
    "jwu_job_inspect",
    "jwu_jobs", "jwu_plan", "jwu_plan_now", "jwu_plan_next", "jwu_disk", "jwu_workspace_delete_preview",
    "jwu_features", "jwu_changes", "jwu_mentions", "jwu_notes", "jwu_context", "jwu_job_resources",
    "jwu_worker_list", "jwu_review_misses", "jwu_voice_profile", "jwu_voice_profile_read",
    "jwu_voice_examples", "jwu_job_reviewer",
    "jwu_rules", "jwu_project_rules", "jwu_guides", "jwu_guide",
    "jwu_workspaces", "jwu_workspace_current", "jwu_resolve_workspace", "jwu_query",
    "jwu_sweep", "jwu_sweep_preview", "jwu_job_reconcile_preview", "jwu_git_patches_preview",
    "jwu_workspace_paths", "jwu_branches", "jwu_ssh_servers", "jwu_thresholds",
    "jwu_job_handoff_preview", "jwu_pr_review_history_cached",
}


def _snapshot_call(fn, args, kwargs):
    name = fn.__name__
    if name in _SNAPSHOT_TOOLS:
        return True
    supplied = inspect.signature(fn).bind(*args, **kwargs).arguments
    if name == "jwu_job_reconcile":
        return supplied.get("dry_run", True)
    if name == "jwu_plan_step":
        return all(k in ("step", "workspace", "force", "expected_scope") or v is None for k, v in supplied.items())
    if name == "jwu_pr_review_history":
        return not supplied.get("fetch_comments")
    if name in _query_tools:
        if any(supplied.get(key) for key in ("save", "download", "fetch_comments", "prepare_directory")):
            return False
        with _snapshot(supplied.get("workspace")) as (_, ws):
            _resolved.set(ws)
        return True
    return False


@contextmanager
def _snapshot(workspace):
    query = _query_workspace.get()
    with local_ops.read_workspace(db_path(), workspace, exact=os.environ.get("JWU_MCP_SHARED") == "1",
                                  expected_id=query.id if query else None) as pair:
        _resolved.set(pair[1])
        yield pair


def _settled_tool(*args, **kwargs):
    """The operation owns its transaction. Client hints never grant permissions."""
    annotation = kwargs.get("annotations")
    register = _mcp_tool(*args, **kwargs)

    def wrap(fn):
        signature = inspect.signature(fn)
        @functools.wraps(fn)
        async def tool(*a, **kw):
            ok = False
            started = time.monotonic()
            result = None
            token = _resolved.set(None)
            readers = None
            try:
                with local_ops.operation(), addon_api._request(_store_only, _session_name):
                    snapshot = _snapshot_call(fn, a, kw)
                    if os.environ.get("JWU_MCP_SHARED") == "1":
                        _shared_mcp_check(fn, a, kw, snapshot=snapshot)
                    if (snapshot and fn.__name__ in _query_tools and fn.__name__ not in _SNAPSHOT_TOOLS
                            and _read_services.get() is None):
                        readers = _read_services.set(_cached_readers)
                    if "lifecycle_token" in signature.parameters:
                        from .core.job_access import actor

                        generation = signature.bind(*a, **kw).arguments.get("lifecycle_token", "")
                        with actor(_executor_session(), generation):
                            result = await fn(*a, **kw)
                    else:
                        result = await fn(*a, **kw)
                ok = True
                return result
            finally:
                if readers is not None:
                    _read_services.reset(readers)
                # Подсказки ядра не отключают измерения. У аддонов сохраняем прежний режим.
                if fn.__name__ != "jwu_workspace_delete_preview" and (
                    fn.__module__ == __name__ or not getattr(annotation, "readOnlyHint", False)
                ):
                    _measure(fn.__name__, kw, result, ok, started)
                _resolved.reset(token)

        return register(tool)

    return wrap


def _shared_mcp_check(fn, args, kwargs, *, snapshot=False):
    """Safety checks for clients sharing one server across workspaces and chats."""
    import inspect

    params = inspect.signature(fn).bind(*args, **kwargs)
    params.apply_defaults()
    k = params.arguments
    name = fn.__name__
    installation_rules = (
        (name == "jwu_project_rules" and k.get("global_only"))
        or (name in ("jwu_rule_add", "jwu_rule_edit", "jwu_rule_rm") and k.get("global_"))
    )
    if snapshot:
        # Проверка активности и точного slug остаётся на соединении снимка.
        if "workspace" in k and not k.get("workspace") and not installation_rules:
            raise ValueError("Укажите точный slug активного воркспейса")
    elif name != "jwu_workspace_create" and "workspace" in k and not installation_rules:
        ws = local_ops.by_slug(_registry(), k["workspace"] or "")
        if ws is None or ws.archived:
            raise ValueError("Укажите точный slug активного воркспейса")
        _resolved.set(ws)
    if name.startswith("jwu_git_") and "path" in k:
        by_job = name == "jwu_git_push" and k.get("job_id") and not k["path"]
        if not by_job and not Path(k["path"] or "").is_absolute():
            raise ValueError("Нужен абсолютный путь к репозиторию")
    if name == "jwu_git_commit" and (not k["files"] or (
            not k["dry_run"] and (not k["user_approved"] or not k["expected_plan"]))):
        raise ValueError("Для превью нужны файлы, для коммита — подтверждение и expected_plan")
    if name == "jwu_git_push" and (k["force"] or not (k["dry_run"] or k["user_approved"])):
        raise ValueError("Нужно превью и согласие на обычный push без force")
    if name == "jwu_git_commit_push" and not k["dry_run"] and (
        not k["expected_plan"] or k["approval"] != "commit_and_push"
    ):
        raise ValueError("Нужен подтверждённый общий план commit + push")
    if name == "jwu_git_worktree_remove" and (
        not k["job_id"] or not k["resource_id"] or k["delete_branch"]
        or (k["user_approved"] and not k["preview_token"])
    ):
        raise ValueError("Нужны job_id, resource_id, delete_branch=false и точное превью для удаления")
    if name == "jwu_job_close" and k["cleanup"]:
        raise ValueError("Уборка ресурсов подтверждается отдельно; закройте работу с cleanup=false")
    if name in ("jwu_todo", "jwu_todo_refresh", "jwu_todo_take", "jwu_duty_question_take",
                "jwu_reportbot_draft", "jwu_reportbot_send") and _request_session_name() is None:
        raise ValueError("Для общего MCP нужны метаданные чата")


def _measure(name: str, kwargs: dict, result, ok: bool, started: float) -> None:
    """Метрика вызова (core.toolstats): без аргументов и содержимого — имя, размер, время."""
    try:
        from .core import toolstats

        if not toolstats.enabled() or _query_workspace.get() is not None:
            return
        chars = len(json.dumps(result, ensure_ascii=False, default=str)) if result is not None else None
        ws = (result.get("workspace") if isinstance(result, dict) else "") or kwargs.get("workspace") or ""
        inner = result.get("calls") if name == "jwu_query" and isinstance(result, dict) else None
        inner_calls = len(inner) if isinstance(inner, list) else None
        raw_chars = None
        if inner_calls is not None and all(isinstance(c, dict) and type(c.get("chars")) is int for c in inner):
            raw_chars = sum(c["chars"] for c in inner)
        resolved = _resolved.get()
        toolstats.record(name, session=_request_session_name() or "", workspace=str(ws),
                         workspace_id=resolved.id if resolved and resolved.slug == ws else None,
                         database=toolstats.database_identity(db_path()),
                         ms=int((time.monotonic() - started) * 1000), chars=chars, ok=ok,
                         inner_calls=inner_calls, raw_chars=raw_chars)
        toolstats.start_flusher(db_path)
    except Exception:  # noqa: BLE001 — метрика не должна мешать инструменту
        pass


mcp.tool = _settled_tool

# Ленивые кэши ПО воркспейсам — тут и живёт переиспользуемая сессия/соединения.
_full: dict[int, Service] = {}    # полный сервис (Jira/Support + Bitbucket + Jenkins)
_builds: dict[int, Service] = {}  # лёгкий сервис для сборок (Bitbucket + Jenkins, без Jira)
_cached_readers: dict[tuple, Service] = {}
_stores: dict[int, Store] = {}    # только память (работы/заметки/фичи), без сети
_base_store: Store | None = None  # без скоупа: нужен, чтобы вообще найти воркспейс


def _ensure_db() -> None:
    ensure_db_available(db_path())


def _registry() -> Store:
    """Store без скоупа — реестр воркспейсов (по нему же идёт резолв)."""
    global _base_store
    if _base_store is None:
        _ensure_db()
        _base_store = local_ops.open_database(db_path())
    return _base_store


def _resolve(workspace: Optional[str] = None) -> Workspace:
    """Воркспейс вызова: явный параметр → JWU_WORKSPACE → папка процесса → активный."""
    current = _resolved.get() or _query_workspace.get()
    if current is not None and (not workspace or current.slug == workspace):
        return current
    store = _registry()
    ws_mod.migrate_legacy_config(store)  # однократный доезд старого конфига, как в CLI
    return ws_mod.resolve_workspace(store, explicit=workspace)


def _full_svc(workspace: Optional[str] = None) -> Service:
    """Полный сервис воркспейса с логином в Jira/Support (создаётся один раз на воркспейс)."""
    ws = _resolve(workspace)
    if _resolved.get() and not db_path().exists():
        raise ValueError("Сначала настройте интеграции воркспейса")
    if _read_services.get() is not None:
        return _read_service(ws, Service.for_workspace)
    svc = _full.get(ws.id)
    if svc is None:
        svc = _full[ws.id] = Service.for_workspace(ws)
    return svc


def _builds_svc(workspace: Optional[str] = None) -> Service:
    """Сервис для сборок: Bitbucket + Jenkins, без зависимости от Jira (как CLI build/builds)."""
    ws = _resolve(workspace)
    if _resolved.get() and not db_path().exists():
        raise ValueError("Сначала настройте интеграции воркспейса")
    if _read_services.get() is not None:
        return _read_service(ws, Service.builds_for_workspace)
    svc = _builds.get(ws.id)
    if svc is None:
        svc = _builds[ws.id] = Service.builds_for_workspace(ws)
    return svc


def _read_service(ws, factory):
    services = _read_services.get()
    key = (db_path(), ws.id, factory)
    if key not in services:
        services[key] = factory(ws, read_only=True)
    return services[key]


def _store_only(workspace: Optional[str] = None) -> Store:
    """Только локальная память воркспейса — без сети и токенов (как CLI `jobs`)."""
    ws = _resolve(workspace)
    store = _stores.get(ws.id)
    if store is None:
        store = _stores[ws.id] = local_ops.open_database(db_path(), ws.id)
    return store


def _job_write_store(workspace: Optional[str]) -> Store:
    """Shared MCP processes cannot infer the caller's workspace from their cwd."""
    if not workspace or not workspace.strip():
        raise ValueError("Для записи работы нужен явный workspace (slug)")
    ws = _resolve(workspace)
    if ws.slug != workspace:
        raise ValueError("Укажите точный slug в workspace")
    return _store_only(workspace)


def _version() -> str:
    """Версия ИСПОЛНЯЕМОГО кода — из ``jwu.__version__``, а не из метаданных пакета.

    Метаданные при editable-установке остаются от момента установки и врут: сервер
    может крутить свежий код, отчитываясь старой версией (и наоборот). Сервер живёт
    долго, поэтому расхождение с установленной версией — главный признак того, что
    сессию пора перезапустить.
    """
    return __version__


def _installed_version() -> str:
    """Версия по метаданным пакета — для контраста с версией кода."""
    try:
        return _pkg_version("jwu")
    except PackageNotFoundError:  # запуск из исходников
        return "dev"


def _version_warning() -> Optional[str]:
    """Сервер живёт на старом коде, а пакет уже обновлён: пора перезапустить сессию.

    Метаданные читаются с диска при каждом вызове, `__version__` — из памяти процесса.
    После обновления пакета работающий процесс сохраняет прежний код до перезапуска.
    """
    running, installed = _version(), _installed_version()
    if installed in ("dev", running):
        return None
    return (f"MCP-сервер jwu работает на версии {running}, а установлена {installed}: "
            "перезапусти MCP-сервер jwu, чтобы загрузить новые инструменты.")


def _with_version(payload: dict) -> dict:
    warning = _version_warning()
    if warning:
        payload["version_warning"] = warning
    return payload


def _job_summary(job) -> dict:
    """Работа без журнала: id, статус, заголовок, когда обновлена, последняя запись."""
    last = job.records[-1] if job.records else None
    return {
        "id": job.id, "status": job.status, "title": job.title, "task_key": job.task_key,
        "updated_at": job.updated_at, "records": len(job.records),
        "last_record": ({"kind": last.kind, "text": last.text[:300], "ts": last.ts,
                         "branch": last.branch, "commit": last.commit} if last else None),
    }


def _stamp(payload: dict, workspace: Workspace) -> dict:
    """Пометить ответ воркспейсом: запись не должна молча уехать не в тот контур."""
    payload["workspace"] = workspace.slug
    return payload


def _require_jira(svc: Service) -> Service:
    """Проверить, что у контура есть трекер задач (Jira или GitHub Issues)."""
    if svc.tasks_client is None:
        slug = svc.workspace.slug if svc.workspace else "?"
        raise ValueError(
            f"В воркспейсе «{slug}» нет провайдера задач (контур локальный). "
            f"Используй jwu_features / jwu_jobs, либо выбери провайдера: "
            f"jwu_workspace_provider(provider=\"jira\"|\"github\")"
        )
    return svc


@atexit.register
def _cleanup() -> None:
    from .core import toolstats

    toolstats.flush_now(db_path)   # метрики последней минуты
    for svc in list(_full.values()) + list(_builds.values()) + list(_cached_readers.values()):
        try:
            svc.close()
        except Exception:  # noqa: BLE001 — гасим на завершении процесса
            pass
    for store in list(_stores.values()) + ([_base_store] if _base_store else []):
        try:
            local_ops.close(store)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# Инструменты (read-only)
# --------------------------------------------------------------------------- #


def _workspace_payload(store: Store, ws: Workspace, *, with_context: bool = True) -> dict:
    """Карточка воркспейса. ``with_context=False`` — без правил и папок: в списке ВСЕХ
    контуров они лишние (на вопрос «какие есть воркспейсы» не должны приезжать правила
    каждого проекта), там хватает счётчиков."""
    local_ops.select_workspace(store, ws.id)
    payload = {
        **local_ops.workspace_summary(store, ws),
        "features": len(local_ops.features(store)),
        "rules": len(local_ops.rules(store)),
    }
    if with_context:
        # Контекст проекта одним куском: папки с тегами (где что лежит) и правила
        # текстом (как тут принято). Общие правила целиком, у остальных — только
        # заголовки; полный текст правил своего репозитория — jwu_rules(tag=…).
        payload.update(local_ops.context(store))
    return payload


@mcp.tool()
async def jwu_workspaces() -> list[dict]:
    """Все воркспейсы jwu: slug, подключённые интеграции, папки и счётчики.

    Воркспейс — контур работы: свои папки, свои интеграции и свои локальные данные.
    """
    with local_ops.read_database(db_path()) as store:
        return [_workspace_payload(store, ws, with_context=False) for ws in local_ops.contexts(store)]


@mcp.tool()
async def jwu_workspace_current() -> dict:
    """Какой воркспейс сейчас активен и ПОЧЕМУ (source: explicit|env|cwd|active|only).

    Вызывай первым, когда неясен контекст: по `provider` видно, откуда берутся задачи и
    PR. `jira`/`github` — работают jwu_task/jwu_prs/jwu_build (у GitHub ключ задачи
    выглядит как `repo#42`, таймтрекера нет). `local` — внешних задач нет, работай с
    фичами (jwu_features) и работами (jwu_jobs).
    """
    with local_ops.read_database(db_path()) as store:
        try:
            res = ws_mod.resolve(store)
        except ws_mod.WorkspaceNotSelected as exc:
            return {"workspace": None, "error": str(exc), "cwd": str(Path.cwd())}
        payload = _workspace_payload(store, res.workspace)
    payload.update({"source": res.source, "matched_path": res.matched_path,
                    "cwd": str(Path.cwd()), "jwu_version": _version(),
                    "installed_version": _installed_version()})
    return _with_version(payload)


@mcp.tool()
async def jwu_version() -> dict:
    """Версия кода, на котором работает MCP-сервер, и версия установленного пакета.

    Если версии расходятся, перезапусти MCP-сервер jwu
    (`version_warning` говорит то же самое). Без сети.
    """
    return _with_version({"running": _version(), "installed": _installed_version()})


@mcp.tool()
async def jwu_features(
    status: Optional[str] = None,
    workspace: Optional[str] = None,
) -> list[dict]:
    """Локальные фичи воркспейса — мини-трекер для контуров без Jira.

    Фича играет роль карточки задачи: её ключ (напр. HOMEJWU-1) служит якорем работы
    и префиксом ветки/коммита. status — open | in_progress | review | done | cancelled.
    """
    if status is not None and status not in LOCAL_FEATURE_STATUSES:
        raise ValueError(f"Недопустимый статус {status!r}. "
                         f"Допустимо: {', '.join(LOCAL_FEATURE_STATUSES)}")
    with _snapshot(workspace) as (store, _):
        return [f.model_dump() for f in local_ops.features(store, status=status)]


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_tasks(
    view: str = "mine",
    jql: Optional[str] = None,
    workspace: Optional[str] = None,
    offset: Optional[int] = None,
    limit: Optional[int] = None,
) -> list[dict] | dict:
    """Список задач Jira по вью или произвольному JQL — то же, что `jwu tasks`.

    ХОДИТ В СЕТЬ (в отличие от jwu_jobs/jwu_changes, которые читают память).
    view: mine — задачи на мне. jql перекрывает view.
    Jira: offset (с 0) или limit (по умолчанию 50) — одна страница кратких задач.
    Передай next как следующий offset, пока next не null. Для mentions total и
    next относятся к кандидатам до фильтра, даже если items пуст. Без параметров — весь список.

    Про упоминания: `view="mentions"` идёт по СТАРОМУ пути (JQL + дотягивание карточки
    каждого кандидата) и отдаёт ЗАДАЧИ, а не записи упоминаний. Сами упоминания —
    отдельная сущность, она копится при синке и видна на вкладке «Упоминания» дашборда.
    """
    svc = _require_jira(_full_svc(workspace))
    if offset is not None or limit is not None:
        return svc.tasks(view, jql=jql, offset=offset, limit=limit)
    return [i.task_payload() for i in svc.tasks(view, jql=jql)]


@mcp.tool()
async def jwu_changes(workspace: Optional[str] = None) -> list[dict]:
    """Накопленные изменения с прошлого синка — то же, что `jwu changes`. Без сети.

    Дельты копятся, пока их не закроют явно (в дашборде — `c` / `C`): новые комментарии,
    смена статуса, новые PR и коммиты, апрувы, merge-конфликты, исчезновение из выборки.
    Полезно как быстрый ответ на «что поменялось, пока меня не было».
    """
    with _snapshot(workspace) as (store, _):
        return [d.model_dump() for d in local_ops.changes(store)]


@mcp.tool()
async def jwu_day_context(brief: bool = True, as_json: bool = False,
                          workspace: Optional[str] = None) -> dict:
    """Контекст дневного анализа — то же, что `jwu action day-analyze`, но без shell:
    фулл-синк, затем markdown с промптом, дельтами, разделом «Застряло», задачами, PR
    (с состоянием, сборкой, задачами на комментах, status-заметками) и упоминаниями.

    brief=True — только требующее действия (рекомендуется). as_json=True — вдобавок
    структурированный `data`. Требует трекер задач в контуре. Синк занимает до минуты.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core import daycontext

    svc = _require_jira(_full_svc(workspace))
    ctx = svc.collect_day_context(brief=brief)
    payload: dict = {"brief": brief, "markdown": daycontext.render_day_context_md(ctx)}
    if as_json:
        payload["data"] = daycontext.day_context_json(ctx)
    return payload


@mcp.tool()
async def jwu_mentions(unseen: bool = False, limit: int = 50, workspace: Optional[str] = None) -> list[dict]:
    """Упоминания меня (из памяти, без сети): автор, текст, дата, seen. source=tracker — в
    комментарии задачи (task_key — задача); иначе — в чате (source — его имя, place — комната,
    url — ссылка на сообщение). unseen=True — только непрочитанные.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    with _snapshot(workspace) as (store, _):
        items = local_ops.mentions(store, unseen=unseen, limit=limit)
    return [m.model_dump() for m in items[:limit]]


@mcp.tool()
async def jwu_mentions_seen(ids: Optional[list[int]] = None, workspace: Optional[str] = None) -> dict:
    """Пометить упоминания прочитанными (локальная запись): перечисленные ids или все
    (ids=None). Зови, когда пользователь разобрал упоминания в сводке.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    store = _store_only(workspace)
    local_ops.mark_seen(store, None if ids is None else list(ids))
    return _stamp({"ok": True, "ids": ids}, _resolve(workspace))


@mcp.tool()
async def jwu_mentions_archive(older_than_days: int = 30, include_unseen: bool = False,
                               workspace: Optional[str] = None) -> dict:
    """Удалить из памяти упоминания старше N дней (локальная запись; по умолчанию только
    прочитанные).

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    store = _store_only(workspace)
    n = local_ops.archive_mentions(store, older_than_days=older_than_days, seen_only=not include_unseen)
    return _stamp({"removed": n}, _resolve(workspace))


@mcp.tool()
async def jwu_thresholds(workspace: Optional[str] = None) -> dict:
    """Пороги «давно» контура (дни): stale_pr_days, approval_wait_days, review_wait_days,
    testing_days, mention_days. По ним day-analyze считает раздел «Застряло». Менять —
    `jwu workspace thresholds --stale-pr N …`.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core import thresholds as th_mod

    with _snapshot(workspace) as (store, ws):
        return th_mod.load(store, ws.id).as_dict()


@mcp.tool()
async def jwu_review_queue(
    include_approved: bool = False,
    include_needs_work: bool = False,
    prs: Optional[list[int]] = None,
    repos: Optional[list[str]] = None,
    workspace: Optional[str] = None,
    prepare_directory: bool = False,
) -> dict:
    """Очередь ревью для скилла jwu-review-queue: PR на моём ревью без тех, где мой статус
    уже APPROVED (include_approved=True — с ними), с фильтром по номерам `prs` и
    репозиториям `repos`. Ничего не пишет наружу.

    По каждому PR: project/repo/target, ключ задачи, мой статус, `reviewer_agent`
    (ревьювер репозитория из настроек, иначе reviewer-jwu-sample), файлы разделов
    `review_file` (вывод ревьювера) и `facts_file` (вывод фильтра). `dir`/`summary` —
    каталог сводки в данных jwu (создаётся только с prepare_directory=True), `filter_agent` — агент фильтра
    замечаний, `skipped` — пропущенные PR с причиной.

    `needs_work` — PR, где мой статус уже NEEDS_WORK: в очередь сами не идут, их надо
    отдельно спросить у пользователя («проверять ли?»). У каждого — те же поля, что в
    очереди, плюс `my_review_at`, `new_commits` (коммитов после моего ревью; 0 — автор
    ещё не правил), `last_commit_at` (epoch ms). Выбранные пользователем добавь в очередь
    как есть. include_needs_work=True или явные `prs` — сразу в очередь, без вопроса.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core import reviewq

    ws = _resolve(workspace)
    svc = _full_svc(workspace)
    result = reviewq.queue(svc, ws, include_approved=include_approved, include_needs_work=include_needs_work,
                           ids=prs, repos=repos, prepare_directory=prepare_directory)
    return _stamp(result, ws)


@mcp.tool()
async def jwu_voice_profile(workspace: Optional[str] = None) -> dict:
    """Голос пользователя: какой субагент пишет внешние тексты от его имени, профиль стиля
    (markdown, правится пользователем) и сводка корпуса его реальных текстов.

    `analysis` — раздел «Анализ корпуса» в профиле: есть ли, когда сделан, по каким
    каналам (`channels`), устарел ли (`stale`). Пишут по профилю; примеры корпуса нужны,
    только если канала нет в анализе или пользователь сказал «не похоже на меня».

    Агент редактирует готовый полный черновик. При отсутствии файла возвращается
    нейтральный шаблон без записи на диск. Без сети.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core import voice as voice_mod

    with _snapshot(workspace) as (store, ws):
        return _stamp({"agent": voice_mod.agent_name(store, ws.id),
                       "profile_path": str(voice_mod.profile_path(ws.slug)),
                       "profile_md": voice_mod.read_profile(ws.slug),
                       "corpus": voice_mod.corpus_stats(ws.slug),
                       "analysis": voice_mod.analysis_info(ws.slug)}, ws)


@mcp.tool()
async def jwu_voice_analysis_save(markdown: str, channels: list[str],
                                  workspace: Optional[str] = None) -> dict:
    """Сохранить раздел «Анализ корпуса» в профиль голоса (заменяет прежний, ручные правки
    профиля не трогает). Локальная запись — ТОЛЬКО после того, как пользователь увидел
    анализ и сказал «да» (скилл jwu-voice-profile). channels — каналы, которые анализ
    покрывает (pr_comment, jira_comment, commit …).
    """
    from .core import voice as voice_mod

    ws = _resolve(workspace)
    path = voice_mod.save_analysis(ws.slug, markdown, channels=channels)
    return _stamp({"ok": True, "profile_path": str(path), "analysis": voice_mod.analysis_info(ws.slug)}, ws)


@mcp.tool()
async def jwu_voice_examples(channel: str, audience: Optional[str] = None, limit: int = 8,
                             workspace: Optional[str] = None) -> dict:
    """Примеры реальных текстов пользователя для канала — few-shot для агента голоса.

    channel — pr_comment | pr_reply | pr_review_body | pr_task | pr_description |
    jira_comment | support_client | task | qa_note | commit | message | chat. audience — colleague |
    qa | analyst | client. Если в канале мало текстов, добираются соседние по жанру.
    Без сети; пустой корпус собирает `jwu voice collect` (или jwu_voice_collect).
    """
    from .core import voice as voice_mod

    with _snapshot(workspace) as (_, ws):
        return _stamp({"channel": channel,
                       "examples": voice_mod.examples(ws.slug, channel, audience=audience, limit=limit)}, ws)


@mcp.tool()
async def jwu_voice_feedback(channel: str, verdict: str, before: str, after: str = "",
                             reason: str = "", audience: str = "",
                             workspace: Optional[str] = None) -> dict:
    """Дописать в профиль голоса пару «было → стало» (verdict=edited), «отклонено, почему»
    (rejected) или удачный пример (accepted). Локальная запись — но ТОЛЬКО после того, как
    пользователь согласился записать эту правку в профиль.
    """
    from .core import voice as voice_mod

    ws = _resolve(workspace)
    path = voice_mod.add_feedback(ws.slug, channel=channel, verdict=verdict, before=before,
                                  after=after, reason=reason, audience=audience)
    return _stamp({"ok": True, "profile_path": str(path)}, ws)


@mcp.tool()
async def jwu_voice_collect(days: int = 180, workspace: Optional[str] = None) -> dict:
    """Собрать/обновить корпус голоса: мои комменты и описания в PR, мои комменты в
    Jira/Support, мои коммиты за `days` дней. Внешние системы только ЧИТАЮТСЯ; пишется
    локальный файл корпуса. Долго (десятки запросов) — звать по просьбе пользователя.
    Переписку с ассистентом в корпус не класть никогда.
    """
    from .core import voice as voice_mod

    ws = _resolve(workspace)
    svc = _full_svc(workspace)
    report = voice_mod.collect(svc, ws.slug, [p.path for p in ws.paths], days=days)
    return _stamp({"added": report.added, "total": report.total, "by_source": report.by_source,
                   "errors": report.errors[:20]}, ws)


@mcp.tool()
async def jwu_ssh_servers(workspace: Optional[str] = None) -> dict:
    """SSH-стенды воркспейса без секретов. Для логов и статуса используй jwu_ssh.

    access перечисляет действия и точные цели, настроенные пользователем через
    jwu ssh policy. Для остальных действует default_access. Секреты пользователь
    вводит в CLI. Поля mcp_server и tools_prefix описывают прежнюю интеграцию ssh-mcp.
    """
    from .core import ssh as ssh_mod

    with _snapshot(workspace) as (store, ws):
        return _stamp(ssh_mod.describe(store, ws.id, ws.slug), ws)


@mcp.tool()
async def jwu_ssh(server: str, action: Literal["logs", "status"], kind: Literal["systemd", "docker"],
                  target: str, lines: Optional[int] = None, user_approved: bool = False,
                  grant_id: Optional[int] = None, workspace: Optional[str] = None) -> dict:
    """Посмотреть логи или статус конкретного systemd-юнита или Docker-контейнера на SSH-стенде.

    Имена стендов и разрешённые цели — jwu_ssh_servers. Для logs параметр lines от 1 до 1000
    (по умолчанию 100). При blocked=ask покажи команду пользователю и после его «да»
    повтори вызов с user_approved=True. При blocked=grant и status=requested попроси пользователя
    выполнить jwu -W <workspace> ssh grant <grant_id>, затем повтори тот же вызов с grant_id.
    denied, expired и used завершают запрос. blocked=deny запрещает действие.
    Стенд должен быть в воркспейсе папки сессии или заданном при запуске MCP JWU_WORKSPACE.
    """
    from .core import sshops
    from .core.ssh import SshError

    registry = _registry()
    try:
        ws_mod.migrate_legacy_config(registry)
        context = ws_mod.resolve(registry)
    except ws_mod.WorkspaceError as exc:
        return {"ok": False, "error": str(exc)}
    ws = context.workspace
    requested = ws_mod.find_workspace(registry, workspace) if workspace else ws
    if context.source not in ("cwd", "env") or requested is None or requested.id != ws.id:
        return _stamp({"ok": False, "error": "Для SSH нужен воркспейс папки сессии или JWU_WORKSPACE."}, ws)
    try:
        result = await sshops.execute(_store_only(ws.slug), server, action, kind, target, lines,
                                      user_approved=user_approved, grant_id=grant_id)
    except SshError as exc:
        result = {"ok": False, "error": str(exc)}
    return _stamp(result, ws)


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_task(key: str, workspace: Optional[str] = None, brief: bool = False,
                   comments_offset: Optional[int] = None, comments_limit: Optional[int] = None) -> dict:
    """Полная карточка задачи Jira/Support по ключу (напр. ACME-123 или SUP-7).

    Инстанс выбирается по префиксу ключа автоматически. Возвращает поля задачи,
    описание, все комментарии, links, dev-панель (ветки/PR), плюс локальные заметки
    (`notes`), связанные работы (`jobs`) и статусы CI-сборок по OPEN-PR (`pr_builds`).
    При отказе см. pr_builds_status (index в pull_requests, ci_unavailable, ci_history).
    Пустой список в pr_builds — подтверждённое отсутствие сборок. При совпадении номеров
    ключ включает проект и репозиторий.

    Jira/Support: brief=True — только основные поля без комментариев, dev и CI.
    Вместо brief можно указать comments_offset (с 0) или comments_limit (по умолчанию
    10) для страницы комментариев. Передавай next в comments_offset до null.
    comments_incomplete в полной карточке означает неполную загрузку комментариев.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _require_jira(_full_svc(workspace))
    if brief or comments_offset is not None or comments_limit is not None:
        return svc.task_slice(key, brief=brief, comments_offset=comments_offset, comments_limit=comments_limit)
    issue = svc.issue(key)
    notes = svc.get_notes(key)
    jobs = svc.jobs_for_task(key)
    pr_builds, pr_builds_status = svc.task_builds(issue) if issue.pull_requests else ({}, {})
    payload = issue.task_payload()
    payload["notes"] = [n.model_dump() for n in notes]
    payload["jobs"] = [job_brief(j) for j in jobs]     # журнал целиком — jwu_job_handoff(id)
    payload["pr_builds"] = {pid: [b.model_dump() for b in bs] for pid, bs in pr_builds.items()}
    payload["pr_builds_status"] = pr_builds_status
    return payload


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_prs(view: str = "review", with_conflicts: bool = True,
                  with_builds: bool = True, workspace: Optional[str] = None) -> list[dict]:
    """Список PR по роли: view = "review" (ждут моего ревью) или "mine" (мои).

    Источник — хостинг контура: Bitbucket у jira-контура, GitHub у github-контура.

    with_conflicts=True добавляет статус merge-конфликта по каждому PR (чуть медленнее).
    with_builds=True добавляет статусы CI-сборок по head-коммиту (`builds` и сводный
    `build_state`: FAILED | INPROGRESS | SUCCESSFUL | ""). При ci_unavailable или
    queue_unavailable не делай вывод, что сборок нет. Ещё два запроса на PR.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    return [p.model_dump() for p in svc.prs(view, with_conflicts=with_conflicts,
                                           with_builds=with_builds)]


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr(
    pr_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    brief: bool = False,
    page: Optional[str] = None,
    start: int = 0,
    limit: Optional[int] = None,
) -> dict:
    """Детали одного PR: статус конфликта, ревьюеры, все комментарии ревью (с file:line
    и вложенностью), коммиты, статусы сборок и связанные работы.

    Только Bitbucket: brief=True — карточка без обсуждений, CI и истории;
    page="threads" или "commits" — одна страница (limit 1–100, по умолчанию 5 или 25 соответственно).
    Для threads лимит по activities: comments может быть пуст даже при наличии продолжения.
    Передавай next_start как start до complete=true. При error данные неполные,
    retry_start — повтор текущей страницы с заменой. В полном ответе проверяй pages.
    context_start/end — границы [start,end) в строках diff активности, отсчёт с нуля.

    project/repo — проект и репозиторий (у Bitbucket ключ проекта и slug, у GitHub owner
    и имя репозитория); если не заданы, берутся дефолтные из конфига. Если у PR
    NEEDS_WORK, а комментарии пусты — укажи project/repo.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    if brief or page is not None or start or limit is not None:
        return svc.pr_selection(project, repo, pr_id, brief=brief, page=page, start=start, limit=limit)
    detail = svc.pr_detail(project, repo, pr_id)
    jobs = svc.jobs_for_pr(pr_id, project or "", repo or "")
    payload = detail.pr.model_dump()
    if detail.pages:
        payload["pages"] = detail.pages
    payload["comments"] = [c.model_dump() for c in detail.comments]
    payload["commits"] = detail.commits
    # Работы — сводкой: полный журнал (сотни записей) раздувал ответ до 100 КБ.
    # Детали — jwu_jobs(pr=…) / jwu_job_handoff(job_id).
    payload["jobs"] = [_job_summary(j) for j in jobs]
    # Открытые задачи на комментах — чек-лист правок по PR, отдельным списком.
    payload["open_tasks"] = [
        t.model_dump() for c in detail.comments for t in c.tasks if not t.resolved
    ]
    # Файлы в описании и комментах (скриншоты): скачать — jwu_pr_attachments(download=True).
    payload["attachments"] = [a.model_dump() for a in detail.pr.attachments] + [
        a.model_dump() for c in detail.comments for a in c.attachments
    ]
    # история ревью коротко: открыто, повтор отклонённого в последнем внешнем круге (полная — jwu_pr_review_history)
    payload["review_history"] = svc.review_brief(detail.pr.project, detail.pr.repository, detail.pr.id)
    from .core import reviewhist
    payload["review_history_checked_at"] = reviewhist.checked_at(svc, detail.pr)
    return payload


@mcp.tool()
async def jwu_pr_attachments(
    pr_id: int,
    download: bool = False,
    dest: Optional[str] = None,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    low_disk_ok: bool = False,
) -> dict:
    """Вложения PR Bitbucket: файлы, вставленные в описание и в комментарии ревью
    (скриншоты «как выглядит» / «что сломано»). У каждого — `comment_id` якоря (пусто —
    из описания), чтобы понимать, к какой реплике относится картинка.

    download=True — скачать в dest (по умолчанию отдельная папка workspace и PR);
    low_disk_ok=True — только с согласия на мягкий порог, жёсткий остаётся.
    локальные пути в `downloaded[].path` — их потом читать через Read. Только Bitbucket.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    default_project, default_repo = svc.default_pr_ref()
    proj = project or default_project
    rp = repo or default_repo
    detail = svc.pr_detail(proj, rp, pr_id)
    items = list(detail.pr.attachments) + [a for c in detail.comments for a in c.attachments]
    payload: dict = {
        "pr": pr_id, "project": proj, "repo": rp,
        "attachments": [a.model_dump() for a in items],
    }
    if download:
        dest_dir = Path(dest) if dest else svc.pr_attachments_dir(proj, rp, pr_id)
        downloaded = svc.download_pr_attachments(proj, rp, pr_id, dest=dest_dir, detail=detail,
                                                  low_disk_ok=low_disk_ok)
        payload["dest"] = str(dest_dir)
        payload["downloaded"] = [svc.downloaded_file(a, p, pr=detail.pr) for a, p in downloaded]
    return payload


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_diff(
    pr_id: int,
    path: Optional[str] = None,
    max_chars: int = 60000,
    numbered: bool = False,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    include: Optional[list[str]] = None,
    exclude: Optional[list[str]] = None,
    context: Optional[int] = None,
    ignore_whitespace: bool = False,
) -> dict:
    """Unified diff PR — ревью и ответы на замечания без локального клона репозитория.

    path — один файл. include/exclude — списки glob по полному пути (* включает /),
    обе стороны rename, exclude приоритетнее. context ≥ 0 и ignore_whitespace — Bitbucket.
    files — выбранные файлы до max_chars, skipped — исключённые фильтром.
    truncated_jwu — лимит вывода, truncated_upstream — обрезка провайдером (GitHub: null).
    numbered=True — дифф с номерами строк слева («старая новая │ ±текст»): правый номер
    и есть `line` для inline-коммента в jwu_pr_comment. Работает у Bitbucket и GitHub.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    return svc.pr_diff_view(project, repo, pr_id, path=path, max_chars=max_chars,
                            numbered=numbered, include=include, exclude=exclude,
                            context=context, ignore_whitespace=ignore_whitespace)


def _pr_issue_preview_service(workspace):
    with _snapshot(workspace) as (_, ws):
        if workspace != ws.slug:
            raise ValueError("Укажите точный workspace")
        marker = _read_services.set(_cached_readers)
        try:
            return _read_service(ws, Service.for_workspace)
        finally:
            _read_services.reset(marker)


def _pr_publication(workspace, project, repo, expected_head, user_approved):
    if not (workspace and project and repo and expected_head and user_approved):
        raise ValueError("Нужны workspace, project, repo, согласованный expected_head и user_approved=True")
    return _full_svc(workspace)


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_head(workspace: str, project: str, repo: str, pr_id: int) -> dict:
    """Полный head открытого PR для сверки ревизии до ревью и согласования публикации."""
    svc = _pr_issue_preview_service(workspace)
    return dict(workspace=workspace, project=project, repo=repo, pr_id=pr_id,
                head=svc.pr_head(project, repo, pr_id))


@mcp.tool()
async def jwu_pr_comment(
    pr_id: int,
    text: str,
    reply_to: Optional[int] = None,
    path: Optional[str] = None,
    line: Optional[int] = None,
    line_type: Optional[str] = None,
    side: Optional[str] = None,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    expected_head: str = "",
    user_approved: bool = False,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: комментарий в PR (Bitbucket/GitHub) — звать только после того, как
    пользователь увидел текст целиком и явно подтвердил (скилл jwu-pr-comment).

    reply_to — id комментария ревьювера, в тред которого отвечаем («поправил», «не
    согласен, потому что…»); path+line — новый inline-коммент на строку файла; без
    обоих — общий комментарий к PR.

    line — номер строки НОВОЙ версии файла (правый номер в jwu_pr_diff(numbered=True)).
    Тип строки (ADDED/CONTEXT/REMOVED) jwu берёт из диффа PR сам; строки нет в диффе —
    ошибка до отправки. Удалённую строку («-») адресуй side="FROM" и номером старой
    версии. line_type — ручное переопределение, сверяется с диффом. В ответе
    `anchored`: false — коммент не привязался к диффу (см. `warning`).

    Укажи workspace, project, repo, исходный expected_head из jwu_pr_head и user_approved=True.
    При смене HEAD повтори проверку и согласование.
    """
    svc = _pr_publication(workspace, project, repo, expected_head, user_approved)
    result = svc.pr_comment_add(project, repo, pr_id, text, parent_id=reply_to, path=path,
                                line=line, line_type=line_type, side=side, expected_head=expected_head)
    payload = {"pr": pr_id, "id": result.get("id", ""), "reply_to": reply_to,
               "path": path, "line": line}
    for key in ("line_type", "file_type", "anchored", "warning"):
        if key in result:
            payload[key] = result[key]
    return _stamp(payload, _resolve(workspace))


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_comment_preview(workspace: str, project: str, repo: str, pr_id: int,
                                 comment_id: int, text: Optional[str] = None) -> dict:
    """Превью изменения своего комментария: text — новый текст, без text — удаление.
    Покажи действие и before/after. Для записи сохрани head и plan_id до согласования."""
    plan = _pr_issue_preview_service(workspace).pr_comment_preview(project, repo, pr_id, comment_id, text)
    return dict(plan, workspace=workspace, dry_run=True)


@mcp.tool()
async def jwu_pr_comment_delete(
    pr_id: int,
    comment_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    expected_head: str = "",
    user_approved: bool = False,
    expected_plan: str = "",
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: удалить СВОЙ комментарий в PR — только после явного «да»
    пользователя (показать, какой коммент удаляем). Чужие комменты jwu не удаляет.
    Bitbucket не даёт удалить коммент, на который уже ответили.

    Укажи workspace, project, repo, expected_head=head, expected_plan=plan_id из
    jwu_pr_comment_preview без text и user_approved=True.
    """
    svc = _pr_publication(workspace, project, repo, expected_head, user_approved)
    return _stamp({"pr": pr_id, **svc.pr_comment_delete(project, repo, pr_id, comment_id,
                                                        expected_head=expected_head, expected_plan=expected_plan)},
                  _resolve(workspace))


@mcp.tool()
async def jwu_pr_comment_edit(pr_id: int, comment_id: int, text: str, project: Optional[str] = None,
                              repo: Optional[str] = None, workspace: Optional[str] = None,
                              expected_head: str = "", user_approved: bool = False, expected_plan: str = "") -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: заменить текст своего коммента в PR (Bitbucket/GitHub). Ответ —
    before/after. Покажи было → стало и дождись «да». Укажи workspace, project, repo,
    expected_head=head, expected_plan=plan_id из jwu_pr_comment_preview с тем же text и user_approved=True."""
    svc = _pr_publication(workspace, project, repo, expected_head, user_approved)
    return _stamp({"pr": pr_id, **svc.pr_comment_update(project, repo, pr_id, comment_id, text,
                                                        expected_head=expected_head, expected_plan=expected_plan)},
                  _resolve(workspace))



@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_reviewers_preview(workspace: str, project: str, repo: str, pr_id: int,
                                  add: Optional[list[str]] = None, remove: Optional[list[str]] = None) -> dict:
    """Показать изменение ревьюеров Bitbucket и plan_id без записи."""
    result = _pr_issue_preview_service(workspace).pr_reviewers(
        project, repo, pr_id, add=add or [], remove=remove or [], dry_run=True)
    return dict(result, workspace=workspace)


@mcp.tool()
async def jwu_pr_reviewers(workspace: str, project: str, repo: str, pr_id: int,
                           add: Optional[list[str]] = None, remove: Optional[list[str]] = None,
                           dry_run: bool = True, expected_plan: str = "", user_approved: bool = False) -> dict:
    """Bitbucket: изменить точные логины ревьюеров своего открытого PR. Покажи before/after,
    HEAD и версию. Только после согласия передай dry_run=False, user_approved=True и
    expected_plan=plan_id из этого превью. При неопределённом результате не повторяй PUT."""
    return _stamp(_full_svc(workspace).pr_reviewers(
        project, repo, pr_id, add=add or [], remove=remove or [], dry_run=dry_run,
        expected_plan=expected_plan, user_approved=user_approved), _resolve(workspace))


@mcp.tool()
async def jwu_pr_update(pr_id: int, title: Optional[str] = None, description: Optional[str] = None,
                        project: Optional[str] = None, repo: Optional[str] = None,
                        workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: поправить заголовок и/или описание своего PR (None — не трогать;
    ревьюеры сохраняются). Ответ — before/after. Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _full_svc(workspace)
    return _stamp(svc.pr_update(project, repo, pr_id, title=title, description=description),
                  _resolve(workspace))


@mcp.tool()
async def jwu_pr_task_edit(task_id: int, text: str, workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: поправить текст своей задачи на комменте PR (Bitbucket, до 10 слов;
    текст формулирует пользователь). Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _full_svc(workspace)
    return _stamp(svc.pr_task_update(task_id, text).model_dump(), _resolve(workspace))


@mcp.tool()
async def jwu_pr_task_delete(task_id: int, workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: удалить свою задачу на комменте PR (Bitbucket). Закрыть — это
    jwu_pr_task_done, удаление — если задача была лишней. Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _full_svc(workspace)
    return _stamp(svc.pr_task_delete(task_id), _resolve(workspace))


@mcp.tool()
async def jwu_comment_edit(key: str, comment_id: str, text: str, client_facing: bool = False,
                           workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: заменить текст своего комментария в задаче Jira/Support. Для Support
    (читает КЛИЕНТ) — только с client_facing=True после отдельного подтверждения.
    id коммента — из jwu_task (comments[].id). Ответ — before/after. Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _require_jira(_full_svc(workspace))
    return _stamp(svc.issue_comment_update(key, comment_id, text, client_facing=client_facing),
                  _resolve(workspace))


@mcp.tool()
async def jwu_comment_delete(key: str, comment_id: str, client_facing: bool = False,
                             workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: удалить свой комментарий в задаче Jira/Support (для Support —
    client_facing=True). Необратимо: покажи текст удаляемого и дождись «да». Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _require_jira(_full_svc(workspace))
    return _stamp(svc.issue_comment_delete(key, comment_id, client_facing=client_facing),
                  _resolve(workspace))


@mcp.tool()
async def jwu_issue_update(key: str, summary: Optional[str] = None, description: Optional[str] = None,
                           assignee: Optional[str] = None, priority: Optional[str] = None,
                           labels: Optional[list[str]] = None, workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: поправить поля задачи Jira — заголовок, описание (wiki-разметка),
    исполнитель (логин; "" — снять), приоритет (имя), метки (список целиком). None — не
    трогать. Удаления задач в jwu НЕТ и не будет. Показать было → стало, дождаться «да»."""
    svc = _require_jira(_full_svc(workspace))
    return _stamp(svc.issue_update(key, summary=summary, description=description, assignee=assignee,
                                   priority=priority, labels=labels), _resolve(workspace))


@mcp.tool()
async def jwu_worklog_edit(key: str, worklog_id: str, time: Optional[str] = None,
                           started: Optional[str] = None, comment: Optional[str] = None,
                           workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: поправить свой ворклог — время («1h 30m»), начало («2026-09-30 10:00»
    в поясе контура или ISO со смещением), описание. id — из jwu_worklogs. Сдвиг одного
    ворклога ломает цепочку дня — предложи сдвинуть соседние. Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _require_jira(_full_svc(workspace))
    return _stamp(svc.worklog_update(key, worklog_id, time=time, started=started, comment=comment),
                  _resolve(workspace))


@mcp.tool()
async def jwu_worklog_delete(key: str, worklog_id: str, workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: удалить свой ворклог (id — из jwu_worklogs). Только СВОЁ (иначе отказ): покажи было → стало и дождись «да»."""
    svc = _require_jira(_full_svc(workspace))
    return _stamp(svc.worklog_delete(key, worklog_id), _resolve(workspace))



def _zephyr(workspace: Optional[str], project: Optional[str] = None, *, require: bool = True):
    svc = _full_svc(workspace)
    try:
        z = svc.zephyr(require_project=require and not project)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if project:
        z.project_key = project
    return z


def _push_job(job_id: int, repo: str, *, dry_run: bool, user_approved: bool, force: bool,
              workspace: Optional[str], expected_head: str = "", expected_remote_sha: str = "",
              expected_destination: str = "") -> dict:
    """Пуш копии работы: папка — по работе, ветка обязана быть веткой работы. Отказ — ответом."""
    from .core import gitops, jobspace

    store = _store_only(workspace)
    job = local_ops.get_job(store, job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    try:
        res = jobspace.push_worktree(store, job, repo, dry_run=dry_run, user_approved=user_approved,
                                     force=force, notify=_grant_notify, expected_head=expected_head,
                                     expected_remote_sha=expected_remote_sha, expected_destination=expected_destination)
    except gitops.Blocked as b:   # отказ политики — ответом с причиной
        res = b.to_dict()
    except jobspace.JobSpaceError as exc:
        raise ValueError(str(exc)) from exc
    return _stamp(res, _resolve(workspace))


def _grant_notify(store: Store, req: dict) -> bool:
    """Запрос допуска — кнопками в Telegram. False — бот у воркспейса не настроен."""
    from .core import gitgrant

    return gitgrant.notify(store, req)


def _git_call(path: str, workspace: Optional[str], fn) -> dict:
    """Общая обёртка jwu_git_*: контекст репозитория, отказ политики — ответом, а не ошибкой."""
    import os

    from .core import gitops

    store = _store_only(workspace)
    try:
        ctx = gitops.context(store, path or os.getcwd(), notify=_grant_notify, require_workspace=True)
        res = fn(ctx)
    except gitops.Blocked as b:
        res = b.to_dict()
    except (gitops.GitOpError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    return _stamp(res, _resolve(workspace))


@mcp.tool()
async def jwu_git_status(path: str = "", workspace: Optional[str] = None) -> dict:
    """Git: состояние репозитория в папке path (по умолчанию — папка сессии): репозиторий
    (project/repo), копия работы или основная папка, ветка, HEAD, ahead/behind, изменённые
    файлы, конфликты, идёт ли merge/rebase, целевая ветка. Только чтение.

    Для обычных команд используйте jwu_git в проверенной копии."""
    from .core import gitops

    return _git_call(path, workspace, gitops.status)


@mcp.tool()
async def jwu_git_diff(path: str = "", staged: bool = False, ref: str = "", paths: Optional[list[str]] = None,
                       stat: bool = False, workspace: Optional[str] = None) -> dict:
    """Git: дифф рабочего дерева (staged — индекса; ref — против коммита/ветки; stat — только
    сводка). Только чтение; длинный вывод обрезается."""
    from .core import gitops

    return _git_call(path, workspace, lambda c: gitops.diff(c, staged=staged, ref=ref, paths=paths, stat=stat))


@mcp.tool()
async def jwu_git_log(path: str = "", n: int = 20, ref: str = "", workspace: Optional[str] = None) -> dict:
    """Git: последние n коммитов (sha, автор, дата, тема). Только чтение."""
    from .core import gitops

    return _git_call(path, workspace, lambda c: gitops.log(c, n=n, ref=ref))


@mcp.tool()
async def jwu_git_commit(message: str, path: str = "", files: Optional[list[str]] = None,
                         user_approved: bool = False, workspace: Optional[str] = None,
                         job_id: Optional[int] = None, lifecycle_token: str = "", dry_run: bool = True,
                         expected_plan: str = "") -> dict:
    """Git: add + commit. С files — точные файлы, лишнее в индексе блокирует коммит.
    Сначала dry_run=True: покажи путь, ветку, HEAD, файлы и сообщение. После согласия повтори
    с dry_run=False, expected_plan=plan_id, user_approved=True и исходным lifecycle_token работы.
    С job_id обязательны workspace, абсолютный путь корня копии, files и явное «да».
    Работа должна быть активна, копия, ветка и репозиторий должны совпасть с её ресурсом.
    Без job_id и files — прежнее поведение add -A. Сообщение — из jwu-commit-message.
    Под политикой: в копии работы обычно allow, в основной папке и общих ветках — ask
    (user_approved после «да»), в прод-ветках — deny. Отказ — {blocked, ask_user, retry}."""
    from .core import gitops

    if job_id is not None and (not path.strip() or not workspace or not workspace.strip()):
        raise ValueError("Для коммита работы явно укажи path и workspace")
    return _git_call(path, workspace, lambda c: gitops.commit(
        c, message, files=files, user_approved=user_approved, job_id=job_id,
        dry_run=dry_run, expected_plan=expected_plan))


@mcp.tool()
async def jwu_git_commit_push(workspace: str, job_id: int, path: str, files: list[str], message: str,
                              pr_id: int, pr_project: str, pr_repo: str, dry_run: bool = True,
                              expected_plan: str = "", approval: str = "", lifecycle_token: str = "") -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: один коммит работы и только FF в существующую ветку своего открытого Bitbucket PR.
    Сначала dry_run=True. Покажи работу, путь, репозиторий, обе ветки, PR, SHA, файлы, сообщение и ВСЕ
    commits (включая неопубликованные). При merged_target отдельно покажи ref, sha, count и merge_sha:
    это история уже опубликованной целевой ветки. Только по выбору «Закоммитить и запушить» повтори тот же запрос
    с dry_run=False, expected_plan=plan_id и approval='commit_and_push'. Не user_approved. При grant/deny
    общего пути нет. Только коммит — отдельно jwu_git commit. При сбое проверь state и local_sha;
    не повторяй запись автоматически. Нельзя подменять инструмент обычным git push."""
    from .core import commitpush

    req = commitpush.Request(workspace, job_id, path, tuple(files), message, pr_id, pr_project, pr_repo)
    return await asyncio.to_thread(commitpush.run, req, dry_run=dry_run, expected_plan=expected_plan,
                                   approval=approval)


@mcp.tool()
async def jwu_git_switch(branch: str, path: str = "", create: bool = False, base: str = "",
                         user_approved: bool = False, workspace: Optional[str] = None, lifecycle_token: str = "") -> dict:
    """Git: переключиться на ветку (create — создать, base — от чего). Под политикой."""
    from .core import gitops

    return _git_call(path, workspace,
                     lambda c: gitops.switch(c, branch, create=create, base=base, user_approved=user_approved))


@mcp.tool()
async def jwu_git_sync(path: str = "", action: str = "start", target: str = "", mode: str = "",
                       user_approved: bool = False, workspace: Optional[str] = None,
                       files: Optional[list[str]] = None, job_id: Optional[int] = None, lifecycle_token: str = "") -> dict:
    """Git: подтянуть целевую ветку в текущую. action: start (fetch + merge|rebase origin/<target>;
    target и mode по умолчанию из политики репозитория; перед этим backup-ссылка) | continue
    (конфликты решены — завершить) | abort (отменить merge/rebase). Конфликт — ok:false и список
    файлов. После правки вызови continue с точным списком всех ещё конфликтующих files,
    абсолютным path рабочей копии активной работы и user_approved=True; job_id можно указать для сверки. Без files
    continue ничего не индексирует. Посторонние staged/изменённые tracked файлы блокируют продолжение;
    untracked не добавляются. Откатить всё — jwu_git_undo(backup)."""
    from .core import gitops

    def run(c):
        if action == "continue":
            return gitops.sync_continue(c, files=files, job_id=job_id, user_approved=user_approved)
        if files is not None:
            raise ValueError("files допустим только для action='continue'")
        if action == "abort":
            return gitops.sync_abort(c, job_id=job_id, user_approved=user_approved)
        if action != "start":
            raise ValueError("action: start | continue | abort")
        return gitops.sync(c, target=target, mode=mode, user_approved=user_approved, job_id=job_id)

    return _git_call(path, workspace, run)


@mcp.tool()
async def jwu_git_local_merge(workspace: str, path: str, source: str, target: str, dry_run: bool = True,
                              expected_source: str = "", expected_target: str = "", user_approved: bool = False,
                              expected_plan: str = "", resolutions: dict[str, str] | None = None,
                              lifecycle_token: str = "") -> dict:
    """Влить source в target: только локальные ветки, без переключения, fetch и push.

    Обязательны workspace (slug или id) и абсолютный path зарегистрированного корня
    основного репозитория или зарегистрированной копии ветки-источника. Цель может быть свободна
    или открыта в чистой основной копии. Для простых конфликтов можно передать resolutions
    {путь: точный итоговый текст UTF-8} для всех конфликтных файлов: сначала новый preview, затем тот же ввод.
    Сначала dry_run=True. Для применения повтори те же workspace, path, source и target с dry_run=False
    и тремя значениями из превью: expected_source, expected_target и expected_plan=plan_id.
    Действует local_merge цели (если не задан — её sync), а для merge-коммита ещё commit.
    При blocked=ask покажи план и спроси в чате; только после «да» повтори его с user_approved=True.
    При allow отдельное подтверждение политики не нужно. При blocked=grant покажи запрос на консольный допуск,
    при blocked=deny остановись. Активный Git-хук reference-transaction блокирует изменение ветки.
    Если план изменился, нужно новое превью и согласие.
    О смене ветки сообщай только при ok=True, dry_run=False и changed=True;
    новый SHA — в result_sha. Если изменять нечего, changed=False.
    """
    if not (workspace.strip() and path.strip() and Path(path).is_absolute() and source.strip() and target.strip()):
        raise ValueError("Нужны явный workspace, абсолютный path и непустые source и target")
    if not dry_run and not (expected_source.strip() and expected_target.strip() and expected_plan.strip()):
        raise ValueError("Для применения нужны expected_source, expected_target и expected_plan из превью")

    def run() -> dict:
        from .core import gitops, localmerge

        try:
            db = db_path()
            ensure_db_available(db)
            with local_ops.open_database(db) as store:
                ws = ws_mod.resolve_workspace(store, explicit=workspace)
                local_ops.select_workspace(store, ws.id)
                try:
                    result = localmerge.local_merge(
                        store, path, source, target, dry_run=dry_run,
                        expected_source=expected_source, expected_target=expected_target,
                        expected_plan=expected_plan, user_approved=not dry_run and user_approved, resolutions=resolutions,
                    )
                except gitops.Blocked as exc:
                    result = exc.to_dict()
                return _stamp(result.copy(), ws)
        except (ws_mod.WorkspaceError, gitops.GitOpError) as exc:
            raise ValueError(str(exc)) from exc

    return await asyncio.to_thread(run)


@mcp.tool()
async def jwu_git_discard(path: str = "", files: Optional[list[str]] = None, untracked: bool = False,
                          user_approved: bool = False, workspace: Optional[str] = None, lifecycle_token: str = "") -> dict:
    """Git: выкинуть несохранённое (files — только эти; untracked — и неотслеживаемые файлы).
    Перед этим backup-ссылка (неотслеживаемые в неё не попадают). Обычно ask — после «да»."""
    from .core import gitops

    return _git_call(path, workspace,
                     lambda c: gitops.discard(c, files=files, untracked=untracked, user_approved=user_approved))


@mcp.tool()
async def jwu_git_history(action: str, path: str = "", message: str = "", ref: str = "",
                          keep_changes: bool = True, user_approved: bool = False,
                          workspace: Optional[str] = None, lifecycle_token: str = "") -> dict:
    """Git: переписать НЕзапушенную историю. action: amend (последний коммит + текущие правки;
    message — новое сообщение) | reset (ветку на ref; keep_changes — правки остаются в дереве).
    Запушенное не переписывает (нужен был бы force) — откажет. Перед этим backup-ссылка."""
    from .core import gitops

    def run(c):
        if action == "amend":
            return gitops.amend(c, message, user_approved=user_approved)
        if action == "reset":
            return gitops.reset_to(c, ref, keep_changes=keep_changes, user_approved=user_approved)
        raise ValueError("action: amend | reset")

    return _git_call(path, workspace, run)


@mcp.tool()
async def jwu_git_push(path: str = "", force: bool = False, dry_run: bool = False, user_approved: bool = False,
                       job_id: Optional[int] = None, repo: str = "",
                       workspace: Optional[str] = None, pr_id: Optional[int] = None, pr_project: str = "",
                       pr_repo: str = "", expected_head: str = "", expected_remote_sha: str = "",
                       expected_destination: str = "", lifecycle_token: str = "") -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: отдельный пуш текущей ветки в одноимённую на origin. Совместный путь — jwu_git_commit_push.
    Сначала dry_run=True. Показать ветку, коммиты и назначение, спросить «да», потом dry_run=False
    с expected_head, expected_remote_sha и expected_destination из превью (также для новой ветки).
    job_id — пуш ветки рабочей копии работы: папку jwu найдёт сам и проверит, что ветка — та,
    что у работы (repo — какая копия, если их несколько); path тогда не нужен.
    pr_id + job_id — отправить только fast-forward в существующую исходную ветку связанного открытого
    Bitbucket PR; pr_project/pr_repo уточняют связь, repo выбирает копию. dry_run=True показывает
    branch, work_branch, expected_head, expected_remote_sha и expected_destination. Передай три expected_* без изменений.
    В режиме PR path и force запрещены. В обычном режиме force — только --force-with-lease при расхождении.
    Под политикой: ask — user_approved после «да»; grant (develop, release* …) — «да» мало,
    нужен допуск владельца через разрешённый канал из ask_user (терминал, Dashboard или Telegram); deny — никогда.
    Отказ — ответ {ok: false, blocked, reason, ask_user, retry}: сделай, что в ask_user."""
    from .core import gitops

    if pr_id is not None:
        from .core import jobspace

        if job_id is None or path or force:
            raise ValueError("Для пуша в PR нужен job_id; path и force запрещены")
        ws = _resolve(workspace)
        if ws.provider != "jira" or not ws.prs_enabled:
            raise ValueError("Нужен воркспейс с включённым Bitbucket")
        store = _store_only(workspace)
        job = local_ops.get_job(store, job_id)
        if job is None:
            raise ValueError(f"Работа #{job_id} не найдена")
        bb = _builds_svc(workspace).bitbucket
        if bb is None:
            raise ValueError("Bitbucket недоступен")
        try:
            result = jobspace.push_linked_pr(store, job, repo, pr_id=pr_id, pr_project=pr_project, pr_repo=pr_repo,
                                             read_pr=bb.pr_raw, read_clone_urls=bb.clone_urls, notify=_grant_notify,
                                             dry_run=dry_run, user_approved=user_approved, expected_head=expected_head,
                                             expected_remote_sha=expected_remote_sha, expected_destination=expected_destination)
        except gitops.Blocked as blocked:
            result = blocked.to_dict()
        except jobspace.JobSpaceError as exc:
            raise ValueError(str(exc)) from exc
        return _stamp(result, ws)
    if pr_project or pr_repo:
        raise ValueError("Параметры пуша в PR требуют pr_id")
    snapshot = dict(expected_head=expected_head, expected_remote_sha=expected_remote_sha,
                    expected_destination=expected_destination)
    if job_id is not None:
        return _push_job(int(job_id), repo, dry_run=dry_run, user_approved=user_approved, force=force,
                         workspace=workspace, **snapshot)
    return _git_call(path, workspace,
                     lambda c: gitops.push(c, force=force, dry_run=dry_run, user_approved=user_approved, **snapshot))


@mcp.tool()
async def jwu_git_worktree_remove(path: str, delete_branch: bool = True, user_approved: bool = False,
                                  workspace: Optional[str] = None, job_id: Optional[int] = None,
                                  resource_id: Optional[int] = None, preview_token: str = "",
                                  lifecycle_token: str = "") -> dict:
    """Git: убрать рабочую копию (git worktree) — вместо голого `git worktree remove/prune`.

    path — копия: только в <репо>/.claude/worktrees/ (копии субагентов с isolation: "worktree")
    или в каталоге работ jwu, иначе отказ. Несохранённое в копии — норма (субагент оставляет
    правки в индексе): перед удалением всё уходит в бэкап — патч (staged + unstaged +
    неотслеживаемое) в каталоге данных jwu и backup-ссылка refs/jwu/backup/…-worktree-<имя>,
    хранятся backup_days. Без job_id/resource_id резервация или регистрация за работой
    исключает это удаление. Удаление отдельной допустимой копии не запускает prune всего
    репозитория. Ветка сохраняется. Если передан delete_branch
    и у копии была ветка, причина сохранения возвращается в branch_kept. Удаление папки не
    разрешает менять историю PR. path = корень репозитория — только отчёт: report_only=True,
    prunable (кандидаты по данным Git), pruned=[]; никакого удаления или допуска для чтения.
    Удаление отдельной копии — политика worktree (по умолчанию ask: user_approved после «да»). Ответ: что
    удалено, ветка, backup {ref, patch, files, restore}; отказ — {blocked, ask_user, retry}.

    Для собственной зарегистрированной копии активной или закрытой работы: точные workspace (slug), job_id,
    resource_id и канонический абсолютный path. Сначала вызови без preview_token; покажи путь,
    ветку, HEAD, весь local_losses (в том числе ignored), git_admin_paths и notice. Если владелец прямо
    поручил уборку этой работы и заранее разрешил удаление чистой собственной копии без потерь,
    повторное «да» не нужно. При риске потерь нужно отдельное решение. После согласия повтори
    с возвращённым preview_token и user_approved=True; deny и grant действуют. «Нет» — не повторяй.
    Этот режим не делает бэкап: удаляет только показанную копию, сохраняет ветку и снимает
    её регистрацию только после проверки Git. Статус работы не меняется. Для новой копии активной
    работы отдельно вызови jwu_job_worktree. После закрытия назначенной работы превью и удаление
    доступны текущему исполнителю уборки с точным lifecycle_token закрытой работы."""
    import os

    from .core import gitops

    job_mode = job_id is not None or resource_id is not None or bool(preview_token)
    store = _job_write_store(workspace) if job_mode else _store_only(workspace)
    try:
        from .opencode_cleanup import check_sessions
        caller = _executor_session()
        res = gitops.worktree_remove(store, path if job_mode else (path or os.getcwd()), delete_branch=delete_branch,
                                     user_approved=user_approved, notify=_grant_notify, job_id=job_id,
                                     resource_id=resource_id, preview_token=preview_token,
                                     check_paths=lambda paths: check_sessions(caller, paths))
    except gitops.Blocked as b:
        res = b.to_dict()
    except (gitops.GitOpError, ValueError) as exc:
        raise ValueError(str(exc)) from exc
    return _stamp(res, _resolve(workspace))


@mcp.tool()
async def jwu_git_undo(path: str = "", ref: str = "", user_approved: bool = False,
                       workspace: Optional[str] = None, lifecycle_token: str = "") -> dict:
    """Git: откат к backup-ссылке jwu (снимаются перед sync/discard/amend/reset/squash/undo).
    Без ref — список ссылок. С ref — вернуть ветку и дерево; всегда после «да» (user_approved)."""
    from .core import gitops

    return _git_call(path, workspace, lambda c: gitops.undo(c, ref, user_approved=user_approved))


@mcp.tool()
async def jwu_git_grant_wait(grant_id: int, timeout: int = 150, workspace: Optional[str] = None) -> dict:
    """Git: ждать ответа пользователя на запрос допуска (grant_id из отказа «нужен допуск»).

    Смотрит раз в несколько секунд и возвращается, как только владелец ответил в Dashboard,
    терминале или Telegram — до timeout секунд (не больше 240). status: granted — повтори
    только тот же заблокированный вызов после сверки; used — допуск израсходован, сверь result и
    фактическое состояние без повтора. denied — отказал; expired — время вышло;
    revoked — канал отключён политикой; dropped — бот не ответил;
    pending — время вызова вышло, запрос жив (expires_in — сколько ещё), вызови снова. Сам
    допуск не выдаёт — только ждёт."""
    from .core import gitpolicy

    store = _store_only(workspace)
    try:
        return _stamp(await gitpolicy.wait_grant(store, grant_id, timeout), _resolve(workspace))
    except gitpolicy.PolicyError as exc:
        raise ValueError(str(exc)) from None


@mcp.tool()
async def jwu_git_policy(path: str = "", workspace: Optional[str] = None, branch: str = "", server: str = "") -> dict:
    """Git: политика для репозитория в path и ветки branch (короткое имя; по умолчанию текущая) — какой уровень у каждой
    операции (allow | ask | grant | deny) и каким правилом решено, плюс ожидающие допуски.
    Для правил отправки на конкретный сервер передайте его имя в server.
    Только чтение: менять политику и выдавать допуски агент НЕ может (это делает пользователь
    сам: jwu git policy edit / jwu git grant)."""
    from .core import gitpolicy

    def run(c):
        target = branch or c.branch
        table = {op: gitpolicy.decide(c.policy, op, remote=c.remote, branch=target, where=c.where, server=server).to_dict()
                 for op in gitpolicy.OPS}
        return {"ok": True, "repo": c.remote, "branch": target, "where": c.where,
                "guard": gitpolicy.guard_on(c.policy, c.remote),
                "ops": {op: {"level": d["level"], "rule": d["rule"]} for op, d in table.items()},
                "pending_grants": gitpolicy.pending_for_context(c)}

    return _git_call(path, workspace, run)


@mcp.tool()
async def jwu_git_patches_preview(workspace: str) -> dict:
    """Точный список просроченных патчей workspace с подтверждённой принадлежностью. Без удаления."""
    from .core.gitops import patch_cleanup
    with local_ops.read_workspace(db_path(), workspace, exact=True) as (store, _):
        return patch_cleanup(store)


@mcp.tool()
async def jwu_git_patches_remove(workspace: str, preview_token: str, user_approved: bool = False) -> dict:
    """Удалить патчи только после отдельного согласия на весь список jwu_git_patches_preview."""
    from .core.gitops import patch_cleanup
    if not user_approved or not preview_token:
        raise ValueError("Нужны превью и отдельное подтверждение списка патчей")
    return patch_cleanup(_job_write_store(workspace), preview_token=preview_token, user_approved=True)


@mcp.tool()
async def jwu_sweep(apply: bool = False, groups: Optional[list[str]] = None, force: bool = False,
                    user_approved: bool = False, workspace: Optional[str] = None) -> dict:
    """Инвентаризация только выбранного workspace. В omitted перечислены пропуски.
    Для глобального отчёта о неподтверждённых объектах владелец использует локальный CLI.

    Все группы только для чтения. Если docker_inventory.complete=false, смотри errors:
    пустой список не доказывает отсутствие ресурсов. Для остановки внешнего процесса — jwu_worker_stop с превью.
    """
    from .core import sweep

    if apply or force or user_approved:
        raise ValueError("Sweep — только отчёт. Остановка и освобождение требуют отдельных превью.")
    with _snapshot(workspace) as (store, ws):
        return _stamp(sweep.scan(store, scoped=True), ws)


@mcp.tool()
async def jwu_job_reviewer(repo: str = "", workspace: Optional[str] = None) -> dict:
    """Кого звать ревьювером своих правок в репозитории (без записи, без вопросов пользователю):
    reviewer — субагент из настроек воркспейса для repo (папка/слаг репозитория), иначе дефолт;
    max_iterations — сколько раз подряд гонять «правки → ревью», пока остаются блокеры
    (настройка job.review.max_iterations, по умолчанию 3), дальше — вопрос пользователю."""
    from .core import reviewq
    from .core import voice as voice_mod

    with _snapshot(workspace) as (store, ws):
        raw = (local_ops.settings(store, ws.id).get("job.review.max_iterations") or "").strip()
        return _stamp({"repo": repo, "reviewer": reviewq.reviewer_for(store, ws.id, repo) if repo else reviewq.DEFAULT_REVIEWER,
                       "max_iterations": int(raw) if raw.isdigit() and int(raw) > 0 else 3,
                       "voice_agent": voice_mod.agent_name(store, ws.id)}, ws)


@mcp.tool()
async def jwu_zephyr_context(issue_key: str, project: Optional[str] = None,
                             workspace: Optional[str] = None) -> dict:
    """Всё для работы с тест-кейсами задачи одним вызовом (без записи): кейсы, уже привязанные к
    задаче; папки, куда класть новые (папки её кейсов); статусы, приоритеты и свои поля проекта
    кейсов; агент тестировщика воркспейса и есть ли инструкция-регламент (jwu_guide)."""
    from .core import guides, zephyr

    z = _zephyr(workspace, project)
    store = _store_only(workspace)
    cases = z.for_issue(issue_key)
    try:
        guides.get_guide(store, local_ops.workspace_id(store), zephyr.RULES_GUIDE)
        rules = zephyr.RULES_GUIDE
    except guides.GuideError:
        rules = ""
    return _stamp({
        "project": z.project_key, "issue": issue_key,
        "cases": [{"key": c.get("key"), "name": c.get("name"), "folder": c.get("folder"),
                   "status": c.get("status"), "url": z.case_url(c.get("key", ""))} for c in cases],
        "suggested_folders": z.suggest_folder(issue_key),
        "fields": z.fields(), "agent": zephyr.agent(store, local_ops.workspace_id(store)), "rules_guide": rules,
    }, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_case(key: str, workspace: Optional[str] = None) -> dict:
    """Тест-кейс Zephyr Scale целиком: шаги (testScript), папка, статус, связи с задачами. Без записи."""
    z = _zephyr(workspace, require=False)
    return _stamp({**z.case(key), "url": z.case_url(key)}, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_search(query: str, limit: int = 50, workspace: Optional[str] = None) -> dict:
    """Поиск кейсов по TQL Zephyr Scale (напр. projectKey = "QA" AND folder = "/smoke"). Без записи."""
    return _stamp({"cases": _zephyr(workspace, require=False).search(query, limit)}, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_folders(project: Optional[str] = None, workspace: Optional[str] = None) -> dict:
    """Дерево папок кейсов проекта: путь и число кейсов. Без записи."""
    return _stamp({"folders": _zephyr(workspace, project).folders()}, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_create(name: str, steps: list[dict], objective: str = "", precondition: str = "",
                            folder: str = "", status: str = "", priority: str = "",
                            labels: Optional[list[str]] = None, issue_links: Optional[list[str]] = None,
                            custom_fields: Optional[dict] = None, project: Optional[str] = None,
                            user_approved: bool = False, workspace: Optional[str] = None) -> dict:
    """Создать тест-кейс — ВНЕШНЯЯ запись, только после «да» пользователя на показанный кейс
    (user_approved=True). steps — [{"description", "testData"?, "expectedResult"}].
    issue_links — ключи задач (могут быть из другого проекта, чем проект кейсов)."""
    if not user_approved:
        raise ValueError("Кейс создаётся только после «да» пользователя на показанный текст.")
    z = _zephyr(workspace, project)
    res = z.create(name=name, steps=steps, objective=objective, precondition=precondition, folder=folder,
                   status=status, priority=priority, labels=labels or [], issueLinks=issue_links or [],
                   customFields=custom_fields or {})
    return _stamp({**res, "url": z.case_url(res.get("key", ""))}, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_update(key: str, name: Optional[str] = None, steps: Optional[list[dict]] = None,
                            objective: Optional[str] = None, precondition: Optional[str] = None,
                            folder: Optional[str] = None, status: Optional[str] = None,
                            priority: Optional[str] = None, labels: Optional[list[str]] = None,
                            custom_fields: Optional[dict] = None, user_approved: bool = False,
                            workspace: Optional[str] = None) -> dict:
    """Поправить тест-кейс — ВНЕШНЯЯ запись, только после «да» (user_approved=True). Передавай только меняемое."""
    if not user_approved:
        raise ValueError("Правка кейса — только после «да» пользователя на показанные изменения.")
    z = _zephyr(workspace, require=False)
    res = z.update(key, steps=steps, name=name, objective=objective, precondition=precondition,
                   folder=folder, status=status, priority=priority, labels=labels, customFields=custom_fields)
    return _stamp({**res, "url": z.case_url(key)}, _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_link(key: str, issue_keys: list[str], user_approved: bool = False,
                          workspace: Optional[str] = None) -> dict:
    """Привязать кейс к задачам (добавляет к уже привязанным) — ВНЕШНЯЯ запись, только после «да»."""
    if not user_approved:
        raise ValueError("Привязка — только после «да» пользователя.")
    return _stamp(_zephyr(workspace, require=False).link(key, issue_keys), _resolve(workspace))


@mcp.tool()
async def jwu_zephyr_folder_create(path: str, project: Optional[str] = None, user_approved: bool = False,
                                   workspace: Optional[str] = None) -> dict:
    """Завести папку кейсов (напр. /Чат/Вложения) — ВНЕШНЯЯ запись, только после «да».
    Сначала посмотри jwu_zephyr_folders: папка часто уже есть."""
    if not user_approved:
        raise ValueError("Папка заводится только после «да» пользователя.")
    return _stamp(_zephyr(workspace, project).create_folder(path), _resolve(workspace))


@mcp.tool()
async def jwu_confluence_page(page_id: str, with_body: bool = True, workspace: Optional[str] = None) -> dict:
    """Страница Confluence: заголовок, пространство, версия, путь (предки), url и текст в
    формате storage (XHTML). Без записи. Удаления страниц в jwu нет."""
    svc = _full_svc(workspace)
    return _stamp(svc.confluence().page(page_id, with_body=with_body), _resolve(workspace))


@mcp.tool()
async def jwu_confluence_children(page_id: str, workspace: Optional[str] = None) -> dict:
    """Дочерние страницы Confluence (id, title, version, url). Без записи. «Рядом с
    страницей X» = дочерняя того же родителя: parent_id из jwu_confluence_page(X)."""
    svc = _full_svc(workspace)
    return _stamp({"page_id": page_id, "children": svc.confluence().children(page_id)}, _resolve(workspace))


@mcp.tool()
async def jwu_confluence_search(cql: str, limit: int = 25, workspace: Optional[str] = None) -> dict:
    """Поиск страниц Confluence по CQL, напр. `space = DOCS and title ~ "LINE"`. Без записи."""
    svc = _full_svc(workspace)
    return _stamp({"cql": cql, "results": svc.confluence().search(cql, limit=limit)}, _resolve(workspace))


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_confluence_create_preview(workspace: str, title: str, body: str, parent_id: Optional[str] = None,
                                        space: Optional[str] = None, fmt: str = "storage") -> dict:
    """Проверить создание страницы Confluence без публикации."""
    result = _pr_issue_preview_service(workspace).confluence_create(
        title=title, body=body, parent_id=parent_id, space=space, fmt=fmt, dry_run=True)
    return dict(result, workspace=workspace)


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_confluence_update_preview(workspace: str, page_id: str, title: Optional[str] = None,
                                        body: Optional[str] = None, fmt: str = "storage", message: str = "") -> dict:
    """Показать изменения и текущую version страницы Confluence без публикации."""
    result = _pr_issue_preview_service(workspace).confluence_update(
        page_id, title=title, body=body, fmt=fmt, message=message, dry_run=True)
    return dict(result, workspace=workspace)


@mcp.tool()
async def jwu_confluence_create(title: str, body: str, parent_id: Optional[str] = None,
                                space: Optional[str] = None, fmt: str = "storage",
                                dry_run: bool = True, workspace: Optional[str] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: создать страницу Confluence. parent_id — под какой страницей
    (пространство берётся у родителя), иначе space или настройка контура. body — storage
    (XHTML) или вики-разметка при fmt="wiki". dry_run=True (по умолчанию) — превью: где
    появится, заголовок, объём; занятый заголовок — ошибка. Показать пользователю и только
    после «да» — dry_run=False. Удаления страниц в jwu НЕТ."""
    svc = _full_svc(workspace)
    return _stamp(svc.confluence_create(title=title, body=body, parent_id=parent_id, space=space,
                                        fmt=fmt, dry_run=dry_run), _resolve(workspace))


@mcp.tool()
async def jwu_confluence_update(page_id: str, title: Optional[str] = None, body: Optional[str] = None,
                                fmt: str = "storage", message: str = "", dry_run: bool = True,
                                workspace: Optional[str] = None, expected_version: Optional[int] = None) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: новая версия страницы Confluence — заголовок и/или текст целиком
    (None — оставить). Текст заменяется ПОЛНОСТЬЮ: сначала прочитай jwu_confluence_page и
    правь его. dry_run=True — превью (версия, было/стало по заголовку и объёму); после «да»
    — dry_run=False и expected_version из поля version показанного превью. При расхождении
    запросить новое согласие. message — комментарий к версии. Удаления страниц в jwu НЕТ."""
    svc = _full_svc(workspace)
    return _stamp(svc.confluence_update(page_id, title=title, body=body, fmt=fmt, message=message,
                                        dry_run=dry_run, expected_version=expected_version), _resolve(workspace))


@mcp.tool()
async def jwu_video_frames(path: str, every: float = 5, start: Optional[str] = None,
                           end: Optional[str] = None, width: int = 1280, max_frames: int = 60,
                           sheet: bool = True, out_dir: Optional[str] = None) -> dict:
    """Нарезать локальное видео (запись экрана из вложений задачи/PR) на кадры для анализа.

    every — шаг в секундах; start/end — отрезок («90», «1:30», «1m30s»; по умолчанию всё
    видео). На каждом кадре отметка времени. sheet=True — ещё и контактный лист: сетка
    4×4 миниатюр (`sheets`). Порядок: прочитай лист(ы) через Read, найди интересный момент,
    открой нужные кадры (`frames[].path`) целиком; детальнее — повтори с мелким шагом на
    узком отрезке. Видео скачивается так: jwu_attachments(key, download=True,
    kinds=["video"]). Нужен системный ffmpeg. Ничего не отправляет наружу.
    """
    from .core import frames as frames_mod

    res = frames_mod.extract(Path(path), every=every, start=frames_mod.parse_time(start),
                             end=frames_mod.parse_time(end), width=width, max_frames=max_frames,
                             sheet=sheet, out_dir=Path(out_dir) if out_dir else None)
    return res.as_dict()


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_create_preview(workspace: str, target: str, source: str, title: str = "",
                                description: str = "", from_job: Optional[int] = None,
                                reviewers: Optional[list[str]] = None, project: Optional[str] = None,
                                repo: Optional[str] = None) -> dict:
    """Собрать черновик PR без создания и привязки. Не подтверждает права на запись."""
    if not source.strip():
        raise ValueError("Укажите source явно")
    result = _pr_issue_preview_service(workspace).create_pr_for_job(
        project, repo, source=source, target=target, title=title, description=description,
        reviewers=list(reviewers or []), from_job=from_job, dry_run=True)
    return dict(result, workspace=workspace, dry_run=True)


@mcp.tool()
async def jwu_pr_create(
    target: str,
    title: str = "",
    source: Optional[str] = None,
    description: str = "",
    from_job: Optional[int] = None,
    reviewers: Optional[list[str]] = None,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    lifecycle_token: str = "",
    expected_plan: str = "",
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: создать PR (Bitbucket/GitHub) из уже запушенной ветки. Только после
    того, как пользователь увидел заголовок, описание, ветки и ревьюверов и сказал «да».

    from_job — взять заголовок/описание из журнала работы (title/description перекрывают).
    Если хотя бы одно поле берётся из работы, передай expected_plan=plan_id из jwu_pr_create_preview.
    Для назначенной работы нужен исходный lifecycle_token из осмотра до согласования.
    В общем MCP и для работы без копии явно укажи source. При job_linked=False PR уже создан: проверь
    привязку, не повторяй создание.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    if os.environ.get("JWU_MCP_SHARED") == "1" and not (source or "").strip():
        raise ValueError("В общем MCP укажите source явно")
    if from_job is not None and not workspace:
        raise ValueError("Для from_job нужен явный workspace")
    ws = _resolve(workspace)
    svc = _full_svc(workspace)
    result = svc.create_pr_for_job(project, repo, source=source, target=target, title=title,
                                   description=description, reviewers=list(reviewers or []),
                                   from_job=from_job, dry_run=False, expected_plan=expected_plan)
    return _stamp(result, ws)


@mcp.tool()
async def jwu_pr_people(names: Optional[list[str]] = None, workspace: Optional[str] = None) -> dict:
    """Ревьюверы для PR (без записи). Без names — кого пользователь обычно ставит (`usual`,
    по его PR): предложи их вариантами меню. names — как пользователь их назвал словами
    («Макс Тестовский», «Миша Пример», фамилия, логин): по каждому — кандидаты
    (`name` — логин для jwu_pr_create(reviewers=…), `display_name`). Один кандидат — бери;
    несколько — уточни меню; ноль — скажи, кого не нашёл."""
    svc = _full_svc(workspace)
    out: dict = {"usual": svc.usual_reviewers()}
    if names:
        out["found"] = {n: svc.find_people(n) for n in names if n.strip()}
    return _stamp(out, _resolve(workspace))


@mcp.tool()
async def jwu_pr_review(
    pr_id: int,
    status: str,
    text: str = "",
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
    expected_head: str = "",
    user_approved: bool = False,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: мой статус ревью на чужом PR — APPROVED | NEEDS_WORK | UNAPPROVED.
    Только после явного подтверждения пользователя; обычно после ревью субагентом
    (скилл jwu-job-review) и показа выводов.

    text — замечание: у GitHub обязательно для NEEDS_WORK и уходит в отзыв; у Bitbucket
    статус без текста, поэтому текст отправляется отдельным общим комментарием.
    UNAPPROVED (снять апрув) есть только у Bitbucket.

    Укажи workspace, project, repo, исходный expected_head из jwu_pr_head и user_approved=True.
    При смене HEAD повтори проверку и согласование.
    """
    svc = _pr_publication(workspace, project, repo, expected_head, user_approved)
    ws = _resolve(workspace)
    result = svc.pr_review(project, repo, pr_id, status, body=text, expected_head=expected_head)
    comment_id = None
    partial = {}
    if text.strip() and svc.bitbucket is not None:
        try:
            comment_id = svc.pr_comment_add(project, repo, pr_id, text, expected_head=expected_head).get("id")
        except Exception:
            partial = {"comment_confirmed": False, "warning": "Статус выставлен, комментарий не подтверждён. "
                       "Сверьте HEAD и ленту PR, не повторяйте отзыв."}
    return _stamp({"pr": pr_id, "status": status.upper().replace("-", "_"),
                   "comment_id": comment_id, "result": result, **partial}, ws)


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_pr_tasks(
    pr_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
) -> list[dict]:
    """Задачи на комментах PR (Bitbucket tasks) — чек-лист «что поправить»: id, текст,
    state OPEN|RESOLVED, автор, comment_id якоря. Открытые задачи = что ещё не сделано
    по этому PR; закрывай их по мере правок через jwu_pr_task_done. Только Bitbucket.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    return [t.model_dump() for t in svc.pr_tasks(project, repo, pr_id)]


@mcp.tool()
async def jwu_pr_task_add(
    pr_id: int,
    text: str,
    comment_id: Optional[int] = None,
    comment_text: Optional[str] = None,
    path: Optional[str] = None,
    line: Optional[int] = None,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ в Bitbucket: повесить задачу на коммент PR. Звать только после
    явного подтверждения пользователя.

    text — ТЕКСТ ЗАДАЧИ ФОРМУЛИРУЕТ ПОЛЬЗОВАТЕЛЬ, не придумывай его сам; до 10 слов,
    длиннее инструмент отказывает. comment_id — коммент-якорь (любой, включая свой);
    без него jwu оставляет СВОЙ коммент (общий, либо на строку path:line) с текстом
    comment_text (по умолчанию — текст задачи) и вешает задачу на него.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    task = svc.pr_task_add(project, repo, pr_id, text, comment_id=comment_id,
                           comment_text=comment_text, path=path, line=line)
    return _stamp(task.model_dump(), _resolve(workspace))


@mcp.tool()
async def jwu_pr_task_done(
    task_ids: list[int],
    reopen: bool = False,
    workspace: Optional[str] = None,
) -> list[dict]:
    """ВНЕШНЯЯ ЗАПИСЬ в Bitbucket: закрыть задачи PR (RESOLVED) — сделано. reopen=True
    открывает их заново. Одно подтверждение пользователя на всю пачку task_ids.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _full_svc(workspace)
    tasks = svc.pr_task_set_state(list(task_ids), "OPEN" if reopen else "RESOLVED")
    return [_stamp(t.model_dump(), _resolve(workspace)) for t in tasks]


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_builds(
    pr_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """CI PR: сборки по head-коммиту (build-status Bitbucket либо check-runs GitHub),
    очередь CI и автотесты PR.

    review — история ревью PR коротко (без сети; null — кругов нет): open — открытых проблем,
    repeat_rejected — сколько отклонённого снова подняло последнее внешнее ревью, last_external —
    его разбор (новое / повтор / повтор отклонённого / исчезло). Полная — jwu_pr_review_history.
    Ответ: builds (у каждой kind: tests | other — «other» не сборка тестов, напр. ИИ-ревью,
    настройка builds.not_tests), build_state — сводно по сборкам тестов, build_queued — сборка
    ветки стоит в очереди Jenkins, autotests — состояние автотестов PR от аддона (state:
    not_started | queued | running | passed | failed | aborted | unknown, summary — по-русски;
    null — источника нет), queue_error — очередь Jenkins не читается (нет прав у токена).
    ci_history и ci_warning при недоступности источника показывают прошлые сведения с возрастом.
    Они не подтверждают текущее состояние. project/repo — по умолчанию из конфига воркспейса.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _builds_svc(workspace)
    default_project, default_repo = svc.default_pr_ref()
    return _stamp(svc.pr_ci(project or default_project, repo or default_repo, pr_id), _resolve(workspace))


@mcp.tool()
async def jwu_pr_autotests_run(
    pr_id: int,
    expected_head: str,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    options: Optional[dict] = None,
    user_approved: bool = False,
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: запустить автотесты PR (кнопка «Run autotests» и т.п.) через аддон.

    Только после «да» пользователя: user_approved=True, expected_head — полный SHA согласованной
    ревизии PR. При смене ревизии снова покажи PR, SHA и параметры. Сначала посмотри jwu_builds —
    autotests в queued/running значит, что уже ждут или идут, второй запуск не нужен.
    options — параметры источника (что принимает аддон, напр. {"maxfail": 10}); без них —
    как по умолчанию у кнопки. Аддона, умеющего запуск, нет — ошибка.
    """
    if not user_approved:
        raise ValueError("Запуск автотестов — внешнее действие: спроси пользователя и повтори с user_approved=True")
    svc = _builds_svc(workspace)
    return _stamp(svc.run_autotests(project, repo, pr_id, options, expected_head=expected_head), _resolve(workspace))


def _review_call(fn, *args, **kwargs):
    from .core.reviewhist import ReviewError

    try:
        return fn(*args, **kwargs)
    except ReviewError as exc:
        raise ValueError(str(exc)) from None


@mcp.tool()
async def jwu_pr_review_history(
    pr_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    max_chars: int = 5000,
    fetch_comments: bool = False,
    workspace: Optional[str] = None,
) -> dict:
    """История ревью PR для нового круга: отклонено и почему · было исправлено, но подняли снова ·
    открыто · исправлено (проверить регрессию от фикса) · снято без отметки. markdown — как есть.

    Источники: local — наше ревью (записи kind=review в работах по PR), external — внешнее
    (треды PR на строку кода или с задачами; круги, добавленные jwu_review_add). Одна проблема
    в разных кругах сведена в одну (F<id> — номер для jwu_review_fate). Звать ПОСЛЕ своего
    независимого прохода, а не до: иначе ревьюер заякорится на старом. По умолчанию только
    ранее импортированная история. fetch_comments=True обновляет локальные связи и историю
    из журналов и комментариев. counts — проблемы по состояниям, rejected_repeats —
    сколько раз отклонённое поднимали снова.
    """
    if not fetch_comments:
        from .core.reviewhist import cached_history

        return _review_call(cached_history, db_path(), workspace, project, repo, pr_id, max_chars,
                            exact=os.environ.get("JWU_MCP_SHARED") == "1")
    svc = _full_svc(workspace)
    return _stamp(_review_call(svc.pr_review_history, project, repo, pr_id, fetch_comments=fetch_comments,
                               max_chars=max_chars), _resolve(workspace))


@mcp.tool()
async def jwu_review_add(
    pr_id: int,
    findings: list[dict],
    side: str = "local",
    label: str = "",
    commit: str = "",
    verdict: str = "",
    ref: str = "",
    full_pass: bool = True,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Записать круг ревью PR в историю (локально, наружу ничего): находки одного прохода одного
    ревьюера. side — local (наше ревью) | external (всё внешнее); label — подпись как угодно
    (имя агента, логин, «ревью в CI #898»). findings — [{level: blocker|critical|major|important|
    minor|info, text: суть одной строкой, file?, line?, anchor? («I1»), fate?, reason?, fate_commit?}].
    full_pass — ревьюер каждый круг смотрит весь PR (тогда непрозвучавшее в его следующем круге —
    снято). Записи kind=review в работах по PR попадают в историю сами — их сюда не дублируй.
    → round_id, added, matched (какие находки сведены с прошлыми кругами: id → same_as)."""
    from .core import reviewhist

    svc = _full_svc(workspace)
    default_project, default_repo = svc.default_pr_ref()
    ref_pr = reviewhist.PRRef(pr_id, project or default_project, repo or default_repo)
    return _review_call(reviewhist.record_round, svc, ref_pr, side=side, label=label, findings=findings,
                        commit=commit, verdict=verdict, ref=ref, full_pass=full_pass)


@mcp.tool()
async def jwu_review_misses(days: int = 30, workspace: Optional[str] = None) -> dict:
    """Пропуски нашего ревью за days дней по всем PR воркспейса (без сети): что нашёл внешний
    ревьюер (люди, ревью в CI), а наш на том же коде — нет, по категориям (документация, нейминг,
    права и окружение, конкурентность …) с примерами. Отклонённое, «вне PR», «не подтвердилось»
    не считаются. Для предложения правок в описание агента-ревьюера — только предложение,
    правит пользователь. markdown — как есть."""
    from .core import reviewhist

    with _snapshot(workspace) as (store, ws):
        return _stamp(reviewhist.misses(store, days), ws)


@mcp.tool()
async def jwu_review_fate(
    finding_ids: list[str],
    fate: str,
    reason: str = "",
    ref: str = "",
    commit: str = "",
    same_as: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Судьба находок ревью (F<id> из jwu_pr_review_history), локально: fixed (commit — коммит
    фикса) | rejected | out_of_pr | fabricated (по коду не подтверждается) | duplicate (с same_as)
    | "" — снять. rejected/out_of_pr/fabricated — только с reason (довод): по нему следующий круг
    не поднимет это снова. ref — ссылка на ответ в треде или запись журнала. same_as без fate
    нельзя; чтобы только связать две находки — fate=duplicate.
    """
    from .core import reviewhist

    store = _store_only(workspace)
    ids = _review_call(reviewhist.set_fate, store, finding_ids, fate, reason=reason, ref=ref, commit=commit,
                       by=_session_name(store), same_as=same_as)
    return {"updated": [f"F{i}" for i in ids], "fate": fate}


@mcp.tool()
async def jwu_build(
    pr_id: int,
    project: Optional[str] = None,
    repo: Optional[str] = None,
    url: Optional[str] = None,
    workspace: Optional[str] = None,
) -> Optional[dict]:
    """Детальный разбор сборки PR: статус из Bitbucket + причина падения из Jenkins
    (упавшие тест-кейсы, хвост консоли). По умолчанию берётся упавшая сборка по
    head-коммиту; url — конкретная сборка Jenkins. None — если сборок по коммиту нет.

    Не зависит от Jira. Без Jenkins-токена деградирует до статуса из Bitbucket.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _builds_svc(workspace)
    report = svc.build_report(project, repo, pr_id, build_url=url)
    return report.model_dump() if report is not None else None


@mcp.tool()
async def jwu_attachments(
    key: str,
    download: bool = False,
    kinds: Optional[list[str]] = None,
    dest: Optional[str] = None,
    workspace: Optional[str] = None,
    low_disk_ok: bool = False,
) -> dict:
    """Вложения задачи: список с видами и счётчиками; с download=True — скачать в tmp.
    У каждого вложения `referenced_by` — где оно вставлено в текст: "description" и/или
    id комментариев (у комментария есть `images`). Так понятно, к какой реплике скриншот.

    kinds — какие виды качать (image|log|doc|archive|video); по умолчанию все, кроме видео:
    видео качается только явно (kinds=["video"]) — оно тяжёлое. Смотреть его — через
    jwu_video_frames(path). dest — каталог (по умолчанию отдельная папка workspace и задачи).
    low_disk_ok=True — только с согласия на мягкий порог, жёсткий остаётся. При download
    возвращает локальные пути в `downloaded[].path` — их потом читать через Read.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _require_jira(_full_svc(workspace))
    issue = svc.issue(key)
    atts = issue.attachments
    counts: dict[str, int] = {}
    for a in atts:
        counts[a.kind] = counts.get(a.kind, 0) + 1
    payload: dict = {
        "key": key,
        "counts": counts,
        "attachments": [a.model_dump() for a in atts],
    }
    if download:
        dest_dir = Path(dest) if dest else svc.attachments_dir(key)
        downloaded = svc.download_attachments(key, kinds=kinds or None, dest=dest_dir, issue=issue,
                                              low_disk_ok=low_disk_ok)
        payload["dest"] = str(dest_dir)
        payload["downloaded"] = [svc.downloaded_file(att, p, key=key) for att, p in downloaded]
    return payload


@mcp.tool()
async def jwu_job_inspect(workspace: str, job_id: int) -> dict:
    """Локальный осмотр работы без записи и сети. Не выдаёт права. Сверь executor_state,
    checkout, pending и доступ к ресурсам. Исходный lifecycle_token нужен для защищённых
    операций с назначенной работой. Не передавай его другим исполнителям."""
    from .core.job_inspect import inspect_job

    session = _executor_session()
    def run():
        with local_ops.read_workspace(db_path(), workspace, exact=True) as (store, ws):
            return ws, inspect_job(store, job_id, session=session)

    ws, result = await asyncio.to_thread(run)
    _resolved.set(ws)
    return result


@mcp.tool()
async def jwu_jobs(
    task: Optional[str] = None,
    pr: Optional[int] = None,
    status: Optional[str] = None,
    feature: Optional[str] = None,
    on: Optional[str] = None,
    tz: Optional[str] = None,
    full: bool = False,
    workspace: Optional[str] = None,
    job_id: Optional[int] = None,
    summary: bool = False,
) -> list[dict]:
    """Список работ (jobs) воркспейса — по задаче / PR / статусу / локальной фиче. Без сети.

    По умолчанию кратко: без журнала, с числом записей (records_count), последней записью
    (last) и итогом (summary). Для одной работы передайте job_id (номер внутри workspace)
    без фильтров: вернётся список из одной работы или пустой. С full=True — весь её журнал.
    Без job_id full=True возвращает журналы всех найденных работ. Для одной работы
    summary=True возвращает resume: результат, проверки, блокеры и следующий шаг.
    lifecycle_token — версия конкретной работы для закрытия или возобновления, сохраняйте до подтверждения. Done не переоткрывается.

    feature — id или ключ локальной фичи (HOMEJWU-1); нужен там, где Jira не подключена.
    on — YYYY-MM-DD («today» — сегодня): работы с записями за этот день по МЕСТНОМУ времени
    (tz — другой пояс, напр. МСК), с итогом и записями дня — для трекинга и итогов дня."""
    if summary and (job_id is None or full):
        raise ValueError("summary требует job_id без full")
    with _snapshot(workspace) as (store, _):
        if job_id is not None:
            if job_id <= 0 or any(value is not None for value in (task, pr, status, feature, on, tz)):
                raise ValueError("Укажите положительный job_id без фильтров списка")
            job = local_ops.get_job(store, job_id)
            if summary and job:
                return [local_ops.resume_card(store, job)]
            jobs = [job] if job else []
        elif on:
            return local_ops.jobs_on(store, on, tz)[1]
        elif not full:
            return local_ops.job_briefs(store, task=task, pr=pr, status=status, feature=feature)
        else:
            jobs = local_ops.jobs(store, task=task, pr=pr, status=status, feature=feature)
    return [j.model_dump() if full else job_brief(j) for j in jobs]


# --------------------------------------------------------------------------- #
# Планы (core.plans): дерево шагов с зависимостями, ожиданиями и доказательствами
# --------------------------------------------------------------------------- #


def _plans():
    from .core import plans

    return plans


def _plan_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except _plans().PlanError as exc:
        raise ValueError(str(exc)) from exc


@mcp.tool()
async def jwu_plan(key: Optional[str] = None, workspace: Optional[str] = None) -> dict:
    """План целиком (key = PLAN-3): дерево шагов с состояниями, кто делает, где лежит, чем
    проверено, чего ждёт; правила плана и последние события. Для jwu_plan_progress передай
    scope_digest из этого ответа как expected_scope. Поле markdown — готовая сводка,
    используй plan_label выбранного шага. Без key — список планов. done/total — статистика завершения."""
    plans = _plans()
    with _snapshot(workspace) as (store, ws):
        data = _plan_call(plans.view, store, key) if key else {"plans": plans.summaries(store)}
        return _stamp(data, ws)


@mcp.tool()
async def jwu_plan_now(key: Optional[str] = None, workspace: Optional[str] = None) -> dict:
    """Ответ на «чо там / что по плану / что дальше»: по каждому активному плану (или по key) —
    что идёт, что ждёт владельца, что стоит и почему, что можно брать. Для ответа используй plan_label."""
    with _snapshot(workspace) as (store, ws):
        return _stamp(_plan_call(_plans().now, store, key), ws)


@mcp.tool()
async def jwu_plan_next(plan: Optional[str] = None, slots: int = 3, workspace: Optional[str] = None) -> dict:
    """Какие шаги можно брать прямо сейчас: открыты, ничего не ждут (зависимости сделаны,
    ожидания сняты), не владельцу, без открытых подшагов, файлы не пересекаются с идущими.
    Есть план в фокусе — без plan только из него. slots — сколько вернуть."""
    with _snapshot(workspace) as (store, ws):
        return _stamp({"next": _plan_call(_plans().next_steps, store, plan, slots)}, ws)


def _progress_session():
    caller = _request_session_name()
    if not caller:
        raise ValueError("Нужны метаданные чата MCP")
    return caller


@mcp.tool()
async def jwu_plan_progress(workspace: str, step: str, expected_scope: str, status: Optional[str] = None,
                            evidence: Optional[list[dict]] = None, access: str = "") -> dict:
    """Продвинуть открытый шаг (doing/review/done) и добавить проверенные доказательства {kind, text, ref}.
    В локальном профиле согласование неизменённого шага сохраняется при смене чата.
    Первое разрешение на шаг запрашивает MCP через форму, если владелец заранее
    не разрешил локальный прогресс в профиле Build. Не дублируй форму вопросом.
    Только по отдельному поручению владельца при потере чата: access=revoke отзывает право
    на один шаг, access=reassign передаёт его текущему чату. Обязательна отдельная форма,
    без status и evidence. Назначения связанных работ не меняются.
    При отмене или отсутствии формы остановись. Goal сессии не меняется.
    Прочитай jwu_plan(key, workspace) и передай scope_digest как expected_scope. При блокере
    не закрывай шаг. Для needs tests:api укажи kind=tests и ref=job:61:api с номером
    работы и именем набора. Изменение условий согласуй отдельно."""
    import asyncio
    from mcp.types import ClientCapabilities
    from pydantic import BaseModel, Field

    caller = _progress_session()
    plans = _plans()
    if access and (status is not None or evidence is not None):
        raise ValueError("Для отзыва или передачи права не передавайте status и evidence")
    if not workspace or (not access and status is None and not evidence):
        raise ValueError("Нужны точный workspace и статус или доказательство")
    local = os.environ.get("JWU_MCP_SHARED") == "1" and os.environ.get("JWU_LOCAL_PLAN_PROGRESS") == "1"
    with _snapshot(workspace) as (store, ws):
        if ws.slug != workspace:
            raise ValueError("Укажите точный slug в workspace")
        preview = plans.progress_preview(store, step, caller, expected_scope=expected_scope, access=access, local=local)
    include_listed = False
    local_allowed = local and preview and not access and (not preview.available[0][2] or preview.legacy_approval)
    if preview and not local_allowed:
        ctx = mcp.get_context()
        if not ctx.session.check_client_capability(ClientCapabilities(elicitation={"form": {}})):
            raise ValueError("Для согласования прогресса нужна форма MCP")

        class Decision(BaseModel):
            approve: bool = Field(title="Разрешить прогресс указанного шага", strict=True)

        class Selection(Decision):
            include_listed: bool = Field(False, title="Также разрешить все перечисленные шаги", strict=True)

        class ChangeAccess(BaseModel):
            approve: bool = Field(title=("Отозвать и передать право этому чату" if access == "reassign"
                                         else "Отозвать право без передачи"), strict=True)

        schema = ChangeAccess if access else Selection if len(preview.available) > 1 else Decision
        answer = await asyncio.wait_for(ctx.elicit(preview.message, schema), timeout=150)
        if answer.action != "accept" or not answer.data.approve:
            raise ValueError("Прогресс не согласован")
        include_listed = getattr(answer.data, "include_listed", False)
    return plans.record_session_progress(_job_write_store(workspace), step, caller, workspace=workspace,
                                         expected_scope=expected_scope, status=status, evidence=evidence,
                                         approved=preview, include_listed=include_listed, local=local)


@mcp.tool()
async def jwu_plan_create(title: str, goal: str = "", rules: Optional[list[str]] = None,
                          needs: Optional[list[str]] = None, priority: int = 0, focus: bool = False,
                          workspace: Optional[str] = None) -> dict:
    """Новый план воркспейса (локальная запись). goal — цель одной фразой; rules — правила
    владельца для всех шагов («агенты на opus»); needs — какие доказательства нужны для
    «готово» любого шага (tests, build, stand, browser, screenshot, review, owner; code =
    tests|build, ui = browser|screenshot); focus — план в фокусе, остальные ждут."""
    store = _store_only(workspace)
    plan = _plan_call(_plans().create_plan, store, title, goal, rules=rules, needs=needs, priority=priority,
                      focus=focus, by=_request_session_name() or "")
    return _stamp(plan.to_dict(), _resolve(workspace))


@mcp.tool()
async def jwu_plan_edit(plan: str, title: Optional[str] = None, goal: Optional[str] = None,
                        status: Optional[str] = None, priority: Optional[int] = None,
                        focus: Optional[bool] = None, rules: Optional[list[str]] = None,
                        needs: Optional[list[str]] = None, workspace: Optional[str] = None,
                        preview_token: str = "", user_approved: bool = False) -> dict:
    """Изменить план: заголовок, цель, статус (active | paused | done | dropped), приоритет,
    фокус, правила, needs. Переданное заменяет прежнее целиком. При отмене с зависимостями
    покажи affected_labels, после согласия сохранить блокировки повтори с preview_token и user_approved=True."""
    store = _store_only(workspace)
    if status == "dropped" and not user_approved:
        preview = _plan_call(_plans().cancellation_preview, store, plan)
        if preview["affected"]:
            return _stamp({**preview, "applied": False}, _resolve(workspace))
    p = _plan_call(_plans().edit_plan, store, plan, title=title, goal=goal, status=status, priority=priority,
                   focus=focus, rules=rules, needs=needs, by=_request_session_name() or "",
                   preview_token=preview_token, user_approved=user_approved)
    return _stamp(p.to_dict(), _resolve(workspace))


@mcp.tool()
async def jwu_plan_step_add(plan: str, title: str, detail: str = "", key: str = "", parent: str = "",
                            after: Optional[list[str]] = None, waits: Optional[list[dict]] = None,
                            together_with: Optional[list[str]] = None, executor: str = "main",
                            model: str = "", est: str = "", needs: Optional[list[str]] = None,
                            workspace: Optional[str] = None) -> dict:
    """Шаг плана. detail — что сделать, самодостаточно для агента. key — свой ключ («4а»;
    пусто — следующий номер). parent — подшаг чего. after — шаги, которые должны быть
    сделаны раньше («4б» или «PLAN-2/5» из другого плана; круг — отказ). waits — чего ещё
    ждёт: [{kind: question|owner|external|resource, text}]. together_with — вливать вместе.
    executor — main | owner | agent:<имя>. needs — доказательства для «готово» этого шага,
    например tests:api для явного набора с suite_id=api."""
    plans = _plans()
    store = _store_only(workspace)
    st = _plan_call(plans.add_step, store, plan, title, detail=detail, key=key, parent=parent, after=after,
                    waits=waits, together_with=together_with, executor=executor, model=model, est=est,
                    needs=needs, by=_request_session_name() or "")
    p = plans.get_plan(store, plan)
    return _stamp(plans.step_dict(store, p, st), _resolve(workspace))


@mcp.tool()
async def jwu_plan_review_link(step: str, job_id: int, decision: str, workspace: str,
                               dry_run: bool = True, preview_token: str = "", user_approved: bool = False) -> dict:
    """Сверить сомнительную связь шага с работой: confirm или reject. Старые тесты не засчитываются.
    После согласия на превью: dry_run=False, preview_token и user_approved=True."""
    from .core.link_review import link_review_store

    with link_review_store(workspace, apply=not dry_run) as store:
        return _plan_call(_plans().review_link, store, step, job_id, decision,
                          apply=not dry_run, preview_token=preview_token, user_approved=user_approved, by=_request_session_name() or "")


@mcp.tool()
async def jwu_plan_step(
    step: str,
    status: Optional[str] = None,
    evidence: Optional[list[dict]] = None,
    links: Optional[dict] = None,
    leftovers: Optional[list[str]] = None,
    where: Optional[str] = None,
    add_after: Optional[list[str]] = None,
    remove_after: Optional[list[str]] = None,
    add_waits: Optional[list[dict]] = None,
    resolve_waits: Optional[list[int]] = None,
    executor: Optional[str] = None,
    title: Optional[str] = None,
    detail: Optional[str] = None,
    est: Optional[str] = None,
    spent: Optional[str] = None,
    force: bool = False,
    workspace: Optional[str] = None,
    expected_scope: Optional[str] = None,
    preview_token: str = "",
    user_approved: bool = False,
) -> dict:
    """Шаг плана: прочитать (только step) или изменить — с проверкой правил jwu.

    Для обычного прогресса используй jwu_plan_progress в назначенном чате Build.
    Изменение условий согласуй отдельно. Для записи по expected_scope используй jwu_plan_progress.
    При отмене с зависимостями покажи affected_labels и после согласия сохранить блокировки
    повтори с preview_token и user_approved=True.
    step — «PLAN-3/4а». status: todo | doing | review | done | dropped (blocked и
    waiting_owner jwu вычисляет сам). Правила: в doing — когда всё из after сделано и
    ожидания сняты; в done — только с доказательством (evidence: [{kind, text, ref}], kind —
    tests | build | stand | browser | screenshot | review | owner; ref — абсолютный путь к
    файлу, коммит, job:<id> (для tests — последний прогон test-pass с последней известной
    ревизией работы) или http-ссылка; проверяется) и с пустым
    leftovers (остаток — сначала новыми шагами). links — {jobs: [id], commits, files, issue,
    worktree, migrations}: работы шага, файлы (по ним jwu_plan_next разводит параллельные
    шаги). where — none | branch | main | stand | prod. Откат сделанного шага, на котором
    уже строят, — только force=True. В ответе freed — шаги, которые освободились."""
    plans = _plans()
    changing = any(v is not None for v in (status, evidence, links, leftovers, where, add_after, remove_after,
                                           add_waits, resolve_waits, executor, title, detail, est, spent))
    if not changing:
        with _snapshot(workspace) as (store, ws):
            p, st = _plan_call(plans.get_step, store, step)
            data = plans.step_dict(store, p, st)
            data["rules"] = p.rules
            data["events"] = plans.events(store, p, step=st, limit=10)
            return _stamp(data, ws)
    if expected_scope is not None:
        raise ValueError("Для записи по согласованному снимку используйте jwu_plan_progress")
    store = _store_only(workspace)
    if status == "dropped" and not user_approved:
        preview = _plan_call(plans.cancellation_preview, store, step)
        if preview["affected"]:
            return _stamp({**preview, "applied": False}, _resolve(workspace))
    res = _plan_call(plans.update_step, store, step, status=status, evidence=evidence, links=links,
                     preview_token=preview_token, user_approved=user_approved,
                     leftovers=leftovers, where=where, add_after=add_after, remove_after=remove_after,
                     add_waits=add_waits, resolve_waits=resolve_waits, executor=executor, title=title,
                     detail=detail, est=est, spent=spent, force=force, by=_request_session_name() or "", expected_scope=expected_scope)
    data = plans.step_dict(store, res.plan, res.step)
    data["freed"] = res.freed
    if res.freed:
        data["freed_labels"] = [plans.describe_step(store, ref, res.plan) for ref in res.freed]
    if res.hanging:
        data["hanging"] = res.hanging
        labels = [plans.describe_step(store, ref, res.plan) for ref in res.hanging]
        data["note"] = ("на отменённом шаге держатся " + "; ".join(labels)
                        + " — спроси владельца: снять зависимость (remove_after) или отменить и их")
    return _stamp(data, _resolve(workspace))


def _tool(name: str):
    """MCP-инструмент по имени — для Code Mode (core.codemode зовёт те же функции)."""
    return globals()[name]


def _query_allowlist():
    # A client may restrict reads further, never add methods to the core API.
    raw = os.environ.get("JWU_QUERY_TOOLS")
    return None if raw is None else _query_tools.intersection(raw.split(","))


@mcp.tool()
async def jwu_query(code: str, workspace: Optional[str] = None) -> dict:
    """Code Mode: Python-скрипт против API jwu (ТОЛЬКО ЧТЕНИЕ) — вместо цепочки вызовов.

    Когда нужно несколько чтений подряд или из большого ответа нужна выжимка («по каждому
    моему PR — сборки и автотесты», «номера активных работ по фиче», «задача + PR + сборки
    одним итогом») — напиши скрипт: `jwu.<метод>(...)` зовёт те же функции, что инструменты
    jwu_*, а в ответ приходит только итог (переменная `result` или последнее выражение) и
    print. Методы и сигнатуры — jwu_query_help(). Скрипт в песочнице: без файлов, сети,
    импорта и записи; запись — отдельными инструментами после «да». В ответе — calls: какие
    вызовы сделаны и сколько весили.
    """
    with _snapshot(workspace) as (_, ws):
        slug = ws.slug
    token = _query_workspace.set(ws)
    services = {}
    readers = _read_services.set(services)
    try:
        return _stamp(await codemode.run(code, _tool, slug, allowed=_query_allowlist()), ws)
    finally:
        _read_services.reset(readers)
        _query_workspace.reset(token)
        for svc in services.values():
            svc.close()


@mcp.tool()
async def jwu_query_help() -> dict:
    """Шпаргалка Code Mode: методы jwu.* для jwu_query, сигнатуры, лимиты и пример."""
    from .core import codemode

    return {"markdown": codemode.help_md(_tool, allowed=_query_allowlist())}


# --------------------------------------------------------------------------- #
# Инструменты (write). Локальная память — кроме jwu_worklog (внешняя запись в Jira).
# --------------------------------------------------------------------------- #


@mcp.tool()
async def jwu_workspace_suggest(path: Optional[str] = None) -> dict:
    """ЧТО стоит завести для папки: имя воркспейса, какие репозитории привязать, какие теги.

    Ничего не создаёт — только предложение, показать его пользователю и спросить.
    Если папка уже привязана, вернёт `already_bound` и текущий воркспейс: тогда заводить
    новый не надо, максимум добавить папки (jwu_workspace_add_path) или теги.
    Применять — jwu_workspace_create + jwu_workspace_add_path.
    """
    store = _registry()
    sg = ws_mod.suggest(store, path)
    return {
        "path": sg.path,
        "already_bound": sg.already_bound,
        "workspace": sg.workspace.slug if sg.workspace else None,
        "suggested": {
            "slug": sg.slug,
            "name": sg.name,
            "paths": sg.suggested_paths,
            "tags": sg.suggested_tags,
        },
        "repos": [{"root": r.root, "name": r.name, "branch": r.branch} for r in sg.repos],
        "jwu_version": _version(),
    }


@mcp.tool()
async def jwu_workspace_create(
    slug: str,
    name: str = "",
    provider: str = "local",
    bitbucket: bool = False,
    paths: Optional[list[str]] = None,
    tags: Optional[list[str]] = None,
    use: bool = False,
) -> dict:
    """Создать воркспейс — контур со своими папками, провайдером и данными.

    slug — короткое имя латиницей (home-jwu, work). paths — папки, которые сразу
    привязать: по ним jwu потом определяет воркспейс автоматически.
    provider — ОДИН источник задач и PR: `local` (свои фичи, ничего снаружи),
    `jira` (Jira + Bitbucket + Jenkins) или `github` (Issues + PR + Actions).
    По умолчанию контур локальный, креды не нужны вовсе; доступы настраиваются потом
    командой `jwu configure -W <slug>`. bitbucket=True имеет смысл только у jira.
    use=True делает воркспейс активным по умолчанию для команд вне привязанных папок.
    """
    store = _registry()
    try:
        ws = ws_mod.create(store, slug, name=name, provider=provider, bitbucket=bitbucket,
                           paths=list(paths or []), tags=list(tags or []))
    except ws_mod.WorkspaceError as exc:
        raise ValueError(str(exc))
    if use:
        ws_mod.set_active(store, ws)
    return _workspace_payload(store, ws)


@mcp.tool()
async def jwu_workspace_provider(
    provider: str,
    bitbucket: Optional[bool] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Сменить провайдера контура: `local` | `jira` | `github`.

    Провайдер — единственный источник задач и PR; смешивать их нельзя. Локальные данные
    (работы, фичи, заметки, правила) при смене остаются на месте. После смены нужны
    доступы: `jwu configure -W <slug>`.
    """
    store = _registry()
    ws = _resolve(workspace)
    try:
        updated = ws_mod.set_provider(store, ws, provider, bitbucket=bitbucket)
    except ws_mod.WorkspaceError as exc:
        raise ValueError(str(exc))
    return _workspace_payload(store, updated)


@mcp.tool()
async def jwu_workspace_add_path(
    path: str,
    label: str = "",
    tags: Optional[list[str]] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Привязать папку к воркспейсу — по ней он и будет определяться автоматически.

    Путь приводится к абсолютному (симлинки резолвятся). Одна папка принадлежит ровно
    одному воркспейсу; у вложенных папок выигрывает самая глубокая привязка.
    Несуществующая папка — не ошибка (может быть на внешнем диске), придёт `warning`.
    tags — метки для поиска («legacy-бэкенд», «новая-версия»), см. jwu_workspace_paths.
    """
    store = _registry()
    ws = _resolve(workspace)
    try:
        norm, warning = ws_mod.add_path(store, ws, path, label, tags=list(tags or []))
    except ws_mod.WorkspaceError as exc:
        raise ValueError(str(exc))
    payload = _workspace_payload(store, local_ops.workspace(store, ws.id) or ws)
    payload.update({"added_path": norm, "warning": warning})
    return payload


@mcp.tool()
async def jwu_workspace_remove_path(
    path: str,
    workspace: Optional[str] = None,
) -> dict:
    """Отвязать папку от воркспейса (сама папка на диске не трогается)."""
    store = _registry()
    ws = _resolve(workspace)
    norm = ws_mod.normalize_path(path)
    removed = local_ops.remove_path(store, norm, ws.id)
    if not removed:
        raise ValueError(f"Папка {norm} не привязана к воркспейсу «{ws.slug}»")
    payload = _workspace_payload(store, local_ops.workspace(store, ws.id) or ws)
    payload["removed_path"] = norm
    return payload


@mcp.tool()
async def jwu_workspace_paths(
    tag: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """ГДЕ ЛЕЖИТ КОД воркспейса: его папки с тегами (и список известных тегов).

    Основной код проекта находится ИМЕННО в этих папках — ищи и правь в них, а не
    где придётся. tag — фильтр: «legacy-бэкенд», «новая-версия», «фронт» и т.п.
    """
    with _snapshot(workspace) as (store, ws):
        return {"workspace": ws.slug, "tag": tag,
                "paths": [p.model_dump() for p in local_ops.paths(store, ws.id, tag=tag)],
                "known_tags": local_ops.tags(store, ws.id)}


@mcp.tool()
async def jwu_workspace_tag(
    path: str,
    add: Optional[list[str]] = None,
    remove: Optional[list[str]] = None,
    replace: Optional[list[str]] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Проставить папке теги — чтобы потом было понятно, где что лежит.

    add — добавить, remove — убрать, replace — заменить весь набор. Теги произвольные
    («legacy-бэкенд», «новая-версия»); по ним ищет jwu_workspace_paths(tag=…).
    Папка должна быть уже привязана (jwu_workspace_add_path).
    """
    store = _registry()
    ws = _resolve(workspace)
    norm = ws_mod.normalize_path(path)
    row = next((p for p in local_ops.paths(store, ws.id) if p.path == norm), None)
    if row is None:
        raise ValueError(
            f"Папка {norm} не привязана к воркспейсу «{ws.slug}» — сначала jwu_workspace_add_path"
        )
    tags = local_ops.tag_path(store, row, replace, add, remove)
    return {"path": norm, "tags": tags, "workspace": ws.slug}


@mcp.tool()
async def jwu_rules(
    kind: Optional[str] = None,
    tag: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Правила установки и воркспейса: что нельзя делать и как работать.

    Это знание о проекте, которого нет в коде: запреты (⛔ constraint — обязательны
    к исполнению), инструкции (howto — как поднять стенд, прогнать тесты), соглашения
    (convention — ветки, формат коммита), грабли (gotcha) и справка (info).

    tag — тег папки («legacy-бэкенд», «фронт»): вернёт правила ЭТОГО репозитория ПЛЮС
    общие. Вызывай с тегом, как только понял, где именно правишь: в
    jwu_workspace_current правила с тегами приходят только списком, без текста.
    """
    if kind is not None and kind not in WORKSPACE_RULE_KINDS:
        raise ValueError(f"Недопустимый тип {kind!r}. "
                         f"Допустимо: {', '.join(WORKSPACE_RULE_KINDS)}")
    with _snapshot(workspace) as (store, ws):
        result = {"workspace": ws.slug, "tag": tag, "known_tags": local_ops.tags(store, ws.id)}
        if kind is None:
            result["rules_md"] = local_ops.rules_markdown(store, tag) or "правил в этом воркспейсе нет"
        else:
            rows = local_ops.rules(store, kind=kind, tag=tag, include_global=True)
            result["kind"] = kind
            result["rules_md"] = "\n".join(
                f"- #{r.id} {'[установка] ' if r.scope == 'global' else ''}{r.title}"
                + (f"\n      {r.text}" if r.text else "") for r in rows) or "правил такого типа нет"
        return result


def _rule_store(workspace: Optional[str], global_: bool) -> Store:
    if global_:
        if workspace is not None:
            raise ValueError("У правила установки не указывайте workspace")
        return _registry()
    return _store_only(workspace)


@mcp.tool()
async def jwu_rule_add(
    title: str,
    text: str = "",
    kind: str = "info",
    tag: str = "",
    user_approved: bool = False,
    workspace: Optional[str] = None,
    global_: bool = False,
) -> dict:
    """Записать правило воркспейса — то, что должно пережить эту сессию.

    ⛔ ТОЛЬКО с явного «да» пользователя на эту формулировку. Сначала покажи title и text,
    спроси «сохранить правило?», дождись «да» — и только тогда user_approved=True. Без
    него инструмент откажет. Свои выводы, «прецеденты» и разовые находки сессии — НЕ
    правила: это журнал работы (jwu_job_add) или заметка на задаче (jwu_note).

    Зови, когда пользователь формулирует что-то про ПРОЕКТ, а не про текущую задачу:
    «никогда не пушь в develop», «стенд поднимается так-то», «фронт лежит там-то».
    Разовое ограничение конкретного цикла работы — это jwu_job_add(kind='constraint'),
    а не правило.

    title — суть одной строкой (её видно в списках), text — подробности (можно
    многострочные). kind: constraint | howto | info | convention | gotcha.
    tag — тег папки; без него правило действует во всём воркспейсе. Для всех
    воркспейсов установки передай global_=True, без workspace и тега; явно
    согласуй область действия вместе с текстом.
    """
    if not user_approved:
        raise ValueError("Правила воркспейса пишутся только с явного «да» пользователя на ЭТУ "
                         "формулировку. Покажи ему title и text, спроси «сохранить правило?» и "
                         "вызови снова с user_approved=True. Сам не решай.")
    if kind not in WORKSPACE_RULE_KINDS:
        raise ValueError(f"Недопустимый тип {kind!r}. "
                         f"Допустимо: {', '.join(WORKSPACE_RULE_KINDS)}")
    store = _rule_store(workspace, global_)
    return local_ops.add_rule(store, title, text=text, kind=kind, tag=tag, global_=global_).model_dump()


@mcp.tool()
async def jwu_rule_edit(
    rule_id: int,
    title: Optional[str] = None,
    text: Optional[str] = None,
    kind: Optional[str] = None,
    tag: Optional[str] = None,
    user_approved: bool = False,
    workspace: Optional[str] = None,
    global_: bool = False,
) -> dict:
    """Изменить правило воркспейса. Передавай только те поля, что меняешь.

    ⛔ ТОЛЬКО с явного «да» пользователя на новую формулировку и область действия.
    Для установки передай global_=True, без workspace и тега.
    """
    if not user_approved:
        raise ValueError("Правила воркспейса пишутся только с явного «да» пользователя на ЭТУ "
                         "формулировку. Покажи ему title и text, спроси «сохранить правило?» и "
                         "вызови снова с user_approved=True. Сам не решай.")
    if kind is not None and kind not in WORKSPACE_RULE_KINDS:
        raise ValueError(f"Недопустимый тип {kind!r}. "
                         f"Допустимо: {', '.join(WORKSPACE_RULE_KINDS)}")
    store = _rule_store(workspace, global_)
    if local_ops.rule(store, rule_id, global_=global_) is None:
        raise ValueError(f"Правило #{rule_id} не найдено в указанной области")
    local_ops.update_rule(store, rule_id, title=title, text=text, kind=kind, tag=tag, global_=global_)
    return local_ops.rule(store, rule_id, global_=global_).model_dump()


@mcp.tool()
async def jwu_rule_rm(rule_id: int, user_approved: bool = False,
                      workspace: Optional[str] = None, global_: bool = False) -> dict:
    """Удалить правило воркспейса (правило устарело / больше не действует).

    ⛔ ТОЛЬКО с явного «да» пользователя (user_approved=True).
    Для установки передай global_=True, без workspace.
    """
    if not user_approved:
        raise ValueError("Правила воркспейса пишутся только с явного «да» пользователя на ЭТУ "
                         "формулировку. Покажи ему title и text, спроси «сохранить правило?» и "
                         "вызови снова с user_approved=True. Сам не решай.")
    store = _rule_store(workspace, global_)
    rule = local_ops.rule(store, rule_id, global_=global_)
    if rule is None:
        raise ValueError(f"Правило #{rule_id} не найдено в указанной области")
    local_ops.delete_rule(store, rule_id, global_=global_)
    return {"removed": rule.model_dump()}


@mcp.tool()
async def jwu_workspace_use(workspace: str) -> dict:
    """Сделать воркспейс активным по умолчанию.

    ПОБОЧНЫЙ ЭФФЕКТ: это меняет выбор и для CLI пользователя, и для дашборда — там, где
    папка не привязана ни к одному воркспейсу. Если нужно просто выполнить одну операцию
    в другом контуре, не переключай активный, а передай `workspace=` в нужный инструмент.
    """
    store = _registry()
    ws = ws_mod.find_workspace(store, workspace)
    if ws is None:
        known = ", ".join(w.slug for w in local_ops.contexts(store)) or "—"
        raise ValueError(f"Воркспейс {workspace!r} не найден. Известные: {known}")
    ws_mod.set_active(store, ws)
    return _workspace_payload(store, ws)


@mcp.tool()
async def jwu_feature_add(
    title: str,
    description: str = "",
    priority: str = "",
    workspace: Optional[str] = None,
) -> dict:
    """Завести локальную фичу — якорь работы там, где Jira не подключена.

    Ключ (напр. HOMEJWU-1) генерируется автоматически и годится как префикс ветки.
    """
    ws = _resolve(workspace)
    return _stamp(local_ops.create_feature(_store_only(workspace),
        title, description=description, priority=priority).model_dump(), ws)


@mcp.tool()
async def jwu_feature_status(
    feature: str,
    status: str,
    workspace: Optional[str] = None,
) -> dict:
    """Сменить статус локальной фичи: open | in_progress | review | done | cancelled.

    feature — id или ключ (HOMEJWU-1).
    """
    if status not in LOCAL_FEATURE_STATUSES:
        raise ValueError(f"Недопустимый статус {status!r}. "
                         f"Допустимо: {', '.join(LOCAL_FEATURE_STATUSES)}")
    store = _store_only(workspace)
    row = local_ops.feature(store, feature)
    if row is None:
        raise ValueError(f"Фича {feature!r} не найдена в этом воркспейсе")
    local_ops.update_feature(store, row.id, status=status)
    return {"ok": True, "key": row.key, "status": status}


@mcp.tool()
async def jwu_note(key: str, text: str, kind: str = "context", pin: bool = False,
                   workspace: Optional[str] = None) -> dict:
    """Заметка-контекст в локальную память (наружу не постит) по ЛЮБОМУ ключу: задача
    PROJ-1, PR PROJ/repo#42 (см. pr_note_key), ветка. kind — context | decision | gotcha |
    todo | status; status — одна закреплённая строка «почему висит / что сейчас», её
    видно в jwu prs, дневном анализе и дашборде. Читается там, где сущность открывают:
    jwu_task, jwu_pr, jwu_context, handoff — без поиска работы.
    """
    ws = _resolve(workspace)
    return _stamp(local_ops.add_note(_store_only(workspace), key, text, kind=kind, pinned=pin).model_dump(), ws)


@mcp.tool()
async def jwu_notes(key: str, workspace: Optional[str] = None) -> list[dict]:
    """Заметки-контекст по ключу (задача, PR PROJ/repo#42, ветка). Без сети."""
    with _snapshot(workspace) as (store, _):
        return [n.model_dump() for n in local_ops.notes(store, key)]


@mcp.tool()
async def jwu_context(key: str, workspace: Optional[str] = None) -> dict:
    """Что я знаю по задаче или PR БЕЗ разбора работ и без сети: заметки-контекст
    (закреплённый status первым), последняя работа с её последней записью и git-состоянием,
    у PR — снапшот последнего синка (состояние, сборка, задачи). Ключ: PROJ-1 либо PROJ/repo#42.

    Зови первым, когда открываешь задачу/PR в новой сессии: обычно этого хватает, чтобы
    понять «где мы», а jwu_job_handoff нужен уже для продолжения конкретной работы.
    """
    with _snapshot(workspace) as (store, _):
        return _local_context(store, key)


def _local_context(store, key):
    import re as _re

    notes = local_ops.notes(store, key)
    payload: dict = {
        "key": key,
        "status": next((n.text for n in reversed(notes) if n.kind == "status" and n.pinned), ""),
        "notes": [n.model_dump() for n in notes],
    }
    match = _re.match(r"^(?P<project>[^/#]+)/(?P<repo>[^#]+)#(?P<id>\d+)$", key)
    if match:
        pr_id = int(match.group("id"))
        jobs = local_ops.pr_jobs(store, pr_id, match.group("project"), match.group("repo"))
        snap = next((p for p in local_ops.prs(store)
                     if p.id == pr_id and p.project == match.group("project") and p.repository == match.group("repo")), None)
        if snap is not None:
            payload["pr"] = {
                "title": snap.title, "state": snap.state, "conflicted": snap.conflicted,
                "ci_history": snap.ci_history, "ci_warning": snap.ci_warning,
                "build_state": snap.build_state, "tasks_open": snap.tasks_open,
                "ci_unavailable": snap.ci_unavailable, "queue_unavailable": snap.queue_unavailable,
                "reviewers": [{"name": r.display_name or r.name, "status": r.status} for r in snap.reviewers],
                "updated": snap.updated,
            }
    else:
        jobs = local_ops.jobs(store, task=key)
        snap_issue = next((i for i in local_ops.issues(store) if i.key == key), None)
        if snap_issue is not None:
            payload["task"] = {"summary": snap_issue.summary, "status": snap_issue.status,
                               "assignee": snap_issue.assignee, "updated": snap_issue.updated}
        try:
            from .core import branches as br

            found = br.collect(br.workspace_roots(store), key=key)
            payload["branches"] = [{**b.as_dict(), "summary": br.summary_line(b)} for b in found[:10]]
        except Exception:  # noqa: BLE001 — git недоступен: контекст всё равно полезен
            payload["branches"] = []
    if jobs:
        last = jobs[0]
        rec = last.records[-1] if last.records else None
        payload["last_job"] = {
            "id": last.id, "status": last.status, "title": last.title, "updated_at": last.updated_at,
            "last_record": rec.model_dump() if rec else None,
            "branch": next((r.branch for r in reversed(last.records) if r.branch), ""),
            "commit": next((r.commit for r in reversed(last.records) if r.commit), ""),
            "prs": [p.model_dump() for p in last.prs],
        }
        payload["jobs_total"] = len(jobs)
    return payload


@mcp.tool()
async def jwu_feature_edit(
    ref: str,
    title: Optional[str] = None,
    description: Optional[str] = None,
    priority: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Изменить локальную фичу (ref — id или ключ вида HOMEJWU-1).

    Передавай только те поля, что меняешь. Смена статуса — отдельный jwu_feature_status.
    """
    store = _store_only(workspace)
    feature = local_ops.feature(store, ref)
    if feature is None:
        raise ValueError(f"Фича {ref!r} не найдена в этом воркспейсе")
    local_ops.update_feature(store, feature.id, title=title, description=description,
                         priority=priority)
    return _stamp(local_ops.feature(store, feature.id).model_dump(), _resolve(workspace))


@mcp.tool()
async def jwu_feature_rm(ref: str, workspace: Optional[str] = None) -> dict:
    """Удалить локальную фичу. Работы по ней остаются, но теряют якорь.

    Необратимо — зови только по явной просьбе пользователя. Если фича просто больше
    не актуальна, честнее сменить статус на cancelled (jwu_feature_status).
    """
    store = _store_only(workspace)
    feature = local_ops.feature(store, ref)
    if feature is None:
        raise ValueError(f"Фича {ref!r} не найдена в этом воркспейсе")
    linked = local_ops.feature_jobs(store, feature.id)
    local_ops.delete_feature(store, feature.id)
    return _stamp({"removed": feature.model_dump(), "jobs_unanchored": len(linked)},
                  _resolve(workspace))


@mcp.tool()
async def jwu_job_start(
    task_key: str = "",
    title: str = "",
    feature: Optional[str] = None,
    step: str = "",
    workspace: Optional[str] = None,
) -> dict:
    """Начать НОВУЮ работу (job). Возвращает созданную работу + список уже существующих
    работ по тому же якорю (их не продолжаем — всегда новый цикл = новая работа).

    В общем MCP проверенный чат назначается сразу. Сверьте executor_state=mine через jwu_job_inspect.
    Якорь: ключ задачи Jira (task_key) ЛИБО локальная фича (feature — id или ключ).
    Без обоих работа заводится без якоря — тогда обязателен title. step — шаг плана
    («PLAN-3/4а»), который делает эта работа: работа привяжется к нему (plan_step в ответе)."""
    store = _job_write_store(workspace)
    from .core import jobspace

    context = local_ops.context(store)
    caller = _request_session_name() or ""
    if os.environ.get("JWU_MCP_SHARED") == "1" and not caller:
        raise ValueError("Для старта через общий MCP нужен подтверждённый чат. Работа не создана.")
    job, existing, display = local_ops.start_job(store, task_key=task_key, title=title, feature=feature,
                                                 step=step, by=caller, executor=caller)
    payload = job.model_dump()
    payload["docker"] = jobspace.docker_names(job)    # метка и compose-проект стенда — брать как есть
    payload["existing_jobs"] = existing
    # Контекст проекта приезжает ровно в момент старта работы: даже если скилл пропустил
    # шаг с jwu_workspace_current, папки с тегами и правила окажутся в контексте ДО правок.
    if step:
        payload["plan_step"] = step
        payload.update(display)
    payload.update(context)
    return _with_version(_stamp(payload, _resolve(workspace)))


@mcp.tool()
async def jwu_job_add(
    job_id: int,
    text: str,
    kind: str = "note",
    status: Optional[str] = None,
    cwd: Optional[str] = None,
    workspace: Optional[str] = None,
    suite_id: str = "",
    resolves_id: Optional[int] = None,
    supersedes_id: Optional[int] = None,
    lifecycle_token: str = "",
) -> dict:
    """Добавить запись в работу (фаза/пункт/замечание/баг/прогон тестов и т.п.).

    kind — один из: phase, note, decision, remark, constraint, warning, bug,
    bug-resolved, test-pass, test-fail, todo, blocker, next, review, summary. Для test-pass/test-fail можно
    указать suite_id (например api для требования tests:api и ссылки job:61:api). status — "done" у фаз;
    resolves_id закрывает todo или blocker, supersedes_id заменяет decision или next.
    Укажи номер записи того же типа в этой работе.
    для bug-resolved укажи status="bug:<ID записи bug>" (обязательно при нескольких багах).
    summary — одна строка простыми словами, что сделано за шаг («перенёс правку в 10.8,
    починил тесты»): без хешей, путей и номеров сборок. Её показывает сводка дня в Telegram
    и берёт трекинг времени — ставь в конце каждого законченного куска работы.
    К записи прикладываются ветка и коммит HEAD только при явно переданном cwd.
    Для выделенной копии проверяются связь с основным репозиторием и ветка. При rebase этой
    ветки с detached HEAD записывается только коммит. В Git ничего не пишется.

    workspace — явно проверенный slug работы, не рабочая папка MCP-сервера.
    """
    from .core.todo import SESSION_MARK

    if kind == "note" and text.startswith(SESSION_MARK):
        raise ValueError("Метка владельца записывается только при штатном взятии работы")
    if kind not in JOB_RECORD_KINDS:
        raise ValueError(f"Недопустимый kind {kind!r}. Допустимо: {', '.join(JOB_RECORD_KINDS)}")
    from .core.jobgit import add_record

    rec = add_record(_job_write_store(workspace), job_id, text, kind=kind, status=status, cwd=cwd, suite_id=suite_id,
                     resolves_id=resolves_id, supersedes_id=supersedes_id)
    return _stamp(rec.model_dump(), _resolve(workspace))


@mcp.tool()
async def jwu_job_handoff(
    job_id: int,
    offline: bool = False,
    save: bool = False,
    workspace: Optional[str] = None,
    lifecycle_token: str = "",
) -> dict:
    """Передача работы другой сессии: самодостаточный markdown-промпт (поле `markdown`)
    по логу работы — задача, ветка и коммит из проверенной копии или истории, что сделано / что
    осталось, запреты и решения, состояние PR (блокеры, открытые задачи на комментах,
    замечания без ответа), правила воркспейса и шаги «как продолжить».

    offline=True — без сети (задача и PR из снапшотов последнего синка). save=True —
    записать выжимку заметкой-контекстом на задачу и PR (jwu_context их покажет).

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core.job_summary import safe_text

    svc = None
    if not offline:
        try:
            svc = _full_svc(workspace)
        except Exception:  # noqa: BLE001 — нет доступов: соберём из памяти
            svc = None
    if save:
        store = _job_write_store(workspace)
        ws = _resolve(workspace)
        data = local_ops.handoff_data(store, job_id, svc)
        keys = local_ops.save_handoff(store, data)
    else:
        with _snapshot(workspace) as (store, ws):
            data = local_ops.handoff_data(store, job_id, svc)
        keys = []
    job = data.job
    payload = _stamp({
        "job_id": job.id, "anchor": job.anchor, "branch": data.branch, "commit": data.commit,
        "issue_source": data.issue_source,
        "open_tasks": [{**t.model_dump(), "text": safe_text(t.text)} for p in data.prs for t in p.open_tasks],
        "markdown": handoff.render(data),
    }, ws)
    payload["context_notes"] = keys
    return payload


@mcp.tool()
async def jwu_job_link(job_id: int, pr: int, project: str = "", repo: str = "",
                       workspace: Optional[str] = None, lifecycle_token: str = "") -> dict:
    """Привязать PR к работе (project — ключ проекта Bitbucket, repo — slug)."""
    store = _job_write_store(workspace)
    if local_ops.get_job(store, job_id) is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    local_ops.link_pr(store, job_id, pr, project=project, repo=repo)
    return _stamp({"ok": True, "job_id": job_id, "pr": pr, "project": project, "repo": repo},
                  _resolve(workspace))


@mcp.tool()
async def jwu_job_status(job_id: int, status: str, workspace: Optional[str] = None,
                         lifecycle_token: str = "") -> dict:
    """Сменить статус работы: active | done | paused | cancelled. Done — конечный статус. Нужен исходный lifecycle_token из jwu_jobs."""
    if status not in JOB_STATUSES:
        raise ValueError(f"Недопустимый статус {status!r}. Допустимо: {', '.join(JOB_STATUSES)}")
    store = _job_write_store(workspace)
    written, keys = local_ops.transition(store, job_id, status, lifecycle_token=lifecycle_token,
                                         session=_executor_session())
    payload = {"ok": True, "job_id": job_id, "status": status, "context_notes": keys}
    if status == "done" and not written:
        payload["already_closed"] = True
    return _stamp(payload, _resolve(workspace))



@mcp.tool()
async def jwu_job_close(job_id: int, summary: str, cleanup: bool = False,
                        workspace: Optional[str] = None,
                        lifecycle_token: str = "", request_cleanup: Optional[bool] = None,
                        request_archive: Optional[bool] = None) -> dict:
    """Закрыть работу в явно указанном workspace, сохранив ресурсы. Уборка — только по отдельному выбору.

    summary — одна строка для трекинга. Передавайте cleanup=False. Для уборки отдельно
    сверьте jwu_job_resources, полномочия и точное превью соответствующей операции.
    Для обычного закрытия передайте lifecycle_token из снимка jwu_jobs до согласования.
    request_cleanup и request_archive фиксируют отдельные решения владельца: true — поручено,
    false — остановлено, пропуск — без изменения. Сами по себе не дают прав и ничего не удаляют.
    При порученной уборке после закрытия возьмите версию закрытой работы для jwu_closed_cleanup_step.
    При потере ответа повторите исходный запрос с тем же токеном. already_closed сообщает
    только о существующем статусе done: итог, журнал и заметки этим вызовом не менялись.
    """
    from .core.jobspace import JobSpaceError

    if not summary.strip():
        raise ValueError("summary обязателен: одна строка простыми словами, что сделано")
    store = _job_write_store(workspace)
    if cleanup:
        if request_cleanup is not None or request_archive is not None:
            raise ValueError("Для записи решений передайте cleanup=false.")
        job = local_ops.get_job(store, job_id)
        if job is None:
            raise ValueError(f"Работа #{job_id} не найдена")
        if job.status != "done":
            raise ValueError("Закрытие сохраняет ресурсы; jwu_job_resources показывает инвентарь; после уборки используйте jwu_job_reconcile")
        already_closed, keys = True, []
    else:
        try:
            already_closed, keys = local_ops.close_job(
                store, job_id, summary=summary, lifecycle_token=lifecycle_token, session=_executor_session(),
                request_cleanup=request_cleanup, request_archive=request_archive)
        except JobSpaceError as exc:
            raise ValueError(str(exc)) from exc
    payload = {"ok": True, "job_id": job_id, "closed": True, "context_notes": keys, "cleanup": None}
    if already_closed:
        payload["already_closed"] = True
    return _stamp(payload, _resolve(workspace))


async def _job_decision(message):
    from mcp.types import ClientCapabilities
    from pydantic import BaseModel, Field

    ctx = mcp.get_context()
    if not ctx.session.check_client_capability(ClientCapabilities(elicitation={"form": {}})):
        raise ValueError("Для разового разрешения владельца нужна форма MCP.")

    class Approval(BaseModel):
        approve: bool = Field(title="Разрешить только показанную операцию", strict=True)

    try:
        answer = await asyncio.wait_for(ctx.elicit(message, Approval), timeout=150)
    except asyncio.TimeoutError as exc:
        raise ValueError("За 150 секунд клиент не передал ответ. Операция не выполнялась. "
                         "Это тайм-аут, решение владельца не получено.") from exc
    if answer.action != "accept" or not answer.data or not answer.data.approve:
        raise ValueError("Операция не согласована.")


async def _confirm_job(workspace, number, generation, caller, operation, snapshot, message, label, description):
    """OpenCode's native question survives a disconnected client and a restarted MCP server."""
    sid = _request_session_fields().get("ai.opencode/sessionID")
    if not sid or not os.environ.get("JWU_OPENCODE_CLI"):
        await _job_decision(message)
        return None
    from .core import job_decision
    from .opencode_cleanup import question_answer

    header = "Уборка"
    question = {"questions": [dict(header=header, question=message,
                                  options=[dict(label=label, description=description),
                                           dict(label="Оставить как есть",
                                                description="Сохранить ресурсы и текущие полномочия.")])]}
    def check():
        with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
            reply = job_decision.resolve(store, number, generation, caller, operation, snapshot, question,
                                         lambda prompt, since: question_answer(sid, caller, prompt, since))
            if callable(reply):
                return reply
            if reply is not None:
                return _stamp(dict(reply, job_id=number, applied=False), ws)
    return await asyncio.to_thread(check)


@mcp.tool()
async def jwu_job_reopen(job_id: int, workspace: Optional[str] = None, lifecycle_token: str = "",
                         assign_current: bool = False, expected_scope: str = "") -> dict:
    """По поручению продолжить здесь передай assign_current=True и lifecycle_token из осмотра.
    Текущий чат принимает работу без участия прежнего чата и повторного вопроса.
    Активная работа остаётся активной. Для paused или cancelled требуется поручение возобновить.
    Для done передай expected_scope из cleanup_scope: меняется только исполнитель уборки.
    Ничего не удаляет и не снимает остановку.
    После смены сверь jwu_job_inspect и jwu_job_resources. Для чтения назначение не меняй."""
    store = _job_write_store(workspace)
    was = local_ops.reopen_job(store, job_id, lifecycle_token=lifecycle_token,
                               session=_executor_session(), assign_current=assign_current, expected_scope=expected_scope)
    return _stamp({"ok": True, "job_id": job_id, "was": was, "assigned": assign_current}, _resolve(workspace))


@mcp.tool()
async def jwu_job_worktree(job_id: int, repo: str, branch: str = "", base: str = "",
                           low_disk_ok: bool = False, workspace: Optional[str] = None,
                           user_approved: bool = False, lifecycle_token: str = "") -> dict:
    """Рабочая копия (git worktree) репозитория для работы — ТОЛЬКО когда будут правки кода.

    Для той же ветки открытого PR автоматически используется проверенная чистая копия завершённой работы.
    При единственном pending=worktree_registration и next_check=verify_registration либо после отказа из-за занятой ветки назначенный чат
    может сверить её тем же вызовом с исходной веткой, репозиторием и lifecycle_token.
    Новая копия ложится в общую папку воркспейса (jobs.dir) с номером работы в имени
    (<repo>-job<id>-<ключ>). На работу не более одной копии по всем репозиториям.
    Точный повтор вернёт проверенную копию (created=False); другая — отказ. Перед созданием
    проверяется свободное место; мало — ошибка с подсказкой, что убрать. branch — ветка
    копии: есть — берётся, нет — создаётся от base (по умолчанию HEAD репозитория).
    Места меньше мягкого порога (disk.min_free_gb), но больше жёсткого
    (disk.hard_min_free_gb) — копию можно создать с разрешения: спроси пользователя меню
    («создать при малом месте» / «сначала убрать» / «подождать»), после «да» повтори с
    low_disk_ok=True. Ниже жёсткого порога — отказ всегда, обхода нет.
    Укажи точный workspace (slug) и канонический абсолютный корень зарегистрированного
    репозитория. Новая копия — операция политики worktree_create на ветке копии.
    При blocked=ask покажи ask_user и повтори точный вызов с user_approved=True только
    после «да». Grant выдаёт владелец; user_approved и low_disk_ok его не заменяют.
    Дальше ВСЯ работа с кодом — в возвращённом пути ref, не в основной папке.
    """
    from .core import gitops, jobspace

    store = _job_write_store(workspace)
    job = local_ops.get_job(store, job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    try:
        res = jobspace.add_worktree(store, job, repo, branch=branch, base=base, low_disk_ok=low_disk_ok,
                                    user_approved=user_approved, shared_mcp=True, notify=_grant_notify,
                                    session=_executor_session())
    except gitops.Blocked as exc:
        return _stamp(exc.to_dict(), _resolve(workspace))
    except jobspace.JobSpaceError as exc:
        raise ValueError(str(exc)) from exc
    return _stamp({**res, "docker": jobspace.docker_names(job)}, _resolve(workspace))


@mcp.tool()
async def jwu_job_worktree_rebind(job_id: int, path: str, branch: str, workspace: str, dry_run: bool = True,
                                  expected_branch: str = "", expected_head: str = "",
                                  user_approved: bool = False, expected_state: str = "",
                                  pr_id: Optional[int] = None, pr_project: str = "", pr_repo: str = "",
                                  lifecycle_token: str = "") -> dict:
    """Перепривязать существующую копию активной работы к уже открытой ветке.

    Только запись Jwu: не меняет Git refs, индекс и файлы, не пушит. Укажи абсолютный
    корень копии и контур. Для грязной копии нужен связанный открытый Bitbucket PR
    (pr_id, при неоднозначности также pr_project и pr_repo); его исходные ветка и
    репозиторий должны совпадать с копией. Без конфликтов или начатых операций Git.
    Сначала dry_run, затем передай old_branch как expected_branch, полный head как
    expected_head и expected_state из превью, те же параметры PR и user_approved
    после подтверждения. Действует Git-политика worktree; пуш проверяется отдельно.
    """
    if not workspace.strip() or not path.strip():
        raise ValueError("Явно укажи path и workspace")

    def run() -> dict:
        from contextlib import ExitStack

        from .core import gitops
        from .core.bitbucket import client_from_config

        db = db_path()
        ensure_db_available(db)
        with ExitStack() as owned:
            store = owned.enter_context(local_ops.open_database(db))
            ws = local_ops.by_slug(store, workspace)
            if ws is None:
                raise ValueError("Укажите точный slug в workspace")
            local_ops.select_workspace(store, ws.id)
            ws_mod.migrate_legacy_config(store)
            bb = None

            def pr_client():
                nonlocal bb
                if bb is None and ws.provider == "jira" and ws.prs_enabled:
                    cfg = ws_mod.config_for_workspace(store, ws)
                    bb = owned.enter_context(client_from_config(cfg))
                return bb

            try:
                ctx = gitops.context(store, path, notify=_grant_notify, register_policy=False)
                result = gitops.rebind_worktree(
                    ctx, job_id, branch, dry_run=dry_run, expected_branch=expected_branch,
                    expected_head=expected_head, expected_state=expected_state, user_approved=user_approved,
                    pr_id=pr_id, pr_project=pr_project, pr_repo=pr_repo, pr_client=pr_client)
            except gitops.Blocked as exc:
                result = exc.to_dict()
            except gitops.GitOpError as exc:
                raise ValueError(str(exc)) from exc
            return _stamp(result, ws)

    return await asyncio.to_thread(run)


@mcp.tool()
async def jwu_job_resource(job_id: int, kind: str, ref: str, workspace: Optional[str] = None,
                           relation: Optional[str] = None, lifecycle_token: str = "",
                           scratch: str = "", files: Optional[list[str]] = None,
                           hashes: Optional[dict[str, str]] = None, generated: str = "",
                           preview_token: str = "") -> dict:
    """Записать ресурс в реестр работы; закрытие его не удаляет.

    relation: owned (создан работой) или attached (подключённый). Укажите workspace явно.

    kind: container | volume | network | image | compose | path | worktree. Для path/worktree
    укажи канонический абсолютный путь. Для одноразовых результатов назначенной работы укажи
    kind=path, relation=owned и исходный lifecycle_token. Для общей папки запусков работы:
    scratch=allocate, ref — разрешённый временный корень. files необязателен. Бери каталог ref
    и env для дочернего процесса из ответа. Для одного прогона используй TemporaryDirectory внутри него.
    Для отдельной папки scratch=create, files=[имена]:
    Jwu сам создаст новый приватный каталог ref в разрешённом временном корне и пустые файлы.
    Для ревью: jwu-job<job_id>-<суффикс>, 8–32 случайных символа [A-Za-z0-9_-], только .diff и .patch.
    До записи дополнительных файлов в той же папке: scratch=extend, files=[новые имена].
    Не заменяй их и не храни там исходники. После записи результатов в журнал передай
    scratch=seal, hashes={имя: SHA-256} без files. Существующие каталоги не присваивай.
    Для выборочной уборки в активной назначенной копии: kind=path, relation=owned,
    ref — точный абсолютный путь .venv, node_modules, dist или build. Без scratch.
    generated=prepare до создания, seal сразу после успешной сборки, preview перед уборкой.
    Только если поручено освободить место, generated=remove с точным preview_token.
    Для стенда используй compose_project. Проверь warning: регистрация не гарантирует уборку.
    Для своего контейнера предпочтителен полный ID;
    при регистрации по имени Jwu запомнит ID обнаруженного контейнера.
    Для worktree принимается только существующая связанная
    копия исходного репозитория, зарегистрированного в этом воркспейсе. Действует общий лимит работы. Docker-ресурсы
    ВСЕГДА создавай с меткой ``label`` (compose: ``-p <compose_project>``) из ответа
    jwu_job_start / jwu_job_resources — строки бери как есть, из номера работы их не собирай
    (они по внутреннему id). Метка помогает опознать Docker-ресурсы, но не разрешает удаление.
    """
    from .core import jobspace

    if generated or preview_token:
        from .core import generated_cleanup
        from .opencode_cleanup import check_sessions
        if (not workspace or not lifecycle_token or kind != "path" or relation != "owned"
                or scratch or files is not None or hashes is not None):
            raise ValueError("Для generated нужны workspace, версия активной работы, kind=path и relation=owned.")
        caller = _executor_session()
        def run():
            with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
                return _stamp(generated_cleanup.manage(store, job_id, caller, ref, generated,
                              preview_token=preview_token, check_paths=lambda paths: check_sessions(caller, paths)), ws)
        return await asyncio.to_thread(run)

    if kind not in jobspace.RESOURCE_KINDS:
        raise ValueError(f"kind: {', '.join(jobspace.RESOURCE_KINDS)}")
    store = _job_write_store(workspace)
    job = local_ops.get_job(store, job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    if scratch or files is not None or hashes is not None:
        from .core.scratch import manage
        rid = manage(store, job_id, _executor_session(), kind, relation, ref, scratch, files, hashes)
        result = rid if isinstance(rid, dict) else {"id": rid, "ref": ref}
        return _stamp({"ok": True, **result, "scratch": scratch}, _resolve(workspace))
    try:
        rid = jobspace.register_resource(store, job_id, kind, ref, shared_mcp=True, relation=relation,
                                         session=_executor_session())
    except jobspace.JobSpaceError as exc:
        raise ValueError(str(exc)) from exc
    from .core import path_purge
    result = {"ok": True, "id": rid, **jobspace.docker_names(job)}
    if warning := path_purge.registration_warning(job, kind, ref, relation):
        result["warning"] = warning
    return _stamp(result, _resolve(workspace))


@mcp.tool()
async def jwu_job_resources(job_id: int, workspace: Optional[str] = None,
                            inspect_resource_id: Optional[int] = None, inspect_ref: str = "") -> dict:
    """Реестр работы, Docker-метка и проект. Для закрытой работы cleanup_candidates — ID для
    проверки через next, без разрешения на удаление. shared=null требует живой проверки Docker.
    inspect_resource_id — проверить фактическое состояние одного своего ресурса закрытой работы
    по регистрации, включая уже убранный. В advice — порядок осмотра и причины удержания.
    В orphans — подтверждения при отсутствии записи. Проверь каждый resource_id через
    inspect_resource_id. Если известен только путь или имя, inspect_ref ищет точное совпадение
    в реестре и подтверждениях этой работы, без обращения к произвольному пути. При hold
    сохрани объект. Вызов не выдаёт прав.
    cleanup_scope привязывает план к остатку. completion — решения по уборке и архиву.
    Перед архивом заново проверь archive_ready в своём чате и фактический остаток."""
    from .core import cleanup_recovery, resource_inventory

    def read():
        with _snapshot(workspace) as (store, ws):
            job = local_ops.get_job(store, job_id)
            if job is None:
                raise ValueError(f"Работа #{job_id} не найдена")
            result = resource_inventory.inventory(store, job, caller=_executor_session())
            if job.status == "done":
                result["cleanup_candidates"] = ([] if result["completion"]["cleanup"] == "paused" else
                                                [r["resource_id"] for r in result["orphans"]] + result["advice"]["order"])
                result["cleanup_scope"] = cleanup_recovery.scope(store, job)
            if inspect_ref:
                if inspect_resource_id is not None or job.status != "done":
                    raise ValueError("Для поиска укажите только inspect_ref в закрытой работе.")
                result["lookup"] = cleanup_recovery.lookup(result, inspect_ref, store=store)
            elif inspect_resource_id is not None:
                result["observation"] = cleanup_recovery.inspect_resource(store, job, inspect_resource_id)
            return _stamp(result, ws)
    return read() if inspect_resource_id is None else await asyncio.to_thread(read)


@mcp.tool()
async def jwu_closed_cleanup_step(job_id: int, workspace: str, lifecycle_token: str, action: str = "next",
                                  resource_id: Optional[int] = None, dry_run: bool = True, preview_token: str = "",
                                  order: Optional[list[int]] = None, expected_scope: str = "",
                                  log_ref: str = "", source_message: str = "", result_message: str = "",
                                  source_messages: Optional[list[str]] = None, cleaner_message: str = "",
                                  request_cleanup: Optional[bool] = None, request_archive: Optional[bool] = None,
                                  backup_file: str = "") -> dict:
    """Уборка работы по поручению владельца. Если cleanup_executor не mine, прими работу здесь
    через jwu_job_reopen с assign_current=true и перечитай реестр. Done сохранится. До удаления перенеси
    текущий чат из копии в основную папку. Передай версию закрытой работы. Для полной уборки
    action=auto, expected_scope из jwu_job_resources.cleanup_scope, dry_run=false. Без order,
    resource_id и preview_token. По умолчанию auto только показывает очередь. При more=true
    сверь остаток и продолжи. При review проверь потери и примени выданный action (follow или verified).
    preserve — превью сохранения через retain, только если владелец разрешил сохранить остаток.
    При изменении поручения action=decision, expected_scope из completion.revision, dry_run=false.
    Меняй только названные этапы: request_cleanup или request_archive, false — остановить,
    true — новое прямое поручение. Решение не назначает исполнителя и ничего не удаляет.
    При uncertain остановись и сверь результат. Для отдельного шага сначала action=next:
    получи следующий шаг. Если он заблокирован, сверь остаток и проверь независимый resource_id
    из alternative_ids через next. При can_apply=true передай ровно action, resource_id, preview_token из ответа
    с dry_run=false. После каждого шага снова next. stop останавливает Compose; purge удаляет собственные
    ресурсы, включая именованные и анонимные тома, образы, временные данные и ignored; reconcile
    сверяет исчезнувшие объекты и порты. Для orphans передай next с ID из осмотра. recover
    восстанавливает только регистрацию; после него заново проверь реестр и получи свежее превью.
    Для собственного старого лога после полной уборки: action=log, log_ref — абсолютный путь,
    source_message и result_message — ID запуска shell и его фонового результата в этом чате.
    Для одиночного диффа с исходным SHA-256 в выводе команды: action=artifact, log_ref —
    точный путь к диффу, source_message — ID исходного запуска, без result_message.
    Для сверки с независимым экспортом или исходным выводом Git в этом же чате
    укажи один ID подтверждающего сообщения в source_messages. Имя папки не доказывает принадлежность.
    Для изменённой зарегистрированной папки: action=verified, resource_id, при необходимости
    source_messages — ID исходных сообщений Build с записью диффов и SHA-256. Неизвестные файлы остаются.
    Для единственного вложения в отдельной временной папке работы: action=verified, resource_id,
    source_message с исходным jwu_attachments и backup_file — путь к сохранённой идентичной копии.
    Для согласованного сохранения старой зарегистрированной папки на месте: action=retain с resource_id.
    Удаления нет, запись переходит в retained, даже если принадлежность содержимого неизвестна.
    Для согласованного сохранения остатка после verified: action=retain, resource_id; для одиночного
    внешнего диффа без доказательств удаления — log_ref. Только журнал и реестр, файлы остаются.
    Для собственных ресурсов используй auto без истории чата. Для старых неклассифицированных
    объектов с отдельным риском потери данных используй action=manual:
    превью и dry_run=false с preview_token для решения владельца здесь же. При requires_question
    передай объект question без правок инструменту question. После ответа повтори тот же вызов.
    При pending без requires_question не дублируй вопрос. При declined остановись. При restored продолжи auto.
    Для записи проверки помощника в применяемом auto или follow передай cleaner_message —
    ID системного результата jwu-job-cleaner. При пустом order в follow запишется только итог.
    Сначала превью, затем те же аргументы с preview_token и dry_run=false. Чужие находки оставь.
    Без force и удаления ветки. Не архивируй до complete=true.
    Штатно работай без субагентов. Если штатная уборка встала, передай весь остаток
    jwu-job-cleaner до завершения. Для первого шага его плана с ID order и
    expected_scope из cleanup_scope запроси action=follow без resource_id, проверь план и повтори
    с теми же order, expected_scope, dry_run=false, preview_token. За проход выполняется один доступный
    шаг или группа свободных портов. Превью одноразовое. Далее сам сверяй остаток и применяй next
    с resource_id только из плана. Не вызывай помощника после успешных шагов.
    При новом препятствии продолжай с тем же помощником. Превью не даёт разрешения на уборку."""
    from .core import closed_cleanup
    from .opencode_cleanup import check_sessions

    caller = _executor_session()
    if not caller or not lifecycle_token:
        raise ValueError("Нужны текущий чат и версия закрытой работы")
    if backup_file and (action != "verified" or not source_message or source_messages is not None):
        raise ValueError("Для сверки сохранённого вложения нужны verified, source_message и backup_file.")
    closing_id = _request_session_fields().get("ai.opencode/sessionID")
    def check_paths(paths):
        check_sessions(caller, paths, closing_id=closing_id)

    if action == "decision":
        from .core import job_decision
        if (resource_id is not None or preview_token or order is not None or log_ref or source_message
                or result_message or source_messages is not None or cleaner_message):
            raise ValueError("Решение по этапам записывается отдельно от уборки.")
        with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
            return _stamp(job_decision.update(store, job_id, lifecycle_token, caller, expected_scope,
                                              request_cleanup, request_archive, dry_run=dry_run), ws)
    if request_cleanup is not None or request_archive is not None:
        raise ValueError("Для изменения решения используйте action=decision.")
    if source_messages is not None and action not in ("verified", "artifact", "auto"):
        raise ValueError("Список сообщений применим только к verified, artifact или auto.")
    if cleaner_message and (action not in ("auto", "follow") or dry_run):
        raise ValueError("Для записи результата помощника нужен применяемый auto или follow.")
    if action == "manual":
        from .core import manual_cleanup

        if (not workspace or not closing_id or resource_id is not None or order is not None or expected_scope
                or log_ref or source_message or result_message or dry_run == bool(preview_token)):
            raise ValueError("Для ручной работы нужны точный workspace, номер, версия и чат OpenCode.")

        def manual(approved="", consume=None):
            with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
                return _stamp(manual_cleanup.run(store, job_id, lifecycle_token, caller,
                              check_paths=check_paths, approved_token=approved, consume=consume), ws)

        plan = await asyncio.to_thread(manual)
        if dry_run:
            return plan
        if not plan["can_apply"] or preview_token != plan["preview_token"]:
            raise ValueError("Нужно точное превью ручной работы.")
        if plan.get("access_only"):
            return await asyncio.to_thread(manual, preview_token)
        items = [{k: v for k, v in entry.items() if k != "preview_token"}
                 for entry in plan["planned"]]
        effect = ("Снять регистрацию подтверждённого отсутствующего объекта?" if plan.get("reconcile")
                  else "Разрешить разовое удаление без резервной копии?")
        message = (f"{workspace} · ручная работа №{job_id}. {effect} "
                   "Остальные ресурсы, ветка и общий stash сохранятся.\n" + json.dumps(items, ensure_ascii=False))
        decision = await _confirm_job(
            workspace, job_id, lifecycle_token, caller, "manual", preview_token, message,
            "Подтвердить операцию",
            "Только для показанного состава. Ветка и общий stash сохранятся.")
        if isinstance(decision, dict):
            return dict(decision, restored=False, removed=[], complete=False)
        return await asyncio.to_thread(manual, preview_token, decision)

    def run():
        with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
            if action == "retain":
                from .core import verified_files
                if order is not None or expected_scope or source_message or result_message:
                    raise ValueError("Для сохранения нужен ID остатка или точный путь диффа.")
                return _stamp(verified_files.retain(store, job_id, caller, resource_id, log_ref, dry_run=dry_run,
                              preview_token=preview_token, check_paths=check_paths), ws)
            if action == "verified":
                from . import opencode_log
                from .core import verified_files
                if order is not None or expected_scope or log_ref or (source_message and not backup_file) or result_message:
                    raise ValueError("Для сверки папки нужны resource_id и при необходимости source_messages.")
                download = (lambda path: opencode_log.downloaded_file(
                    closing_id, caller, ws.slug, path, source_message)) if backup_file else None
                return _stamp(verified_files.cleanup(store, job_id, caller, resource_id, dry_run=dry_run,
                              download=download, backup_file=backup_file,
                              preview_token=preview_token, check_paths=check_paths, evidence=lambda path:
                              opencode_log.recorded_outputs(closing_id, caller, path, source_messages)), ws)
            if action in ("log", "artifact"):
                from . import opencode_log
                from .core import redirected_log
                if (resource_id is not None or order is not None or expected_scope
                        or (action == "log") != bool(result_message) or len(source_messages or []) > 1):
                    raise ValueError("Укажите путь и исходное сообщение. Только для лога нужен ещё результат запуска.")
                return _stamp(redirected_log.cleanup(store, job_id, caller, log_ref,
                              source_message, result_message, dry_run=dry_run, preview_token=preview_token,
                              execution=lambda: opencode_log.execution(closing_id, caller, log_ref, source_message,
                                                                        result_message, *(source_messages or [])),
                              check_paths=check_paths), ws)
            if log_ref or source_message or result_message:
                raise ValueError("Путь и сообщения применимы только к action=log или artifact.")
            if action == "auto":
                from .core import cleanup_recovery, manual_cleanup
                if resource_id is not None or order is not None or preview_token:
                    raise ValueError("Для auto нужен только снимок всей работы, без выбора ресурсов.")
                if source_messages is not None:
                    from .opencode_cleanup import MissingCloseResult, job_history
                    try:
                        plan = manual_cleanup.restore(
                            store, job_id, lifecycle_token, caller, expected_scope, dry_run=dry_run,
                            verify=lambda job, previous: job_history(closing_id, caller, ws.slug, job, previous, source_messages))
                    except MissingCloseResult as exc:
                        return _stamp(dict(action="auto", job_id=job_id, complete=False, steps=[],
                                           owner_review=True, reason=str(exc)), ws)
                    if plan:
                        return _stamp(plan, ws)
                return _stamp(cleanup_recovery.auto(
                    store, job_id, caller, expected_scope, dry_run=dry_run, check_paths=check_paths), ws)
            if action == "follow":
                from .core import cleanup_recovery
                if resource_id is not None:
                    raise ValueError("Для follow используйте только order")
                return _stamp(cleanup_recovery.follow(
                    store, job_id, caller, order, expected_scope, dry_run=dry_run, preview_token=preview_token,
                    check_paths=check_paths), ws)
            if order is not None or expected_scope:
                raise ValueError("План помощника требует action=follow")
            result = closed_cleanup.cleanup(store, job_id, caller, action=action, resource_id=resource_id,
                                            dry_run=dry_run, preview_token=preview_token,
                                            check_paths=check_paths)
            return _stamp(result, ws)
    if cleaner_message:
        from .opencode_cleanup import cleaner_result
        from .core import cleanup_recovery
        completed = await asyncio.to_thread(cleaner_result, closing_id, caller, cleaner_message, workspace, job_id)
        def with_helper():
            held = action == "follow" and order == [] and not preview_token
            with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
                cleanup_recovery.check_helper(store, job_id, caller, completed)
                if held:
                    job = closed_cleanup._check(store, job_id, caller)
                    if expected_scope != cleanup_recovery.scope(store, job) or resource_id is not None:
                        raise ValueError("Состав уборки изменился.")
                    result = _stamp(dict(action="follow", steps=[], complete=False, held=True), ws)
            if not held:
                result = run()
            try:
                with local_ops.scoped_workspace(db_path(), workspace, write=True, exact=True) as (store, ws):
                    cleanup_recovery.record_helper(store, job_id, caller, cleaner_message, result)
                result["helper_recorded"] = True
            except (ValueError, RuntimeError, OSError, sqlite3.Error):
                result["helper_recorded"] = False
            return result
        return await asyncio.to_thread(with_helper)
    return await asyncio.to_thread(run)


@mcp.tool()
async def jwu_job_reconcile(job_id: int, workspace: str, resource_ids: list[int], dry_run: bool = True,
                            lifecycle_token: str = "", preview_token: str = "") -> dict:
    """Сверить регистрации после внешней уборки. Без удаления файлов, Git и Docker.
    Только при can_apply и согласии на planned повторите исходные ID, lifecycle_token,
    preview_token с dry_run=False. При изменениях требуется новое согласование."""
    from .core import resource_inventory
    from .core.jobspace import JobSpaceError

    def run():
        try:
            with local_ops.scoped_workspace(db_path(), workspace, write=not dry_run, exact=True) as (store, ws):
                return _stamp(resource_inventory.reconcile(store, job_id, resource_ids, apply=not dry_run,
                                                           preview_token=preview_token), ws)
        except JobSpaceError as exc:
            raise ValueError(str(exc)) from exc

    return await asyncio.to_thread(run)



@mcp.tool()
async def jwu_job_ports(job_id: int, names: list[str], workspace: Optional[str] = None,
                        lifecycle_token: str = "") -> dict:
    """Свободные порты для стенда работы: names — роли («db», «redis», «web», «kafka») → порт.

    Укажите workspace явно. Повторный вызов отдаёт те же порты. Резервы сохраняются при закрытии; проверенный резерв
    можно освободить отдельно через локальный CLI. Используй ВМЕСТО портов по
    умолчанию из compose/инструкции (через переменные окружения или override-файл).
    """
    from .core import jobspace

    store = _job_write_store(workspace)
    job = local_ops.get_job(store, job_id)
    if job is None:
        raise ValueError(f"Работа #{job_id} не найдена")
    try:
        ports = jobspace.allocate_ports(store, job_id, names, session=_executor_session())
    except jobspace.JobSpaceError as exc:
        raise ValueError(str(exc)) from exc
    return _stamp({"ports": ports, "docker": jobspace.docker_names(job)}, _resolve(workspace))


def _request_session_fields() -> dict:
    try:
        meta = mcp.get_context().request_context.meta
    except (ValueError, LookupError):
        return {}
    return meta.model_dump() if meta is not None else {}


def _request_session_name() -> str | None:
    """Имя из метаданных запроса общего MCP. ID должен подставлять харнесс."""
    from .core.job_access import session_key

    fields = _request_session_fields()
    for key, client in (("ai.opencode/sessionID", "opencode"), ("jwu/sessionID", "mcp")):
        if key not in fields:
            continue
        return session_key(client, fields[key])
    return None


def _executor_session() -> str:
    caller = _request_session_name()
    if caller or os.environ.get("JWU_MCP_SHARED") == "1":
        return caller or ""
    return os.environ.get("JWU_SESSION_NAME", "").strip()


def _session_name(store: "Store", explicit: str = "") -> str:
    """Контекст одного вызова. Никогда не запоминаем имя от предыдущего запроса."""
    caller = _request_session_name()
    if caller is not None:
        if explicit.strip() and explicit.strip() != caller:
            raise ValueError("Нельзя использовать имя другого чата")
        return caller
    return explicit.strip() or os.environ.get("JWU_SESSION_NAME", "").strip()


@mcp.tool()
async def jwu_todo(session: str = "", refresh: Optional[bool] = None,
                   workspace: Optional[str] = None) -> dict:
    """Доска «что делать» из кеша (без сети): нумерованные пункты по группам.

    При настроенных группах sections задаёт порядок разделов, item.sections — все разделы
    карточки. Повторный показ имеет тот же ключ, номер и revision. Для взятия укажи ключ один раз.
    group — действие: prs и tasks — остальные свои PR и задачи; simple — мой PR
    с конфликтом/красной сборкой без замечаний людей; build — мой PR без
    сборки на последнем коммите и не в очереди CI (там, где CI сборки присылает) — запустить
    сборку/тесты; demo — задачи в статусах Dev at stand / Demo (настройка todo.statuses.demo):
    подготовить и провести демо, с PR и апрувами; fixes — правки
    (needs work, открытые задачи PR, возврат с QA; конфликт и сборка там тоже); todo —
    несделанные задачи на мне (не начата / в работе, без открытого PR); review — чужие PR
    ждут моего ревью. У пункта taken — уже взят (работа, кем, сколько назад).
    session — необязательная метка внешнего исполнителя только для этого вызова.
    При взятии передай keys и revisions из этого показа. markdown — готовый вывод:
    показывай его КАК ЕСТЬ — с приоритетом и статусом у каждого пункта и в этом порядке
    (в работе выше не начатого, дальше по приоритету); не переписывай и не сокращай.
    В общем MCP с ID чата имя берётся из запроса, refresh=False по умолчанию. Обновить —
    отдельным jwu_todo_refresh. В отдельном процессе refresh=None — обновить сам, если синку
    больше 30 мин; True — обновить сейчас (пользователь
    попросил «обнови», «свежее», «сходи в сеть»); False — только кеш. Обновление — синк через
    демон (один на все сессии, до нескольких минут), без демона — синк этого контура.
    """
    if _request_session_name() is not None:
        if refresh is True:
            raise ValueError("Для синхронизации доски используйте jwu_todo_refresh")
        refresh = False
    return await _todo(session, refresh, workspace)


@mcp.tool()
async def jwu_todo_refresh(workspace: str) -> dict:
    """Обновить кеш доски и показать результат. Только по явной просьбе о синхронизации."""
    return await _todo("", True, workspace)


async def _todo(session: str, refresh: Optional[bool], workspace: Optional[str]) -> dict:
    from .core import jobspace
    from .core import todo as todo_mod
    from .core.service import _read_identity

    store = _store_only(workspace)
    login = _read_identity(store).get("user", "")
    session = _session_name(store, session)
    points = None
    if refresh is not False and todo_mod.dirty(store):
        # jwu сам менял PR/задачи (пуш, переход, правки PR) — дотянуть только их, без синка
        try:
            points = todo_mod.refresh_dirty(store, _full_svc(workspace))
        except Exception as exc:  # noqa: BLE001 — нет сети/кредов: доска из кеша, как раньше
            points = {"refreshed": [], "failed": [], "error": str(exc)}
    path, ws_id = local_ops.binding(store)
    board = todo_mod.build(store, ws_id, login, session=session)
    refreshed = None
    if refresh or (refresh is None and board.stale and not board.syncing_since):
        def _refresh() -> dict:   # своё соединение: sqlite не любит чужие потоки
            with local_ops.open_database(path, ws_id) as own:
                return todo_mod.refresh(own)

        refreshed = await asyncio.to_thread(_refresh)
        board = todo_mod.build(store, ws_id, login, session=session)
    try:
        disk = jobspace.check_space(store, ws_id, with_docker=False).summary()
    except OSError:
        disk = ""
    return _stamp({**board.to_dict(), "disk": disk, "refreshed": refreshed, "points": points,
                   "markdown": todo_mod.render_md(board, disk=f"Диск: {disk}" if disk else "")},
                  _resolve(workspace))



@mcp.tool()
async def jwu_todo_take(numbers: Optional[list[int]] = None, group: str = "", session: str = "",
                        for_worker: str = "", keys: Optional[list[str]] = None,
                        workspace: Optional[str] = None, revisions: Optional[list[str]] = None) -> dict:
    """Взять перечисленные keys с соответствующими revisions из одного показа jwu_todo.
    Во время синхронизации или при пометке PR, его ветки или задачи для обновления
    Jwu сам перечитает выбранную карточку и связанные PR. Ждать общего синка не нужно.
    Номера существуют в сообщении: при неоднозначности уточни ключ. numbers только для подписи.
    Для группы перечисли показанные свободные строки. В общем MCP group и for_worker запрещены.
    Сверь taken и skipped. Взятая работа уже создана; пропуск не заменяй ручным стартом.
    """
    from .core import todo as todo_mod
    from .core.service import _read_identity

    if group and group not in todo_mod.groups():
        raise ValueError(f"group: {', '.join(todo_mod.groups())}")
    todo_mod.validate_selection(numbers or [], keys or [], revisions or [], group)
    if _request_session_name() is not None:
        if for_worker.strip():
            raise ValueError("В общем MCP можно брать только для своего чата")
        if group:
            raise ValueError("Передайте keys и revisions из снимка своего чата")
    store = _store_only(workspace)
    caller = _session_name(store, session)
    session = for_worker.strip() or caller
    path, ws_id = local_ops.binding(store)
    def take_selected():
        # A point read during sync must not block the shared MCP event loop.
        with local_ops.open_database(path, ws_id) as own:
            return todo_mod.take(own, ws_id, _read_identity(own).get("user", ""),
                                 numbers=numbers or [], group=group, session=session, shown_by=caller,
                                 keys=keys or [], revisions=revisions or [])
    result = await asyncio.to_thread(take_selected)
    return _stamp({**result, "session": session}, _resolve(workspace))



@mcp.tool()
async def jwu_guides(workspace: Optional[str] = None) -> dict:
    """Список инструкций: свои воркспейса и общие для всех (имя, заголовок, тег)."""
    from .core import guides as g

    with _snapshot(workspace) as (store, ws):
        return _stamp({"guides": [i.brief() for i in g.list_guides(store, ws.id)]}, ws)


@mcp.tool()
async def jwu_guide(name: str, workspace: Optional[str] = None) -> dict:
    """Инструкция целиком — когда правило ссылается на неё («по инструкции backend-stand»)
    или когда поднимаешь стенд / ставишь инструмент. Выполняй по шагам, как написано."""
    from .core import guides as g

    try:
        with _snapshot(workspace) as (store, ws):
            return _stamp(g.get_guide(store, ws.id, name).to_dict(), ws)
    except g.GuideError as exc:
        raise ValueError(str(exc)) from exc


@mcp.tool()
async def jwu_guide_save(name: str, title: str, text: str, tag: str = "", scope: str = "workspace",
                         user_approved: bool = False, workspace: Optional[str] = None) -> dict:
    """Сохранить инструкцию (полный пошаговый текст). scope: workspace | global (для всех воркспейсов).

    ⛔ ТОЛЬКО с явного «да» пользователя на этот текст (user_approved=True), как и правила.
    """
    from .core import guides as g

    if not user_approved:
        raise ValueError("Инструкции пишутся только с явного «да» пользователя на этот текст. "
                         "Покажи его, спроси и вызови снова с user_approved=True.")
    if scope not in ("workspace", "global"):
        raise ValueError("scope: workspace | global")
    store = _store_only(workspace)
    try:
        item = g.save_guide(store, local_ops.workspace_id(store), g.Guide(name=name, title=title, text=text, tag=tag, scope=scope))
    except g.GuideError as exc:
        raise ValueError(str(exc)) from exc
    return _stamp(item.brief(), _resolve(workspace))



@mcp.tool()
async def jwu_workspace_delete_preview(workspace: str) -> dict:
    """Только состав удаления и препятствия. Запись доступна владельцу отдельно через CLI/TUI."""
    from .core import workspace_removal

    with local_ops.read_workspace(db_path(), workspace, exact=True) as (store, ws):
        return workspace_removal.preview(store, ws.id)


@mcp.tool()
async def jwu_disk(path: Optional[str] = None, workspace: Optional[str] = None, details: bool = False) -> dict:
    """Свободное место (папка рабочих копий или path), docker и неубранное у закрытых работ.

    details=True — размеры копий по работам, объём снимков и общих резервных копий без удаления.
    ok=False — места меньше мягкого порога (disk.min_free_gb, 20 ГБ): НЕ создавай копий, не
    поднимай стенд и не собирай образы — сначала скажи пользователю и предложи убрать
    (leftovers, docker «можно освободить»). hard_ok=True — копию можно создать и так, если
    пользователь разрешит (jwu_job_worktree(low_disk_ok=True) после «да»); hard_ok=False —
    ниже жёсткого порога (disk.hard_min_free_gb, 14 ГБ), обхода нет. Docker и агент виснут
    на полном диске.
    """
    from .core import disk_usage, jobspace

    with _snapshot(workspace) as (store, ws):
        result = jobspace.check_space(store, ws.id, path).to_dict()
        if details:
            result["usage"] = disk_usage.breakdown(store)
        return _stamp(result, ws)

@mcp.tool()
async def jwu_worklog(
    key: str,
    time: str,
    comment: Optional[str] = None,
    started: Optional[str] = None,
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: залогировать время в таймтрекер Jira/Support (worklog).

    time — в формате Jira: «2h 30m», «45m», «1d 4h». started — ISO 8601 (по умолчанию
    текущий момент). Инстанс выбирается по префиксу ключа. Вызывать ТОЛЬКО по явному
    подтверждению пользователя — это реальная запись в Jira, не локальная память.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    svc = _require_jira(_full_svc(workspace))
    result = svc.add_worklog(key, time, comment=comment, started=started)
    return {"ok": True, "key": key, "timeSpent": time, "worklog": result}


@mcp.tool()
async def jwu_worklog_links(date: str, keys: Optional[list[str]] = None,
                            workspace: Optional[str] = None) -> dict:
    """Ссылки на мои ворклоги за день (поиск в Jira; Support — если среди keys есть его задачи).
    Показывай их пользователю ПОСЛЕ трека — чтобы он сам посмотрел, что записалось."""
    from .core import timechain

    ws = _resolve(workspace)
    store = _store_only(workspace)
    cfg = ws_mod.config_for_workspace(store, ws)
    return _stamp({"links": timechain.worklog_links(cfg, date, keys or [])}, ws)


@mcp.tool()
async def jwu_worklog_timezone(tz: Optional[str] = None, workspace: Optional[str] = None) -> dict:
    """Часовой пояс для трекинга времени (настройка контура worklog.timezone).

    Без `tz` — прочитать (пусто — не задан: спроси пользователя один раз). С `tz` —
    сохранить: IANA-имя (Europe/Moscow) или короткое («МСК»). Локальная запись.
    """
    from .core import timechain

    ws = _resolve(workspace)
    store = _store_only(workspace)
    value = timechain.set_timezone(store, ws.id, tz) if tz else timechain.get_timezone(store, ws.id)
    return _stamp({"timezone": value}, ws)


@mcp.tool()
async def jwu_worklog_chain(
    items: list[dict],
    start: str,
    on: Optional[str] = None,
    tz: Optional[str] = None,
    dry_run: bool = True,
    workspace: Optional[str] = None,
    reconcile_id: Optional[str] = None,
) -> dict:
    """Ворклоги ЦЕПОЧКОЙ: каждый начинается ровно там, где закончился предыдущий.

    items — [{"key": "PROJ-1", "time": "1h 30m", "comment": "…"}, …] по порядку;
    start — «10:00»; on — YYYY-MM-DD (по умолчанию сегодня); tz — пояс (по умолчанию
    настройка контура, см. jwu_worklog_timezone). dry_run=True (по умолчанию) — только
    план: по строке «с · по · длительность», итог, `overlaps` (пересечения с уже
    затреканным за день) и `existing_ends_at` (где кончается затреканное). Показать план
    пользователю, и только после «да» — dry_run=False: ВНЕШНЯЯ запись в Jira по
    порядку, стоп на первой ошибке (`failed`, новые записи — в `written`).
    Всегда проверяй failed и checks: total — расчёт, даже при ошибке. checked_sources —
    проверенные трекеры цепочки. `checks`: confirmed — уже записано, пропускается; new — к записи. При not_sent
    (нет соединения) или rejected (отказ Jira) можно заново согласовать остаток.
    При других failed, unknown или existing не повторяй отправку. Сверь в Jira автора, задачу, начало,
    длительность, комментарий и ID (matches, worklog_id). Отсутствие совпадения
    не доказывает отказ. После ручной сверки отдельно согласуй новый план остатка.
    Для одного unknown передай исходный пункт и reconcile_id из Jira. Сначала dry_run=True,
    после согласия dry_run=False подтвердит только точное совпадение в локальном журнале без POST.
    """
    from datetime import date as _date

    from .core import http

    svc = _require_jira(_full_svc(workspace))
    day = on or _date.today().isoformat()
    try:
        # план — только чтение: общий бюджет, чтобы медленная Jira не вешала сессию минутами
        if dry_run:
            with http.deadline(WORKLOG_PLAN_BUDGET, "План ворклогов: Jira"):
                res = svc.worklog_chain(items, start=start, day=day, tz=tz or "", dry_run=True,
                                        reconcile_id=reconcile_id)
        else:
            res = svc.worklog_chain(items, start=start, day=day, tz=tz or "", dry_run=False,
                                    reconcile_id=reconcile_id)
    except http.DeadlineExceeded as exc:
        raise ValueError(str(exc)) from exc
    return _stamp(res, _resolve(workspace))


WORKLOG_PLAN_BUDGET = 60   # секунд на все запросы плана jwu_worklog_chain(dry_run=True)


@mcp.tool()
async def jwu_auth_refresh(workspace: Optional[str] = None) -> dict:
    """Переподключиться к Jira/Support/Bitbucket свежими кредами и проверить доступ.

    MCP-сервер держит соединения открытыми, поэтому креды,
    прочитанные при первом обращении, живут вместе с ним. Протухшую СЕССИЮ Jira клиент
    переустанавливает сам; а вот если пользователь поменял пароль или PAT (`jwu configure`),
    сервер об этом не узнает — соединения нужно пересоздать этим инструментом.

    Зови его, когда любой инструмент вернул 401 («токен невалиден», «сессия не
    восстановилась»), и повтори исходный вызов. Ответ — тот же отчёт, что у
    `jwu auth check`: по системам, у каждой `ok` либо `error`. Ничего не пишет
    и никаких секретов не показывает.
    """
    ws = _resolve(workspace)
    expired = [_full.pop(ws.id, None), _builds.pop(ws.id, None)]
    expired.extend(_cached_readers.pop(k) for k in list(_cached_readers) if k[:2] == (db_path(), ws.id))
    for svc in expired:
        if svc is not None:
            try:
                svc.close()
            except Exception:  # noqa: BLE001 — соединение и так считаем мёртвым
                pass
    try:
        checked = _full_svc(workspace).auth_check()
    except Exception as exc:  # noqa: BLE001 — логин может упасть прямо здесь
        return _stamp({"ok": False, "error": str(exc)}, ws)
    ok = all(item.get("ok") for item in checked.values()) if checked else True
    return _stamp({"ok": ok, "auth": checked}, ws)


@mcp.tool()
async def jwu_worklogs(
    on: str,
    keys: Optional[list[str]] = None,
    workspace: Optional[str] = None,
) -> dict:
    """Мои worklog'и за дату — что уже затрекано. Без записи.

    Без `keys` отвечает на вопрос «что вообще затрекано за такой-то день»: задачи
    находятся сами по JQL (worklogAuthor/worklogDate) в Jira и Support. Со списком ключей
    смотрит только их. Обязательная проверка перед jwu_worklog, чтобы не задвоить время.

    on — дата YYYY-MM-DD. Ответ: {KEY: [{id, time, seconds, comment, started}, …]};
    id — для jwu_worklog_edit / jwu_worklog_delete. При неполном ответе есть поле
    _warnings со списком пропусков. Не считай такой день пустым.
    """
    svc = _require_jira(_full_svc(workspace))
    return svc.worklog_day(list(keys or []), on)


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_comment_preview(workspace: str, key: str, text: str) -> dict:
    """Показать комментарий Jira/Support и аудиторию без отправки."""
    svc = _require_jira(_pr_issue_preview_service(workspace))
    return _issue_comment_preview(key, text, svc.key_is_client_facing(key))


def _issue_comment_preview(key, text, to_client):
    return {"ok": False, "dry_run": True, "key": key, "text": text,
            "client_facing": to_client,
            "hint": ("Задача Support: текст увидит клиент — показать его пользователю "
                     "дословно и получить согласие на отправку КЛИЕНТУ"
                     if to_client else "Показать текст пользователю и получить подтверждение")}


@mcp.tool()
async def jwu_comment(
    key: str,
    text: str,
    client_facing: bool = False,
    dry_run: bool = True,
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: комментарий в задачу Jira/Support. Только по явному подтверждению.

    Это НЕ локальная заметка (для неё есть jwu_note) — текст уходит в саму Jira и
    править и удалять — jwu_comment_edit / jwu_comment_delete. Порядок обязателен: сначала dry_run=True (по умолчанию)
    — вернётся текст и признак `client_facing`; ПОКАЗАТЬ текст пользователю целиком,
    дождаться явного «да» и только потом повторить с dry_run=False.

    Комментарий во внутренней задаче читает команда. Комментарий в Support **читает
    КЛИЕНТ** — для таких ключей нужен ещё и client_facing=True, и подтверждение
    пользователя должно быть получено именно на отправку клиенту, а не «вообще».
    """
    svc = _require_jira(_full_svc(workspace))
    to_client = svc.key_is_client_facing(key)
    if dry_run:
        return _issue_comment_preview(key, text, to_client)
    result = svc.add_comment(key, text, client_facing=client_facing)
    return {"ok": True, "key": key, "id": result.get("id", ""), "client_facing": to_client}


@mcp.tool()
async def jwu_branches(key: Optional[str] = None, all_branches: bool = False,
                       limit: int = 40, workspace: Optional[str] = None) -> list[dict]:
    """Где лежит код по задаче: локальные ветки во всех репозиториях воркспейса, свежие
    первыми — репозиторий, ветка, коммит, дата, апстрим, ahead/behind, `current`
    (checkout'нута в клоне), `worktree` (путь, если checkout'нута там), `dirty`
    (незакоммиченных файлов там, где checkout'нута), `task_key` из имени, `note` —
    закреплённый статус ветки. key — ключ задачи или кусок имени; без key — все
    ветки с ключом задачи в имени; all_branches — вообще все. limit — сколько самых
    свежих вернуть (в больших контурах веток сотни; без key бери по ключу, а не всё).
    Только чтение git, без сети.

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке (текущий
    можно узнать через jwu_workspace_current).
    """
    from .core import branches as br

    with _snapshot(workspace) as (store, _):
        items = br.collect(br.workspace_roots(store), key=key, all_branches=all_branches)
        items = items[: max(1, int(limit))]
        status = local_ops.status_notes(store, [b.branch for b in items])
    return [{**b.as_dict(), "note": status.get(b.branch, ""), "summary": br.summary_line(b)}
            for b in items]


@mcp.tool()
async def jwu_task_branches(
    key: str,
    branch_patterns: Optional[list[str]] = None,
    workspace: Optional[str] = None,
) -> dict:
    """В какие релизные ветки доехал фикс задачи, а в какие нет. Без записи.

    Отвечает на вопрос поддержки «баг известный, но есть ли фикс в версии клиента»:
    коммиты и PR берутся из dev-панели задачи, ветки — из локальных клонов репозиториев
    воркспейса (git branch --contains). Ничего не фетчит: если клон давно не обновлялся,
    свежих веток в нём может не быть.

    `repos[].reached` — ветки, куда доехали ВСЕ коммиты задачи; `partial` — куда доехала
    часть (самый опасный случай); `missing` — где фикса нет. Ветки идут от свежих к
    старым. `dev_ok=false` значит, что dev-панель ответила не полностью и пустой список
    коммитов означает «не знаем», а не «коммитов нет».

    branch_patterns — свои шаблоны релизных веток (по умолчанию release/*, hotfix/*,
    master, main, develop).
    """
    svc = _require_jira(_full_svc(workspace))
    return svc.task_branch_reach(key, patterns=branch_patterns)


@mcp.tool()
async def jwu_issue_create_meta(project: str, workspace: Optional[str] = None, issuetype: str = "") -> dict:
    """Что можно создать в проекте: типы задач и обязательные поля (createmeta). Без записи.

    Читающий инструмент: показывает, какие типы задач доступны в проекте и какие поля
    он требует. Полезно вызвать ДО jwu_issue_create, если проект незнакомый — у разных
    проектов обязательные поля разные. Пустой `issue_types` — проекта нет либо нет прав
    на создание в нём.
    """
    svc = _require_jira(_full_svc(workspace))
    meta = svc.issue_create_meta(project, issuetype)
    return {
        "project": meta.get("key", "") or project,
        "issue_types": [
            {
                "name": t.get("name", ""),
                "subtask": bool(t.get("subtask")),
                "complete": "summary" in (t.get("fields") or {}),
                "custom_fields": {fid: {k: f.get(k) for k in ("name", "schema", "required", "allowedValues")}
                                  for fid, f in (t.get("fields") or {}).items() if fid.startswith("customfield_")},
                "required": [
                    f.get("name", fid)
                    for fid, f in (t.get("fields") or {}).items()
                    if f.get("required") and fid not in ("project", "issuetype", "reporter")
                ],
            }
            for t in (meta.get("issuetypes") or []) if not issuetype or t["name"].casefold() == issuetype.casefold()
        ],
    }


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_issue_create_preview(
    workspace: str, project: str, summary: str, description: Optional[str] = None, issuetype: str = "Task",
    priority: Optional[str] = None, assignee: Optional[str] = None, labels: Optional[list[str]] = None,
    components: Optional[list[str]] = None, fix_versions: Optional[list[str]] = None, parent: Optional[str] = None,
    from_job: Optional[int] = None, custom_fields: Optional[dict[str, str]] = None,
) -> dict:
    """Проверить поля задачи Jira/Support, получить check.plan_id без создания."""
    return _require_jira(_pr_issue_preview_service(workspace)).create_issue(
        project, summary, description=description, issuetype=issuetype, priority=priority,
        assignee=assignee, labels=labels, components=components, fix_versions=fix_versions,
        parent=parent, from_job=from_job, custom_fields=custom_fields, dry_run=True)


@mcp.tool()
async def jwu_issue_create(
    project: str,
    summary: str,
    description: Optional[str] = None,
    issuetype: str = "Task",
    priority: Optional[str] = None,
    assignee: Optional[str] = None,
    labels: Optional[list[str]] = None,
    components: Optional[list[str]] = None,
    fix_versions: Optional[list[str]] = None,
    parent: Optional[str] = None,
    from_job: Optional[int] = None,
    dry_run: bool = True,
    workspace: Optional[str] = None,
    custom_fields: Optional[dict[str, str]] = None,
    expected_plan: str = "",
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: создать задачу в Jira/Support. Только по явному подтверждению.

    Создаёт РЕАЛЬНУЮ задачу, которую увидит команда (а в Support — клиент). Порядок
    обязателен: сначала dry_run=True (по умолчанию) — вернётся итоговый payload и
    результат проверки по createmeta, ничего не отправляя; ПОКАЗАТЬ этот текст
    пользователю целиком, дождаться явного «да» и только потом повторить вызов с
    dry_run=False, expected_plan=check.plan_id. Без подтверждения пользователя dry_run=False НЕ вызывать.
    custom_fields: ID customfield_N → логин, ключ задачи, значение опции или текст.

    Поля Jira Server: description — обычный wiki-текст (не ADF), assignee и другие
    пользователи задаются логином, issuetype/priority/components/fixVersions — именами.
    parent — для подзадач. Инстанс выбирается по префиксу ключа проекта. from_job — id
    работы jwu: описание собирается из её лога (фазы, баги, ревью, прогоны тестов) как
    ЧЕРНОВИК, который пользователь правит перед отправкой; вместе с description не
    используется.

    Ответ: `ok` (создано ли), `fields` (что уходит/ушло в Jira), `check` (проверка
    createmeta: `problems` — почему нельзя отправлять), `issue` (ключ и ссылка).

    workspace — воркспейс jwu; по умолчанию определяется по рабочей папке.
    """
    svc = _require_jira(_full_svc(workspace))
    return svc.create_issue(
        project, summary,
        description=description, issuetype=issuetype, priority=priority,
        assignee=assignee, labels=labels, components=components,
        fix_versions=fix_versions, parent=parent, from_job=from_job, dry_run=dry_run,
        custom_fields=custom_fields, expected_plan=expected_plan,
    )


@mcp.tool()
async def jwu_issue_similar(
    project: str,
    summary: str,
    months: int = 12,
    workspace: Optional[str] = None,
) -> list[dict]:
    """Похожие по тексту задачи проекта — проверка на дубль. Без записи.

    Разбираемый баг вполне может оказаться точной копией задачи годичной давности:
    проверять стоит ДО того, как заводить новую (jwu_issue_create с dry_run=True делает
    этот же поиск сам и кладёт результат в поле `similar`). Поиск нечёткий — это
    подсказка человеку, решение за ним.
    """
    svc = _require_jira(_full_svc(workspace))
    return svc.find_similar_issues(project, summary, months=months)


@mcp.tool()
async def jwu_issue_transitions(key: str, workspace: Optional[str] = None) -> list[dict]:
    """Какие переходы по процессу доступны задаче прямо сейчас. Без записи.

    Набор зависит от ТЕКУЩЕГО статуса и схемы проекта — спрашивать нужно перед каждым
    переводом, а не помнить. Ответ: [{id, name, to}], где `to` — статус после перехода.
    """
    svc = _require_jira(_full_svc(workspace))
    return svc.transitions(key)


@mcp.tool()
async def jwu_issue_transition(
    key: str,
    target: str,
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: перевести задачу по процессу. Только по явному подтверждению.

    Статус задачи видит вся команда, а обратный переход из нового статуса может быть
    недоступен. Сначала jwu_issue_transitions — показать пользователю доступные переходы,
    дождаться выбора и «да», и только потом звать этот инструмент.

    target — имя перехода (или его id). Неизвестное имя вернёт ошибку со списком
    доступных, ничего не изменив.
    """
    svc = _require_jira(_full_svc(workspace))
    return {"ok": True, **svc.transition(key, target)}


@mcp.tool(annotations=_REMOTE_READ)
async def jwu_issue_attach_preview(workspace: str, key: str, paths: list[str]) -> dict:
    """Показать размеры, SHA-256 и аудиторию вложений Jira/Support без загрузки. Сохрани plan_id."""
    return _issue_attach_preview(_require_jira(_pr_issue_preview_service(workspace)), key, paths)


def _issue_attach_preview(svc, key, paths):
    from .core.attachment_snapshot import capture

    plan, _, _ = capture(svc, key, paths)
    return {"ok": False, "dry_run": True, **plan,
            "hint": "Показать список пользователю и получить подтверждение"}


@mcp.tool()
async def jwu_issue_attach(
    key: str,
    paths: list[str],
    dry_run: bool = True,
    workspace: Optional[str] = None,
    expected_plan: str = "",
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: приложить файлы к задаче. Только по явному подтверждению.

    Вложение видно всем, у кого есть доступ к задаче (в Support — клиенту), и удалить его
    через jwu нельзя. Сначала dry_run=True (по умолчанию) — вернётся список файлов с
    размерами и SHA-256; показать его пользователю, дождаться «да», потом dry_run=False
    и expected_plan=plan_id из превью.

    ВАЖНО: har-файлы, логи и выгрузки часто содержат токены, куки и персональные данные.
    Прежде чем прикладывать — скажи пользователю, что именно уедет в задачу.
    """
    svc = _require_jira(_full_svc(workspace))
    if dry_run:
        return _issue_attach_preview(svc, key, paths)
    return {"ok": True, "key": key, "attachments": svc.add_attachment(key, paths, expected_plan=expected_plan)}


@mcp.tool()
async def jwu_issue_link(
    inward: str,
    outward: str,
    link_type: str = "Relates",
    workspace: Optional[str] = None,
) -> dict:
    """ВНЕШНЯЯ ЗАПИСЬ: связать две задачи в Jira. Только по явному подтверждению.

    Направление как в Jira: link_type применяется от `inward` к `outward`
    («PROJ-2 blocks PROJ-1» — inward=PROJ-2, outward=PROJ-1, link_type=Blocks).
    Неизвестный тип связи вернёт список доступных, а не создаст мусор. Обе задачи
    должны жить в одном инстансе (Jira ↔ Support связать нельзя).
    """
    svc = _require_jira(_full_svc(workspace))
    return {"ok": True, **svc.link_issues(inward, outward, link_type)}


@mcp.tool()
async def jwu_addons() -> dict:
    """Установленные аддоны jwu: состояние (active | disabled | broken | blocked — нет нужного
    аддона из requires), и что они предлагают после шагов jwu (after: {скилл: подсказка}).

    После jwu-track-time и других шагов загляни сюда: если у аддона есть продолжение для
    этого шага — предложи его пользователю одной строкой (сам не запускай).
    """
    from .core import addons

    return {"addons": addons.describe()}


@mcp.tool()
async def jwu_resolve_workspace(directory: str) -> dict:
    """Определить workspace по пути клиента. chat_target доступен только при доверенной
    настройке клиента и сервера. Перед передачей клиент сверяет права, чат и компонент.
    Назначение не даёт полномочий. Не пересылай при неопределённом результате доставки."""
    with local_ops.read_database(db_path()) as store:
        return _resolve_directory(store, directory)


def _resolve_directory(store, directory):
    from .core import gitops

    path = Path(directory).expanduser()
    if not path.is_absolute() or not path.is_dir():
        return {"source": "invalid_directory"}
    path = path.resolve()
    try:
        copy = gitops.registered_component(store, path)
        if copy:
            owner, repo = copy
            hit = ws_mod.workspace_for_path(store, repo, strict=True)
            if not hit or hit[0].id != owner:
                return {"source": "ambiguous"}
            direct = [r for r in local_ops.all_paths(store) if path.is_relative_to(r.path)]
            if direct and max(direct, key=lambda r: len(Path(r.path).parts)).workspace_id != owner:
                return {"source": "ambiguous"}
        else:
            hit = ws_mod.workspace_for_path(store, path, strict=True)
    except (ws_mod.WorkspaceError, gitops.GitOpError):
        return {"source": "ambiguous"}
    if not hit or hit[0].archived:
        return {"source": "unbound"}
    ws, root = hit
    binding = next((row for row in local_ops.paths(store, ws.id) if row.path == root), None)
    result = {"source": "cwd", "directory": str(path), "matched_path": root,
              "workspace": ws.slug, "provider": ws.provider,
              "tags": binding.tags if binding else [], "version": _version()}
    if copy:
        result["component_path"] = repo
    elif binding:
        repo_root = gitinfo.find_repo_root(path)
        result["component_path"] = str(repo_root) if repo_root and repo_root.is_relative_to(root) else root
    if "component_path" in result:
        from .core.chat_targets import trusted_target
        target = trusted_target(store, result["component_path"])
        if target:
            result["chat_target"] = target
    return result


@mcp.tool()
async def jwu_project_rules(workspace: Optional[str] = None, tag: str = "", offset: int = 0,
                            tags: Optional[list[str]] = None, global_only: bool = False,
                            component_path: Optional[str] = None) -> dict:
    """Правила установки, воркспейса и подтверждённых tag или tags; дочитай next_offset.

    До определения воркспейса передай global_only=True без workspace и тегов.
    Для просмотра назначения укажи точный component_path из jwu_resolve_workspace.
    """
    if offset < 0:
        raise ValueError("offset должен быть неотрицательным")
    target = None
    if (tag and tags is not None) or (global_only and (tag or tags or component_path is not None)):
        raise ValueError("Укажите tag или tags; для правил установки теги не нужны")
    if not global_only and not workspace:
        raise ValueError("Укажите воркспейс или global_only=True")
    if global_only:
        if workspace is not None:
            raise ValueError("У правила установки не указывайте workspace")
        with local_ops.read_database(db_path()) as store:
            rules = local_ops.rules(store, global_only=True)
    else:
        with _snapshot(workspace) as (store, _):
            if component_path is not None:
                resolved = _resolve_directory(store, component_path)
                if resolved.get("workspace") != workspace or resolved.get("component_path") != component_path:
                    raise ValueError("Проверьте исходный компонент и workspace")
                target = resolved.get("chat_target")
            rules = local_ops.rules(store, tag=tag if tags is None else tags, include_global=True)
    rows = sorted(rules, key=lambda r: (r.scope != "global", r.id))[offset:offset + 21]
    result = {"workspace": workspace, "tag": tag, "rules": [r.model_dump() for r in rows[:20]],
              "next_offset": offset + 20 if len(rows) > 20 else None}
    if tags is not None:
        result["tags"] = tags
    if target:
        result["chat_target"] = target
    return result


@mcp.tool()
async def jwu_worklog_zone(workspace: str) -> dict:
    """Прочитать часовой пояс трекинга, ничего не менять."""
    return await jwu_worklog_timezone(workspace=workspace)


@mcp.tool()
async def jwu_worklog_preview(workspace: str, items: list[dict], start: str, on: str, tz: str) -> dict:
    """Сверить цепочку без записи. Проверь failed, checks и checked_sources.
    При failed расчёт total и пустые overlaps не означают успешную сверку."""
    return await jwu_worklog_chain(items, start, on=on, tz=tz, workspace=workspace, dry_run=True)


@mcp.tool()
async def jwu_attachments_list(workspace: str, key: str) -> dict:
    """Перечислить вложения задачи без скачивания."""
    return await jwu_attachments(key=key, workspace=workspace, download=False)


@mcp.tool()
async def jwu_pr_attachments_list(workspace: str, pr_id: int, project: str = "", repo: str = "") -> dict:
    """Перечислить вложения PR без скачивания."""
    return await jwu_pr_attachments(pr_id=pr_id, project=project, repo=repo, workspace=workspace, download=False)


@mcp.tool()
async def jwu_job_handoff_preview(workspace: str, job_id: int, offline: bool = False) -> dict:
    """Черновик передачи работы без сохранения заметок."""
    return await jwu_job_handoff(job_id=job_id, offline=offline, workspace=workspace, save=False)


@mcp.tool()
async def jwu_job_reconcile_preview(workspace: str, job_id: int, resource_ids: list[int],
                                    lifecycle_token: str = "") -> dict:
    """Превью без записи. Передайте исходный lifecycle_token для проверки полномочий."""
    return await jwu_job_reconcile(job_id=job_id, resource_ids=resource_ids, workspace=workspace,
                                   lifecycle_token=lifecycle_token, dry_run=True)


@mcp.tool()
async def jwu_sweep_preview(workspace: str) -> dict:
    """Инвентаризация ресурсов без уборки."""
    return await jwu_sweep(workspace=workspace, apply=False)


@mcp.tool()
async def jwu_voice_profile_read(workspace: str) -> dict:
    """Прочитать существующий профиль без создания файла."""
    from .core import voice

    with local_ops.read_workspace(db_path(), workspace, exact=True) as (store, ws):
        path = voice.profile_path(ws.slug)
        text = voice.read_profile(ws.slug)
        exists = path.is_file()
        return {"exists": exists, "profile_md": text if exists else "",
                "profile_path": str(path), "corpus": voice.corpus_stats(ws.slug),
                "agent": voice.agent_name(store, ws.id)}


@mcp.tool()
async def jwu_pr_review_history_cached(workspace: str, project: str, repo: str, pr_id: int,
                                       max_chars: int = 5000) -> dict:
    """История только из локального кеша, без импорта, обновления связей и сети."""
    from .core import reviewhist

    if not workspace.strip() or not project.strip() or not repo.strip() or pr_id <= 0:
        raise ValueError("Нужен точный PR")
    return reviewhist.cached_history(db_path(), workspace, project, repo, pr_id, max_chars, exact=True)


@mcp.tool()
async def jwu_cleanup_instructions() -> dict:
    """Общая памятка очистки всех workspace. Только в назначенном чате OpenCode."""
    from .core import cleanup_instructions

    with local_ops.read_database(db_path()) as store:
        cleanup_instructions.require_chat(store, _request_session_name())
        return {"instructions": cleanup_instructions.read(store)}


@mcp.tool()
async def jwu_cleanup_instructions_set(instructions: str, previous: str) -> dict:
    """По просьбе пользователя замени общую памятку очистки в назначенном чате OpenCode.
    previous — полный текст из jwu_cleanup_instructions. Права на удаление не меняются.
    """
    from .core import cleanup_instructions

    return cleanup_instructions.update(_registry(), instructions, previous, caller=_request_session_name())


@mcp.tool()
async def jwu_board_identity() -> dict:
    """Имя чата для доски без регистрации и чтения БД."""
    name = _request_session_name()
    if name is None:
        raise ValueError("Нужны метаданные чата")
    return {"session": name}


def _load_addon_mcp() -> None:
    from .core import addons

    for addon in addons.registration_order():
        if not addon.has("register_mcp"):
            continue
        if addon.name == addons.CLAUDE_WORKERS:
            # Keep the same wrapped callables for jwu_query and direct Python callers.
            for fn in addon.module.register_mcp(mcp, snapshot=_snapshot, write=lambda ws: _job_write_store(ws)):
                globals()[fn.__name__] = fn
            continue
        before = {t.name for t in mcp._tool_manager.list_tools()}
        addon.call("register_mcp", mcp)
        if not addon.active:
            for tool in mcp._tool_manager.list_tools():
                if tool.name not in before:
                    mcp.remove_tool(tool.name)


_load_addon_mcp()


def main() -> None:
    """Точка входа: запустить MCP-сервер по stdio.

    Логи httpx приглушаем до WARNING — иначе каждый HTTP-запрос сыплется в stderr
    (сам протокол в stdout это не ломает, но шумит в логах сервера)."""
    import logging

    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    mcp.run()


if __name__ == "__main__":  # pragma: no cover
    main()
