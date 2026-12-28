import asyncio
import json
import os
import shutil
import stat

import httpx
import pytest
import typer
from typer.testing import CliRunner

from jwu.cli import chat_targets as cli, main
from jwu.core import chat_targets as targets, local_ops, workspace_removal
from jwu.core.store import Store


PAIR = {"client": "opencode", "server": "profile-A"}


@pytest.fixture
def site(tmp_path, monkeypatch):
    db = tmp_path / "state.db"
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    monkeypatch.delenv("JWU_CHAT_CLIENT", raising=False)
    monkeypatch.delenv("JWU_CHAT_SERVER", raising=False)
    root = tmp_path.resolve() / "projects"
    component = root / "one"
    (component / ".git").mkdir(parents=True)
    with Store(db) as store:
        ws = store.create_workspace("routing")
        store.add_workspace_path(ws.id, str(root))
        yield store, component, ws


def preview(store, component):
    return targets.inspect_target(store, component, **PAIR)


def assign(store, component, session="ses_test"):
    selection = preview(store, component)
    targets.save_target(store.path, selection, session)
    return selection.path


def test_owner_cli_and_trusted_mcp(site, monkeypatch):
    from jwu import mcp_server as mcp

    store, component, ws = site
    assign(store, component)
    path = str(component)
    assert "chat_target" not in asyncio.run(mcp.jwu_resolve_workspace(path))
    monkeypatch.setenv("JWU_CHAT_CLIENT", PAIR["client"])
    monkeypatch.setenv("JWU_CHAT_SERVER", PAIR["server"])
    target = dict(PAIR, session_id="ses_test")
    assert asyncio.run(mcp.jwu_resolve_workspace(path))["chat_target"] == target
    assert asyncio.run(mcp.jwu_project_rules(workspace=ws.slug, component_path=path))["chat_target"] == target
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_project_rules(workspace="work", component_path=path))
    assert "chat_target" not in asyncio.run(mcp.jwu_project_rules(workspace=ws.slug))
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    result = CliRunner().invoke(main.app, ["workspace", "show", ws.slug, "--component", path,
                                           "--client", PAIR["client"], "--server", PAIR["server"], "--json"])
    assert result.exit_code == 0, result.exception
    assert json.loads(result.stdout)["chat_target"] == target


@pytest.mark.parametrize("case,outcome,sends", [
    ("missing", "stop", 0), ("archived", "stop", 0), ("child", "stop", 0),
    ("denied", "stop", 0), ("ambiguous", "stop", 0), ("wrong-component", "stop", 0),
    ("changed", "stop", 0), ("wrong-server", "stop", 0),
    ("forwarded", "stop", 0), ("lookup-timeout", "stop", 0), ("changed-between-reads", "stop", 0),
    ("timeout", "unconfirmed", 1), ("no-ack", "unconfirmed", 1),
    ("http-timeout", "unconfirmed", 1), ("lookup-http-timeout", "stop", 0),
    ("wrong-ack", "unconfirmed", 1), ("confirmed", "delivered", 1),
    ("self", "local", 0), ("unassigned", "local", 0),
])
def test_synthetic_client_routing(site, monkeypatch, case, outcome, sends):
    from unittest.mock import Mock
    from jwu import mcp_server as mcp
    from jwu.chat_routing import route_once

    store, component, _ = site
    monkeypatch.setenv("JWU_CHAT_CLIENT", PAIR["client"])
    monkeypatch.setenv("JWU_CHAT_SERVER", PAIR["server"])
    if case != "unassigned":
        assign(store, component)

    def resolve(path):
        result = asyncio.run(mcp.jwu_resolve_workspace(str(path)))
        if case == "changed-between-reads" and len(reads) == 1:
            assign(store, component, "ses_replacement")
        reads.append(path)
        return result

    reads = []
    origin = resolve(component)
    chat = dict(session_id="ses_test", directory=str(component), archived=case == "archived",
                parent_id="ses_parent" if case == "child" else None, permitted=case != "denied")
    if case == "wrong-component":
        chat["directory"] = str(component.parent)
    if case == "changed":
        assign(store, component, "ses_replacement")
    matches = [] if case == "missing" else [chat, chat.copy()] if case == "ambiguous" else [chat]
    send = Mock(return_value={"confirmed": "ses_test", "wrong-ack": "ses_other"}.get(case))
    if case == "timeout":
        send.side_effect = TimeoutError
    if case == "http-timeout":
        send.side_effect = httpx.ReadTimeout("delivery")
    lookup = Mock(return_value=matches)
    if case == "lookup-timeout":
        lookup.side_effect = TimeoutError
    if case == "lookup-http-timeout":
        lookup.side_effect = httpx.ReadTimeout("lookup")
    result = route_once(origin, client=PAIR["client"], server="other" if case == "wrong-server" else PAIR["server"],
                        current="ses_test" if case == "self" else "ses_origin",
                        lookup=lookup, resolve=resolve, send=send, forwarded=case == "forwarded")
    assert result == outcome
    assert send.call_count == sends
    if sends:
        send.assert_called_once_with("ses_test")
    if lookup.called:
        lookup.assert_called_once_with("ses_test")
    assert not store.list_jobs()


