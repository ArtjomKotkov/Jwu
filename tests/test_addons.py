"""Аддоны: поиск, зависимости, вкл/выкл, хуки бота, демона и установки."""

import types

import pytest
from typer.testing import CliRunner

from jwu.core import addons


def test_addon_uses_active_typer_workspace(tmp_path, monkeypatch):
    import typer
    from jwu import addon_api
    from jwu.core.store import Store

    db = tmp_path / "addons.sqlite"
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    with Store(db) as store:
        other = store.create_workspace("other")
    cli = typer.Typer()

    @cli.callback()
    def root(workspace: str = typer.Option(..., "--workspace")):
        pass

    @cli.command()
    def run():
        with addon_api.cli_write_state() as state:
            assert state.workspace_id == other.id
            state.set_workspace_meta("example:enabled", "1")
        with addon_api.cli_read_state() as state:
            assert state.get_workspace_meta("example:enabled") == "1"

    result = CliRunner().invoke(cli, ["--workspace", "other", "run"])
    assert result.exit_code == 0, result.exception
    with addon_api.read_state("work") as state:
        assert not state.get_workspace_meta("example:enabled")


class _EP:
    def __init__(self, name, module=None, error=None, version="1.0"):
        self.name, self._module, self._error = name, module, error
        self.dist = types.SimpleNamespace(version=version)
        self.loaded = False

    def load(self):
        self.loaded = True
        if self._error:
            raise self._error
        return self._module


def _mod(name, **attrs):
    m = types.ModuleType(name)
    m.JWU_API = 4
    for k, v in attrs.items():
        setattr(m, k, v)
    return m


@pytest.fixture
def eps(monkeypatch):
    """Подменить найденные entry points; кэш аддонов — заново на каждый тест."""
    found: list[_EP] = []
    monkeypatch.setattr(addons, "_entry_points", lambda: found)
    monkeypatch.setattr(addons, "_cache", None)
    yield found
    addons._cache = None


def test_claude_workers_required_without_client_or_entrypoint(tmp_path, monkeypatch):
    import json
    from jwu.cli.main import app
    from jwu.builtin import claude_workers

    config = tmp_path / "addons.json"
    config.write_text('{"disabled":["claude-workers","telegram"]}')
    monkeypatch.setattr(addons, "_cache", None)
    monkeypatch.setattr(addons, "state_path", lambda: config)
    shadow = _EP("claude-workers", _mod("shadow"))
    monkeypatch.setattr(addons.metadata, "entry_points", lambda **kw: [shadow])
    monkeypatch.setenv("PATH", str(tmp_path))
    assert addons.get("claude-workers").module is claude_workers and not shadow.loaded
    assert addons.disabled() == {"telegram"}
    with pytest.raises(ValueError, match="обязательный"):
        addons.set_enabled("claude-workers", False)
    runner = CliRunner()
    assert runner.invoke(app, ["addons", "disable", "claude-workers", "--force"]).exit_code != 0
    result = runner.invoke(app, ["addons", "list", "--json"])
    assert result.exit_code == 0, result.exception
    row, = json.loads(result.stdout)
    assert row["mandatory"] and row["state"] == "active"
    assert json.loads(config.read_text())["disabled"] == ["claude-workers", "telegram"]


def test_external_workers_do_not_orchestrate_opencode():
    from pathlib import Path
    from jwu import mcp_server
    from jwu.core import codemode

    tools = [t.name for t in mcp_server.mcp._tool_manager.list_tools() if t.name.startswith("jwu_worker_")]
    assert sorted(tools) == [f"jwu_worker_{action}" for action in ("list", "report", "start", "stop")]
    assert len(codemode.API) == 40 and mcp_server._tool("jwu_worker_list") is mcp_server.jwu_worker_list
    bundles = Path(__file__).parents[1] / "src/jwu/skill_bundles"
    for target in ("opencode", "claude"):
        text = (bundles / target / "jwu-orchestrator/SKILL.md").read_text()
        assert ("jwu_worker_" in text) == (target == "claude")


def test_previous_api_rejected_before_registration(eps):
    eps.append(_EP("legacy", types.ModuleType("legacy")))
    assert addons.active() == []
    assert "API Jwu 4" in addons.get("legacy").error


