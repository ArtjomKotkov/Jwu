"""Фоновый синк без дашборда: цикл по воркспейсам + установка как службы (launchd/systemd).

До этого сетевой синк случался только тремя способами: руками (`jwu sync`), из TUI в
режиме `-a` и внутри `action day-analyze`. Закрыл дашборд — дельты перестали копиться,
уведомления некуда слать. Демон делает синк регулярным и независимым от открытого окна:
раз в ``interval`` секунд проходит по всем контурам с внешним провайдером, синкает и
даёт сработать хукам после синка (уведомления в мессенджер — см. ``core.notify``).

Устройство намеренно простое:

- один процесс на машину — файловый лок (``fcntl.flock``) в каталоге данных; второй
  экземпляр честно выходит, а не синкает параллельно;
- воркспейсы синкаются последовательно, ошибка одного не валит остальных (запись в лог
  и дальше); падение сети — обычная ситуация для ноутбука, а не повод умереть;
- сам процесс ничего не знает о TUI: дашборд с `-a` может работать параллельно, дельты
  считаются по снапшотам и от двойного синка не задваиваются.

Служба — launchd на macOS (``~/Library/LaunchAgents``), systemd --user на Linux. И то и
другое умеет перезапускать процесс и стартовать при входе; логи — в файл в каталоге данных.
"""

from __future__ import annotations

import html
import os
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional
from . import local_ops, syncstate
from .notify import delivery_route, message_route

from .config import data_dir
from .daemon_control import DaemonError, SingleInstance, lock_path, wake

if TYPE_CHECKING:  # только для аннотаций: не тянуть тяжёлые импорты при старте CLI
    from .models import Workspace
    from .service import Service, SyncResult
    from .store import Store

