import copy
import runpy
from pathlib import Path

import pytest

audit = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts/check_opencode_jwu.py"))


@pytest.fixture
def setup():
    documents = [{
        "mcp": {"servers": {"jwu": {"command": ["/venv/bin/jwu-mcp"], "protocol":"legacy",
                                     "codemode":True, "environment":{"JWU_MCP_SHARED":"1"}}}},
        "policies": [{"action": "experimental.tool.auto", "resource": "jwu_jwu_comment:*", "effect": "deny"}],
    }]
    servers = [{"name": "jwu", "status": {"status": "connected"}}]
    agents = [{"id": "build", "permissions": [{"action": "jwu_*", "resource": "*", "effect": "deny"}]}]
    approved = audit["permissions"](documents, agents, [])
    return documents, servers, agents, approved


@pytest.mark.parametrize("violation, diagnostic", [
    ("none", ""),
    ("duplicate", "exactly one configured"),
    ("legacy", "legacy namespace"),
    ("extra grant", "effective agent permissions"),
    ("weaker gate", "managed policies"),
    ("saved approval", "saved project approvals"),
])
def test_installation_audit(setup, violation, diagnostic):
    original, servers, agents, approved = setup
    documents = copy.deepcopy(original)
    sources = []
    saved = []
    if violation == "duplicate":
        documents[0]["mcp"]["servers"]["another-name"] = {"command": ["/venv/bin/jwu-mcp"]}
    elif violation == "legacy":
        sources = [("skill", "Use tools.jwulive.jwu_todo() or jwulive_jwu_todo.")]
    elif violation == "extra grant":
        agents[0]["permissions"].append({"action": "jwu_jwu_query", "resource": "*", "effect": "allow"})
    elif violation == "weaker gate":
        documents[0]["policies"][0]["effect"] = "allow"
    elif violation == "saved approval":
        saved = [{"action": "jwu_jwu_comment", "resource": "*", "effect": "allow"}]
    errors = audit["check"](documents, servers, sources, audit["permissions"](documents, agents, saved), approved)
    if diagnostic:
        assert len(errors) == 1 and diagnostic in errors[0]
    else:
        assert errors == []
