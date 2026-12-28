"""Команды боту и ответы-заметки (core.bot), опрос между проходами демона."""

import json

import httpx
import pytest
import respx

from jwu.builtin.telegram import transport as tg
from jwu.core import bot, daemon, notify, workspaces
from jwu.core.config import Config
from jwu.core.models import Issue, Mention, PR, Reviewer
from jwu.core.store import Store

TG = "https://api.telegram.org"


def _msg(update_id, text, chat=42, reply_to_text=None, message_id=None):
    m = {"chat": {"id": chat}, "text": text, "message_id": message_id or update_id * 10}
    if reply_to_text:
        m["reply_to_message"] = {"text": reply_to_text}
    return {"update_id": update_id, "message": m}


def _env(tmp_path):
    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    cfg = Config()
    cfg.jira.base_url = "https://jira.x"
    cfg.bitbucket.base_url = "https://git.x"
    cfg.telegram.chat_id = "42"
    return store, ws, cfg


@respx.mock
def test_process_updates_commands_notes_and_replies(tmp_path):
    store, ws, cfg = _env(tmp_path)
    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, PR(id=7, project="P", repository="r", title="старый", updated=1,
                                   reviewers=[Reviewer(name="bob", approved=True, status="APPROVED")]), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    store.set_meta(daemon.LAST_PASS_SUMMARY_META, "синк: 1 ок")
    respx.get(f"{TG}/bottok/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": [
        _msg(1, "/help"),
        _msg(2, "/status"),
        _msg(3, "/sync"),
        _msg(4, "/stuck"),
        _msg(5, "поправил, жду ревью", reply_to_text="⚠️ конфликт\n• P/r#7 — x"),
        _msg(6, "просто текст"),
        _msg(7, "/mentions"),
        _msg(8, "PROJ-9 чужой чат", chat=1),
    ]}))
    sent = respx.post(f"{TG}/bottok/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 1}}))
    sender = tg.TelegramNotifier("tok", "42")
    kicks = []
    try:
        handled = bot.process_updates(store, ws, cfg, sender, login="me", on_sync=lambda: kicks.append(1) or True)
    finally:
        sender.close()
    kinds = [h["kind"] for h in handled]
    assert kinds == ["command", "command", "command", "command", "note", "ignored", "command"]
    assert kicks == [1]
    replies = [json.loads(c.request.content) for c in sent.calls]
    assert len(replies) == 7
    # цитатой — только заметка и «не понял»; ответы на команды — обычными сообщениями
    assert [bool(r.get("reply_to_message_id")) for r in replies] == [False, False, False, False, True, True, False]
    texts = [r["text"] for r in replies]
    assert "<b>Команды</b>" in texts[0]
    assert "демон не запущен" in texts[1] and "1 ок" not in texts[1]
    assert texts[2].startswith("🔄 Синк запущен")
    assert texts[3].startswith("Не знаю команду /stuck")   # кнопку и команду убрали
    assert texts[4].startswith("📝 записал в") and "P/r#7" in texts[4]
    assert texts[5].startswith("Не понял")
    assert "Непрочитанных упоминаний нет" in texts[6]
    assert [n.text for n in store.get_notes("P/r#7")] == ["поправил, жду ревью"]
    assert store.get_workspace_meta(notify.OFFSET_META) == "8"   # чужое сообщение тоже сдвигает offset
    store.close()


def test_group_commands_callbacks_and_notes_are_rejected(tmp_path):
    from types import SimpleNamespace

    store, ws, cfg = _env(tmp_path)
    sender = SimpleNamespace(chat_id="-42")
    try:
        for text in ("/sync", "/tasks", "AB-1 note"):
            update = _msg(1, text, chat=-42)
            assert bot.handle_update(update, store=store, ws=ws, cfg=cfg, sender=sender) is None
        for data in ("np:g:qoff", "menu:today", "menu:addon:example:rb:send:2026-01-01", "upd:yes"):
            query = {"message": {"chat": {"id": -42, "type": "group"}}, "data": data,
                     "from": {"id": 42, "is_bot": False}}
            assert bot.handle_callback({"callback_query": query}, store=store, cfg=cfg, sender=sender) is None
        assert not store.get_notes("AB-1")
    finally:
        store.close()


def test_sync_without_daemon_explains(tmp_path):
    store, ws, cfg = _env(tmp_path)
    reply = bot.handle_command("/sync@jwu_bot", store=store, ws=ws, login="", links=None, on_sync=None)
    assert "не запущен" in reply
    assert "Не знаю команду /foo" in bot.handle_command("/foo", store=store, ws=ws, login="", links=None, on_sync=None)
    from jwu.core.models import Mention

    store.add_mentions([Mention(task_key="A-1", comment_id="1", author="x", text="[~me]", created="2026-09-01T10:00:00+03:00")])
    assert "Помечено прочитанными: 1" in bot.handle_command("/seen", store=store, ws=ws, login="", links=None, on_sync=None)
    assert store.unseen_mentions() == []
    assert "не было" in bot.handle_command("/seen", store=store, ws=ws, login="", links=None, on_sync=None)
    store.close()


@respx.mock
def test_daemon_poll_bots_iterates_configured_workspaces(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    store = Store(tmp_path / "s.db")
    work = store.get_workspace_by_slug("work")
    store.set_workspace_settings(work.id, {"telegram.chat_id": "42"})
    workspaces.create(store, "gh", provider="github")   # без Telegram — пропускается
    respx.get(f"{TG}/bottok/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": [
        _msg(1, "PROJ-1 ждём QA")]}))
    respx.post(f"{TG}/bottok/sendMessage").mock(return_value=httpx.Response(200, json={"ok": True, "result": {}}))
    handled = daemon.poll_bots(store)
    assert [(h["workspace"], h["kind"], h["key"]) for h in handled] == [("work", "note", "PROJ-1")]
    store.use_workspace(work.id)
    assert store.get_notes("PROJ-1")[0].author == "telegram"
    store.close()


