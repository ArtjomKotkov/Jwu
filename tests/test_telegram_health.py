import logging
from types import SimpleNamespace

import httpx
import pytest

from jwu.builtin.telegram import transport as tg


@pytest.fixture
def bots(monkeypatch):
    env = SimpleNamespace(now=0, errors={}, calls=[])
    monkeypatch.setattr(tg, "time", SimpleNamespace(monotonic=lambda: env.now))
    monkeypatch.setattr(tg, "_DOWN", {})
    monkeypatch.setattr(tg, "_remember_last", lambda *_: None)

    def handle(request):
        _, bot, method = request.url.path.split("/")
        key = (bot[3:], method)
        env.calls.append(key)
        error = env.errors.get(key)
        if isinstance(error, Exception):
            raise error
        if error:
            return error
        result = [] if method == "getUpdates" else {"message_id": 1, "username": bot}
        return httpx.Response(200, json={"ok": True, "result": result})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        env.main = tg.FallbackNotifier(
            tg.TelegramNotifier("secret", "42", client=client),
            tg.TelegramNotifier("spare", "42", role="backup", client=client),
        )
        env.backup = env.main.swapped()
        yield env


def test_poll_incidents(bots, caplog):
    caplog.set_level(logging.INFO)
    main = ("secret", "getUpdates")
    backup = ("spare", "getUpdates")
    notice = ("spare", "sendMessage")
    bots.errors[main] = httpx.Response(502, text="private")

    def fail(at):
        bots.now = at
        with pytest.raises(tg.TelegramDown):
            bots.main.get_updates()

    bots.backup.get_updates()
    fail(0)
    fail(299)
    assert notice not in bots.calls
    fail(301)  # прежний успех резерва устарел
    bots.errors[backup] = httpx.ReadTimeout("private")
    with pytest.raises(tg.TelegramDown):
        bots.backup.get_updates()
    fail(302)
    assert notice not in bots.calls
    del bots.errors[backup]
    bots.backup.get_updates()
    fail(303)
    assert bots.calls.count(notice) == 1
    bots.main.send("private")
    bots.now = 4100
    bots.backup.get_updates()
    fail(4100)
    assert bots.calls.count(notice) == 1
    del bots.errors[main]
    bots.main.get_updates()
    bots.errors[main] = httpx.ReadTimeout("private")
    fail(4110)
    bots.now = 4410
    bots.backup.get_updates()
    fail(4410)
    assert bots.calls.count(notice) == 2
    assert all(word in caplog.text for word in ("main", "backup", "poll", "502", "recovered"))
    assert "private" not in caplog.text and "secret" not in caplog.text


def test_unknown_edit_never_retries_through_backup(bots):
    bots.errors["secret", "editMessageText"] = httpx.ReadTimeout("private")
    with pytest.raises(tg.TelegramDown) as caught:
        bots.main.edit(1, "private")
    assert caught.value.delivery_unknown
    assert ("spare", "editMessageText") not in bots.calls


def test_existing_messages_stay_with_their_bot(bots):
    bots.errors["secret", "editMessageText"] = httpx.Response(400, json={"ok": False})
    bots.errors["secret", "deleteMessage"] = httpx.Response(400, json={"ok": False})
    with pytest.raises(tg.NotifyError):
        bots.main.edit(1, "fixture")
    assert not bots.main.delete(1)
    assert bots.calls == [("secret", "editMessageText"), ("secret", "deleteMessage")]
    bots.main.second.chat_id = "43"
    with pytest.raises(tg.NotifyError):
        bots.main.swapped()


def test_send_incident_and_manual_recovery(bots):
    bots.errors["secret", "sendMessage"] = httpx.ConnectError("private")
    bots.main.send("a")
    bots.main.get_updates()
    assert tg.is_down("secret")
    bots.now = 300
    bots.main.send("b")
    assert bots.calls.count(("spare", "sendMessage")) == 3
    assert bots.backup.check_main().startswith("✅")
    assert not tg.is_down("secret")
    bots.errors.clear()
    bots.main.send("c")
    assert bots.calls[-1] == ("secret", "sendMessage")


def test_backup_success_alone_does_not_prove_continuous_outage(bots):
    bots.errors["secret", "getUpdates"] = httpx.ReadTimeout("private")
    with pytest.raises(tg.TelegramDown):
        bots.main.get_updates()
    bots.now = 300
    bots.backup.get_updates()
    assert ("spare", "sendMessage") not in bots.calls


def test_explicit_bot_api_refusal_allows_one_fallback(bots):
    bots.errors["secret", "sendMessage"] = httpx.Response(502, json={"ok": False, "error_code": 502})
    assert bots.main.send("private") == [1]
    assert bots.calls == [("secret", "sendMessage"), ("spare", "sendMessage")]


def test_common_send_failure_does_not_warn(bots):
    for token in ("secret", "spare"):
        bots.errors[token, "sendMessage"] = httpx.ConnectTimeout("private")
    for bots.now in (0, 300, 600):
        with pytest.raises(tg.TelegramDown) as caught:
            bots.main.send("private")
        assert not caught.value.delivery_unknown
    assert bots.calls.count(("spare", "sendMessage")) == 3


def test_only_warning_after_sustained_unknown_delivery(bots):
    bots.errors["secret", "sendMessage"] = httpx.ReadTimeout("private")
    with pytest.raises(tg.TelegramDown):
        bots.main.send("first")
    bots.now = 290
    bots.main.send("new")
    bots.now = 300
    with pytest.raises(tg.TelegramDown) as caught:
        bots.main.send("second")
    assert caught.value.delivery_unknown
    assert bots.calls.count(("spare", "sendMessage")) == 2


@pytest.mark.parametrize("error", [httpx.ReadTimeout("private"), httpx.WriteTimeout("private"),
                                   httpx.Response(502), httpx.Response(200, text="broken")])
def test_unknown_delivery_never_replayed(bots, error):
    bots.errors["secret", "sendMessage"] = error
    with pytest.raises(tg.NotifyError) as caught:
        bots.main.send("private")
    assert caught.value.delivery_unknown
    assert len(bots.calls) == 1


def test_partial_delivery(bots, monkeypatch):
    monkeypatch.setattr(tg, "split_message", lambda _: ["one", "two"])
    post = bots.main.first._client.post

    def send(url, *, json):
        if json["text"] == "two":
            raise httpx.ConnectError("private")
        return post(url, json=json)

    monkeypatch.setattr(bots.main.first._client, "post", send)
    with pytest.raises(tg.NotifyError) as caught:
        bots.main.send("private")
    assert caught.value.delivery_unknown
    assert bots.calls == [("secret", "sendMessage")]


@pytest.mark.parametrize("method", ["sendMessage", "getUpdates"])
def test_rate_limit(bots, method):
    bots.errors["secret", method] = httpx.Response(429, json={"parameters": {"retry_after": 37}})
    with pytest.raises(tg.NotifyError) as caught:
        bots.main.send("x") if method == "sendMessage" else bots.main.get_updates()
    assert caught.value.retry_after == 37
    assert not getattr(caught.value, "delivery_unknown", False)
    assert len(bots.calls) == 1