LAUNCHD_LABEL = "dev.jwu.daemon"
SYSTEMD_UNIT = "jwu-daemon.service"
DEFAULT_INTERVAL = 600  # секунд между проходами; отсчёт — от ОКОНЧАНИЯ прохода
MIN_INTERVAL = 60
# Long polling бота Telegram: запрос getUpdates висит до N секунд и возвращается сразу,
# как только пришло сообщение. Реакция мгновенная, пустых опросов нет.
DEFAULT_POLL_INTERVAL = 25


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message: str) -> None:
    """Строка лога с меткой времени в stderr (launchd/systemd перенаправят в файл)."""
    print(f"{_now()} {message}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------- #
# Проход по воркспейсам
# --------------------------------------------------------------------------- #


@dataclass
class PassReport:
    """Итог одного прохода: что синкнули, что упало."""

    started_at: str
    finished_at: str = ""
    synced: list[str] = field(default_factory=list)          # slug'и с успешным синком
    skipped: list[str] = field(default_factory=list)         # локальные контуры
    failed: dict[str, str] = field(default_factory=dict)     # slug → текст ошибки
    deltas: int = 0
    # slug → {"deltas": N, "mentions": N, "notified": bool} — для итога ручного /sync
    per_ws: dict[str, dict] = field(default_factory=dict)

    def summary(self) -> str:
        parts = [f"синк: {len(self.synced)} ок"]
        if self.failed:
            parts.append(f"{len(self.failed)} с ошибкой ({', '.join(self.failed)})")
        if self.skipped:
            parts.append(f"{len(self.skipped)} пропущено")
        parts.append(f"дельт: {self.deltas}")
        return ", ".join(parts)


ServiceFactory = Callable[["Workspace"], "Service"]


def _default_factory(ws: "Workspace") -> "Service":
    from .service import Service

    return Service.for_workspace(ws)


def default_after_sync(svc: "Service", result: "SyncResult") -> None:
    """Хук по умолчанию: забрать ответы боту в Telegram и превратить их в заметки."""
    written = svc.poll_telegram_replies()
    if written:
        log(f"[{svc.workspace.slug if svc.workspace else '?'}] заметок из Telegram: {len(written)}")


def no_telegram_after_sync(svc: "Service", result: "SyncResult") -> None:
    """Хук демона с живым потоком бота: Telegram не опрашиваем — это делает поток бота."""


def syncable(workspaces: Iterable["Workspace"]) -> tuple[list["Workspace"], list["Workspace"]]:
    """Разделить контуры на те, что есть чем синкать, и локальные."""
    todo: list["Workspace"] = []
    skipped: list["Workspace"] = []
    for ws in workspaces:
        if ws.archived:
            continue
        if ws.provider in ("jira", "github"):
            todo.append(ws)
        else:
            skipped.append(ws)
    return todo, skipped


def run_pass(
    store: "Store",
    *,
    factory: ServiceFactory | None = None,
    after_sync: Callable[["Service", "SyncResult"], None] | None = None,
    silent: bool = False,
) -> PassReport:
    """Один проход: синкнуть каждый внешний контур, вызвать ``after_sync`` по каждому.

    ``store`` — реестр воркспейсов (без скоупа). Сервис каждого контура открывает своё
    соединение с БД и закрывается сразу после синка: демон живёт часами, держать
    десяток открытых клиентов ради экономии логина не стоит — сессия Jira всё равно
    протухает быстрее.
    """
    from . import syncstate

    factory = factory or _default_factory
    if after_sync is None:
        after_sync = default_after_sync
    report = PassReport(started_at=_now())
    todo, skipped = syncable(local_ops.contexts(store))
    report.skipped = [w.slug for w in skipped]
    for ws in skipped:
        syncstate.record(store, ws.id, failed=["skipped"], full=False, daemon=True)
    for ws in todo:
        try:
            svc = factory(ws)
        except Exception as exc:  # noqa: BLE001 — нет кредов/сети: лог и дальше
            report.failed[ws.slug] = f"настройка подключения ({type(exc).__name__})"
            syncstate.record(store, ws.id, failed=["configuration"], daemon=True)
            log(f"[{ws.slug}] сервис не создан: {type(exc).__name__}")
            continue
        if silent:
            svc.defer_notifications = True   # тихий синк: данные обновить, уведомления — со следующим обычным
        try:
            result = svc.sync()
            failed = getattr(result, "failed_sections", [])
            if failed:
                report.failed[ws.slug] = "Не обновились: " + ", ".join(failed)
            else:
                report.synced.append(ws.slug)
            syncstate.record(store, ws.id, failed=failed, daemon=True)
            report.deltas += len(result.deltas)
            report.per_ws[ws.slug] = {"deltas": len(result.deltas),
                                      "mentions": len(result.new_mentions),
                                      "notified": bool(result.notified)}
            log(f"[{ws.slug}] синк #{result.run_id}: дельт {len(result.deltas)}")
            if after_sync is not None:
                try:
                    after_sync(svc, result)
                except Exception as exc:  # noqa: BLE001 — хук не должен ронять синк
                    log(f"[{ws.slug}] хук после синка упал: {type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001
            report.failed[ws.slug] = f"синхронизация ({type(exc).__name__})"
            syncstate.record(store, ws.id, failed=["sync"], daemon=True)
            log(f"[{ws.slug}] синк упал: {type(exc).__name__}")
        finally:
            try:
                svc.close()
            except Exception:  # noqa: BLE001
                pass
    report.finished_at = _now()
    syncstate.finish_pass(store, report)
    return report


LAST_PASS_META = syncstate.LAST_PASS_META
LAST_PASS_SUMMARY_META = syncstate.LAST_PASS_SUMMARY_META
SILENT_META = syncstate.SILENT_META
PASSING_META = syncstate.PASSING_META
PASSING_MAX_AGE = 30 * 60         # старше — считаем, что демон упал посреди прохода


def pass_in_progress(store: "Store") -> str | None:
    """Идёт ли синк прямо сейчас: время начала прохода или None.

    Флаг ставит демон в начале прохода и снимает в конце. Демон не запущен или флаг
    протух (упал посреди прохода) — синк не идёт, флагу не верим.
    """
    started, owner = syncstate.pass_snapshot(store)
    if not started:
        return None
    holder = SingleInstance(lock_path()).holder_pid()
    if holder is None or (owner and owner != str(holder)):
        return None
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(started)).total_seconds()
    except (TypeError, ValueError):
        return None
    # A verified owner can legitimately take longer than the legacy timeout.
    return started if owner or 0 <= age < PASSING_MAX_AGE else None


class Waiter:
    """Пауза между проходами, которую можно прервать: SIGUSR1 → внеплановый проход."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def kick(self, *_args) -> None:
        self._event.set()

    def wait(self, seconds: float) -> bool:
        """True — разбудили раньше срока (kick), False — пауза вышла целиком."""
        kicked = self._event.wait(seconds)
        self._event.clear()
        return kicked


def next_pass_delay(store: "Store", interval: int) -> float:
    """Сколько ждать до прохода по расписанию: от ПРОШЛОГО прохода, а не от старта демона —
    перезапуск не повод синкать всё заново."""
    if syncstate.requests(store):
        return 0.0
    last = syncstate.last_pass(store) or ""
    try:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last)).total_seconds()
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, interval - age)


def start_message(store: "Store", workspaces: list, interval: int, local: list = ()) -> str:
    """Нейтральное приветствие даже для общего чата нескольких контуров."""
    delay = next_pass_delay(store, interval)
    nxt = f"следующий через {max(1, round(delay / 60))} мин" if delay else "следующий — сейчас"
    return f"🟢 <b>jwu запущен</b>\nСинк раз в {interval // 60} мин · {nxt}"


def announce_start(store: "Store", interval: int) -> int:
    """Сказать в каждый настроенный чат, что демон поднялся. Вернуть число сообщений.

    Один чат может быть у нескольких контуров — шлём в него один раз. Ошибки Telegram
    не мешают старту: демон нужен ради синка, а не ради приветствия.
    """
    from . import notify
    from .workspaces import config_for_workspace

    todo, local = syncable(local_ops.contexts(store))
    seen_chats: set[str] = set()
    sent = 0
    for ws in todo:
        try:
            sender = notify.notifier_from_config(config_for_workspace(store, ws))
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            continue
        if sender.chat_id in seen_chats:
            sender.close()
            continue
        seen_chats.add(sender.chat_id)
        text = start_message(store, todo, interval, local)
        try:
            sender.set_commands()          # меню на «/» в клиенте
            sender.send(text, keyboard=str(sender.chat_id).isdigit())
            sent += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[{ws.slug}] стартовое сообщение не ушло: {type(exc).__name__}")
        finally:
            sender.close()
    return sent


def _elapsed(start: str, end: str) -> str:
    try:
        sec = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds())
    except (TypeError, ValueError):
        return ""
    return f"{sec // 60} мин {sec % 60} с" if sec >= 60 else f"{sec} с"


def pass_result_text(report: PassReport, slugs: Iterable[str]) -> str:
    """Итог прохода для чата: по каждому контуру — нового нет / сколько событий / ошибка."""
    lines = [f"✅ <b>Синк готов</b> · {_elapsed(report.started_at, report.finished_at)}".rstrip(" ·")]
    if any(s in report.failed for s in slugs):
        lines[0] = f"⚠️ <b>Синк прошёл с ошибками</b> · {_elapsed(report.started_at, report.finished_at)}".rstrip(" ·")
    for slug in slugs:
        if slug in report.failed:
            err = " ".join(report.failed[slug].split())
            lines.append(f"{html.escape(slug)} — ошибка: {html.escape(err[:300])}")
            continue
        info = report.per_ws.get(slug)
        if info is None:
            lines.append(f"{html.escape(slug)} — не синкался (локальный или архивный контур)")
        elif info["notified"]:
            lines.append(f"{html.escape(slug)} — есть новое, уведомление выше")
        elif info["deltas"] or info["mentions"]:
            lines.append(f"{html.escape(slug)} — изменений {info['deltas']}, важных для уведомления нет")
        else:
            lines.append(f"{html.escape(slug)} — нового нет")
    return "\n".join(lines)


def _report_senders(store):
    from . import notify
    from .workspaces import config_for_workspace

    todo, _ = syncable(local_ops.contexts(store))
    senders = {}
    for ws in todo:
        try:
            sender = notify.notifier_from_config(config_for_workspace(store, ws))
        except Exception:  # noqa: BLE001
            sender = None
        if sender is not None:
            senders[ws.id] = (ws.slug, sender)
    return senders


def report_pass(store, report, requested):
    """Save one report per destination before acknowledging the captured requests."""
    from uuid import uuid4

    if not requested:
        return 0
    senders = _report_senders(store)
    try:
        reports = {}
        for slug, request in requested.items():
            ws = local_ops.by_slug(store, slug)
            # Old queues stored an ISO timestamp instead of the request binding.
            binding = request if isinstance(request, dict) else {}
            wid = binding.get("wid") or (ws.id if ws else 0)
            key = f"w{wid}:sync:report:{uuid4().hex}"
            if not ws or ws.archived or wid != ws.id or not binding.get("route") or not binding.get("chat"):
                reports[key] = {"held": True, "request": request, "slug": slug,
                                "text": pass_result_text(report, [slug])}
                continue
            reports[key] = {**binding, "scopes": {slug: wid}, "text": pass_result_text(report, [slug])}
        syncstate.complete_requests(store, requested, reports)
        return _deliver_reports(store, reports, senders)
    finally:
        for _, sender in senders.values():
            sender.close()


def retry_reports(store):
    pending = {k: r for k, r in syncstate.reports(store).items()
               if syncstate.deliverable(r) and r.get("retry_at", 0) <= time.time()}
    if not pending:
        return 0
    senders = _report_senders(store)
    try:
        return _deliver_reports(store, pending, senders)
    finally:
        for _, sender in senders.values():
            sender.close()


def _deliver_reports(store, reports, senders):
    sent = 0
    for key, row in reports.items():
        wid = row.get("wid")
        if not syncstate.deliverable(row) or wid not in senders or not key.startswith(f"w{wid}:sync:report:"):
            continue
        slug, base = senders[wid]
        if (row.get("scopes") != {slug: wid} or row.get("chat") != str(base.chat_id)
                or row["route"] != delivery_route(wid, base) or row.get("role") not in ("main", "backup")):
            continue
        sender = _as_role(base, row["role"])
        if sender is None or not syncstate.claim_report(store, key, row):
            continue
        try:
            sender.send(row["text"])
        except Exception as exc:
            retry = getattr(exc, "delivery_unknown", True) is False
            if retry and getattr(exc, "retry_after", None):
                row["retry_at"] = time.time() + exc.retry_after
            syncstate.finish_report(store, key, row, retry=retry)
            log(f"Итог /sync: {type(exc).__name__}, " + ("отказ" if retry else "доставка не подтверждена"))
        else:
            syncstate.finish_report(store, key, row)
            sent += 1
    return sent


def _bot_senders(store: "Store"):
    """(контур, конфиг, отправщик, логин) для каждого контура с настроенным Telegram."""
    from . import notify
    from .service import _read_identity
    from .workspaces import config_for_workspace

    # Получатель Git-допусков может быть локальным проектом без трекера.
    for ws in local_ops.contexts(store):
        try:
            cfg = config_for_workspace(store, ws)
            sender = notify.notifier_from_config(cfg)
        except Exception:  # noqa: BLE001
            sender = None
        if sender is None:
            continue
        local_ops.select_workspace(store, ws.id)
        yield ws, cfg, sender, _read_identity(store).get("user", "")


def _as_role(sender, role: str):
    """Отправщик, у которого главный — бот этой роли (main | backup); резерва нет — None."""
    if role == "main":
        return sender
    swapped = getattr(sender, "swapped", None)     # есть резервный бот — отправщик умеет поменяться
    return swapped() if callable(swapped) else None


@dataclass
class _PollState:
    """Пауза только для текущего слушателя. Ожидание — после закрытия Store."""

    delay: float = 0
    ready: set[int] = field(default_factory=set)

    def failed(self, role: str, exc: Exception) -> None:
        retry = getattr(exc, "retry_after", None)
        if isinstance(retry, (int, float)):
            self.delay = max(self.delay, min(retry, threading.TIMEOUT_MAX))
        self.delay = max(self.delay, 5)
        log(f"бот ({role}): опрос не удался: {type(exc).__name__}")


def poll_bots(store: "Store", *, on_sync: Callable[[], bool] | None = None,
              long_poll: int = 0, dispatch: Callable[[int, dict], None] | None = None,
              role: str = "main", state: _PollState | None = None) -> list[dict]:
    """Опросить бота по каждому контуру с настроенным Telegram — без сети к трекеру.

    Команды, кнопки и ответы-заметки обрабатывает ``core.bot``. ``dispatch(ws_id, update)``
    — отдать входящее исполнителю (демон: пул потоков), тогда здесь только приём.
    ``role`` — какой бот опрашивать: основной или резервный (у демона — по потоку на каждый,
    чтобы лежащий основной не задерживал нажатия в резервном). Отвечает тот же бот.
    """
    from . import bot

    state = state or _PollState()
    state.delay = 0
    handled: list[dict] = []
    polled: set[str] = set()
    for ws, cfg, base, login in _bot_senders(store):
        sender = _as_role(base, role)
        if sender is None:
            base.close()
            continue
        # Один бот (токен) у нескольких контуров опрашивается ОДИН раз и от первого контура:
        # иначе каждый со своим смещением получал бы те же нажатия ещё раз, а длинные опросы
        # шли бы по очереди.
        if sender.token in polled:
            sender.close()
            continue
        polled.add(sender.token)
        try:
            route = message_route(ws.id, sender)
            per_ws = (lambda upd, wid=ws.id, dest=route: dispatch(
                wid, {**upd, BOT_ROLE_KEY: role, BOT_ROUTE_KEY: dest})) if dispatch else None
            for item in bot.process_updates(store, ws, cfg, sender, login=login, on_sync=on_sync,
                                            long_poll=long_poll, dispatch=per_ws):
                handled.append({"workspace": ws.slug, **item})
            state.ready.add(ws.id)
        except Exception as exc:  # noqa: BLE001
            state.failed(role, exc)
        finally:
            sender.close()
    if not polled:
        state.delay = 60
    return handled


BOT_ROLE_KEY = "_jwu_bot"   # в каком боте (main | backup) пришло входящее — тот и отвечает
BOT_ROUTE_KEY = "_jwu_route"


def has_backup_bot(store: "Store") -> bool:
    found = False
    for _ws, _cfg, sender, _login in _bot_senders(store):
        found = found or callable(getattr(sender, "swapped", None))
        sender.close()
    return found


def handle_bot_update(open_store: Callable[[], "Store"], workspace_id: int, upd: dict, *,
                      on_sync: Callable[[], bool] | None = None) -> dict | None:
    """Обработать одно входящее в своём потоке: своё соединение с БД, свой отправщик."""
    from . import bot

    store = open_store()
    role = upd.get(BOT_ROLE_KEY, "main")
    try:
        for ws, cfg, base, login in _bot_senders(store):
            if ws.id != workspace_id:
                base.close()
                continue
            sender = _as_role(base, role)
            if not sender or not upd.get(BOT_ROUTE_KEY) or upd[BOT_ROUTE_KEY] != message_route(ws.id, sender):
                base.close()
                return None
            try:
                return bot.handle_update(upd, store=store, ws=ws, cfg=cfg, sender=sender,
                                         login=login, on_sync=on_sync)
            finally:
                sender.close()
        return None
    finally:
        local_ops.close(store)


DISK_ALERT_META = "daemon:disk_alert"   # когда последний раз предупреждали о месте (meta воркспейса)
DISK_ALERT_EVERY = 3 * 3600


def disk_alert(store: "Store") -> int:
    """Места меньше порога — предупредить в Telegram (не чаще раза в 3 часа на контур)."""
    from . import jobspace

    sent = 0
    for ws, _cfg, sender, _login in _bot_senders(store):
        try:
            report = jobspace.check_space(store, ws.id, with_docker=False)
            if report.ok:
                local_ops.save_notification_state(store, DISK_ALERT_META, "")
                continue
            last = local_ops.notification_state(store, DISK_ALERT_META) or ""
            if last and time.time() - float(last) < DISK_ALERT_EVERY:
                continue
            jobs = sorted({r["job_id"] for r in report.leftovers})
            text = (f"🔴 <b>Мало места</b> · {html.escape(ws.slug)}\n{html.escape(report.summary())}\n"
                    + (f"Не убрано у закрытых работ: {', '.join(f'#{j}' for j in jobs)} — "
                       "<code>jwu job resources &lt;id&gt;</code>\n" if jobs else "")
                    + "Docker и агент виснут на полном диске — освободи место.")
            from . import notifyprefs

            notifyprefs.deliver(store, sender, text)
            local_ops.save_notification_state(store, DISK_ALERT_META, str(time.time()))
            sent += 1
        except Exception as exc:  # noqa: BLE001
            if getattr(exc, "delivery_unknown", False):
                local_ops.save_notification_state(store, DISK_ALERT_META, str(time.time()))
            log(f"[{ws.slug}] проверка места не удалась: {type(exc).__name__}")
        finally:
            sender.close()
    return sent


def is_stale_action(upd: dict) -> bool:
    """Нажатие кнопки или команда (а не заметка) — то, что после рестарта уже не исполняем."""
    from . import notify

    if upd.get("callback_query"):
        return True
    text = " ".join(((upd.get("message") or {}).get("text") or "").split())
    return text.startswith("/") or text == notify.MENU_BUTTON


def report_bot_failure(open_store: Callable[[], "Store"], workspace_id: int, exc: Exception, route="") -> None:
    """Обработчик упал целиком (БД, конфиг) — хотя бы сказать об этом в чат."""
    try:
        store = open_store()
        try:
            for ws, _cfg, sender, _login in _bot_senders(store):
                try:
                    if ws.id == workspace_id and route and route == message_route(ws.id, sender):
                        sender.send(f"⚠️ jwu: ошибка обработки ({type(exc).__name__}). Сверьте результат.")
                finally:
                    sender.close()
        finally:
            local_ops.close(store)
    except Exception:  # noqa: BLE001
        pass


def resend_grants(store: "Store") -> int:
    """Запросы допуска git, не дошедшие до бота из сессии, — дослать."""
    from . import gitgrant

    try:
        sent = gitgrant.resend_pending(store)
    except Exception as exc:  # noqa: BLE001
        log(f"запрос допуска git не дослан: {type(exc).__name__}")
        return 0
    if sent:
        log(f"запросов допуска git дослано в бот: {sent}")
    return sent


def flush_quiet(store: "Store") -> int:
    """Тихие часы кончились — отложенное по каждому контуру одной сводкой."""
    from . import notifyprefs

    sent = 0
    for ws, _cfg, sender, _login in _bot_senders(store):
        try:
            sent += notifyprefs.flush(store, sender)
        except Exception as exc:  # noqa: BLE001
            log(f"[{ws.slug}] сводка тихих часов не ушла: {type(exc).__name__}")
        finally:
            sender.close()
    return sent


TICK_INTERVAL = 25   # шаг общего периодического цикла демона, с


def _builtin_tasks() -> list[tuple[str, float, Callable[["Store"], object]]]:
    def disk(store):
        if disk_alert(store):
            log("предупреждение о месте на диске отправлено")

    def quiet(store):
        if flush_quiet(store):
            log("отложенное за тихие часы отправлено")

    def update(store):
        from . import update as upd

        if upd.offer_if_due(store):
            log("в бот отправлено предложение обновиться")

    def toolstats_prune(store):
        from . import toolstats

        toolstats.prune(store)

    return [("disk", 300, disk), ("sync_reports", 60, retry_reports),
            ("quiet", 0, quiet), ("grants", 0, resend_grants), ("update", 3600, update),
            ("toolstats", 86400, toolstats_prune)]


def periodic_tasks() -> list[tuple[str, float, Callable[["Store"], object]]]:
    """Что демон делает между синками: встроенное + ``daemon_tasks()`` аддонов.

    (имя, раз в сколько секунд — 0: каждый шаг цикла, функция от отдельного store).
    """
    from . import addons

    from ..addon_api import _bot_senders_for_task
    tasks = list(_builtin_tasks())
    for addon in addons.active():
        for item in addon.call("daemon_tasks", default=[]) or []:
            try:
                name, every, fn = item
                tasks.append((f"{addon.name}:{name}", float(every or 0),
                              lambda store, task=fn: task(lambda: _bot_senders_for_task(store))))
            except (TypeError, ValueError):
                log(f"аддон {addon.name}: задача демона в неверном виде")
    return tasks


def run_due_tasks(store: "Store", tasks, last: dict[str, float], *, now: Optional[float] = None) -> list[str]:
    """Запустить задачи, чей срок подошёл. Падение одной не мешает остальным. → имена запущенных."""
    now = time.monotonic() if now is None else now
    ran: list[str] = []
    tasks = list(tasks)
    previous = syncstate.task_status(store) if store is not None else {}
    states = {name: previous[name] for name, _, _ in tasks if isinstance(previous.get(name), dict)}
    changed = len(states) != len(previous)
    for name, every, fn in tasks:
        if every and name in last and now - last[name] < every:
            continue
        last[name] = now
        attempt, start = _now(), time.monotonic()
        error = None
        try:
            if store is None:
                fn(None)
            else:
                # Без общей транзакции на время сетевых запросов. При закрытии SQLite
                # откатит забытые записи даже у задачи, вернувшейся без исключения.
                with local_ops.open_database(*local_ops.binding(store)) as task_store:
                    fn(task_store)
            ran.append(name)
        except Exception as exc:  # noqa: BLE001
            error = type(exc).__name__
            log(f"задача «{name}» упала: {error}")
        old = states.get(name, {})
        count = old.get("consecutive_errors", 0)
        states[name] = {
            "attempt": attempt,
            "success": old.get("success") if error else _now(),
            "duration_ms": round((time.monotonic() - start) * 1000),
            "consecutive_errors": (count if isinstance(count, int) else 0) + 1 if error else 0,
            "error": error,
        }
        changed = True
    if store is not None and changed:
        syncstate.save_task_status(store, states)
    return ran


def run_loop(
    open_store: Callable[[], "Store"],
    *,
    interval: int = DEFAULT_INTERVAL,
    once: bool = False,
    factory: ServiceFactory | None = None,
    after_sync: Callable[["Service", "SyncResult"], None] | None = None,
    sleep: Callable[[float], None] | None = None,
    announce: bool = True,
    poll_interval: int = DEFAULT_POLL_INTERVAL,
) -> None:
    """Главный цикл демона: проход → пауза ``interval`` → проход… (``once`` — один проход).

    Пауза считается от конца прохода, а не от начала: медленная сеть не должна
    приводить к тому, что следующий проход стартует сразу за предыдущим. Сигнал SIGUSR1
    (`jwu daemon kick`) прерывает паузу и запускает проход немедленно.
    """
    interval = max(MIN_INTERVAL, int(interval))
    waiter = Waiter()
    if sleep is None:
        try:
            signal.signal(signal.SIGUSR1, waiter.kick)
        except (ValueError, OSError):
            pass  # не главный поток (тесты) — без сигналов
    with SingleInstance(lock_path()):
        log(f"демон запущен (pid {os.getpid()}, интервал {interval}с)")
        store = open_store()
        try:
            # Only the new lock holder may retire an interrupted pass, before any
            # announcements, bot threads or the initial scheduled wait.
            syncstate.end_pass(store)
            if announce and not once:
                n = announce_start(store, interval)
                if n:
                    log(f"стартовое сообщение отправлено в {n} чат(а)")
        finally:
            local_ops.close(store)
        # Потоки: синк (этот), слушатели ботов и периодические задачи (jwu-ticks). Слушатель только принимает —
        # каждое нажатие и команда исполняются в пуле, так кнопки отвечают сразу, даже когда
        # другая кнопка ждёт сеть, а синк идёт минутами. /sync будит синк через waiter.
        from concurrent.futures import ThreadPoolExecutor

        passing = threading.Event()
        stop = threading.Event()
        pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jwu-bot-job")

        def on_sync() -> bool:
            waiter.kick()
            return not passing.is_set()

        def run_job(workspace_id: int, upd: dict) -> None:
            try:
                t0 = time.monotonic()
                item = handle_bot_update(open_store, workspace_id, upd, on_sync=on_sync)
                if time.monotonic() - t0 > 2:
                    log(f"бот: обработка заняла {time.monotonic() - t0:.1f} с")
                if item:
                    log(f"бот: обработано событие {item.get('kind')}")
            except Exception as exc:  # noqa: BLE001 — даже без БД/конфига: сказать в чат
                log(f"бот: обработка не удалась: {type(exc).__name__}")
                report_bot_failure(open_store, workspace_id, exc, upd.get(BOT_ROUTE_KEY))

        def bot_loop(role: str = "main") -> None:
            # Первый опрос — без ожидания: всё, что накопилось, пока демон лежал. Кнопки и
            # команды оттуда устарели — не исполняем (иначе после рестарта посыплются ответы
            # на давние нажатия); заметки («PROJ-1 текст») не теряем.
            state = _PollState()

            def dispatch(wid: int, upd: dict) -> None:
                if wid not in state.ready and is_stale_action(upd):
                    return
                pool.submit(run_job, wid, upd)

            while not stop.is_set():
                state.delay = 0
                try:
                    store = open_store()
                    try:
                        t0 = time.monotonic()
                        if role != "main" and not has_backup_bot(store):
                            state.delay = 60
                        else:
                            got = poll_bots(store, long_poll=max(1, poll_interval) if state.ready else 0,
                                            dispatch=dispatch, role=role, state=state)
                            if got:
                                log(f"бот ({role}): опрос вернул {len(got)}"
                                    f" за {time.monotonic() - t0:.1f} с")
                    finally:
                        local_ops.close(store)
                except Exception as exc:  # noqa: BLE001 — поток бота не должен умирать
                    state.failed(role, exc)
                if state.delay:
                    stop.wait(state.delay)

        def ticks_loop() -> None:
            tasks = periodic_tasks()
            last: dict[str, float] = {}
            while not stop.wait(TICK_INTERVAL):
                try:
                    store = open_store()
                    try:
                        run_due_tasks(store, tasks, last)
                    finally:
                        local_ops.close(store)
                except Exception as exc:  # noqa: BLE001 — цикл не должен умирать
                    log(f"периодические задачи: {type(exc).__name__}")

        if sleep is None and not once:
            # Telegram читает поток бота; хук синка его не трогает: второй getUpdates даёт 409
            # и обрывает основной опрос, а нажатия, забранные хуком, терялись бы.
            if after_sync is None:
                after_sync = no_telegram_after_sync
            threading.Thread(target=bot_loop, name="jwu-bot", daemon=True).start()
            threading.Thread(target=bot_loop, args=("backup",), name="jwu-bot-backup", daemon=True).start()
            threading.Thread(target=ticks_loop, name="jwu-ticks", daemon=True).start()
            # Без синка на старте: продолжаем расписание от прошлого прохода (kick и /sync будят раньше).
            store = open_store()
            try:
                retry_reports(store)
                delay = next_pass_delay(store, interval)
            finally:
                local_ops.close(store)
            if delay and waiter.wait(delay):
                log("внеплановый проход по kick")
        try:
            while True:
                try:
                    trim_log()
                except OSError:
                    pass  # не смогли обрезать лог — не повод останавливать синк
                passing.set()
                store = open_store()
                try:
                    silent, requested = syncstate.start_pass(store)
                    if silent:
                        log("тихий проход: данные обновятся, уведомления уйдут со следующим обычным проходом")
                    report = run_pass(store, factory=factory, after_sync=after_sync, silent=silent)
                    # проход закрыл чей-то /sync из бота — ответить итогом, даже если нового нет
                    if requested:
                        report_pass(store, report, requested)
                    pending_sync = bool(syncstate.requests(store))
                finally:
                    try:
                        syncstate.end_pass(store)
                    except Exception:  # noqa: BLE001
                        pass
                    local_ops.close(store)
                    passing.clear()
                log(f"проход завершён: {report.summary()}")
                if once:
                    return
                if sleep is not None:
                    sleep(interval)
                    continue
                # Пауза до следующего прохода; /sync из бота и SIGUSR1 будят раньше.
                if waiter.wait(0 if pending_sync else interval):
                    log("внеплановый проход по kick")
        finally:
            stop.set()
            pool.shutdown(wait=False)


def kick(store: "Store | None" = None, *, silent: bool = False) -> int | None:
    """Разбудить работающий демон (SIGUSR1). Вернуть его pid либо None, если не запущен.

    ``silent`` — проход только обновит данные (доска /jwu-todo, «сходи в сеть»), а уведомлений
    в Telegram не пришлёт. Флаг лежит в meta и снимается проходом, который его взял.
    """
    pid = SingleInstance(lock_path()).holder_pid()
    if pid is not None and silent and store is not None:
        syncstate.silence(store, _now())
    return wake(pid)


# --------------------------------------------------------------------------- #
# Установка как службы
# --------------------------------------------------------------------------- #


def jwu_executable() -> str:
    """Путь до бинаря ``jwu``: тот, которым нас запустили, иначе первый в PATH."""
    argv0 = Path(sys.argv[0]) if sys.argv and sys.argv[0] else None
    if argv0 is not None and argv0.name == "jwu" and argv0.exists():
        return str(argv0.resolve())
    found = shutil.which("jwu")
    if found:
        return found
    raise DaemonError("Не нашёл исполняемый файл jwu в PATH — укажи его флагом --jwu-bin.")


def log_path() -> Path:
    return data_dir() / "daemon.log"


LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_KEEP_BYTES = 1024 * 1024


def trim_log(path: Path | None = None, *, max_bytes: int = LOG_MAX_BYTES,
             keep_bytes: int = LOG_KEEP_BYTES) -> bool:
    """Обрезать лог демона до последних ``keep_bytes``, если он больше ``max_bytes``.

    На месте (truncate + запись хвоста), а не переименованием: launchd/systemd держат файл
    открытым в режиме дозаписи и продолжают писать в тот же inode. Без этого при обрыве
    сети строка «опрос бота не удался» раз в секунду растила лог без предела.
    """
    path = path or log_path()
    try:
        size = path.stat().st_size
    except OSError:
        return False
    if size <= max_bytes:
        return False
    with path.open("r+b") as fh:
        fh.seek(-keep_bytes, 2)
        tail = fh.read()
        cut = tail.find(b"\n")
        tail = tail[cut + 1:] if cut >= 0 else tail  # с начала целой строки
        fh.seek(0)
        fh.truncate()
        fh.write(f"{_now()} … лог обрезан до последних {keep_bytes // 1024} КБ\n".encode())
        fh.write(tail)
    return True


def is_macos() -> bool:
    return platform.system() == "Darwin"


def plist_path() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"


def render_plist(jwu_bin: str, interval: int, *, log_file: Path | None = None,
                 env: dict[str, str] | None = None) -> str:
    """Текст LaunchAgent: KeepAlive — launchd сам перезапустит упавший процесс."""
    log_file = log_file or log_path()
    env_xml = ""
    if env:
        items = "".join(
            f"\n        <key>{k}</key>\n        <string>{v}</string>" for k, v in sorted(env.items())
        )
        env_xml = f"\n    <key>EnvironmentVariables</key>\n    <dict>{items}\n    </dict>"
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{LAUNCHD_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>{jwu_bin}</string>
        <string>daemon</string>
        <string>run</string>
        <string>--interval</string>
        <string>{interval}</string>
    </array>
    <key>RunAtLoad</key>
    <true/>
    <key>KeepAlive</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
    <key>StandardOutPath</key>
    <string>{log_file}</string>
    <key>StandardErrorPath</key>
    <string>{log_file}</string>{env_xml}
</dict>
</plist>
"""


def systemd_unit_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user" / SYSTEMD_UNIT


def render_systemd_unit(jwu_bin: str, interval: int, *, log_file: Path | None = None,
                        env: dict[str, str] | None = None) -> str:
    log_file = log_file or log_path()
    env_lines = "".join(f"Environment={k}={v}\n" for k, v in sorted((env or {}).items()))
    return f"""[Unit]
Description=jwu background sync

[Service]
ExecStart={jwu_bin} daemon run --interval {interval}
Restart=always
RestartSec=30
StandardOutput=append:{log_file}
StandardError=append:{log_file}
{env_lines}
[Install]
WantedBy=default.target
"""


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: команда не найдена"
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def _launchd_domain() -> str:
    return f"gui/{os.getuid()}"


def install(interval: int = DEFAULT_INTERVAL, *, jwu_bin: str | None = None,
            runner: Callable[[list[str]], tuple[int, str]] | None = None) -> list[str]:
    """Записать файл службы и включить её. Возвращает строки для вывода."""
    runner = runner or _run
    interval = max(MIN_INTERVAL, int(interval))
    jwu_bin = jwu_bin or jwu_executable()
    # Демон стартует вне шелла: PATH и переменные окружения пользователя ему не достаются.
    # Путь до БД пробрасываем явно, если он переопределён окружением.
    env = {k: v for k, v in os.environ.items() if k in ("JWU_DB_PATH", "JWU_WORKSPACE")}
    messages: list[str] = []
    if is_macos():
        path = plist_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        target = f"{_launchd_domain()}/{LAUNCHD_LABEL}"
        # уже стоит — перезагрузим, чтобы подхватить новый интервал/путь. bootout
        # асинхронный: пока старая служба не выгрузилась, bootstrap молча не срабатывает
        # (служба остаётся выгруженной) — ждём, пока launchctl перестанет её видеть.
        if path.exists():
            runner(["launchctl", "bootout", target])
            for _ in range(50):
                if runner(["launchctl", "print", target])[0] != 0:
                    break
                time.sleep(0.1)
        path.write_text(render_plist(jwu_bin, interval, env=env), encoding="utf-8")
        code, out = runner(["launchctl", "bootstrap", _launchd_domain(), str(path)])
        if code != 0:
            code, out = runner(["launchctl", "load", "-w", str(path)])
        if code != 0 or runner(["launchctl", "print", target])[0] != 0:
            raise DaemonError(f"launchctl не смог загрузить службу: {out}")
        messages.append(f"LaunchAgent записан: {path}")
        messages.append(f"служба {LAUNCHD_LABEL} загружена, интервал {interval}с, лог {log_path()}")
    else:
        path = systemd_unit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_systemd_unit(jwu_bin, interval, env=env), encoding="utf-8")
        for cmd in (["systemctl", "--user", "daemon-reload"],
                    ["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT]):
            code, out = runner(cmd)
            if code != 0:
                raise DaemonError(f"{' '.join(cmd)}: {out}")
        messages.append(f"unit записан: {path}")
        messages.append(f"служба {SYSTEMD_UNIT} включена, интервал {interval}с, лог {log_path()}")
    return messages


def uninstall(*, runner: Callable[[list[str]], tuple[int, str]] | None = None) -> list[str]:
    runner = runner or _run
    messages: list[str] = []
    if is_macos():
        path = plist_path()
        runner(["launchctl", "bootout", f"{_launchd_domain()}/{LAUNCHD_LABEL}"])
        if path.exists():
            path.unlink()
            messages.append(f"LaunchAgent удалён: {path}")
        else:
            messages.append("LaunchAgent не был установлен")
    else:
        path = systemd_unit_path()
        runner(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT])
        if path.exists():
            path.unlink()
            runner(["systemctl", "--user", "daemon-reload"])
            messages.append(f"unit удалён: {path}")
        else:
            messages.append("unit не был установлен")
    return messages


def status(store: "Store", *, runner: Callable[[list[str]], tuple[int, str]] | None = None) -> dict:
    """Состояние: установлена ли служба, жив ли процесс, когда был последний проход."""
    runner = runner or _run
    installed = plist_path().exists() if is_macos() else systemd_unit_path().exists()
    if is_macos():
        code, _ = runner(["launchctl", "print", f"{_launchd_domain()}/{LAUNCHD_LABEL}"])
    else:
        code, _ = runner(["systemctl", "--user", "is-active", "--quiet", SYSTEMD_UNIT])
    pid = SingleInstance(lock_path()).holder_pid()
    return {
        "installed": installed,
        "service_loaded": code == 0,
        "running": pid is not None,
        "pid": pid,
        "last_pass": syncstate.last_pass(store),
        "pass_in_progress": pass_in_progress(store),
        "last_summary": syncstate.last_summary(store),
        "tasks": syncstate.task_status(store),
        "sync_queue": syncstate.queue_status(store),
        "workspaces": {ws.slug: syncstate.read(store, ws.id) for ws in local_ops.contexts(store)},
        "log": str(log_path()),
        "service_file": str(plist_path() if is_macos() else systemd_unit_path()),
    }
