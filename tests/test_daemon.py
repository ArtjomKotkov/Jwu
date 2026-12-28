"""Демон фонового синка: проход по контурам, лок одного экземпляра, файлы служб."""

import json

from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import daemon, workspaces
from jwu.core.models import Delta
from jwu.core.service import SyncResult
from jwu.core.store import Store

runner = CliRunner()


class _FakeService:
    """Сервис-заглушка: sync() отдаёт заданный результат либо бросает."""

    def __init__(self, ws, *, deltas=0, fail=None):
        self.workspace = ws
        self._deltas = deltas
        self._fail = fail
        self.closed = False

    def sync(self):
        if self._fail is not None:
            raise self._fail
        return SyncResult(run_id=1, counts={}, deltas=[Delta(key="K", kind="x")] * self._deltas)

    def close(self):
        self.closed = True


def _registry(tmp_path):
    """Свежая БД уже содержит дефолтный контур «work» (jira + bitbucket)."""
    store = Store(tmp_path / "state.db")
    workspaces.create(store, "gh", provider="github")
    workspaces.create(store, "home", provider="local")
    return store


def test_run_pass_syncs_external_workspaces_and_survives_errors(tmp_path):
    store = _registry(tmp_path)
    made = []
    seen = []

    def factory(ws):
        svc = _FakeService(ws, deltas=2 if ws.slug == "work" else 0,
                           fail=RuntimeError("сеть") if ws.slug == "gh" else None)
        made.append(svc)
        return svc

    report = daemon.run_pass(store, factory=factory, after_sync=lambda svc, res: seen.append(svc.workspace.slug))
    assert report.synced == ["work"]
    assert list(report.failed) == ["gh"] and "RuntimeError" in report.failed["gh"]
    assert "сеть" not in report.failed["gh"]
    assert report.skipped == ["home"]
    assert report.deltas == 2
    assert seen == ["work"]                      # хук только после успешного синка
    assert all(s.closed for s in made)           # соединения закрыты даже при ошибке
    assert store.get_meta(daemon.LAST_PASS_META)
    assert "1 ок" in store.get_meta(daemon.LAST_PASS_SUMMARY_META)
    store.close()


def test_refresh_tracks_requested_workspace_not_global_completion(tmp_path, monkeypatch):
    from jwu.core import todo, syncstate

    with _registry(tmp_path) as store:
        monkeypatch.setattr(daemon, "pass_in_progress", lambda s: None)
        monkeypatch.setattr(daemon, "kick", lambda *a, **kw: 1)
        ws = store.get_workspace_by_slug("work")
        store.use_workspace(ws.id)

        def refresh(failed):
            def factory(w):
                if w.slug in failed:
                    raise RuntimeError("fixture")
                return _FakeService(w)
            return todo.refresh(store, timeout=2, sleep=lambda _: daemon.run_pass(
                store, factory=factory, after_sync=lambda *_: None))

        assert refresh({"gh"})["ok"]
        success = syncstate.read(store, ws.id)["success"]
        for failed in ({"work"}, {"work", "gh"}):
            assert not refresh(failed)["ok"]
            board = todo.build(store, ws.id, "me")
            assert board.stale and board.synced_at == success
            assert board.sync_state["failed"] == ["configuration"]
        assert refresh(set())["ok"]
        assert not todo.build(store, ws.id, "me").stale
        assert not todo.refresh(store, timeout=1, sleep=lambda _: store.set_meta(daemon.LAST_PASS_META, "later"))["ok"]


def test_refresh_local_factory_error_is_reported(tmp_path, monkeypatch):
    from jwu.core import todo

    with _registry(tmp_path) as store:
        monkeypatch.setattr(daemon, "pass_in_progress", lambda s: None)
        monkeypatch.setattr(daemon, "kick", lambda *a, **kw: None)

        def broken(ws):
            raise ValueError("missing config")

        monkeypatch.setattr(daemon, "_default_factory", broken)
        assert not todo.refresh(store)["ok"]
        assert not store.get_meta(daemon.LAST_PASS_META)


def test_run_pass_hook_error_does_not_fail_sync(tmp_path):
    store = _registry(tmp_path)

    def boom(svc, res):
        raise ValueError("телеграм лежит")

    report = daemon.run_pass(store, factory=lambda ws: _FakeService(ws), after_sync=boom)
    assert report.synced == ["work", "gh"] and not report.failed
    store.close()


