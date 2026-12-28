import json
import runpy
from pathlib import Path

import pytest

from jwu import opencode_install as oc
from jwu.core import doctor


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "jwu"
AUDIT = runpy.run_path(str(ROOT / "scripts" / "check_opencode_jwu.py"))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert oc.home() == tmp_path / "opencode"
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "test"))
    root = oc.home()
    assert root == tmp_path / "test"
    root.mkdir()
    return root


def test_agent_conversion():
    for source in (PACKAGE / "agents").glob("*.md"):
        original = source.read_text()
        head, body = oc.agent_text(original)[4:].split("\n---\n", 1)
        assert "mode: subagent" in head
        assert 'action: "*"\n    resource: "*"\n    effect: deny' in head
        assert all(key not in head for key in ("effect: allow", "tools:", "permission:", "model:"))
        assert "Инструменты недоступны" in body
        assert "Сбор данных выполняет инициатор" in body
        assert "доказательства и пробелы" in body
        assert body.endswith(original[4:].split("\n---\n", 1)[1].lstrip("\n"))
    with pytest.raises(ValueError):
        oc.agent_text("---\ndescription: Example\npermissions: []\n---\nBody")


def test_mcp_preserves_rules_servers_and_order():
    config = {
        "permissions": [{"action": "*", "resource": "*", "effect": "deny"}],
        "agents": {"build": {"permissions": []}},
        "plugins": ["unrelated"],
        "mcp": {"timeout": {"startup": 5000}, "servers": {"another": {"command": ["other"]}}},
    }
    text = oc.mcp_text(json.dumps(config), "/bin/jwu-mcp")
    config["mcp"]["servers"]["jwu"] = {"type": "local", "command": ["/bin/jwu-mcp"],
        "protocol": "legacy", "codemode": True, "environment": {"JWU_MCP_SHARED": "1"}}
    assert json.loads(text) == config
    compact = json.dumps(config)
    assert oc.mcp_text(compact, "/bin/jwu-mcp") == compact
    updated = oc.mcp_text(json.dumps(config), "/new/jwu-mcp")
    config["mcp"]["servers"]["jwu"]["command"] = ["/new/jwu-mcp"]
    assert json.loads(updated) == config
    config["mcp"]["servers"]["jwu"]["codemode"] = False
    with pytest.raises(ValueError, match="общий режим"):
        oc.mcp_text(json.dumps(config), "/new/jwu-mcp")


def test_existing_jsonc_only_verified_never_reformatted():
    text = "// review\n" + oc.mcp_text("", "/bin/jwu-mcp")
    assert oc.verified_jsonc(text, "/bin/jwu-mcp") == text
    for other in ("{}", text.replace('"1"', '"0"'), text.replace("/bin/jwu-mcp", "/other/jwu-mcp")):
        with pytest.raises(ValueError):
            oc.verified_jsonc(other, "/bin/jwu-mcp")


def test_migrate_existing_local_command_without_overwriting_environment():
    original = {"type":"local","command":["jwu-mcp"],"environment":{"LOCAL_SETTING":"keep"}}
    src = json.dumps({"mcp":{"servers":{"jwu":original}}})
    result = json.loads(oc.mcp_text(src,"jwu-mcp"))["mcp"]["servers"]["jwu"]
    assert result["environment"] == {"LOCAL_SETTING":"keep","JWU_MCP_SHARED":"1"}
    result["environment"]["JWU_MCP_SHARED"] = "0"
    with pytest.raises(ValueError, match="JWU_MCP_SHARED"):
        oc.mcp_text(json.dumps({"mcp":{"servers":{"jwu":result}}}),"jwu-mcp")


@pytest.mark.parametrize("text", [
    "[]", "{/* jsonc */}", '{"permissions":[],"permissions":[]}', '{"mcp":null}',
    '{"mcp":{"jwu":{}}}', '{"mcp":{"servers":[]}}', '{"mcpServers":{}}',
])
def test_refuse_ambiguous_json(text):
    with pytest.raises(ValueError):
        oc.mcp_text(text, "/bin/jwu-mcp")


@pytest.mark.parametrize("servers", [
    {"other": {"command": ["/opt/bin/jwu-mcp"]}},
    {"other": {"command": ["python", "-m", "jwu.mcp_server"]}},
    {"other": {"command": ["sh", "-c", "exec /bin/jwu-mcp"]}},
    {"other": {"command": ["python", "/test/readonly314.py"]}},
    {"jwulive": {}},
    {"jwu": {"type": "remote", "url": "https://example.org"}},
    {"jwu": {"type": "local", "command": ["jwu-mcp"], "disabled": True}},
    {"jwu": {"type": "local", "command": ["jwu-mcp", "--extra"]}},
    {"jwu": {"type": "local", "command": ["jwu-mcp"], "environment": {"TEST": "1"}}},
])
def test_refuse_alias_or_unsafe_replacement(servers):
    with pytest.raises(ValueError):
        oc.mcp_text(json.dumps({"mcp": {"servers": servers}}), "/bin/jwu-mcp")


def test_doctor_separates_opencode(home):
    binary = home / "jwu-mcp"
    binary.touch(mode=0o700)
    path = home / "opencode.json"
    path.write_text(oc.mcp_text("", str(binary)))
    checks = {c.name: c.status for c in doctor.check_opencode()}
    assert checks == {"MCP в OpenCode": "ok", "Скиллы в OpenCode": "warn", "Субагенты в OpenCode": "warn"}
    path.write_text('{"mcp":{"servers":{"jwulive":{}}}}')
    assert doctor.check_opencode()[0].status == "fail"
    path.with_suffix(".jsonc").write_text("// untouched")
    assert doctor.check_opencode()[0].status == "warn"


def test_build_migration_and_obsolete_plugin():
    sources = [("skill jwu-session-init",
                (PACKAGE / "skill_bundles/opencode/jwu-session-init/SKILL.md").read_text())]
    rules = [{"action": "jwu_*", "resource": "*", "effect": "deny"}]
    agents = [{"id": "build", "permissions": rules}]
    assert AUDIT["build_errors"](agents, sources)
    rules.append({"action": "jwu_jwu_plan_progress", "resource": "*", "effect": "allow"})
    assert not AUDIT["build_errors"](agents, sources)
    assert AUDIT["build_errors"](agents, [])
    docs = [json.loads(oc.mcp_text("", "/bin/jwu-mcp"))]
    servers = [{"name": "jwu", "status": {"status": "connected"}}]
    assert not AUDIT["check"](docs, servers, sources, {}, {})
    docs[0]["policies"] = [{"action":"experimental.tool.auto","effect":"allow",
                            "resource":"shell:jwu -W work job reconcile *"},
                           {"action":"tool.use","effect":"deny","resource":"jwu_*:*"}]
    errors = AUDIT["check"](docs, servers, sources+[("skill jwu-todo","numbers and keys")], {}, {})
    assert any("reconcile" in error for error in errors)
    assert "tool.use denies jwu_plan_progress" in errors
    assert any("selection contract" in error for error in errors)
    del docs[0]["policies"]
    sources.append(("plugin.js", "tools: { plan_progress: tool({}) }"))
    assert "obsolete" in AUDIT["check"](docs, servers, sources, {}, {})[0]
