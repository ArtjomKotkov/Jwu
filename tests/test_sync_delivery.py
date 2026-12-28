import json
from types import SimpleNamespace

import pytest

from jwu.core import notify, notifyprefs
from jwu.core.config import Config
from jwu.core.models import Delta, Mention
from jwu.core.service import Service, SyncResult
from jwu.core.store import Store


@pytest.fixture
def svc(tmp_path):
    store = Store(tmp_path / "sync.db")
    store.use_workspace(store.get_workspace_by_slug("work").id)
    service = Service(Config(), None, None, store)
    service._notification_roles = lambda note: {"AB-1": notify.Role("моя", True),
                                                "AB-2": notify.Role("участник", False)}
    yield service
    store.close()


def sync(svc, *keys, quiet=False, mentions=()):
    svc.defer_notifications = quiet
    result = SyncResult(1, {}, [Delta(key=k, kind="new_conflict") for k in keys],
                        [Mention(task_key=k, comment_id="7", text="привет") for k in mentions])
    svc._notify_after_sync(result)
    return result


def unknown(svc):
    pattern = svc.store.workspace_meta_key(Service.NOTIFY_UNKNOWN_PREFIX) + "*"
    return [json.loads(r[0])["text"] for r in svc.store.conn.execute("SELECT value FROM meta WHERE key GLOB ?", (pattern,))]


@pytest.mark.parametrize("uncertain", [False, True])
def test_second_failure_preserves_concurrent_append(svc, caplog, uncertain):
    sent = []

    def send(text):
        assert not svc.store.conn.in_transaction
        sent.append(text)
        if len(sent) == 2:
            sync(svc, "AB-3", quiet=True)
            exc = RuntimeError("private-token")
            exc.delivery_unknown = uncertain
            raise exc

    svc._notifier = SimpleNamespace(send=send, chat_id="42", token="fixture")
    sync(svc, "AB-1", quiet=True)
    sync(svc, mentions=["AB-2"])
    assert len(sent) == 2 and "AB-1" in sent[0] and "AB-2" in sent[1]
    assert "private-token" not in caplog.text
    sync(svc)
    sync(svc)
    assert len(sent) == 3 and "AB-3" in sent[2] and "AB-1" not in sent[2]
    assert ("AB-2" in sent[2]) == (not uncertain)
    assert unknown(svc) == ([sent[1]] if uncertain else [])
    assert not svc.store.get_workspace_meta(Service.NOTIFY_BACKLOG_META)


def test_flush_unknown_does_not_claim_unsent_message(svc):
    sent = []

    def send(text, *, silent=False):
        assert not svc.store.conn.in_transaction
        sent.append(text)
        if silent:
            exc = RuntimeError()
            exc.delivery_unknown = True
            raise exc

    svc._notifier = SimpleNamespace(send=send, chat_id="42", token="fixture")
    route = notify.delivery_route(svc.store.workspace_id, svc._notifier)
    svc.store.set_workspace_meta(notifyprefs.HELD_META, json.dumps([{"ts": "12:00", "text": "old", "route": route}]))
    sync(svc, "AB-1")
    assert len(sent) == 1 and "old" in sent[0] and not unknown(svc)
    sync(svc)
    assert len(sent) == 2 and "AB-1" in sent[1]


def test_unknown_first_leaves_second_for_current_preferences(svc):
    sent = []

    def send(text):
        sent.append(text)
        exc = RuntimeError()
        exc.delivery_unknown = True
        raise exc

    svc._notifier = SimpleNamespace(send=send, chat_id="42", token="fixture")
    sync(svc, "AB-1", "AB-2")
    assert len(sent) == 1 and unknown(svc) == sent
    assert "AB-2" in svc.store.get_workspace_meta(Service.NOTIFY_BACKLOG_META)
    notifyprefs.save(svc.store, notifyprefs.Prefs(off={"participate"}))
    sync(svc)
    assert len(sent) == 1 and not svc.store.get_workspace_meta(Service.NOTIFY_BACKLOG_META)


def test_backlog_keeps_legacy_and_resumes_only_original_recipient(svc):
    sent = []
    sender = svc._notifier = SimpleNamespace(send=sent.append, chat_id="42", token="fixture")
    legacy = '{"deltas":[{"key":"AB-9","kind":"new_conflict"}],"mentions":[]}'
    svc.store.set_workspace_meta(Service.NOTIFY_BACKLOG_META, legacy)
    sync(svc, "AB-1", quiet=True)
    sender.chat_id = "43"
    sync(svc, "AB-2")
    assert len(sent) == 1 and "AB-2" in sent[0] and "AB-1" not in sent[0]
    sender.chat_id, sender.token = "42", "replacement"
    sync(svc)
    assert len(sent) == 1
    sender.token = "fixture"
    sync(svc)
    sync(svc)
    assert len(sent) == 2 and "AB-1" in sent[1] and "AB-9" not in "".join(sent)
    assert legacy in svc.store.meta_items(svc.store.workspace_meta_key("notify:backlog:held:")).values()