def test_deep_directory_keeps_repo_address(site, monkeypatch):
    from jwu import mcp_server
    store, component, _ = site
    assign(store, component.parent, "ses_outer")
    assign(store, component, "ses_inner")
    monkeypatch.setenv("JWU_CHAT_CLIENT", PAIR["client"])
    monkeypatch.setenv("JWU_CHAT_SERVER", PAIR["server"])
    deep = component.joinpath(*("sub" for _ in range(10)))
    deep.mkdir(parents=True)
    data = asyncio.run(mcp_server.jwu_resolve_workspace(str(deep)))
    assert data["component_path"] == str(component)
    assert data["chat_target"]["session_id"] == "ses_inner"


def test_empty_preview_expires_after_assign_and_clear(site):
    store, component, _ = site
    initial = preview(store, component)
    assign(store, component)
    assign(store, component, None)
    with pytest.raises(ValueError, match="изменились"):
        targets.save_target(store.path, initial, "ses_old")
    assert not targets.target_for(store, component, **PAIR)
    assign(store, component, "ses_fresh")
    assert preview(store, component).session_id == "ses_fresh"


def test_private_exact_address(site, monkeypatch):
    store, component, ws = site
    first = preview(store, component)
    assert not first.path.parent.exists()
    path = assign(store, component)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert set(json.loads(path.read_text())) == {"scope", "session_id", "revision"}
    assert targets.trusted_target(store, component) is None
    monkeypatch.setenv("JWU_CHAT_CLIENT", "opencode")
    assert targets.trusted_target(store, component) is None
    monkeypatch.setenv("JWU_CHAT_SERVER", "profile-B")
    assert targets.trusted_target(store, component) is None
    monkeypatch.setenv("JWU_CHAT_SERVER", "profile-A")
    with local_ops.read_database(store.path) as reader:
        assert targets.trusted_target(reader, str(component)) == {**PAIR, "session_id": "ses_test"}
    assert not targets.target_for(store, component, client="else", server="profile-A")
    assert not targets.target_for(store, component.parent, **PAIR)
    other = component.parent / "two"
    (other / ".git").mkdir(parents=True)
    assert not targets.target_for(store, other, **PAIR)
    assign(store, other, "ses_other")
    extra = component.parent.parent / "extra"
    extra.mkdir()
    store.add_workspace_path(ws.id, str(extra))
    assert not targets.target_for(store, extra, **PAIR)
    assert preview(store, component).session_id == "ses_test"
    assert preview(store, other).session_id == "ses_other"


def test_invalidated_bindings(site):
    store, component, ws = site
    assign(store, component)
    store.update_workspace(ws.id, archived=True)
    assert not targets.target_for(store, component, **PAIR)
    store.update_workspace(ws.id, archived=False)
    store.remove_workspace_path(str(component.parent), ws.id)
    assert not targets.target_for(store, component, **PAIR)
    store.add_workspace_path(ws.id, str(component.parent))
    assert not targets.target_for(store, component, **PAIR)
    assign(store, component)
    store.add_workspace_path(ws.id, str(component))
    assert not targets.target_for(store, component, **PAIR)
    assign(store, component)
    component.rename(component.with_name("moved"))
    (component / ".git").mkdir(parents=True)
    assert not targets.target_for(store, component, **PAIR)