def test_requires_blocks_chain_when_dependency_missing_or_disabled(eps):
    eps += [_EP("chat", _mod("chat")),
            _EP("work", _mod("work", REQUIRES=["chat"])),
            _EP("extra", _mod("extra", REQUIRES=["work"])),
            _EP("orphan", _mod("orphan", REQUIRES=["nope"]))]
    assert [a.name for a in addons.active()] == ["chat", "work", "extra"]
    assert "nope — он не установлен" in addons.get("orphan").error

    addons.set_enabled("chat", False)
    by = {a.name: a for a in addons.load(refresh=True)}
    assert by["chat"].state == addons.DISABLED and by["chat"].module is None
    assert by["work"].state == addons.BLOCKED and "chat — он выключен" in by["work"].error
    assert by["extra"].state == addons.BLOCKED and "work — он не подключён" in by["extra"].error
    assert addons.active() == []
    assert addons.dependents("chat") == ["work"]


def test_disabled_addon_is_not_even_imported(eps):
    ep = _EP("heavy", _mod("heavy"))
    eps.append(ep)
    addons.set_enabled("heavy", False)
    assert addons.get("heavy").state == addons.DISABLED and not ep.loaded
    addons.set_enabled("heavy", True)
    assert addons.load(refresh=True)[0].active and ep.loaded


def test_broken_addon_hooks_are_not_called(eps):
    eps += [_EP("bad", error=ImportError("нет зависимости")),
            _EP("fine", _mod("fine", REQUIRES=["bad"], bot_commands=lambda: [("x", "y")]))]
    assert addons.get("bad").state == addons.BROKEN and "нет зависимости" in addons.get("bad").error
    assert addons.get("fine").call("bot_commands", default="nope") == "nope"


@pytest.mark.parametrize("client", ["cli", "mcp"])
def test_failed_registration_leaves_no_commands_or_dependents(eps, monkeypatch, client):
    import asyncio
    import typer
    from mcp.server.fastmcp import FastMCP
    from jwu import mcp_server
    from jwu.cli import main

    addons._cache = None
    calls = []

    def hook(name):
        def register(target):
            calls.append(name)
            decorator = target.command(name) if client == "cli" else target.tool(name=name)
            decorator(lambda: "ok")
            if name == "broken":
                raise RuntimeError("partial")
        return register

    for name in ("child", "broken", "healthy"):
        eps.append(_EP(name, _mod(name, REQUIRES=["broken"] if name == "child" else [],
                                  **{f"register_{client}": hook(name)})))
    if client == "cli":
        monkeypatch.setattr(main, "app", typer.Typer())
        main._load_addon_cli()
        names = [cmd.name for cmd in main.app.registered_commands]
    else:
        monkeypatch.setattr(mcp_server, "mcp", FastMCP("fixture"))
        mcp_server._load_addon_mcp()
        names = [t.name for t in asyncio.run(mcp_server.mcp.list_tools())]
    assert names == ["healthy"] and calls == ["broken", "healthy"]
    assert addons.get("child").state == addons.BLOCKED
    assert addons.get("broken").state == addons.BROKEN
    assert "partial" in addons.get("broken").error


def test_cli_list_enable_disable(eps):
    from jwu.cli.main import app

    addons._cache = None                                   # импорт CLI уже прочитал аддоны
    eps += [_EP("chat", _mod("chat")), _EP("work", _mod("work", REQUIRES=["chat"]))]
    run = CliRunner().invoke
    out = run(app, ["addons", "list"]).output
    assert "chat" in out and "work" in out and "включён" in out
    r = run(app, ["addons", "disable", "chat"])
    assert r.exit_code == 1 and "work" in r.output          # от него зависят — без --force нельзя
    assert addons.disabled() == set()
    r = run(app, ["addons", "disable", "chat", "--force"])
    assert r.exit_code == 0 and addons.disabled() == {"chat"}
    assert addons.get("work").state == addons.BLOCKED
    assert "включён" in run(app, ["addons", "enable", "chat"]).output and addons.disabled() == set()
    assert run(app, ["addons", "enable", "nope"]).exit_code == 1