def test_single_instance_lock(tmp_path):
    lock = tmp_path / "d.lock"
    first = daemon.SingleInstance(lock)
    assert first.acquire()
    second = daemon.SingleInstance(lock)
    assert not second.acquire()
    assert second.holder_pid() == first.holder_pid()
    first.release()
    assert second.acquire()
    assert first.holder_pid() is not None  # теперь держит второй
    second.release()
    assert daemon.SingleInstance(lock).holder_pid() is None  # файл остался, лок свободен


def test_run_loop_once_runs_single_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "d.lock")
    calls = []
    slept = []
    db = tmp_path / "state.db"
    Store(db).close()
    daemon.run_loop(lambda: Store(db), once=True,
                    factory=lambda ws: calls.append(ws.slug) or _FakeService(ws),
                    sleep=slept.append)
    assert calls == ["work"] and slept == []  # один проход по дефолтному контуру, без паузы


def test_render_plist_and_unit_contain_command():
    from pathlib import Path

    tmp_log = Path("/tmp/x.log")
    plist = daemon.render_plist("/usr/local/bin/jwu", 300, log_file=tmp_log,
                                env={"JWU_DB_PATH": "/db"})
    assert "<string>/usr/local/bin/jwu</string>" in plist
    assert "<string>--interval</string>\n        <string>300</string>" in plist
    assert "<key>JWU_DB_PATH</key>" in plist and "<string>/db</string>" in plist
    assert f"<string>{tmp_log}</string>" in plist
    unit = daemon.render_systemd_unit("/usr/bin/jwu", 120, log_file=tmp_log)
    assert "ExecStart=/usr/bin/jwu daemon run --interval 120" in unit
    assert "Restart=always" in unit


def test_install_writes_service_file_and_calls_launchctl(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "is_macos", lambda: True)
    monkeypatch.setattr(daemon, "plist_path", lambda: tmp_path / "agents" / "x.plist")
    monkeypatch.setattr(daemon, "log_path", lambda: tmp_path / "daemon.log")
    monkeypatch.delenv("JWU_DB_PATH", raising=False)
    cmds = []

    def runner_ok(cmd):
        cmds.append(cmd)
        return 0, ""

    msgs = daemon.install(90, jwu_bin="/opt/jwu", runner=runner_ok)
    assert (tmp_path / "agents" / "x.plist").exists()
    assert ["launchctl", "bootstrap"] in [c[:2] for c in cmds]
    assert cmds[-1][:2] == ["launchctl", "print"]          # проверили, что служба реально загружена
    assert any("90с" in m for m in msgs)
    # интервал ниже минимума поднимается до минимума
    daemon.install(5, jwu_bin="/opt/jwu", runner=runner_ok)
    assert f"<string>{daemon.MIN_INTERVAL}</string>" in (tmp_path / "agents" / "x.plist").read_text()
    # снятие удаляет файл
    daemon.uninstall(runner=runner_ok)
    assert not (tmp_path / "agents" / "x.plist").exists()


def test_status_reports_last_pass(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "is_macos", lambda: True)
    monkeypatch.setattr(daemon, "plist_path", lambda: tmp_path / "none.plist")
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "d.lock")
    store = Store(tmp_path / "state.db")
    store.set_meta(daemon.LAST_PASS_META, "2026-09-11T10:00:00+00:00")
    info = daemon.status(store, runner=lambda cmd: (1, "not loaded"))
    assert info["installed"] is False and info["service_loaded"] is False
    assert info["running"] is False and info["last_pass"].startswith("2026-09-11")
    store.close()


def test_cli_daemon_status_json(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "is_macos", lambda: True)
    monkeypatch.setattr(daemon, "plist_path", lambda: tmp_path / "none.plist")
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "d.lock")
    monkeypatch.setattr(daemon, "_run", lambda cmd: (1, ""))
    monkeypatch.setattr(cli, "_open_store", lambda: Store(tmp_path / "state.db"))
    res = runner.invoke(cli.app, ["daemon", "status", "--json"])
    assert res.exit_code == 0, res.output
    payload = json.loads(res.stdout)
    assert payload["installed"] is False and payload["running"] is False


