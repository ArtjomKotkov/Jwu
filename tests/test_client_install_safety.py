import json
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jwu import skills_install as si
from jwu.cli.main import app


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("jwu.core.addons.active", lambda: [])
    return tmp_path


def invoke(*args, reply=""):
    return CliRunner().invoke(app, ["install", *args], input=reply)


def test_requires_client_and_preview_never_writes(home):
    assert invoke().exit_code != 0
    assert invoke("--for", "cursor", "--preview").exit_code == 0
    assert not (home / ".cursor").exists() and not (home / ".claude").exists()


def test_invalid_config_prevents_early_writes(home):
    cfg = si.cursor_mcp_path()
    cfg.parent.mkdir()
    cfg.write_text("{invalid")
    assert invoke("--for", "cursor").exit_code != 0
    assert list(cfg.parent.iterdir()) == [cfg]


def test_replace_only_after_one_answer_with_verified_backup(home):
    files = [si.cursor_skills_dest() / "jwu-todo/SKILL.md",
             si.cursor_agents_dest() / "voice-writer-sample.md", si.cursor_mcp_path()]
    originals = [b"personal skill", b"personal agent", b'{"mcpServers":{"jwu":{"command":"old"},"other":{}}}']
    for path, old in zip(files, originals):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(old)
    custom = files[0].with_name("local.txt")
    custom.write_bytes(b"keep")
    for answer in ("", "n\n"):
        assert invoke("--for", "cursor", reply=answer).exit_code != 0
        assert [p.read_bytes() for p in files] == originals
        assert not (si.cursor_skills_dest() / "jwu-update").exists()
    result = invoke("--for", "cursor", reply="y\n")
    assert not result.exit_code, result.output
    assert all(path.read_bytes() != old for path, old in zip(files, originals))
    assert custom.read_bytes() == b"keep"
    assert "other" in json.loads(files[-1].read_bytes())["mcpServers"]
    manifest, = (home / "data/jwu/backups").glob("install-*/manifest.json")
    assert manifest.stat().st_mode & 0o077 == 0
    assert set(originals) <= {p.read_bytes() for p in manifest.parent.iterdir()}
    assert invoke("--for", "cursor").exit_code == 0


def test_retired_requires_separate_approval(home):
    old = si.cursor_skills_dest() / "jwu-queue/SKILL.md"
    old.parent.mkdir(parents=True)
    old.write_text("legacy")
    extra = old.with_name("keep.md")
    extra.write_text("mine")
    assert not invoke("--for", "cursor", "--skip-mcp").exit_code
    assert old.exists()
    assert not invoke("--for", "cursor", "--skip-mcp", "--remove-retired", reply="y\n").exit_code
    assert not old.exists() and extra.read_text() == "mine"


def test_refuse_symlink_and_interrupted_install(home, monkeypatch):
    target = si.cursor_skills_dest() / "jwu-todo/SKILL.md"
    target.parent.mkdir(parents=True)
    real = home / "real"
    real.write_bytes(b"unrelated")
    target.symlink_to(real)
    assert invoke("--for", "cursor", reply="y\n").exit_code != 0
    assert real.read_bytes() == b"unrelated"
    target.unlink()
    target.write_bytes(b"previous")
    from jwu import install_files
    publish = install_files.publish

    def fail(path, *args, **kwargs):
        if path == si.cursor_mcp_path():
            raise OSError("full")
        return publish(path, *args, **kwargs)

    monkeypatch.setattr(install_files, "publish", fail)
    assert invoke("--for", "cursor", reply="y\n").exit_code != 0
    assert target.read_bytes() == b"previous"
    assert not (si.cursor_skills_dest() / "jwu-update/SKILL.md").exists()


def test_changed_after_preview_stops_whole_install(home, monkeypatch):
    target = si.cursor_agents_dest() / "voice-writer-sample.md"
    target.parent.mkdir(parents=True)
    target.write_text("old")
    def confirm(*a, **kw):
        target.write_text("later")
        return True
    monkeypatch.setattr("typer.confirm", confirm)
    assert invoke("--for", "cursor").exit_code != 0
    assert target.read_text() == "later"
    assert not si.cursor_skills_dest().exists()


def test_backup_failure_aborts_before_client_writes(home, monkeypatch):
    from jwu import install_files
    path = si.cursor_agents_dest() / "voice-writer-sample.md"
    path.parent.mkdir(parents=True)
    path.write_text("original")
    publish = install_files.publish

    def corrupt(dest, *args, **kwargs):
        publish(dest, *args, **kwargs)
        if dest.name.isdecimal():
            dest.write_text("damaged")

    monkeypatch.setattr(install_files, "publish", corrupt)
    result = invoke("--for", "cursor", reply="y\n")
    assert result.exit_code and "проверить копию" in result.output
    assert path.read_text() == "original" and not si.cursor_skills_dest().exists()


def test_addon_collision_aborts_and_broken_addon_is_reported(home, monkeypatch):
    from jwu.core import addons
    root = home / "addon"
    folder = root / "JWU-TODO"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("foreign")
    addon = addons.Addon("custom", module=SimpleNamespace(skills_dir=lambda: root))
    monkeypatch.setattr(addons, "active", lambda: [addon] if addon.active else [])
    monkeypatch.setattr(addons, "load", lambda: [addon])
    assert "Пересекаются" in invoke("--for", "cursor").output
    addon.state = addons.BROKEN
    assert not si.cursor_skills_dest().exists()
    assert "Пропущен аддон custom" in invoke("--for", "cursor", "--preview").output


def test_concurrent_addition_is_not_overwritten(home, monkeypatch):
    from jwu import install_files
    target = si.cursor_mcp_path()
    publish = install_files.publish

    def compete(path, *args, **kwargs):
        if path == target:
            path.write_text("new")
        publish(path, *args, **kwargs)

    monkeypatch.setattr(install_files, "publish", compete)
    assert invoke("--for", "cursor").exit_code != 0
    assert target.read_text() == "new"
    assert not list(si.cursor_skills_dest().glob("*/SKILL.md"))


def test_ambiguous_json_prevents_changes(home):
    cfg = si.cursor_mcp_path()
    cfg.parent.mkdir()
    cfg.write_text('{"mcpServers": {}, "mcpServers": {}}')
    assert invoke("--for", "cursor", reply="y\n").exit_code != 0
    assert list(cfg.parent.iterdir()) == [cfg]


@pytest.mark.parametrize("client,config,text", [
    ("cursor", si.cursor_mcp_path, '{"mcpServers":{"alias":{"command":"/bin/jwu-mcp"}}}'),
    ("codex", si.codex_config_path, '[mcp_servers.alias]\ncommand="python"\nargs=["-m","jwu.mcp_server"]'),
])
def test_second_registration_is_rejected(home, client, config, text):
    cfg = config()
    cfg.parent.mkdir()
    cfg.write_text(text)
    result = invoke("--for", client, reply="y\n")
    assert result.exit_code and "другая регистрация" in result.output
    assert cfg.read_text() == text and list(cfg.parent.iterdir()) == [cfg]