def test_bot_routes_addon_commands_and_callbacks(eps, tmp_path):
    from jwu.core import bot, notify
    from jwu.core.config import Config
    from jwu.core.store import Store

    seen = []
    eps.append(_EP("chat", _mod(
        "chat",
        bot_commands=lambda: [("ping", "Проверка связи")],
        bot_command=lambda ctx, cmd, text: seen.append((cmd, text)) or ("pong", {"inline_keyboard": []}),
        callback_prefixes=lambda: ["chat:"],
        bot_callback=lambda ctx, data: (f"нажато {data}", {}),
    )))
    assert ("/ping", "Проверка связи") in bot.addon_commands()
    cmds = [c["command"] for c in notify.all_commands()]
    assert "ping" in cmds and cmds[-1] == "help"

    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    cfg = Config()
    cfg.telegram.chat_id = "42"
    sent = []
    sender = types.SimpleNamespace(chat_id="42", role="main",
                                   send=lambda text, **kw: sent.append(text) or [1],
                                   edit=lambda mid, text, **kw: sent.append(text),
                                   answer_callback=lambda *a, **kw: None)
    upd = {"message": {"message_id": 5, "chat": {"id": 42}, "text": "/ping раз"}}
    res = bot.handle_update(upd, store=store, cfg=cfg, sender=sender, ws=ws, login="me")
    assert res["reply"] == "pong" and seen == [("/ping", "/ping раз")]
    upd = {"callback_query": {"id": "1", "data": "chat:go", "message": {"message_id": 9, "chat": {"id": 42}}}}
    res = bot.handle_update(upd, store=store, cfg=cfg, sender=sender, ws=ws, login="me")
    assert res["reply"] == "нажато chat:go"
    store.close()


def test_daemon_runs_addon_tasks_on_their_schedule(eps):
    from jwu.core import daemon

    calls = []
    eps.append(_EP("chat", _mod("chat", daemon_tasks=lambda: [
        ("poll", 0, lambda store: calls.append("poll")),
        ("slow", 100, lambda store: calls.append("slow")),
        ("boom", 0, lambda store: 1 / 0),
    ])))
    tasks = [t for t in daemon.periodic_tasks() if t[0].startswith("chat:")]
    last: dict = {}
    ran = daemon.run_due_tasks(None, tasks, last, now=1000)
    assert ran == ["chat:poll", "chat:slow"]                 # упавшая не мешает остальным
    daemon.run_due_tasks(None, tasks, last, now=1050)
    assert calls == ["poll", "slow", "poll"]                 # slow — не раньше чем через 100 с
    daemon.run_due_tasks(None, tasks, last, now=1101)
    assert calls[-2:] == ["poll", "slow"]


def test_install_puts_addon_agents_next_to_bundled(eps, tmp_path):
    from jwu import skills_install

    src = tmp_path / "agents"
    src.mkdir()
    (src / "chat-helper.md").write_text("---\nname: chat-helper\ndescription: x\n---\nтело\n")
    eps.append(_EP("chat", _mod("chat", agents_dir=lambda: src)))
    dest = tmp_path / "out"
    res = dict(skills_install.install_agents(dest))
    assert res["chat-helper"] == "добавлен" and (dest / "chat-helper.md").read_text().endswith("тело\n")


def test_telegram_is_builtin_addon_and_can_be_disabled(eps, monkeypatch):
    from jwu.builtin import telegram
    from jwu.builtin.telegram import transport
    from jwu.core import notify
    from jwu.core.config import Config

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tok")
    cfg = Config()
    cfg.telegram.chat_id = "42"
    eps.append(_EP("telegram", telegram))
    sender = notify.notifier_from_config(cfg)
    assert isinstance(sender, transport.TelegramNotifier) and sender.chat_id == "42"
    sender.close()
    addons.set_enabled("telegram", False)
    addons.load(refresh=True)
    assert notify.notifier_from_config(cfg) is None          # фасад выключен — слать некуда


def test_addon_config_section_and_secret_slot(eps, tmp_path, monkeypatch):
    from jwu.core import config, secrets
    from jwu.core.store import Store
    from jwu.core.workspaces import config_for_workspace

    eps.append(_EP("chatx", _mod("chatx", config_sections=lambda: ["chatx"],
                                 secret_slots=lambda: {"chatx.token": "CHATX_TOKEN"})))
    store = Store(tmp_path / "s.db")
    ws = store.get_workspace_by_slug("work")
    store.set_workspace_settings(ws.id, {"chatx.host": "https://chat.x", "chatx.user": "@me"})
    store.set_workspace_secret(ws.id, "chatx.token", "sekret")
    cfg = config_for_workspace(store, ws)
    assert cfg.addons["chatx"] == {"host": "https://chat.x", "user": "@me"}
    assert config.get_slot(cfg, "chatx.token") == "sekret"
    assert "chatx.token" in secrets.all_slots() and secrets.slot_env("chatx.token") == "CHATX_TOKEN"
    monkeypatch.setenv("CHATX_TOKEN", "из-окружения")
    assert config.get_slot(cfg, "chatx.token") == "из-окружения"
    store.close()
