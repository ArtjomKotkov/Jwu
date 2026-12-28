"""jwu update: версии, проверка релиза, план и прогон обновления, предложение в боте."""

import json
from datetime import date

import httpx
import pytest
import respx
from typer.testing import CliRunner

from jwu.cli.main import app
from jwu.core import update as upd
from jwu.core.store import Store

API = "https://api.github.com/repos/example/jwu/releases/latest"


def test_version_order():
    order = ["2.14.2", "2.15.0", "3.0.0.dev1", "3.0.0.dev2", "3.0.0rc1", "3.0.0", "3.0.1", "v3.1"]
    assert sorted(reversed(order), key=upd.version_key) == order
    assert upd.is_newer("3.0.0", "3.0.0.dev7") and not upd.is_newer("2.15.0", "3.0.0.dev1")


@respx.mock
def test_check_compares_with_latest_release(monkeypatch):
    monkeypatch.setenv("JWU_UPDATE_REPO", "example/jwu")
    respx.get(API).mock(return_value=httpx.Response(200, json={
        "tag_name": "v3.0.0", "html_url": "https://github.com/x/r", "body": "- новое"}))
    info = upd.check(current="2.15.0")
    assert info["newer"] and info["latest"] == "3.0.0" and info["tag"] == "v3.0.0" and info["notes"] == "- новое"
    assert not upd.check(current="3.0.0")["newer"]


def _pipx_json(source, injected=(), editable=False):
    return json.dumps({"venvs": {"jwu": {"metadata": {
        "main_package": {"package_or_url": source, "pip_args": ["-e"] if editable else []},
        "injected_packages": {n: {"package_or_url": src, "pip_args": ["--editable"] if ed else []}
                              for n, src, ed in injected}}}}})


def test_plan_from_release_reinjects_addons_and_keeps_daemon_interval(tmp_path, monkeypatch):
    monkeypatch.setenv("JWU_UPDATE_REPO", "example/jwu")
    calls = []
    addon_dir = tmp_path / "addons"
    addon_dir.mkdir()

    def runner(cmd):
        calls.append(cmd)
        if cmd[:2] == ["pipx", "list"]:
            return 0, _pipx_json("jwu", [("my-addons", str(addon_dir), True)])
        return 0, ""

    monkeypatch.setattr(upd, "daemon_interval", lambda: 600)
    inst = upd.current_install(runner)
    assert not inst.from_folder and inst.injected[0]["editable"]
    rel = upd.Release("3.0.0", "v3.0.0")
    steps = upd.plan(rel, inst)
    assert steps[0] == ["pipx", "install", "--force", "git+https://github.com/example/jwu.git@v3.0.0"]
    assert steps[1] == ["pipx", "inject", "--force", "jwu", "-e", str(addon_dir)]
    assert len(steps) == 3 and steps[2][1:] == ["daemon", "install", "--interval", "600"]
    messages = []
    res = upd.run(rel, runner=runner, log=messages.append, inst=inst)
    assert calls[1:-1] == steps and res["steps"] == len(steps)
    assert "jwu install --for <клиент>" in messages[-1]
    assert "claude, cursor, codex, opencode, both (claude + cursor) или all (все четыре)" in messages[-1]
    assert res["ok"] and res["addons"] == ["my-addons"] and calls[-1][1:] == ["--help"]


def test_plan_from_folder_and_stops_on_failed_step(tmp_path, monkeypatch):
    monkeypatch.setattr(upd, "daemon_interval", lambda: None)
    inst = upd.Install(source=str(tmp_path))
    assert upd.plan(None, inst)[0] == ["pipx", "install", "--force", str(tmp_path)]
    assert len(upd.plan(None, inst)) == 1                      # демона нет — не ставим

    def runner(cmd):
        return (1, "boom") if cmd[:2] == ["pipx", "install"] else (0, "")

    with pytest.raises(upd.UpdateError, match="boom"):
        upd.run(None, runner=runner, log=lambda m: None, inst=inst)


def test_failed_addon_stops_before_next_addon_daemon_and_help(tmp_path, monkeypatch):
    monkeypatch.setattr(upd, "daemon_interval", lambda: 600)
    inst = upd.Install(str(tmp_path), [{"name": name, "source": name, "editable": False}
                                      for name in ("first", "second")])
    calls = []

    def runner(cmd):
        calls.append(cmd)
        return (1, "broken addon") if cmd[:2] == ["pipx", "inject"] else (0, "")

    with pytest.raises(upd.UpdateError, match="broken addon"):
        upd.run(None, runner=runner, inst=inst)
    assert calls == [["pipx", "install", "--force", str(tmp_path)],
                     ["pipx", "inject", "--force", "jwu", "first"]]


def test_daemon_interval_read_from_plist(tmp_path, monkeypatch):
    from jwu.core import daemon

    plist = tmp_path / "x.plist"
    plist.write_text(daemon.render_plist("/bin/jwu", 777))
    monkeypatch.setattr(daemon, "is_macos", lambda: True)
    monkeypatch.setattr(daemon, "plist_path", lambda: plist)
    assert upd.daemon_interval() == 777
    plist.unlink()
    assert upd.daemon_interval() is None