@respx.mock
def test_shared_bot_is_polled_once(tmp_path, monkeypatch):
    """Один бот у нескольких контуров — один опрос: нажатие не приходит дважды."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    store = Store(tmp_path / "s.db")
    work = store.get_workspace_by_slug("work")
    store.set_workspace_settings(work.id, {"telegram.chat_id": "42"})
    gh = workspaces.create(store, "gh", provider="github")
    store.set_workspace_settings(gh.id, {"telegram.chat_id": "42"})
    route = respx.get(f"{TG}/bottok/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": [
        _msg(1, "PROJ-1 ждём QA")]}))
    respx.post(f"{TG}/bottok/sendMessage").mock(return_value=httpx.Response(200, json={"ok": True, "result": {}}))
    handled = daemon.poll_bots(store)
    assert route.call_count == 1 and [h["workspace"] for h in handled] == ["work"]
    store.close()


def test_daemon_sync_hook_does_not_touch_telegram():
    assert daemon.no_telegram_after_sync(None, None) is None


@respx.mock
def test_get_updates_long_poll_passes_timeout():
    route = respx.get(f"{TG}/bottok/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": []}))
    sender = tg.TelegramNotifier("tok", "42")
    try:
        assert sender.get_updates(5, timeout=25) == []
        params = route.calls.last.request.url.params
        assert params["timeout"] == "25" and params["offset"] == "5"
        sender.get_updates()
        assert route.calls.last.request.url.params["timeout"] == "0"
    finally:
        sender.close()


def test_cmd_tasks_groups_by_status_meaning(tmp_path):
    store, ws, _ = _env(tmp_path)
    run = store.start_sync_run(["mine"])
    for issue in (Issue(key="AB-1", summary="Ревью", status="In Review", priority="Major"),
                  Issue(key="AB-2", summary="Новая", status="To Do", priority="Critical"),
                  Issue(key="AB-3", summary="Делаю", status="In Progress", priority="Minor")):
        store.save_issue_snapshot(run, issue, ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 3})
    text = bot._cmd_tasks(store, ws, None)
    assert "В работе" in text and "Не начаты" in text and "На ревью" in text
    assert text.index("В работе") < text.index("Не начаты") < text.index("На ревью")
    store.close()


def test_today_shows_only_latest_summary_of_a_job(tmp_path):
    """Работу закрыли дважды — в «Сегодня» один, последний итог, а не оба."""
    store, ws, cfg = _env(tmp_path)
    job = store.create_job("PROJ-1", "задача")
    store.add_job_record(job.id, "добавил пример", kind="summary")
    store.add_job_record(job.id, "добавил и проверил пример", kind="summary")
    other = store.create_job("PROJ-1", "возврат")
    store.add_job_record(other.id, "исправил пустой ввод", kind="summary")
    text = bot._cmd_today(store, ws, None)
    assert "добавил пример" not in text
    assert text.count("✍️") == 2
    assert "добавил и проверил пример" in text and "исправил пустой ввод" in text


def test_today_uses_local_day_not_worklog_tz(tmp_path):
    """Пояс трекинга далеко от местного — «Сегодня» всё равно по местному времени."""
    from datetime import datetime

    from jwu.core import timechain

    store, ws, _ = _env(tmp_path)
    timechain.set_timezone(store, ws.id, "Pacific/Kiritimati")       # +14 — там уже другой день
    job = store.create_job("PROJ-1", "задача")
    store.add_job_record(job.id, "сделал сегодня", kind="summary")
    text = bot._cmd_today(store, ws, None)
    assert datetime.now().strftime("%d.%m") in text and "сделал сегодня" in text
    store.close()


def test_manual_poll_sync_checks_current_holder(monkeypatch):
    from types import SimpleNamespace
    from jwu.core import daemon_control
    from jwu.core.service import Service

    holders = iter([None, 123, None])
    signals = []
    monkeypatch.setattr(daemon.SingleInstance, "holder_pid", lambda self: next(holders))
    monkeypatch.setattr(daemon_control.os, "kill", lambda pid, sig: signals.append((pid, sig)))
    monkeypatch.setattr(bot, "process_updates", lambda *a, on_sync, **kw: [on_sync(), on_sync()])
    svc = SimpleNamespace(store=None, workspace=object(), cfg=None, notifier=object, _me_names=tuple)
    assert Service.poll_telegram_replies(svc) == [True, False]
    assert signals == [(123, daemon_control.signal.SIGUSR1)]


def test_poll_replies_refused_while_daemon_reads_bot(tmp_path, monkeypatch):
    """Пока демон жив, другой процесс бота не читает — иначе Telegram 409 рвёт опрос демона."""
    from jwu.core.service import Service

    monkeypatch.setattr(daemon.SingleInstance, "holder_pid", lambda self: 999999)
    store = Store(tmp_path / "s.db")
    svc = Service.__new__(Service)
    svc.store = store
    with pytest.raises(notify.NotifyError, match="демон jwu"):
        Service.poll_telegram_replies(svc)
    store.close()


@respx.mock
def test_backup_bot_polled_separately_and_replies_itself(tmp_path, monkeypatch):
    """Резервный бот: свой опрос и своё смещение; ответ на сообщение в нём — через него же."""
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    monkeypatch.setenv("TELEGRAM_BACKUP_BOT_TOKEN", "spare")
    store = Store(tmp_path / "s.db")
    work = store.get_workspace_by_slug("work")
    store.set_workspace_settings(work.id, {"telegram.chat_id": "42"})
    main_poll = respx.get(f"{TG}/bottok/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": []}))
    respx.get(f"{TG}/botspare/getUpdates").mock(return_value=httpx.Response(200, json={"ok": True, "result": [
        _msg(5, "PROJ-2 из резерва")]}))
    main_send = respx.post(f"{TG}/bottok/sendMessage").mock(return_value=httpx.Response(200, json={"ok": True, "result": {}}))
    spare_send = respx.post(f"{TG}/botspare/sendMessage").mock(
        return_value=httpx.Response(200, json={"ok": True, "result": {"message_id": 3}}))
    assert daemon.has_backup_bot(store)
    got: list = []
    daemon.poll_bots(store, role="backup", dispatch=lambda wid, upd: got.append((wid, upd)))
    assert main_poll.call_count == 0 and len(got) == 1 and got[0][1][daemon.BOT_ROLE_KEY] == "backup"
    store.use_workspace(work.id)
    assert store.get_workspace_meta(f"{notify.OFFSET_META}:backup") == "5" and not store.get_workspace_meta(notify.OFFSET_META)
    daemon.handle_bot_update(lambda: Store(tmp_path / "s.db"), work.id, got[0][1])
    assert spare_send.call_count == 1 and main_send.call_count == 0
    store.close()


@respx.mock
def test_backup_menu_marked_and_checks_main(monkeypatch):
    """Меню резервного бота помечено «резервный» и умеет проверить основной."""
    tg._DOWN.clear()
    pair = tg.FallbackNotifier(tg.TelegramNotifier("tok", "42"),
                                   tg.TelegramNotifier("spare", "42", role="backup"))
    title, kb = bot.main_menu(pair.swapped())
    assert "резервный бот" in title and "menu:checkmain" in str(kb)
    assert "резервный" not in bot.main_menu(pair)[0] and "checkmain" not in str(bot.main_menu(pair)[1])
    respx.get(f"{TG}/bottok/getMe").mock(side_effect=httpx.ReadTimeout("timed out"))
    assert bot.check_main_bot(pair.swapped()).startswith("❌") and tg.is_down("tok")
    respx.get(f"{TG}/bottok/getMe").mock(return_value=httpx.Response(200, json={"ok": True, "result": {"username": "main_bot"}}))
    assert "@main_bot отвечает" in bot.check_main_bot(pair.swapped()) and not tg.is_down("tok")


def test_mentions_screen_groups_by_source_and_marks_read(tmp_path):
    """«📣 Упоминания»: задачи и чаты отдельно, где читать; «прочитано» — всё или по источнику."""
    store, ws, cfg = _env(tmp_path)
    store.add_mentions([
        Mention(task_key="AB-1", comment_id="1", author="Иван", text="[~me] глянь", created="2026-09-02T10:00:00+03:00"),
        Mention(task_key="AB-1", comment_id="2", author="Иван", text="ещё", created="2026-09-01T10:00:00+03:00"),
        Mention(task_key="!r:x", comment_id="$e", author="Пётр", text="релиз сегодня?", source="chatx",
                place="Релизы", url="https://chat.x/r/e", created="2026-09-02T11:00:00+03:00"),
    ])
    assert ("📣 Упоминания", "mentions") in sum(bot.MENU_ROWS, []) and not any(
        a == "seen" for row in bot.MENU_ROWS for _, a in row)
    text, kb = bot.handle_menu("mentions", store=store, ws=ws, cfg=cfg, login="", on_sync=None)
    assert "3 непрочитанных" in text and "📋 Задачи и PR</b> · 2" in text and "💬 chatx</b> · 1" in text
    assert "Иван (2)" in text and '<a href="https://chat.x/r/e">Релизы</a> ↗' in text
    datas = [b["callback_data"] for row in kb["inline_keyboard"] for b in row]
    assert {"menu:seen", "menu:seen:tracker", "menu:seen:chatx", "menu:main"} <= set(datas)
    text, _ = bot.handle_menu("seen:chatx", store=store, ws=ws, cfg=cfg, login="", on_sync=None)
    assert "Помечено прочитанными: 1" in text and [m.source for m in store.unseen_mentions()] == ["tracker"] * 2
    text, kb = bot.handle_menu("seen", store=store, ws=ws, cfg=cfg, login="", on_sync=None)
    assert "Помечено прочитанными: 2" in text and "Непрочитанных упоминаний нет" in text
    store.close()


def test_main_menu_counts_mentions_and_groups_connectors(tmp_path, monkeypatch):
    import types

    from jwu.core import addons

    store, ws, cfg = _env(tmp_path)
    mod = types.ModuleType("fake")
    mod.JWU_API = 4
    mod.menu_buttons = lambda: [("💼 Работа", "home"), ("💬 Чат", "chat", "connectors")]
    monkeypatch.setattr(addons, "_entry_points", lambda: [types.SimpleNamespace(
        name="fake", dist=types.SimpleNamespace(version="1"), load=lambda: mod)])
    monkeypatch.setattr(addons, "_cache", None)
    try:
        labels = lambda kb: [[b["text"] for b in row] for row in kb["inline_keyboard"]]  # noqa: E731
        assert ["📣 Упоминания", "🔔 Уведомления"] in labels(bot.main_menu(None, store)[1])
        store.add_mentions([Mention(task_key="A-1", comment_id="1", author="x", text="[~me]")])
        rows = labels(bot.main_menu(None, store)[1])
        assert ["📣 Упоминания · 1", "🔔 Уведомления"] in rows
        assert ["💼 Работа"] in rows and ["🔌 Коннекторы"] in rows and ["💬 Чат"] not in rows
        text, kb = bot.handle_menu("connectors", store=store, ws=ws, cfg=cfg, login="", on_sync=None)
        assert "Коннекторы" in text and labels(kb) == [["💬 Чат"], ["← меню"]]
        assert kb["inline_keyboard"][0][0]["callback_data"] == "menu:addon:fake:chat"
    finally:
        addons._cache = None
    store.close()
