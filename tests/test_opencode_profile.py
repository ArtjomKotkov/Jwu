import hashlib
import json
from zipfile import ZipFile

import pytest
from typer.testing import CliRunner

from jwu import mcp_server, opencode_install as oc, opencode_profile as profile, skills_install as si
from jwu.cli.main import app
from jwu.core import codemode, doctor


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr("jwu.core.addons.active", lambda: [])
    binary = tmp_path / "jwu-mcp"
    binary.touch(mode=0o700)
    monkeypatch.setattr(si, "mcp_command", lambda: str(binary))
    return oc.home()


def install(**kwargs):
    plan, _ = si.prepare("opencode", **kwargs)
    plan.apply(confirmed=True)
    return plan


def test_public_profile_and_role_boundaries(root):
    plan, _ = si.prepare("opencode")
    assert not root.exists()
    plan.apply(confirmed=True)
    data = json.loads((root / "opencode.json").read_text())
    assert data["instructions"] == [str(root / "jwu-rules.md")]
    assert len(list((root / "skills").glob("*/SKILL.md"))) == 32
    assert len(list((root / "agents").glob("*.md"))) == 10
    assert all(c.status == "ok" for c in doctor.check_opencode())
    assert not (root / "plugins").exists() and not data.get("plugins")
    assert list(data["mcp"]["servers"]) == ["jwu"]
    entry = data["mcp"]["servers"]["jwu"]
    assert entry["cwd"] == str(root) and oc.shared(entry)
    assert "JWU_LOCAL_PLAN_PROGRESS" not in entry["environment"]
    query = entry["environment"]["JWU_QUERY_TOOLS"].split(",")
    assert len(query) == 32 and set(query) <= {m.tool for m in codemode.API}
    assert all(hasattr(mcp_server, tool) for tool in profile.READS | profile.BUILD)
    assert not profile.READS.intersection(profile.BUILD)
    assert data["permissions"][0]["effect"] == "ask"
    assert all(rule["effect"] == "deny" for rule in data["policies"])
    for tool in ("jwu_git_push", "jwu_pr_review", "jwu_comment", "jwu_git_commit", "jwu_worklog",
                 "jwu_attachments", "jwu_job_handoff", "jwu_review_queue", "jwu_rule_add", "jwu_rule_edit",
                 "jwu_workspace_provider", "jwu_workspace_add_path", "jwu_workspace_remove_path", "jwu_review_fate"):
        assert tool not in profile.READS | profile.BUILD
    assert "jwu_closed_cleanup_step" in profile.BUILD
    assert not si.prepare("opencode")[0].changes()


def test_core_only_does_not_discover_or_modify_private_extensions(root, monkeypatch):
    for name in ("load", "active"):
        monkeypatch.setattr("jwu.core.addons." + name, lambda: pytest.fail("addon discovery"))
    local = [root / "agents/site-only.md", root / "skills/site-only/SKILL.md",
             root / "skills/jwu-queue/SKILL.md", root / "skills/jwu-todo/references/site.md"]
    for file in local:
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("Synthetic extension")
    result = CliRunner().invoke(app, ["install", "--for", "opencode", "--core-only", "--skip-mcp"])
    assert result.exit_code == 0, result.output
    assert all(f.read_text() == "Synthetic extension" for f in local)
    assert not (root / "opencode.json").exists()
    manifest = json.loads((root / profile.MANIFEST).read_text())
    assert all(f.relative_to(root).as_posix() not in manifest for f in local)
    assert not si.prepare("opencode", core_only=True, skip_mcp=True)[0].changes()


def test_all_public_agents_have_a_calling_skill(root):
    install(core_only=True)
    expected = {
        "jenkins-build-analyst": "jwu-build-failure",
        "jwu-job-cleaner": "jwu-cleanup",
        "jwu-review-verifier": "jwu-review-pr",
        "jwu-reviewer-external-pr": "jwu-review-pr",
        "jwu-scope-analyst": "jwu-job-review",
        "jwu-testing-agent": "jwu-zephyr-testcase",
        "jwu-ui-qa": "jwu-ui-qa",
        "review-filter-sample": "jwu-review-pr",
        "reviewer-jwu-sample": "jwu-job-review",
        "voice-writer-sample": "jwu-voice-rewrite",
    }
    assert {p.stem for p in (root / "agents").glob("*.md")} == expected.keys()
    for name, skill in expected.items():
        body = (root / "skills" / skill / "SKILL.md").read_text().split("\n---\n", 1)[1]
        assert f"`{name}`" in body
        assert "mode: subagent" in (root / "agents" / f"{name}.md").read_text()


def test_pinned_private_header_never_supplies_shared_body_or_new_permissions(root):
    install(core_only=True)
    rel = "agents/jenkins-build-analyst.md"
    target = root / rel
    source = target.read_bytes()
    header, sep, body = source.partition(b"\n---\n")
    local = header + b'\nmodel: "example/local"'
    target.write_bytes(local + sep + b"personal text")
    (root / profile.LOCAL_HEADERS).write_text(json.dumps({rel: hashlib.sha256(local).hexdigest()}))
    assert not si.prepare("opencode", core_only=True)[0].changes()
    install(core_only=True, replace_custom=True)
    assert target.read_bytes() == local + sep + body
    assert all(c.status == "ok" for c in doctor.check_opencode())
    assert not si.prepare("opencode", core_only=True)[0].changes()
    target.write_bytes(header + sep + body)
    with pytest.raises(ValueError, match="заголовок"):
        install(core_only=True, replace_custom=True)
    assert target.read_bytes() == source