def test_waiter_kick_interrupts_wait():
    import threading
    import time as _t

    w = daemon.Waiter()
    threading.Timer(0.05, w.kick).start()
    started = _t.monotonic()
    assert w.wait(5) is True                      # разбудили раньше срока
    assert _t.monotonic() - started < 2
    assert w.wait(0.01) is False                  # обычная пауза вышла целиком


def test_announce_start_sends_once_per_chat(tmp_path, monkeypatch):
    from jwu.core import notify

    store = _registry(tmp_path)
    sent = []

    class _Sender:
        def __init__(self, chat):
            self.chat_id = chat

        def set_commands(self):
            return True

        def send(self, text, **kw):
            sent.append((self.chat_id, text))
            assert kw.get("keyboard") is True

        def close(self):
            pass

    # work и gh настроены на один чат, третий контур локальный — без уведомлений
    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: _Sender("42"))
    assert daemon.announce_start(store, 3600) == 1
    assert sent[0][0] == "42" and "jwu запущен" in sent[0][1] and "60 мин" in sent[0][1]
    assert "Работа" not in sent[0][1] and "gh" not in sent[0][1] and "kick" not in sent[0][1]
    # ошибка Telegram не мешает старту
    class _Broken(_Sender):
        def send(self, text, **kw):
            raise RuntimeError("нет сети")

    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: _Broken("7"))
    assert daemon.announce_start(store, 60) == 0
    store.close()


def test_kick_without_daemon_and_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "d.lock")
    assert daemon.kick() is None
    res = runner.invoke(cli.app, ["daemon", "kick"])
    assert res.exit_code == 1 and "не запущен" in res.output
    # держим лок сами — kick найдёт pid и пошлёт сигнал (SIGUSR1 в тестовом процессе игнорируем)
    import signal

    monkeypatch.setattr(signal, "SIGUSR1", 0) if False else None
    lock = daemon.SingleInstance(tmp_path / "d.lock")
    assert lock.acquire()
    received = []
    old = signal.signal(signal.SIGUSR1, lambda *_: received.append(1))
    try:
        assert daemon.kick() == __import__("os").getpid()
        import time as _t
        _t.sleep(0.05)
        assert received
    finally:
        signal.signal(signal.SIGUSR1, old)
        lock.release()


def test_run_loop_once_skips_announce(tmp_path, monkeypatch):
    monkeypatch.setattr(daemon, "lock_path", lambda: tmp_path / "d.lock")
    called = []
    monkeypatch.setattr(daemon, "announce_start", lambda store, interval: called.append(1) or 0)
    db = tmp_path / "state.db"
    Store(db).close()
    daemon.run_loop(lambda: Store(db), once=True, factory=lambda ws: _FakeService(ws), sleep=lambda s: None)
    assert not called


# --- итог ручного /sync в Telegram ------------------------------------------ #

def _report(**per_ws):
    r = daemon.PassReport(started_at="2026-09-28T10:00:00+00:00", finished_at="2026-09-28T10:01:05+00:00")
    for slug, info in per_ws.items():
        if isinstance(info, str):
            r.failed[slug] = info
        else:
            r.synced.append(slug)
            r.per_ws[slug] = info
    return r


def test_pass_result_text_variants():
    quiet = {"deltas": 0, "mentions": 0, "notified": False}
    text = daemon.pass_result_text(_report(work=quiet), ["work"])
    assert text.startswith("✅ <b>Синк готов</b> · 1 мин 5 с") and "work — нового нет" in text
    text = daemon.pass_result_text(_report(work={"deltas": 3, "mentions": 0, "notified": True},
                                           gh="RuntimeError: сеть <timeout>"), ["work", "gh", "home"])
    assert text.startswith("⚠️ <b>Синк прошёл с ошибками</b>")
    assert "work — есть новое, уведомление выше" in text
    assert "gh — ошибка: RuntimeError: сеть &lt;timeout&gt;" in text
    assert "home — не синкался" in text
    text = daemon.pass_result_text(_report(work={"deltas": 5, "mentions": 0, "notified": False}), ["work"])
    assert "изменений 5, важных для уведомления нет" in text


