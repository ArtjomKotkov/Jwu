import json
import os
import shutil
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from jwu import dashboard_install
from jwu.install_files import Installation


DASHBOARD = Path(__file__).resolve().parents[1] / "dashboard"


def test_dashboard_is_opt_in_staged_and_repeatable(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    plan = Installation()
    root = Path("client config")
    bridge = dashboard_install.plan_dashboard(plan, root)
    assert bridge == tmp_path / root / "jwu-dashboard/bridge"
    assert bridge.as_uri().endswith("/client%20config/jwu-dashboard/bridge")
    notices = "\n".join(plan.notices)
    assert "@opencode/plugin" in notices and "jwu-dashboard.zip" in notices
    assert "jwu web --opencode --allow" in notices and "--admin" not in notices
    assert not root.exists()
    assert plan.apply() is None
    assert {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()} == {
        "jwu-dashboard/bridge/bridge.mjs", "jwu-dashboard/bridge/launch.mjs",
        "jwu-dashboard/bridge/package.json", "jwu-dashboard/agent.py",
        "jwu-dashboard/README.md", "jwu-dashboard/jwu-dashboard.zip",
    }
    package = json.loads((bridge / "package.json").read_bytes())
    assert package["dependencies"] == {"@opencode/plugin": "2.6.7"}
    assert package["exports"] == {".": "./bridge.mjs"}
    assert "scripts" not in package
    for name in ("bridge.mjs", "launch.mjs"):
        assert (bridge / name).read_bytes() == (DASHBOARD / "opencode" / name).read_bytes()
    with ZipFile(bridge.parent / "jwu-dashboard.zip") as archive:
        assert sorted(archive.namelist()) == [
            "jwu-dashboard/init.js", "jwu-dashboard/panel.js", "jwu-dashboard/plugin.toml",
        ]
        panel = archive.read("jwu-dashboard/panel.js").decode()
        assert panel.startswith("module.exports = ")
        html = json.loads(panel.removeprefix("module.exports = "))
        assert "script-src 'sha256-" in html
        assert '<script type="module"' not in html and '<link rel="stylesheet"' not in html
        assert "modules['main.js']" in html
    again = Installation()
    assert dashboard_install.plan_dashboard(again, root) == bridge
    assert not again.changes()


def test_bridge_replacement_needs_confirmation_and_backup(tmp_path):
    bridge = tmp_path / "jwu-dashboard/bridge"
    bridge.mkdir(parents=True)
    old = bridge / "bridge.mjs"
    old.write_bytes(b"custom")
    plan = Installation()
    dashboard_install.plan_dashboard(plan, tmp_path)
    with pytest.raises(ValueError, match="подтверждение"):
        plan.apply()
    assert old.read_bytes() == b"custom"
    assert not (bridge.parent / "jwu-dashboard.zip").exists()
    backup = plan.apply(confirmed=True)
    record = next(r for r in json.loads((backup / "manifest.json").read_bytes()) if r["path"] == str(old))
    assert (backup / record["file"]).read_bytes() == b"custom"
    assert old.read_bytes() == (DASHBOARD / "opencode/bridge.mjs").read_bytes()


def test_dashboard_rejects_symlink_in_destination(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (tmp_path / "jwu-dashboard").symlink_to(outside)
    with pytest.raises(ValueError, match="ссылок|Ссылка"):
        dashboard_install.plan_dashboard(Installation(), tmp_path)
    assert not list(outside.iterdir())


def test_incomplete_wheel_does_not_pick_up_checkout_assets(tmp_path, monkeypatch):
    site = tmp_path / "site-packages"
    monkeypatch.setattr(dashboard_install, "__file__", str(site / "jwu/dashboard_install.py"))
    shutil.copytree(DASHBOARD / "opencode", site / "dashboard/opencode",
                    ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
    plan = Installation()
    with pytest.raises(FileNotFoundError, match="main.js"):
        dashboard_install.plan_dashboard(plan, tmp_path / "config")
    assert not plan.files


@pytest.mark.skipif(not shutil.which("npm"), reason="Node.js/npm нужны только для сверки сборок")
def test_desktop_zip_matches_npm_build(tmp_path):
    # build.js replaces dist/. Never run it on the developer's checkout.
    build = tmp_path / "build"
    for folder in ("scripts", "src", "opencode"):
        shutil.copytree(DASHBOARD / folder, build / folder,
                        ignore=shutil.ignore_patterns("node_modules", "__pycache__"))
    shutil.copyfile(DASHBOARD / "package.json", build / "package.json")
    subprocess.run(
        ["npm", "run", "build"], cwd=build, check=True, timeout=60,
        env={"PATH": os.environ["PATH"], "HOME": str(tmp_path),
             "npm_config_offline": "true", "npm_config_update_notifier": "false",
             "npm_config_globalconfig": str(tmp_path / "npmrc")},
    )
    plan = Installation()
    bridge = dashboard_install.plan_dashboard(plan, tmp_path / "config")
    plan.apply()
    with ZipFile(bridge.parent / "jwu-dashboard.zip") as archive:
        for name in ("plugin.toml", "init.js", "panel.js"):
            assert archive.read(f"jwu-dashboard/{name}") == (build / "dist/opencode" / name).read_bytes()
