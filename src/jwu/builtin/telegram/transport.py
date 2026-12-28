"""Транспорт Telegram: Bot API, резервный бот, отметка «лежит», последнее сообщение в чате.

Встроенный фасад jwu (аддон ``telegram``): ядро шлёт и читает чат только через отправщик,
который собирает :func:`sender_from_config`, — само о Telegram ничего не знает.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from functools import wraps
from typing import TYPE_CHECKING, Optional

import httpx

from jwu.core.notify import KEYBOARD, OFFSET_META, NotifyError, all_commands, split_message

if TYPE_CHECKING:
    from jwu.core.config import Config

TELEGRAM_API = "https://api.telegram.org"
_log = logging.getLogger(__name__)


def _hide_bot_url(record: logging.LogRecord) -> bool:
    # httpx на INFO пишет полный URL вместе с токеном.
    return not any(isinstance(arg, httpx.URL) and arg.path.startswith("/bot")
                   and arg.path.count("/") >= 2 for arg in record.args or ())


logging.getLogger("httpx").addFilter(_hide_bot_url)


def _last_path():
    from jwu.core.config import data_dir

    return data_dir() / "telegram-last.json"


def last_message_id(chat_id: str) -> int:
    """id последнего сообщения бота в чате (по отметке jwu): склейка дописывает только в него."""
    import json

    try:
        return int(json.loads(_last_path().read_text(encoding="utf-8")).get(str(chat_id), 0))
    except (OSError, ValueError, TypeError):
        return 0


def _remember_last(chat_id: str, message_id: int) -> None:
    import json

    if not message_id:
        return
    path = _last_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data[str(chat_id)] = int(message_id)
    try:
        path.write_text(json.dumps(data), encoding="utf-8")
    except OSError:
        pass


_SHARED: dict[str, httpx.Client] = {}
_SHARED_LOCK = threading.Lock()


class TelegramError(NotifyError):
    delivery_unknown = False
    retry_after: Optional[int] = None


class TelegramDown(TelegramError):
    """Нет связи с ботом. Повтор допустим только при известном отказе."""


DOWN_FOR = 300.0
FRESH_FOR = 60.0
_HEALTH_LOCK = threading.Lock()


@dataclass
class _Health:
    failed_since: dict[str, float] = field(default_factory=dict)
    last_failure: dict[str, float] = field(default_factory=dict)
    success: dict[str, float] = field(default_factory=dict)
    bypass_until: float = 0
    noticed: bool = False


_DOWN: dict[str, _Health] = {}


def is_down(token: str) -> bool:
    with _HEALTH_LOCK:
        return token in _DOWN and _DOWN[token].bypass_until > time.monotonic()


def _record(bot, operation: str, error: Optional[TelegramError]) -> None:
    with _HEALTH_LOCK:
        state = _DOWN.setdefault(bot.token, _Health())
        now = time.monotonic()
        if error:
            state.success.pop(operation, None)
            if isinstance(error, TelegramDown) and operation != "check":
                state.failed_since.setdefault(operation, now)
                state.last_failure[operation] = now
                if operation == "send":
                    state.bypass_until = now + DOWN_FOR
            _log.warning("telegram role=%s operation=%s failure=%s", bot.role, operation, error)
            return
        state.success[operation] = now
        if operation == "send":
            state.bypass_until = 0
        if state.failed_since.pop(operation, None) is not None:
            state.last_failure.pop(operation, None)
            _log.warning("telegram role=%s operation=%s recovered", bot.role, operation)
        if not state.failed_since:
            state.noticed = False


def _tracked(operation: str):
    def decorate(method):
        @wraps(method)
        def call(self, *args, **kwargs):
            try:
                result = method(self, *args, **kwargs)
            except TelegramError as exc:
                _record(self, operation, exc)
                raise
            _record(self, operation, None)
            return result
        return call
    return decorate


def _unavailable(exc: Exception, *, sending: bool = False) -> TelegramDown:
    error = TelegramDown(f"Telegram недоступен: {type(exc).__name__}")
    error.delivery_unknown = sending and not isinstance(
        exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout))
    return error


def _failed(resp: httpx.Response, text: str = "", *, sending: bool = False) -> TelegramError:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if "message is not modified" in str(body.get("description")):
        text = "message is not modified"
    msg = f"Telegram ответил {resp.status_code}" + (f": {text}" if text else "")
    if resp.status_code >= 500:
        error = TelegramDown(msg)
        # Ответ шлюза не подтверждает, что Telegram отклонил запрос.
        error.delivery_unknown = sending and body.get("ok") is not False
        return error
    error = TelegramError(msg)
    if resp.status_code == 429:
        params = body.get("parameters")
        delay = params.get("retry_after") if isinstance(params, dict) else None
        try:
            error.retry_after = max(1, int(delay or resp.headers.get("Retry-After", 1)))
        except (TypeError, ValueError, OverflowError):
            error.retry_after = 1
    return error


def _shared_client(token: str, timeout: float) -> httpx.Client:
    """Одно постоянное соединение на бота на весь процесс. Новое TLS-соединение до Telegram
    стоит ~1 с и временами виснет на 10+ с — каждое нажатие кнопки ждало бы его заново."""
    with _SHARED_LOCK:
        client = _SHARED.get(token)
        if client is None or client.is_closed:
            client = httpx.Client(
                timeout=httpx.Timeout(timeout, connect=3.0),
                transport=httpx.HTTPTransport(retries=2),       # завис коннект — быстро ещё раз
                limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=300),
            )
            _SHARED[token] = client
        return client


class TelegramNotifier:
    """Отправка в чат через Bot API. ``client`` подменяется в тестах."""

    def __init__(self, token: str, chat_id: str, *, client: Optional[httpx.Client] = None,
                 timeout: float = 10.0, api: str = TELEGRAM_API, role: str = "main") -> None:
        if not token or not chat_id:
            raise NotifyError("Telegram не настроен: нужны токен бота и chat_id")
        self.token = token
        self.chat_id = chat_id
        self._message_key = hashlib.sha256(f"telegram:{chat_id}:{token}".encode()).hexdigest()
        self.role = role                  # main | backup — у каждого бота своё смещение опроса
        self.offset_meta = OFFSET_META if role == "main" else f"{OFFSET_META}:{role}"
        self._owns_client = False    # общий клиент процесса не закрываем вместе с отправщиком
        self._client = client or _shared_client(token, timeout)
        self._api = api.rstrip("/")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def last_message_id(self) -> int:
        """id последнего сообщения бота в этом чате — склейка уведомлений дописывает только в него."""
        return last_message_id(self._message_key)

    @_tracked("send")
    def send(self, text: str, *, reply_to: Optional[int] = None,
             keyboard: bool = False, markup: Optional[dict] = None, silent: bool = False) -> list[int]:
        """Отправить текст (при необходимости — несколькими сообщениями). Вернуть их id.

        ``reply_to`` — ответить на конкретное сообщение (подтверждение заметки, ответ на
        команду), чтобы в чате было видно, к чему это. ``keyboard`` — приложить постоянную
        клавиатуру с командами (к последнему куску). ``markup`` — своя клавиатура (например,
        inline-кнопки меню), тоже к последнему куску; главнее ``keyboard``.
        """
        ids: list[int] = []
        chunks = split_message(text)
        for i, chunk in enumerate(chunks):
            payload: dict = {
                "chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                "disable_web_page_preview": True,
            }
            if silent:
                payload["disable_notification"] = True
            if reply_to is not None:
                payload["reply_to_message_id"] = int(reply_to)
                payload["allow_sending_without_reply"] = True
            if i == len(chunks) - 1:
                if markup:
                    payload["reply_markup"] = markup
                elif keyboard:
                    payload["reply_markup"] = KEYBOARD
            try:
                body = self._post("sendMessage", payload)
                result = body.get("result")
                if body.get("ok") is not True or not isinstance(result, dict):
                    raise ValueError
                ids.append(int(result.get("message_id") or 0))
            except TelegramError as exc:
                if ids:
                    exc.delivery_unknown = True
                raise
            except (ValueError, TypeError, AttributeError, OverflowError):
                error = TelegramDown("Telegram: некорректный ответ sendMessage")
                error.delivery_unknown = True
                raise error from None
        if ids:
            _remember_last(self._message_key, ids[-1])
        return ids

    def set_commands(self) -> bool:
        """Меню команд бота (подсказки на «/»). Ошибка не критична."""
        try:
            resp = self._client.post(f"{self._api}/bot{self.token}/setMyCommands",
                                     json={"commands": all_commands()})
        except httpx.HTTPError:
            return False
        return resp.status_code < 400

    @_tracked("poll")
    def get_updates(self, offset: Optional[int] = None, *, limit: int = 100,
                    timeout: int = 0) -> list[dict]:
        """Входящие сообщения боту. ``timeout`` > 0 — long polling: Telegram держит запрос
        до появления сообщения (или до истечения секунд), так что реакция мгновенная,
        а пустых опросов нет."""
        params: dict = {"limit": limit, "timeout": max(0, int(timeout)),
                        "allowed_updates": '["message","callback_query"]'}
        if offset is not None:
            params["offset"] = offset
        try:
            resp = self._client.get(f"{self._api}/bot{self.token}/getUpdates", params=params,
                                    timeout=httpx.Timeout(float(max(10, timeout + 10))))
        except httpx.HTTPError as exc:
            raise _unavailable(exc) from None
        if resp.status_code >= 400:
            raise _failed(resp)
        try:
            body = resp.json()
            if body.get("ok") is True and isinstance(body.get("result"), list):
                return body["result"]
        except (ValueError, AttributeError):
            pass
        raise TelegramDown("Telegram: некорректный ответ getUpdates")

    def _post(self, method: str, payload: dict) -> dict:
        sending = method in ("sendMessage", "editMessageText")
        try:
            resp = self._client.post(f"{self._api}/bot{self.token}/{method}", json=payload)
        except httpx.HTTPError as exc:
            raise _unavailable(exc, sending=sending) from None
        if resp.status_code >= 400:
            raise _failed(resp, sending=sending)
        try:
            body = resp.json() if resp.content else {}
        except ValueError:
            body = None
        if not isinstance(body, dict) or (sending and body.get("ok") is not True):
            error = TelegramDown(f"Telegram: некорректный ответ {method}")
            error.delivery_unknown = sending
            raise error
        return body

    def edit(self, message_id: int, text: str, *, markup: Optional[dict] = None) -> None:
        """Заменить текст и кнопки своего сообщения (меню, склейка уведомлений)."""
        payload: dict = {"chat_id": self.chat_id, "message_id": int(message_id), "text": text,
                         "parse_mode": "HTML", "disable_web_page_preview": True,
                         "reply_markup": markup or {"inline_keyboard": []}}
        try:
            self._post("editMessageText", payload)
        except NotifyError as exc:
            if "message is not modified" in str(exc):
                return   # нажали то, что уже на экране — не ошибка
            raise

    def delete(self, message_id: int) -> bool:
        """Удалить сообщение в чате (своё меню или нажатие кнопки меню). Не вышло — не беда."""
        try:
            self._post("deleteMessage", {"chat_id": self.chat_id, "message_id": int(message_id)})
            return True
        except NotifyError:
            return False

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        """Снять «часики» с нажатой кнопки (без этого Telegram крутит их ~15 с)."""
        payload: dict = {"callback_query_id": callback_id}
        if text:
            payload["text"] = text[:200]
        self._post("answerCallbackQuery", payload)

    def get_me(self) -> dict:
        """Проверка токена: кто мы (`/getMe`)."""
        try:
            resp = self._client.get(f"{self._api}/bot{self.token}/getMe")
        except httpx.HTTPError as exc:
            raise _unavailable(exc) from None
        if resp.status_code >= 400:
            raise _failed(resp, "токен бота неверный?")
        try:
            body = resp.json()
            if body.get("ok") is True and isinstance(body.get("result"), dict) and body["result"]:
                return body["result"]
        except (ValueError, AttributeError):
            pass
        raise TelegramDown("Telegram: некорректный ответ getMe")


class FallbackNotifier:
    """Резерв для новых отправок и подтверждённых отказов. Опрос у каждого бота свой."""

    def __init__(self, first: TelegramNotifier, second: TelegramNotifier) -> None:
        if str(first.chat_id) != str(second.chat_id):
            raise NotifyError("Основной и резервный боты должны использовать один чат")
        self.first, self.second = first, second
        self.sent_by_first = False
        self.token = first.token
        self.chat_id = first.chat_id
        self.role = first.role
        self.offset_meta = first.offset_meta

    def swapped(self) -> "FallbackNotifier":
        return FallbackNotifier(self.second, self.first)

    def bots(self) -> list[TelegramNotifier]:
        if is_down(self.first.token) and not is_down(self.second.token):
            return [self.second, self.first]
        return [self.first, self.second]

    def _notice(self, operation: str) -> None:
        main, backup = (self.first, self.second) if self.role == "main" else (self.second, self.first)
        with _HEALTH_LOCK:
            state = _DOWN.get(main.token)
            spare = _DOWN.get(backup.token)
            if not state or state.noticed or not spare or spare.failed_since:
                return
            now = time.monotonic()
            since = state.failed_since.get(operation)
            success = spare.success.get(operation)
            if since is None or success is None or now - success > FRESH_FOR:
                return
            last = state.last_failure[operation]
            if last - since < DOWN_FOR or now - last > FRESH_FOR:
                return
            state.noticed = True
        what = "опрос" if operation == "poll" else "отправка"
        try:
            backup.send(f"⚠️ Основной бот не отвечает ({what}) уже 5 минут или дольше. "
                        "Проверить его — «🩺 Проверить основной бот» в меню.")
        except NotifyError:
            pass

    def send(self, text: str, **kwargs) -> list[int]:
        self.sent_by_first = False
        last: Optional[Exception] = None
        for bot in ([self.first] if kwargs.get("reply_to") is not None else self.bots()):
            try:
                result = bot.send(text, **kwargs)
            except TelegramDown as exc:
                if exc.delivery_unknown:
                    if bot.role == "main":
                        self._notice("send")
                    raise
                last = exc
            else:
                self.sent_by_first = bot is self.first
                if bot.role == "backup":
                    self._notice("send")
                return result
        raise last  # type: ignore[misc]

    def edit(self, message_id: int, text: str, **kwargs) -> None:
        self.first.edit(message_id, text, **kwargs)

    def delete(self, message_id: int) -> bool:
        return self.first.delete(message_id)

    def answer_callback(self, callback_id: str, text: str = "") -> None:
        self.first.answer_callback(callback_id, text)     # нажатие пришло в этот бот — ему и отвечать

    def get_updates(self, offset: Optional[int] = None, **kwargs) -> list[dict]:
        try:
            got = self.first.get_updates(offset, **kwargs)
        except TelegramDown:
            if self.role == "main":
                self._notice("poll")
            raise
        if self.role == "backup":
            self._notice("poll")
        return got

    def set_commands(self) -> bool:
        return all([self.first.set_commands(), self.second.set_commands()])

    def get_me(self) -> dict:
        return self.first.get_me()

    def last_message_id(self) -> int:
        return self.first.last_message_id()

    def check_main(self) -> str:
        """Кнопка резервного бота «проверить основной»: отвечает ли он. Ожил — снять отметку «лежит»."""
        import html

        main = self.first if self.role == "main" else self.second
        try:
            me = main.get_me()
        except TelegramError as exc:
            _record(main, "check", exc)
            with _HEALTH_LOCK:
                _DOWN[main.token].bypass_until = time.monotonic() + DOWN_FOR
            return f"❌ Основной бот не отвечает: {html.escape(str(exc))}\nПишу через резервный, проверю ещё раз сам."
        with _HEALTH_LOCK:
            _DOWN.pop(main.token, None)
        _log.warning("telegram role=main operation=check recovered")
        return (f"✅ Основной бот @{html.escape(me.get('username', '?'))} отвечает — "
                "уведомления снова идут через него. Кнопки и команды — тоже в нём.")

    def close(self) -> None:
        self.first.close()
        self.second.close()


def sender_from_config(cfg: "Config"):
    """Собрать отправщик из конфига воркспейса; None — уведомления не настроены.

    Задан резервный бот (секрет ``telegram.backup_token``) — :class:`FallbackNotifier`.
    """
    from jwu.core.config import telegram_backup_token, telegram_token

    chat_id = (cfg.telegram.chat_id or "").strip()
    if not chat_id:
        return None
    token = telegram_token(cfg)
    if not token:
        return None
    main = TelegramNotifier(token, chat_id)
    backup = telegram_backup_token(cfg)
    if backup and backup != token:
        return FallbackNotifier(main, TelegramNotifier(backup, chat_id, role="backup"))
    return main