def test_report_pass_only_requested_workspace(tmp_path, monkeypatch):
    store = _registry(tmp_path)
    sent = []

    class Sender:
        token = "fixture"

        def __init__(self, chat):
            self.chat_id = chat

        def send(self, text, **kw):
            sent.append((self.chat_id, text))

        def close(self):
            pass

    chats = {"work": "42", "gh": "42"}
    monkeypatch.setattr("jwu.core.notify.notifier_from_config", lambda cfg: None)
    monkeypatch.setattr("jwu.core.workspaces.config_for_workspace", lambda store, ws: ws.slug)
    monkeypatch.setattr("jwu.core.notify.notifier_from_config",
                        lambda slug: Sender(chats[slug]) if slug in chats else None)
    report = _report(work={"deltas": 0, "mentions": 0, "notified": False}, gh="RuntimeError: сеть")
    from jwu.core import bot, syncstate
    bot.request_sync(store, "gh", chat_id="42", sender=Sender("42"))
    assert daemon.report_pass(store, report, syncstate.start_pass(store)[1]) == 1
    assert len(sent) == 1 and "work" not in sent[0][1] and "gh — ошибка" in sent[0][1]
    assert daemon.report_pass(store, report, []) == 0   # никто не просил — молчим
    store.close()


def test_run_loop_reports_after_bot_sync(tmp_path, monkeypatch):
    """/sync из бота (слушатель в своём потоке) будит синк → итог после внепланового прохода."""
    import os
    import signal

    from jwu.core import bot

    db = tmp_path / "state.db"
    Store(db).close()
    passes, reported = [], []

    def fake_pass(store, **kw):
        passes.append(daemon._now())
        return _report(work={"deltas": 0, "mentions": 0, "notified": False})

    polls = []

    def fake_poll(store, **kw):
        import time

        polls.append(1)
        if len(polls) == 1:
            while not passes:                     # запрос — строго после старта первого прохода
                time.sleep(0.05)
            bot.request_sync(store, "work")       # как кнопка «Синк сейчас»
            os.kill(os.getpid(), signal.SIGUSR1)  # как on_sync → waiter.kick
        time.sleep(0.2)
        return []

    def fake_report(store, report, requested):
        reported.append(list(requested))
        raise KeyboardInterrupt   # после внепланового прохода — выходим из цикла

    monkeypatch.setattr(daemon, "run_pass", lambda store, **kw: _stamped(fake_pass(store)))
    monkeypatch.setattr(daemon, "poll_bots", fake_poll)
    monkeypatch.setattr(daemon, "report_pass", fake_report)
    try:
        daemon.run_loop(lambda: Store(db), interval=3600, announce=False, poll_interval=1)
    except KeyboardInterrupt:
        pass
    # первый проход — плановый, без отчёта; второй — по /sync, с отчётом в контур work
    assert len(passes) == 2 and reported == [["work"]]


def _stamped(report):
    report.started_at = daemon._now()
    return report


def test_sync_request_during_pass_reported_after_next_pass(tmp_path):
    """/sync, забранный хуком во время прохода, закрывается только СЛЕДУЮЩИМ проходом."""
    from jwu.core import bot, syncstate

    store = Store(tmp_path / "s.db")
    try:
        _, batch = syncstate.start_pass(store)
        bot.request_sync(store, "work")                      # пришёл во время прохода
        assert not batch
        _, following = syncstate.start_pass(store)
        assert list(following) == ["work"]
        daemon.report_pass(store, daemon.PassReport(daemon._now()), following)
        assert not syncstate.requests(store)
    finally:
        store.close()


def test_bot_sync_command_records_request(tmp_path):
    from jwu.core import bot

    store = Store(tmp_path / "s.db")
    try:
        ws = store.get_workspace_by_slug("work")
        reply = bot.handle_command("/sync", store=store, ws=ws, login="", links=None, on_sync=lambda: True)
        assert "пришлю итог" in reply
        assert "work" in json.loads(store.get_meta(bot.SYNC_REQUEST_META))
    finally:
        store.close()


def test_trim_log_keeps_tail_from_line_start(tmp_path):
    log = tmp_path / "daemon.log"
    log.write_text("".join(f"line {i:05d}\n" for i in range(3000)))   # ~33 КБ
    assert daemon.trim_log(log, max_bytes=40_000) is False             # меньше порога — не трогаем
    assert daemon.trim_log(log, max_bytes=10_000, keep_bytes=1_000) is True
    text = log.read_text()
    lines = text.splitlines()
    assert "лог обрезан" in lines[0] and lines[-1] == "line 02999"
    assert all(ln.startswith("line ") for ln in lines[1:])             # без обрывка строки
    assert len(text) < 1_200
    assert daemon.trim_log(tmp_path / "нет.log") is False
