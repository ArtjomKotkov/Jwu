"""Допуск на git-операцию уровня ``grant`` кнопкой в Telegram-боте.

Агент упёрся в ``grant`` → :func:`notify` присылает в чат бота «что, куда, сколько коммитов»
с кнопками. Нажать их может только пользователь в своём чате — агенту до них не дотянуться,
поэтому «допуск» здесь настоящий, а не «модель сказала, что пользователь разрешил».
"""

from __future__ import annotations

import hashlib
import html
import json
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Callable, Optional
from uuid import uuid4

from . import gitpolicy as gp
from .notify import delivery_route

if TYPE_CHECKING:
    from .store import Store

CALLBACK_PREFIX = "git:"
ROUTE_KEY = "git:grant:telegram"


def _identity(ws):
    if not ws or ws.archived or not ws.created_at:
        raise gp.PolicyError("Воркспейс маршрута недоступен")
    return [ws.id, ws.slug, ws.created_at]


@contextmanager
def _primary(store, target):
    """Only the configured main bot; never accept an environment-only credential or backup."""
    from . import notify as notify_mod
    from .workspaces import config_for_workspace

    token = store.get_workspace_secret(target.id, "telegram.token") or ""
    chat = store.workspace_settings(target.id).get("telegram.chat_id", "").strip()
    bot_id, _, secret = token.partition(":")
    if not (bot_id.isdigit() and int(bot_id) > 0 and secret and chat.isdigit() and int(chat) > 0):
        raise gp.PolicyError("Нужен основной Telegram-бот с личным чатом")
    try:
        base = notify_mod.notifier_from_config(config_for_workspace(store, target))
    except Exception:
        raise gp.PolicyError("Telegram-бот недоступен") from None
    if not base:
        raise gp.PolicyError("Telegram-бот недоступен")
    try:
        bot = getattr(base, "first", base)
        if bot.token != token or str(bot.chat_id) != chat:
            raise gp.PolicyError("Основной бот или чат изменился")
        yield bot
    finally:
        base.close()


def telegram_destinations(store, *, allowed=None):
    """Общий список основных ботов. Как и демон, один бот учитываем только один раз."""
    choices = {}
    seen = set()
    for dest in store.list_workspaces():
        try:
            with _primary(store, dest) as bot:
                if bot.token in seen:
                    continue
                seen.add(bot.token)
                if allowed is not None and not allowed(dest):
                    continue
                choices[dest.slug] = dict(target=_identity(dest), route=delivery_route(dest.id, bot),
                                          bot_id=bot.token.partition(":")[0], chat_id=str(bot.chat_id))
        except gp.PolicyError:
            continue
    return choices


def _saved_destination(store, source, raw):
    """Один и тот же выбор для показа, доставки и проверки нажатия."""
    try:
        binding = json.loads(raw)
        if binding["source"] == _identity(source):
            if "target" not in binding:
                return None, ""
            target = store.get_workspace(binding["target"][0])
            if binding["target"] == _identity(target):
                return target, binding["route"]
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        pass
    raise gp.PolicyError("Получатель запроса изменился. Выберите его заново.")


def telegram_selection(store, source, channels, choices):
    """Клиенту передаём только подписи. Сохранённый выбор не содержит токена или chat_id."""
    raw = store.get_workspace_meta(ROUTE_KEY)
    target = ""
    state = "off"
    if "telegram" in channels:
        state = "missing"
        if raw is None:
            target = source.slug if source.slug in choices else ""
        else:
            try:
                dest, route = _saved_destination(store, source, raw)
                if dest and dest.slug in choices and route == choices[dest.slug]["route"]:
                    target = dest.slug
                elif dest:
                    state = "changed"
            except gp.PolicyError:
                state = "changed"
        if target:
            state = "ready"
    options = [{"slug": slug, "label": f"{slug} · бот {item['bot_id']} · чат {item['chat_id']}"}
               for slug, item in choices.items()]
    return {"target": target, "state": state, "options": options}, raw


def set_channels_locked(store, ws, config, after, target, choices, *, source, renew=False):
    """Один путь записи для CLI и Dashboard. Пустой адрес отключает Telegram."""
    gp.validate_channels(after)
    if target is not None:
        if (not isinstance(target, str) or bool(target) != ("telegram" in after)
                or (target and target not in choices)):
            raise gp.PolicyError("Выберите доступный Telegram-бот и личный чат.")
        selection, _ = telegram_selection(store, ws, config.grant_via, choices)
        if renew or target != selection["target"] or (not target and selection["state"] != "off"):
            binding = dict(source=_identity(ws), version=uuid4().hex)
            if target:
                dest = choices[target]
                binding.update(target=dest["target"], route=dest["route"])
            store.write_workspace_meta_locked(ROUTE_KEY, json.dumps(binding))
    gp.edit_channels_locked(store, config, after, source=source)