def test_custom_files_are_preserved_then_replaced_only_explicitly(root):
    agent = root / "agents/jwu-review-verifier.md"
    agent.parent.mkdir(parents=True)
    agent.write_text("existing reviewer")
    install()
    skill = root / "skills/jwu-todo/SKILL.md"
    skill.write_text("my task rules")
    plan, _ = si.prepare("opencode")
    assert not plan.changes() and len(plan.notices) >= 2
    assert agent.read_text() == "existing reviewer" and skill.read_text() == "my task rules"
    replace, _ = si.prepare("opencode", replace_custom=True)
    assert {agent, skill} <= {x.path for x in replace.changes()}
    with pytest.raises(ValueError, match="подтверждение"):
        replace.apply()
    backup = replace.apply(confirmed=True)
    assert (backup / "manifest.json").is_file()
    assert agent.read_text() != "existing reviewer" and skill.read_text() != "my task rules"
    assert not si.prepare("opencode")[0].changes()


def test_non_normalized_root_keeps_custom_agents(root, monkeypatch):
    monkeypatch.setenv("OPENCODE_CONFIG_DIR", str(root / "folder" / ".."))
    user = root / "agents/jwu-review-verifier.md"
    user.parent.mkdir(parents=True)
    user.write_text("user customization")
    install()
    assert user.read_text() == "user customization"
    assert json.loads((root / "opencode.json").read_text())["instructions"] == [str(root / profile.RULES)]


def test_never_enables_unrecognized_instruction_file(root):
    root.mkdir()
    source = root / profile.RULES
    source.write_text("unknown instructions")
    with pytest.raises(ValueError, match="jwu-rules"):
        si.prepare("opencode")
    assert source.read_text() == "unknown instructions"
    assert not (root / "opencode.json").exists()


def test_preserve_order_and_unknown_settings(root):
    root.mkdir()
    path = root / "opencode.json"
    custom = dict(permissions=[dict(action="*", resource="*", effect="deny")],
                  policies=[dict(action="tool.use", resource="jwu_*:*", effect="deny")],
                  agents={"build":{"permissions":[]}}, instructions=["mine.md"], plugins=["mine"])
    path.write_text(json.dumps(custom))
    install(dashboard=True, local_progress=True, goal=True)
    data = json.loads(path.read_text())
    assert data["instructions"] == ["mine.md", str(root / profile.RULES)]
    assert data["plugins"] == ["mine", (root / "jwu-dashboard/bridge").as_uri()]
    for key in ("permissions", "policies", "agents"):
        assert data[key] == custom[key]
    assert data["mcp"]["servers"]["jwu"]["environment"]["JWU_LOCAL_PLAN_PROGRESS"] == "1"
    assert (root / "plugins/session-goal.ts").is_file()
    with ZipFile(root / "jwu-dashboard/jwu-dashboard.zip") as z:
        assert z.testzip() is None and len(z.namelist()) == 3
    assert not si.prepare("opencode", dashboard=True, local_progress=True, goal=True)[0].changes()
    assert not si.prepare("opencode")[0].changes()


def test_jsonc_never_rewritten_and_unrequested_clients_untouched(root):
    root.mkdir()
    path = root / "opencode.jsonc"
    original = "// user\n" + oc.mcp_text("", si.mcp_command())
    path.write_text(original)
    plan = install(dashboard=True)
    assert path.read_text() == original and not (root / "opencode.json").exists()
    assert any("instructions" in msg for msg in plan.notices)
    assert any("plugins" in msg for msg in plan.notices)
    with pytest.raises(ValueError):
        si.prepare("opencode", local_progress=True)
    with pytest.raises(ValueError):
        si.prepare("all", dashboard=True)
    with pytest.raises(ValueError):
        si.prepare("opencode", skip_mcp=True, dashboard=True)


def test_plugin_only_json_and_verified_jsonc_are_both_preserved(root):
    root.mkdir()
    primary, secondary = root / "opencode.json", root / "opencode.jsonc"
    original = "// existing\n" + oc.mcp_text("", si.mcp_command())
    secondary.write_text(original)
    primary.write_text('{"plugins":["example"]}')
    install()
    assert primary.read_text() == '{"plugins":["example"]}' and secondary.read_text() == original
    primary.write_text(oc.mcp_text("", si.mcp_command()))
    with pytest.raises(ValueError, match="opencode.json и opencode.jsonc"):
        si.prepare("opencode")


def test_cli_explicit_options_preview_writes_nothing(root):
    result = CliRunner().invoke(app, ["install", "--for", "opencode", "--dashboard", "--goal",
                                      "--local-progress", "--preview"])
    assert result.exit_code == 0, result.output
    assert "jwu-dashboard.zip" in result.output and "session-goal.ts" in result.output
    assert not root.exists()
