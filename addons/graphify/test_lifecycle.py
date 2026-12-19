"""Opt-in integration test: use a staged package and a fresh XDG_DATA_HOME."""

import os
import subprocess

import pytest

from jwu_graphify import doctor, index, lifecycle


@pytest.mark.parametrize("name", ["graphify", "ponytail"])
def test_cycle(tmp_path, monkeypatch, name):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    root = index.home()
    root.mkdir(parents=True)
    sentinel = root / "user.json"
    sentinel.write_text("unchanged")
    dest = lifecycle.directory(name)
    dest.mkdir()
    old = dest / "previous"
    old.write_text("original")

    def fail(*args):
        raise OSError("unavailable")

    with monkeypatch.context() as m:
        m.setattr(lifecycle, "install", fail)
        with pytest.raises(OSError):
            lifecycle.manage(name, "update")
    assert old.read_text() == "original"
    assert not lifecycle.manage(name, "disable")["enabled"]
    assert lifecycle.manage(name, "remove")["version"] == "missing"
    assert not dest.exists()
    assert not lifecycle.manage(name, "rollback")["enabled"]
    assert old.read_text() == "original" and sentinel.read_text() == "unchanged"
    with pytest.raises(ValueError):
        lifecycle.manage(name, "enable")


@pytest.mark.skipif(
    os.getenv("JWU_TEST_INSTALL") != "1", reason="downloads official dependencies"
)
def test_installed_cycle(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    root = index.home()
    root.mkdir(parents=True)
    sentinel = root / "settings.json"
    sentinel.write_text("preserve")
    for name in ("graphify", "ponytail"):
        assert lifecycle.manage(name, "install")["compatible"]
        assert not lifecycle.manage(name, "disable")["enabled"]
        dest = lifecycle.directory(name)
        old = dest.stat().st_ino
        assert not lifecycle.manage(name, "update")["enabled"]
        assert dest.stat().st_ino != old
        assert lifecycle.manage(name, "rollback")["compatible"]
        assert dest.stat().st_ino == old
        assert lifecycle.manage(name, "enable")["enabled"]
        assert lifecycle.manage(name, "remove")["version"] == "missing"
        if name == "ponytail":
            assert (dest / "index.js").is_file() and (dest / ".adapter-only").exists()
            assert not (dest / "node_modules").exists()
        assert lifecycle.manage(name, "rollback")["compatible"]
        assert sentinel.read_text() == "preserve"
    subprocess.run(["node", "check.mjs"], cwd=root / "opencode", check=True)
    subprocess.run(
        [index.python(), "-IB", "-c", "import graphify, tree_sitter"], check=True
    )
    assert [row[1] for row in doctor(None, None)] == ["ok", "ok"]