def configure_route(store: "Store", source: str, target: str, *, confirm: Callable[[dict], bool]) -> None:
    """Owner CLI only. Empty target explicitly disables Telegram grants, including local delivery."""
    original = store.workspace_id
    try:
        ws = store.get_workspace_by_slug(source)
        _identity(ws)
        store.use_workspace(ws.id)
        plan = gp.channel_preview(store, all_active=False, telegram=target)
        preview = dict(source=_identity(ws), **plan[1].get(target, {}))
        if not confirm({k: v for k, v in preview.items() if k != "route"}):
            raise gp.PolicyError("Маршрут не изменён")
        gp.apply_channel_preview(store, plan, all_active=False, telegram=target, renew=True)
    finally:
        store.use_workspace(original)


def pin_route_locked(store, grant_id):
    """Stamp only newly inserted requests. Retries and daemon reads cannot adopt another route."""
    raw = store.get_workspace_meta(ROUTE_KEY)
    if raw is not None:
        store.write_workspace_meta_locked(f"git:grant:pin:{grant_id}", hashlib.sha256(raw.encode()).hexdigest())


@contextmanager
def _destination(store, grant_id):
    source = store.get_workspace(store.workspace_id)
    _identity(source)
    raw = store.get_workspace_meta(ROUTE_KEY)
    pin = store.get_workspace_meta(f"git:grant:pin:{grant_id}")
    if raw is None and pin is None:
        bot = _sender(store)
        if not bot:
            raise gp.PolicyError("Получатель запроса недоступен.")
        try:
            yield source.id, bot, delivery_route(source.id, bot), False
        finally:
            bot.close()
        return
    changed = gp.PolicyError("Получатель запроса изменился. Сверьте допуск в терминале.")
    if not raw or not pin or hashlib.sha256(raw.encode()).hexdigest() != pin:
        raise changed
    target, route = _saved_destination(store, source, raw)
    if not target:
        raise changed
    with _primary(store, target) as bot:
        if delivery_route(target.id, bot) != route:
            raise changed
        yield target.id, bot, pin, True


def _text(req: dict) -> str:
    what = gp.OP_TITLES.get(req["op"], req["op"])
    lines = [f"🔐 <b>Нужен допуск: {html.escape(what)}</b>",
             f"{html.escape(req['remote'] or '?')} → <code>{html.escape(req['branch'])}</code>"]
    if req.get("where"):
        lines.append(f"Копия: {html.escape(req['where'])} · сервер: {html.escape(req['server'] or 'локальный')}")
    if req.get("head_sha"):
        lines.append(f"HEAD: <code>{html.escape(req['head_sha'])}</code>")
    if req.get("detail"):
        lines.append(html.escape(req["detail"]))
    if req.get("job_id"):
        lines.append(f"работа #{req['job_id']}")
    lines.append(f"запрос #{req['id']} · «да» в чате с агентом тут не считается")
    return "\n".join(lines)


