"""Публичный API jwu для аддонов: то, на что аддон может опираться, не лазая во внутренности.

Всё остальное в ``jwu.*`` — внутреннее и меняется без предупреждения.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
import sqlite3
from typing import TYPE_CHECKING, Iterator, Optional

if TYPE_CHECKING:
    from .core.config import Config
    from .core.store import Store
    from .core.workspaces import Workspace


def cli_store() -> "Store":
    """Store воркспейса текущей папки — для команд CLI аддона."""
    from .cli.main import _store

    return _store()


def mcp_store(workspace: Optional[str] = None) -> "Store":
    """Store воркспейса для MCP-инструмента аддона (по папке сессии или ``workspace``)."""
    from .mcp_server import _store_only

    return _store_only(workspace)


@contextmanager
def mcp_read_config(workspace: str) -> Iterator["Config"]:
    """Прочитать конфиг явного воркспейса без миграций, отметок сессии и записи в БД."""
    from .core.config import db_path
    from .core.store import Store
    from .core.workspaces import config_for_workspace

    class ReadSettings:
        workspace_settings = Store.workspace_settings
        get_workspace_secret = Store.get_workspace_secret

        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

    with closing(sqlite3.connect(db_path().resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT id FROM workspaces WHERE slug=? AND archived=0", (workspace,)
        ).fetchone()
        if row is None:
            raise ValueError("Нужен точный slug активного воркспейса")
        from types import SimpleNamespace

        yield config_for_workspace(ReadSettings(conn), SimpleNamespace(id=row["id"]))


def bot_senders(store: "Store") -> Iterator[tuple["Workspace", "Config", object, str]]:
    """(контур, конфиг, отправщик, логин) для каждого контура с ботом. Отправщик закрывает вызывающий."""
    from .core.daemon import _bot_senders

    return _bot_senders(store)


def deliver(store: "Store", sender, text: str) -> str:
    """Отправить в чат контура или, в тихие часы, отложить. → «sent» | «held»."""
    from .core import notifyprefs

    return notifyprefs.deliver(store, sender, text)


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
    return store.add_mentions(mentions)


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


def session_name(store: "Store") -> str:
    """Имя текущей сессии агента (как его видят доска и строка статуса) — для MCP-инструментов."""
    from .mcp_server import _session_name

    return _session_name(store)
