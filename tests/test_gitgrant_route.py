from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jwu.core import gitgrant, gitpolicy as gp, notify
from jwu.core.store import Store


@pytest.fixture
def route(tmp_path, monkeypatch):
    with Store(tmp_path / "db") as store:
        dest = store.get_workspace_by_slug("work")
        src = store.create_workspace("demo")
        store.use_workspace(src.id)
        gp.save(store, gp.Policy(grant_via=["telegram", "cli"]))
        store.set_workspace_settings(dest.id, {"telegram.chat_id": "42"})
        store.set_workspace_secret(dest.id, "telegram.token", "123:fake")
        sent = []
        main = SimpleNamespace(chat_id="42", token="123:fake",
                               send=lambda text, markup: sent.append((text, markup)))
        base = SimpleNamespace(first=main, close=lambda: None, send=lambda *a, **k: pytest.fail("fallback"))
        monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: base)
        yield store, src, dest, base, sent


def request(store, head="abc"):
    return gp.request_grant(store, remote="example/repo", branch="topic", op="tag", head=head)


def configure(store, target="work"):
    gitgrant.configure_route(store, "demo", target, confirm=lambda _: True)


def test_future_only_mcp_and_daemon(route):
    store, src, dest, base, sent = route
    old = request(store)
    configure(store)
    assert not gitgrant.notify(store, old)
    assert not gitgrant.notify(store, request(store))
    assert not store.workspace_secrets(src.id) and not store.workspace_settings(src.id)
    assert "123:fake" not in store.get_workspace_meta(gitgrant.ROUTE_KEY)
    new = request(store, "new")
    assert gp.notify_grant(store, new, gitgrant.notify) == "sent"
    assert gp.notify_grant(store, new, gitgrant.notify) == "already_sent"
    later = request(store, "later")
    store.use_workspace(dest.id)
    assert gitgrant.resend_pending(store) == 1 and len(sent) == 2
    assert store.workspace_id == dest.id and gitgrant.resend_pending(store) == 0
    for index, (text, markup) in enumerate(sent):
        assert src.slug in text
        button = markup["inline_keyboard"][0][index]["callback_data"]
        reply, _ = gitgrant.handle_callback(store, button, owner_chat="42", sender=base)
        assert reply.startswith(("✅", "⛔")[index]) and store.workspace_id == dest.id
    store.use_workspace(src.id)
    assert gp.grant_status(store, old["id"])["status"] == "pending"
    assert gp.grant_status(store, new["id"])["status"] == "granted"
    assert gp.grant_status(store, later["id"])["status"] == "denied"


@pytest.mark.parametrize("change", ["chat", "token", "rebind", "revoke", "src_archive", "dest_archive",
                                    "src_creation", "dest_creation", "dest_slug", "src_slug", "missing"])
def test_changed_route_blocks_both_buttons_and_retry(route, change):
    store, src, dest, base, sent = route
    configure(store)
    req = request(store)
    assert gitgrant.notify(store, req)
    if change == "chat":
        base.first.chat_id = "43"
        store.set_workspace_settings(dest.id, {"telegram.chat_id": "43"})
    elif change == "token":
        base.first.token = "123:changed"
        store.set_workspace_secret(dest.id, "telegram.token", "123:changed")
    elif change == "missing":
        store.delete_workspace_secret(dest.id, "telegram.token")
    elif change in ("revoke", "rebind"):
        configure(store, "" if change == "revoke" else "work")
    else:
        side, field = change.split("_")
        update = {"slug": "slug='new'", "creation": "created_at='new'", "archive": "archived=1"}[field]
        with store.conn:
            store.conn.execute(f"UPDATE workspaces SET {update} WHERE id=?", ((src if side == "src" else dest).id,))
    assert not gitgrant.notify(store, req) and len(sent) == 1
    store.use_workspace(dest.id)
    for button in sent[0][1]["inline_keyboard"][0]:
        gitgrant.handle_callback(store, button["callback_data"], owner_chat=base.first.chat_id, sender=base)
        assert store.workspace_id == dest.id
    store.use_workspace(src.id)
    assert gp._grant_row(store, req["id"])["status"] == "requested"


def test_wrong_incoming_bot_or_workspace(route):
    store, src, dest, base, sent = route
    configure(store)
    req = request(store)
    assert gitgrant.notify(store, req)
    data = sent[0][1]["inline_keyboard"][0][0]["callback_data"]
    for wid, sender in [(src.id, base), (dest.id, None), (dest.id, SimpleNamespace(token="backup", chat_id="42"))]:
        store.use_workspace(wid)
        gitgrant.handle_callback(store, data, owner_chat="42", sender=sender)
        assert store.workspace_id == wid
    store.use_workspace(src.id)
    assert gp._grant_row(store, req["id"])["status"] == "requested"


def test_check_before_config_write(route):
    store, src, dest, base, _ = route

    def replace_bot(preview):
        assert preview["bot_id"] == "123" and preview["chat_id"] == "42"
        base.first.token = "456:new"
        store.set_workspace_secret(dest.id, "telegram.token", "456:new")
        return True

    with pytest.raises(gp.PolicyError):
        gitgrant.configure_route(store, src.slug, dest.slug, confirm=replace_bot)
    assert store.get_workspace_meta(gitgrant.ROUTE_KEY) is None


def test_cli_only_from_explicit_owner_terminal(route, monkeypatch):
    from jwu.cli import main as cli

    store, src, dest, _, _ = route
    monkeypatch.setattr(cli, "_open_store", lambda: Store(store.path))
    args = ["-W", src.slug, "git", "grant-route", "--via", dest.slug]
    runner = CliRunner()
    assert runner.invoke(cli.app, args, input="y\n").exit_code != 0
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    assert runner.invoke(cli.app, args[2:], input="y\n").exit_code != 0
    assert runner.invoke(cli.app, args, input="n\n").exit_code != 0
    assert store.get_workspace_meta(gitgrant.ROUTE_KEY) is None
    result = runner.invoke(cli.app, args, input="y\n")
    assert result.exit_code == 0, result.output
    assert "123:fake" not in result.output and store.get_workspace_meta(gitgrant.ROUTE_KEY)