def markup(req: dict, ttl: int, snapshot: str) -> dict:
    """Кнопки ответа. В данных — воркспейс запроса: бот может быть чужого контура."""
    mins = max(1, ttl // 60)
    ref = f"{req['workspace_id']}:{req['id']}:{snapshot}"
    return {"inline_keyboard": [[
        {"text": f"✅ Разрешить ({mins} мин)", "callback_data": f"{CALLBACK_PREFIX}ok:{ref}"},
        {"text": "⛔ Отказать", "callback_data": f"{CALLBACK_PREFIX}no:{ref}"},
    ]]}


def _sender(store: "Store"):
    """Только личный чат исходного контура."""
    from . import notify as notify_mod
    from .workspaces import config_for_workspace

    own = store.get_workspace(store.workspace_id)
    if not own or own.archived:
        return None
    try:
        sender = notify_mod.notifier_from_config(config_for_workspace(store, own))
    except Exception:
        return None
    if sender and (not str(sender.chat_id).isdigit() or int(sender.chat_id) <= 0):
        sender.close()
        return None
    return sender


def notify(store: "Store", req: dict) -> bool:
    """Отправить запрос в бот воркспейса. Бот не настроен / grant_via без telegram — False."""
    policy = gp.load(store)
    if "telegram" not in policy.grant_via:
        return False
    ws = store.get_workspace(store.workspace_id)
    head = f"<i>воркспейс {html.escape(ws.slug)}</i>\n" if ws else ""
    wait = f"\n<i>ждёт ответа {max(1, policy.request_ttl // 60)} мин, потом истечёт</i>"
    if (req["workspace_id"] != store.workspace_id or not ws or ws.archived or not gp.grant_preview_safe(req)
            or gp._context_block(req, policy)):
        return False
    snapshot = gp.grant_snapshot(req, policy)
    text = head + _text(req) + wait
    buttons = markup(req, policy.grant_ttl, snapshot)
    if len(text) > 4000 or any(len(b["callback_data"].encode()) > 64 for b in buttons["inline_keyboard"][0]):
        return False
    try:
        with ExitStack() as stack:
            key = f"git:grant:route:{req['id']}"
            with store.job_write():
                _, sender, route, pinned = stack.enter_context(_destination(store, req["id"]))
                row = gp._grant_row(store, req["id"])
                if (row["status"] != "requested" or gp.grant_snapshot(row, gp.load(store)) != snapshot
                        or gp.notify_failures(store, req["id"]) >= gp.NOTIFY_ATTEMPTS):
                    return False
                bound = store.get_workspace_meta(key)
                if not route or (bound != route and (bound or not (pinned or req.get("new")))):
                    return False
                if not bound:
                    store.write_workspace_meta_locked(key, route)
            sender.send(text, markup=buttons)
    except gp.PolicyError:
        return False
    return True


RESEND_HOURS = 12   # старше — агент давно не ждёт, в бот не дошлём


def resend_pending(store: "Store", *, now: Optional[datetime] = None) -> int:
    """Дослать в бот запросы допуска без отметки «отправлено» — по всем контурам.

    Запрос заводит MCP-сервер сессии; бот мог не ответить, сессия — жить на старой версии
    jwu. Демон держит связь с ботом постоянно и досылает такие запросы сам.
    """
    original = store.workspace_id
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(hours=RESEND_HOURS)
    sent = 0
    try:
        for ws in store.list_workspaces():
            store.use_workspace(ws.id)
            policy = gp.load(store)
            if "telegram" not in policy.grant_via:
                gp.expire_requests(store, policy)
                continue
            for req in gp.pending_grants(store):
                try:
                    created = datetime.fromisoformat(req["created_at"].replace("Z", "+00:00"))
                except ValueError:
                    continue
                if created >= cutoff and gp.notify_grant(store, req, notify) == "sent":
                    sent += 1
    finally:
        store.use_workspace(original)
    return sent


def handle_callback(store: "Store", data: str, *, owner_chat: str, sender=None) -> tuple[str, dict]:
    """Кнопка «Разрешить / Отказать» → ответ на запрос; сообщение перерисовывается итогом."""
    parts = data[len(CALLBACK_PREFIX):].split(":")
    try:
        action, wid, gid, snapshot = parts
        ws_id, grant_id = int(wid), int(gid)
        if not data.startswith(CALLBACK_PREFIX) or action not in ("ok", "no") or not snapshot:
            raise ValueError
    except (ValueError, IndexError):
        return "Кнопка допуска устарела.", {}
    original = store.workspace_id

    def check_route():
        if ws_id != original and (sender is None or store.get_workspace_meta(ROUTE_KEY) is None):
            raise gp.PolicyError("Кнопка допуска устарела.")
        with _destination(store, grant_id) as (wid, recipient, route, pinned):
            incoming = getattr(sender, "first", sender) if pinned else sender
            if (wid != original or str(recipient.chat_id) != owner_chat or (pinned and not incoming)
                    or (incoming is not None and (
                        not route or delivery_route(wid, recipient) != delivery_route(wid, incoming)
                        or route != store.get_workspace_meta(f"git:grant:route:{grant_id}")))):
                raise gp.PolicyError("Получатель запроса изменился. Сверьте допуск в терминале.")

    try:
        if not (0 < ws_id < 2**63 and 0 < grant_id < 2**63):
            return "Кнопка допуска устарела.", {}
        store.use_workspace(ws_id)
        row = gp.answer_grant(store, grant_id, allow=action == "ok", via="telegram",
                              expected_snapshot=snapshot, check_route=check_route)
    except gp.PolicyError as exc:
        return f"⚠️ {html.escape(str(exc))}", {}
    finally:
        store.use_workspace(original)
    what = f"{gp.OP_TITLES.get(row['op'], row['op'])} → <code>{html.escape(row['branch'])}</code>"
    if row["status"] == "granted":
        return (f"✅ Разрешено: {what} ({html.escape(row['remote'])}), до {row['expires_at'][11:16]} UTC, "
                f"один раз. Исполнение проверяется отдельно."), {}
    return f"⛔ Отказано: {what} ({html.escape(row['remote'])}).", {}