def test_recreated_workspace(site):
    store, component, ws = site
    assign(store, component)
    token = workspace_removal.preview(store, ws.id)["preview_token"]
    store.delete_workspace(ws.id, preview_token=token, user_approved=True)
    replacement = store.create_workspace(ws.slug)
    store.add_workspace_path(replacement.id, str(component.parent))
    assert not targets.target_for(store, component, **PAIR)


def test_other_installation_and_reused_directory(site, monkeypatch, tmp_path):
    store, component, ws = site
    store.add_workspace_path(ws.id, str(component))
    original = assign(store, component)
    with monkeypatch.context() as env:
        env.setenv("XDG_DATA_HOME", str(tmp_path / "elsewhere"))
        other = preview(store, component).path
        shutil.copytree(original.parent, other.parent)
        assert not targets.target_for(store, component, **PAIR)
    (component / ".git").rename(component / "old")
    (component / ".git").mkdir()
    assert not targets.target_for(store, component, **PAIR)


def test_foreign_record_and_bad_input(site):
    store, component, _ = site
    first = assign(store, component)
    second = assign(store, component.parent, "ses_another")
    shutil.copyfile(second, first)
    assert not targets.target_for(store, component, **PAIR)
    assert not targets.target_for(store, component, client="", server="profile-A")
    with pytest.raises(ValueError):
        assign(store, component, "ses_invalid\n")
    assert first.read_bytes() == second.read_bytes()


def test_replaced_database(site):
    store, component, _ = site
    assign(store, component)
    store.close()
    copy = component.parent / "copy.db"
    shutil.copyfile(store.path, copy)
    os.replace(copy, store.path)
    with local_ops.read_database(store.path) as reader:
        assert not targets.target_for(reader, component, **PAIR)


@pytest.mark.parametrize("damage", ["permissions", "link", "broken", "directory", "hardlink"])
def test_unsafe_storage_hidden_and_preserved(site, damage):
    store, component, _ = site
    path = assign(store, component)
    before = preview(store, component)
    if damage == "permissions":
        path.chmod(0o644)
    elif damage == "directory":
        path.parent.chmod(0o755)
    elif damage == "broken":
        path.write_text("{")
    elif damage == "hardlink":
        os.link(path, path.with_suffix(".copy"))
    else:
        other = path.with_suffix(".copy")
        path.rename(other)
        path.symlink_to(other)
    assert not targets.target_for(store, component, **PAIR)
    with pytest.raises((OSError, ValueError)):
        targets.save_target(store.path, before, "ses_new")
    assert "ses_new" not in path.read_text()


def test_stale_preview_and_clear(site):
    store, component, ws = site
    first = preview(store, component)
    assign(store, component)
    with pytest.raises(ValueError):
        targets.save_target(store.path, first, "ses_late")
    previous = preview(store, component)
    assign(store, component, "ses_new")
    with pytest.raises(ValueError):
        targets.save_target(store.path, previous, None)
    assert preview(store, component).session_id == "ses_new"
    assign(store, component, None)
    assert not targets.target_for(store, component, **PAIR)
    before = preview(store, component)
    store.update_workspace(ws.id, archived=True)
    with pytest.raises(ValueError):
        targets.save_target(store.path, before, "ses_late")


def test_owner_cli(site, monkeypatch):
    store, component, _ = site
    monkeypatch.setattr(main, "_WORKSPACE_ARG", None)
    app = typer.Typer()
    cli.register(app)
    args = [str(component), "--client", "opencode", "--server", "profile-A"]
    runner = CliRunner()
    change = args + ["--session", "ses_cli"]
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_agent")
    assert runner.invoke(app, change, input="y\n").exit_code != 0
    assert not preview(store, component).path.exists()
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    assert runner.invoke(app, change, input="n\n").exit_code != 0
    assert not preview(store, component).path.exists()
    result = runner.invoke(app, change, input="y\n")
    assert result.exit_code == 0, result.output
    assert "ses_cli" in runner.invoke(app, args).output
    assert runner.invoke(app, args + ["--clear"], input="y\n").exit_code == 0
    assert not targets.target_for(store, component, **PAIR)
