"""Публичный API jwu для аддонов: то, на что аддон может опираться, не лазая во внутренности.

Всё остальное в ``jwu.*`` — внутреннее и меняется без предупреждения.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from types import SimpleNamespace
from typing import TYPE_CHECKING, Iterator, Optional

from .core.chats import ChatError, ChatMessage, ChatNews, ChatRoom, ChatSource, RoomNews, sort_rooms
from .core.chats import restricted_config as _restricted_config
from .core import link_review
from .core.config import db_path
from .core import local_ops

_caller = ContextVar("addon_caller", default=None)


@contextmanager
def _request(write, session):
    token = _caller.set((write, session))
    try:
        yield
    finally:
        _caller.reset(token)


def _cli_workspace():
    from .cli.parameters import get_current_context
    return get_current_context().find_root().params.get("workspace")


class WorkspaceState:
    """API 4. A workspace binding, never a mutable SQLite connection."""
    __slots__ = ("__store", "__wid", "__write")

    def __init__(self, store, *, write=False):
        self.__store = store
        self.__wid = store.workspace_id
        self.__write = write

    @property
    def workspace_id(self):
        return self.__wid

    def _check(self, wid=None, *, write=False):
        if self.__store.workspace_id != self.__wid or wid is not None and wid != self.__wid:
            raise ValueError("Сменился workspace аддона")
        if write and not self.__write:
            raise ValueError("Операция аддона только для чтения")

    def get_workspace_meta(self, key):
        self._check()
        return self.__store.get_workspace_meta(key)

    def set_workspace_meta(self, key, value):
        self._check(write=True)
        self.__store.set_workspace_meta(key, value)

    def workspace_settings(self, workspace_id):
        self._check(workspace_id)
        return self.__store.workspace_settings(workspace_id)

    def set_workspace_settings(self, workspace_id, values):
        self._check(workspace_id, write=True)
        self.__store.set_workspace_settings(workspace_id, values)

    def get_workspace_secret(self, workspace_id, slot):
        self._check(workspace_id)
        return self.__store.get_workspace_secret(workspace_id, slot)

    def set_workspace_secret(self, workspace_id, slot, value):
        self._check(workspace_id, write=True)
        self.__store.set_workspace_secret(workspace_id, slot, value)


def _storage(state, *, write=False):
    if isinstance(state, WorkspaceState):
        state._check(write=write)
        return state._WorkspaceState__store
    return state


def _config(cfg, slots=("matrix.token",)):
    return _restricted_config(cfg, slots)


def _bot_context(store, ws, cfg=None):
    if store.workspace_id != ws.id:
        raise ValueError("Контур бота изменился")
    return {"workspace": ws, "state": WorkspaceState(store, write=cfg is not None), "cfg": _config(cfg)}


@contextmanager
def read_state(workspace: Optional[str]) -> Iterator[WorkspaceState]:
    """Снимок для MCP без обслуживания базы или регистрации чата."""
    import os

    with local_ops.read_workspace(db_path(), workspace, exact=os.getenv("JWU_MCP_SHARED") == "1") as (store, _):
        yield WorkspaceState(store)


@contextmanager
def cli_read_state() -> Iterator[WorkspaceState]:
    with local_ops.read_workspace(db_path(), _cli_workspace()) as (store, _):
        yield WorkspaceState(store)


def workspace_slug(store: "Store") -> str:
    store = _storage(store)
    return store.get_workspace(store.workspace_id).slug


def graph_checkout(state, directory, *, require_clean=False):
    from pathlib import Path
    from .core import gitops

    store = _storage(state)
    ctx = gitops.context(store, str(directory), register_policy=False)
    if ctx.job_id is None and not any(Path(p.path).resolve() == Path(ctx.root).resolve()
                                      for p in store.workspace_paths(store.workspace_id)):
        raise ValueError("unregistered checkout")
    if require_clean and gitops.status(ctx)["files"]:
        raise ValueError("PR checkout has local changes; use the exact revision diff")
    return SimpleNamespace(root=ctx.root, head=ctx.head, branch=ctx.branch,
                           files=lambda: ctx.git("ls-files", "-z", "--cached", "--others", "--exclude-standard"))


def workspace_config(store: "Store", workspace=None) -> "Config":
    from .core.workspaces import config_for_workspace

    store = _storage(store)
    if workspace and workspace.id != store.workspace_id:
        raise ValueError("Чужой workspace")
    cfg = config_for_workspace(store, workspace or store.get_workspace(store.workspace_id))
    return _config(cfg)


def telegram_config(state, workspace):
    from .core.workspaces import config_for_workspace
    state._check(workspace.id)
    return _config(config_for_workspace(_storage(state), workspace), ("telegram.token", "telegram.backup_token"))


def config_slot(cfg: "Config", slot: str):
    from .core.config import get_slot

    return get_slot(cfg, slot)


def chat_factory(source: str, cfg: "Config"):
    from .core.chats import factory

    return factory(source, cfg)


def review_location(text: str) -> tuple[str, Optional[int]]:
    from .core.reviewhist import find_file

    return find_file(text)


def assignment_write(store: "Store"):
    """Для прямого вызова. Доска уже держит транзакцию при вызове take_locked."""
    return _storage(store, write=True).job_write()


def save_state_locked(store: "Store", key: str, value: str) -> None:
    _storage(store, write=True).write_workspace_meta_locked(key, value)


def linked_job(store: "Store", number: int | None, uid: int | None):
    if not number or not uid:
        return None
    job = _storage(store).get_job(int(number))
    return job if job and job.uid == uid else None


def linked_job_state(store: "Store", number: int | None, uid: int | None):
    """For internal revision checks only. Never expose the session or token in an add-on response."""
    if not number or not uid:
        return None
    return _storage(store).job_assignment_state(int(number), uid)


def assign_locked(store: "Store", key: str, session: str, title: str, *, notes=(), reason=""):
    return _storage(store, write=True).create_assigned_job(key, session, title, notes=(*notes, reason) if reason else notes)


def defer_or_flush(store: "Store", sender, text: str) -> bool:
    """В тихие часы отложить сообщение, иначе сначала отправить накопленное."""
    from .core import notifyprefs

    store = _storage(store, write=True)
    prefs = notifyprefs.load(store)
    if prefs.is_quiet():
        notifyprefs.deliver(store, sender, text, prefs=prefs)
        return True
    notifyprefs.flush(store, sender, prefs=prefs)
    return False


def review_job_link(state, **kwargs):
    return link_review.review_job_link(_storage(state, write=kwargs.get("apply", False)), **kwargs)


@contextmanager
def link_state(workspace, *, apply):
    with link_review.link_review_store(workspace, apply=apply) as store:
        yield WorkspaceState(store, write=apply)


def cli_link_state(*, apply: bool):
    return link_state(_cli_workspace(), apply=apply)

if TYPE_CHECKING:
    from .core.config import Config
    from .core.store import Store
    from .core.workspaces import Workspace


@contextmanager
def cli_write_state():
    from .core import workspaces

    with local_ops.open_database(db_path()) as store:
        ws = workspaces.resolve_workspace(store, explicit=_cli_workspace())
        local_ops.select_workspace(store, ws.id)
        yield WorkspaceState(store, write=True)


def write_state(workspace: Optional[str] = None) -> WorkspaceState:
    write, _ = _caller.get()
    return WorkspaceState(write(workspace), write=True)


@contextmanager
def mcp_read_config(workspace: str) -> Iterator["Config"]:
    """Прочитать конфиг явного воркспейса без миграций, отметок сессии и записи в БД."""
    from .core.config import db_path
    from .core.local_ops import read_workspace
    from .core.workspaces import config_for_workspace

    with read_workspace(db_path(), workspace, exact=True) as (store, ws):
        yield _config(config_for_workspace(store, ws))


def _bot_senders_for_task(store):
    """(контур, конфиг, отправщик, логин) для каждого контура с ботом. Отправщик закрывает вызывающий."""
    from .core.daemon import _bot_senders

    for ws, cfg, sender, login in _bot_senders(store):
        yield WorkspaceState(store, write=True), ws, _config(cfg), sender, login


def delivery_route(state, sender) -> str:
    """Привязка очереди к контуру, получателю и паре ботов. Пустое значение запрещает повтор."""
    from .core import notify

    return notify.delivery_route(_storage(state).workspace_id, sender)


def message_route(state, sender) -> str:
    """Для изменения сообщения нужна привязка к конкретному боту."""
    from .core import notify

    return notify.message_route(_storage(state).workspace_id, sender)


def deliver(store: "Store", sender, text: str) -> str:
    """Отправить в чат контура или, в тихие часы, отложить. → «sent» | «held»."""
    from .core import notifyprefs

    return notifyprefs.deliver(_storage(store, write=True), sender, text)


def log(message: str) -> None:
    """Строка в лог демона."""
    from .core.daemon import log as _log

    _log(message)


def chat_mention(source, room_id: str, room_name: str, message, who: str):
    """Упоминание из чата (``jwu.core.chats.ChatMessage``) в общем виде — для ``add_mentions``."""
    from .core.chats import mention

    return mention(source, room_id, room_name, message, who)


def add_mentions(store: "Store", mentions: list) -> list:
    """Записать упоминания в общий список jwu (/mentions, дашборд). Повторы пропускаются."""
    return _storage(store, write=True).add_mentions(mentions)


def bitbucket_request(cfg: "Config", method: str, path: str, *, json: Optional[dict] = None,
                      timeout: float = 20.0) -> tuple[int, object]:
    """Запрос к REST Bitbucket с авторизацией контура (PAT или Basic).

    ``path`` — от корня хоста (``/rest/<плагин>/…``). → (HTTP-код, JSON или текст ответа).
    Нет Bitbucket в конфиге — ``ValueError``.
    """
    from .core.bitbucket import client_from_config

    base = (cfg.bitbucket.base_url or "").rstrip("/")
    if not base:
        raise ValueError("в контуре нет Bitbucket")
    with client_from_config(cfg, timeout=timeout) as client:
        return client.addon_request(method, path, json)


def session_name(store: WorkspaceState) -> str:
    """Имя текущей сессии агента (как его видят доска и строка статуса) — для MCP-инструментов."""
    _, session = _caller.get()
    return session(store)
