from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jwu.core import gitgrant, gitpolicy as gp, notify
from jwu.core.store import Store


@pytest.fixture
def route(tmp_path, monkeypatch):
    monkeypatch.setenv("JWU_DB_PATH", str(tmp_path / "db"))
    monkeypatch.delenv("JWU_WORKSPACE", raising=False)
    with Store(tmp_path / "db") as store:
        from jwu.core.workspaces import LEGACY_MIGRATED_META
        store.set_meta(LEGACY_MIGRATED_META, "1")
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


def test_cli_telegram_select_deliver_and_disable(route, monkeypatch):
    from jwu.cli import main as cli

    store, src, dest, _, sent = route
    gp.save(store, gp.Policy(grant_via=["cli", "dashboard"]))
    runner = CliRunner()
    args = ["-W", src.slug, "git", "channels"]
    via = args + ["--telegram", dest.slug]
    assert runner.invoke(cli.app, via, input="y\n").exit_code != 0
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    assert runner.invoke(cli.app, via, input="n\n").exit_code != 0
    assert not store.get_workspace_meta(gitgrant.ROUTE_KEY)
    result = runner.invoke(cli.app, via, input="y\n")
    assert result.exit_code == 0 and "123:fake" not in result.output, result.output
    assert "work · бот 123 · чат 42" in result.output
    assert set(gp.load(store).grant_via) == {"cli", "dashboard", "telegram"}
    assert "Telegram: work" in runner.invoke(cli.app, args).output
    req = request(store)
    assert gp.notify_grant(store, req, gitgrant.notify) == "sent" and len(sent) == 1
    assert runner.invoke(cli.app, args + ["--telegram", "off"], input="y\n").exit_code == 0
    assert gp.load(store).grant_via == ["cli", "dashboard"]
    assert not gitgrant.notify(store, request(store, "next")) and len(sent) == 1
    assert not store.workspace_secrets(src.id)


def test_cli_repairs_enabled_channel_with_no_recipient(route, monkeypatch):
    from jwu.cli import main as cli

    store, src, dest, _, _ = route
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    runner = CliRunner()
    args = ["-W", src.slug, "git", "channels"]
    assert "получатель не настроен" in runner.invoke(cli.app, args).output
    result = runner.invoke(cli.app, args + ["--add", "telegram"], input="y\n")
    assert result.exit_code == 0 and dest.slug in result.output, result.output
    assert gitgrant.notify(store, request(store))
    assert "123:fake" not in result.output


def test_dashboard_telegram_destination_scope_and_snapshot(route):
    from jwu.web.server import Dashboard

    store, src, dest, base, sent = route
    old = request(store)
    page = dict(ws=src.slug, page="policies")
    with Dashboard(store.path, [src.slug], True, rpc_only=True, policy_editor=True) as restricted:
        data = restricted.dispatch("view", page)["data"]
        assert not data["telegram"]["options"]
        with pytest.raises(ValueError):
            restricted.dispatch("policy", dict(ws=src.slug, payload=dict(target="channels", before=data["channels"],
                                after=data["channels"], telegramTarget=dest.slug, snapshot=data["channelEditor"])))
    with Dashboard(store.path, [src.slug, dest.slug], True, rpc_only=True, policy_editor=True) as app:
        def edit():
            data = app.dispatch("view", page)["data"]
            assert "123:fake" not in str(data)
            return dict(target="channels", before=data["channels"], after=data["channels"],
                        snapshot=data["channelEditor"], telegramTarget=dest.slug)

        payload = edit()
        base.first.token = "123:changed"
        store.set_workspace_secret(dest.id, "telegram.token", base.first.token)
        with pytest.raises(ValueError):
            app.dispatch("policy", dict(ws=src.slug, payload=payload))
        assert not store.get_workspace_meta(gitgrant.ROUTE_KEY)
        updated = edit()
        assert app.dispatch("policy", dict(ws=src.slug, payload=updated))["ok"]
        data = app.dispatch("view", page)["data"]
        assert data["telegram"]["target"] == "work" and data["telegram"]["state"] == "ready"
        assert not gitgrant.notify(store, old)
        req = request(store, "new")
        assert gp.notify_grant(store, req, gitgrant.notify) == "sent" and len(sent) == 1
        off = dict(edit(), after=["cli"], telegramTarget="")
        app.dispatch("policy", dict(ws=src.slug, payload=off))
        assert not gitgrant.notify(store, request(store, "disabled"))
        assert app.dispatch("view", page)["data"]["telegram"]["state"] == "off"
        assert not store.workspace_secrets(src.id)