@respx.mock
def test_offer_once_a_day_once_per_version_and_snooze(tmp_path, monkeypatch):
    monkeypatch.setenv("JWU_UPDATE_REPO", "example/jwu")
    monkeypatch.setattr(upd, "current_install", lambda: upd.Install("git+https://github.com/example/jwu.git@v1"))
    route = respx.get(API).mock(return_value=httpx.Response(200, json={"tag_name": "v9.0.0"}))
    store = Store(tmp_path / "s.db")
    d1, d2 = date(2026, 11, 1), date(2026, 11, 2)
    assert upd.due_offer(store, today=d1)["latest"] == "9.0.0"
    assert upd.due_offer(store, today=d1) is None and route.call_count == 1    # раз в день
    assert upd.due_offer(store, today=d2) is None                              # про 9.0.0 уже сказали
    upd.snooze(store, today=d2)
    assert upd.due_offer(store, today=date(2026, 11, 4)) is None               # отложено на 3 дня
    assert upd.due_offer(store, today=date(2026, 11, 5))["latest"] == "9.0.0"  # срок вышел — снова
    assert "9.0.0" in upd.offer_text({"latest": "9.0.0", "current": "1.0", "notes": "", "url": ""})
    store.close()


def test_bot_buttons_snooze_and_start(tmp_path, monkeypatch):
    store = Store(tmp_path / "s.db")
    text, _ = upd.handle_callback(store, "upd:snooze")
    assert "напомню" in text and store.get_meta(upd.SNOOZE_META)
    monkeypatch.setattr(upd, "start_detached", lambda **kw: 4242)
    text, _ = upd.handle_callback(store, "upd:go")
    assert "4242" in text
    for message in (text, upd.offer_text({"latest": "2", "current": "1"})):
        assert "jwu install --for &lt;клиент&gt;" in message
    store.close()


@pytest.mark.parametrize("value", ["", "  ", "../repo", "https://github.com/example/jwu"])
def test_release_requires_explicit_repo(monkeypatch, value):
    monkeypatch.setenv("JWU_UPDATE_REPO", value)
    with pytest.raises(upd.UpdateError, match="JWU_UPDATE_REPO"):
        upd.latest_release(client=object())
    with pytest.raises(upd.UpdateError, match="JWU_UPDATE_REPO"):
        upd.plan(upd.Release("1", "v1"), upd.Install("jwu"))


def test_no_default_source(monkeypatch):
    monkeypatch.delenv("JWU_UPDATE_REPO", raising=False)
    assert upd.due_offer(None) is None
    monkeypatch.setattr(upd, "current_install", lambda: upd.Install("jwu"))
    monkeypatch.setattr(upd, "check", lambda: pytest.fail("unexpected release check"))
    for flag in ("--check", "--force"):
        result = CliRunner().invoke(app, ["update", flag])
        assert result.exit_code == 1 and "JWU_UPDATE_REPO" in result.output


@pytest.mark.parametrize("as_uri", [False, True])
def test_local_cli_keeps_editable_and_skips_release(tmp_path, monkeypatch, as_uri):
    folder = tmp_path / "local source"
    folder.mkdir()
    source = folder.as_uri() if as_uri else str(folder)
    inst = upd.current_install(lambda cmd: (0, _pipx_json(source, editable=True)))
    monkeypatch.setenv("JWU_UPDATE_REPO", "example/jwu")
    monkeypatch.setattr(upd, "current_install", lambda: inst)
    monkeypatch.setattr(upd, "check", lambda *a: pytest.fail("unexpected release check"))
    monkeypatch.setattr(upd, "daemon_interval", lambda: None)
    calls = []

    def run(target, *, inst, log):
        assert target is None
        calls.extend(upd.plan(target, inst))
        return {"from": "1"}

    monkeypatch.setattr(upd, "run", run)
    result = CliRunner().invoke(app, ["update", "--check", "--json"])
    assert result.exit_code == 0 and json.loads(result.stdout)["checked"] is False
    assert not calls
    assert CliRunner().invoke(app, ["update", "--yes"]).exit_code == 0
    assert calls == [["pipx", "install", "--force", "-e", str(folder)]]
    store = Store(tmp_path / "local.db")
    assert upd.due_offer(store) is None
    store.close()


def test_no_fallback_to_another_source(tmp_path, monkeypatch):
    monkeypatch.setenv("JWU_UPDATE_REPO", "example/jwu")
    monkeypatch.setattr(upd, "check", lambda: pytest.fail("unexpected release check"))
    for source in (str(tmp_path / "missing"), "git+https://github.com/other/jwu.git", ""):
        inst = upd.Install(source)
        monkeypatch.setattr(upd, "current_install", lambda: inst)
        result = CliRunner().invoke(app, ["update", "--yes", "--force"])
        assert result.exit_code == 1
        with pytest.raises(upd.UpdateError):
            upd.plan(upd.Release("1", "v1"), inst)
