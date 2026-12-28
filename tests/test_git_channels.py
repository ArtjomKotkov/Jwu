import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import gitpolicy as gp
from jwu.core.store import Store
from jwu.web.server import Dashboard


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "channels.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.delenv("JWU_WORKSPACE", raising=False)
    with Store(path) as store:
        store.use_workspace(store.get_workspace_by_slug("work").id)
        store.create_workspace("second")
        config = gp.default_policy()
        config.grant_via = ["telegram", "cli"]
        gp.save(store, config)
        yield store


def test_owner_selects_channels_and_preserves_other_rules(db, monkeypatch):
    runner = CliRunner()
    cmd = ["-W", "work", "git", "channels"]
    args = cmd + ["--set", "cli,dashboard"]
    initial = gp.load(db)
    assert "telegram, cli" in runner.invoke(cli.app, cmd).output
    assert runner.invoke(cli.app, args, input="y\n").exit_code != 0
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    assert runner.invoke(cli.app, args[2:], input="y\n").exit_code != 0
    assert runner.invoke(cli.app, args, input="n\n").exit_code != 0
    assert initial == gp.load(db)
    result = runner.invoke(cli.app, args, input="y\n")
    assert result.exit_code == 0, result.output
    initial.grant_via = ["cli", "dashboard"]
    assert initial == gp.load(db)
    assert gp.audit_log(db)[0]["decision"] == "policy:channels"


def test_bulk_add_rechecks_selection_and_keeps_routes(db, monkeypatch):
    archived = db.create_workspace("archived")
    db.update_workspace(archived.id, archived=True)
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    original = gp.load(db)
    cmd = ["git", "channels", "--all-active", "--add", "cli,dashboard"]
    runner = CliRunner()
    with monkeypatch.context() as patch:
        def change(*args, **kwargs):
            db.create_workspace("third")
            return True
        patch.setattr(cli.typer, "confirm", change)
        assert runner.invoke(cli.app, cmd).exit_code != 0
    assert gp.load(db) == original
    result = runner.invoke(cli.app, cmd, input="y\n")
    assert result.exit_code == 0 and "archived" not in result.output, result.output
    assert gp.load(db).grant_via == ["telegram", "cli", "dashboard"]
    assert gp.load(db, db.get_workspace_by_slug("third").id).grant_via == ["cli", "dashboard"]
    assert not gp.has_policy(db, archived.id)


def test_bulk_add_is_atomic_for_unconfigured_workspaces(db, monkeypatch):
    monkeypatch.setattr(cli, "_owner_terminal", lambda: True)
    db.create_workspace("third")
    db.set_workspace_settings(db.workspace_id, {"telegram.chat_id": "42"})
    db.set_workspace_secret(db.workspace_id, "telegram.token", "123:fake")
    original = gp.edit_channels_locked
    def fail_last(store, *args, **kwargs):
        if store.workspace_id == db.get_workspace_by_slug("third").id:
            raise gp.PolicyError("changed")
        original(store, *args, **kwargs)
    monkeypatch.setattr(gp, "edit_channels_locked", fail_last)
    result = CliRunner().invoke(cli.app, ["git", "channels", "--all-active", "--add", "telegram,dashboard"],
                                input="y\n")
    assert result.exit_code != 0 and "changed" in result.output
    assert gp.load(db).grant_via == ["telegram", "cli"]
    assert not gp.has_policy(db, db.get_workspace_by_slug("second").id)
    from jwu.core import gitgrant
    db.use_workspace(db.get_workspace_by_slug("second").id)
    assert not db.get_workspace_meta(gitgrant.ROUTE_KEY)


def test_channel_editor_needs_owner_preview_of_this_workspace(db):
    req = gp.request_grant(db, op="tag", remote="atlas/api", branch="topic", head="abc", detail="v1")
    page = {"page": "policies", "ws": "work"}
    with Dashboard(db.path, ["work", "second"], True, rpc_only=True, policy_editor=True) as app:
        preview = app.dispatch("view", page)["data"]
        payload = dict(target="channels", before=preview["channels"], after=["dashboard", "cli"],
                       snapshot=preview["channelEditor"])
        def decide(slug="work", **changes):
            return app.dispatch("policy", dict(ws=slug, payload={**payload, **changes}))
        with pytest.raises(ValueError):
            decide(snapshot=preview["editor"])
        with pytest.raises(ValueError):
            decide("second")
        for invalid in [[], ["telegram"], ["cli", "cli"], ["cli", "bot"], "cli", [True], [{}]]:
            with pytest.raises(ValueError):
                decide(after=invalid)
        assert decide()["channels"] == ["dashboard", "cli"]
        assert gp.grant_status(db, req["id"])["status"] == "pending"
        with pytest.raises(ValueError):
            decide(after=["cli"])
    for admin, rpc, editor in [(True, False, True), (False, True, True), (True, True, False)]:
        with Dashboard(db.path, ["work"], admin, rpc_only=rpc, policy_editor=editor) as server:
            assert not server.dispatch("view", page)["data"]["channelEditor"]
            with pytest.raises((PermissionError, ValueError)):
                server.dispatch("policy", dict(ws="work", payload=payload))