def test_shared_bot_catalog_cli_and_dashboard_round_trip(route, monkeypatch):
    from jwu.cli import main as cli
    from jwu.core import daemon
    from jwu.web.server import Dashboard

    store, src, dest, _, sent = route
    other = store.create_workspace("alerts", provider="local")
    store.set_workspace_settings(other.id, {"telegram.chat_id": "77"})
    store.set_workspace_secret(other.id, "telegram.token", "456:second")

    def sender(cfg):
        chat = cfg.telegram.chat_id
        if not chat:
            return None
        return SimpleNamespace(chat_id=chat, token=cfg.secrets.get("telegram.token"), close=lambda: None,
                               send=lambda text, markup: sent.append((chat, markup)))

    monkeypatch.setattr(notify, "notifier_from_config", sender)
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    args = ["-W", src.slug, "git", "channels"]
    runner = CliRunner()
    assert runner.invoke(cli.app, args + ["--add", "telegram"], input="y\n").exit_code != 0
    assert runner.invoke(cli.app, args + ["--telegram", dest.slug], input="y\n").exit_code == 0
    with Dashboard(store.path, [src.slug, dest.slug, other.slug], True, rpc_only=True, policy_editor=True) as app:
        data = app.dispatch("view", dict(ws=src.slug, page="policies"))["data"]
        assert data["telegram"]["target"] == dest.slug
        assert {o["slug"] for o in data["telegram"]["options"]} == {"work", "alerts"}
        assert "123:fake" not in str(data) and "456:second" not in str(data)
        payload = dict(target="channels", before=data["channels"], after=data["channels"],
                       snapshot=data["channelEditor"], telegramTarget=other.slug)
        assert app.dispatch("policy", dict(ws=src.slug, payload=payload))["ok"]
    assert "Telegram: alerts" in runner.invoke(cli.app, args).output
    assert not store.workspace_secrets(src.id)
    raw = store.get_workspace_meta(gitgrant.ROUTE_KEY)
    assert "chat_id" not in raw and "bot_id" not in raw and "456:second" not in raw
    req = request(store)
    assert gp.notify_grant(store, req, gitgrant.notify) == "sent"
    assert len(sent) == 1 and sent[0][0] == "77"
    button = sent[0][1]["inline_keyboard"][0][0]["callback_data"]
    bots = {ws.slug: bot for ws, _, bot, _ in daemon._bot_senders(store)}
    assert set(bots) == {"work", "alerts"}
    store.use_workspace(other.id)
    reply, _ = gitgrant.handle_callback(store, button, owner_chat="77", sender=bots["alerts"])
    assert reply.startswith("✅")
    store.use_workspace(src.id)
    assert gp.grant_status(store, req["id"])["status"] == "granted"


def test_duplicate_bot_does_not_move_to_another_workspace_when_filtered(route):
    store, src, dest, _, _ = route
    store.set_workspace_secret(src.id, "telegram.token", "123:fake")
    store.set_workspace_settings(src.id, {"telegram.chat_id": "42"})
    assert list(gitgrant.telegram_destinations(store)) == [dest.slug]
    assert not gitgrant.telegram_destinations(store, allowed=lambda ws: ws.id == src.id)
