"""CLI/MCP wiring only: the core is stubbed; no Git commands are run."""

import asyncio
import json
from unittest.mock import create_autospec

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as srv
from jwu.cli import main as cli
from jwu.core import gitops, localmerge, workspaces
from jwu.core.store import Store


SOURCE_SHA = "1" * 40
TARGET_SHA = "2" * 40
PLAN_ID = "3" * 64
SNAPSHOT = dict(expected_source=SOURCE_SHA, expected_target=TARGET_SHA, expected_plan=PLAN_ID)
APPLY_FLAGS = ("--apply", "--expected-source", SOURCE_SHA, "--expected-target", TARGET_SHA, "--expected-plan", PLAN_ID)


@pytest.fixture
def operation(tmp_path, monkeypatch):
    db = tmp_path / "merge-adapters.db"
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    repo = tmp_path / "main repository"
    repo.mkdir()
    path = str(repo)
    with Store(db) as store:
        workspace = workspaces.create(store, "local-merge-tests")
        workspaces.add_path(store, workspace, path)
    params = dict(workspace=workspace.slug, path=path, source="feature/topic", target="main")
    preview = dict(ok=True, dry_run=True, changed=False, kind="fast-forward", result_sha=SOURCE_SHA,
                   expected_source=SOURCE_SHA, expected_target=TARGET_SHA, plan_id=PLAN_ID)
    calls = []

    def stub(store, path, source, target, **kwargs):
        # Query on this thread, not only inspect the captured workspace_id.
        calls.append((store.get_workspace(store.workspace_id).slug, path, source, target, kwargs))
        return preview if kwargs["dry_run"] else {**preview, "dry_run": False, "changed": True}

    merge = create_autospec(localmerge.local_merge, side_effect=stub)
    monkeypatch.setattr(localmerge, "local_merge", merge)
    return params, preview, calls, merge


def _cli(params, *options):
    args = ["--workspace", params["workspace"]] if "workspace" in params else []
    args += ["git", "local-merge"]
    for key in ("path", "source", "target"):
        if key in params:
            args += [f"--{key}", params[key]]
    return CliRunner().invoke(cli.app, [*args, *options])


def _mcp(**params):
    return asyncio.run(srv.jwu_git_local_merge(**params))


def test_cli_preview_and_apply_are_distinct(operation):
    params, preview, calls, _ = operation
    res = _cli(params, "--yes")
    assert res.exit_code == 0, res.exception
    assert json.loads(res.stdout) == {**preview, "workspace": params["workspace"]}
    assert _cli(params, *APPLY_FLAGS).exit_code == 0
    applied = _cli(params, *APPLY_FLAGS, "--yes")
    assert applied.exit_code == 0, applied.exception
    assert json.loads(applied.stdout) == {**preview, "workspace": params["workspace"],
                                          "dry_run": False, "changed": True}
    base = tuple(params.values())
    assert calls == [
        (*base, dict(dry_run=True, resolutions=None, expected_source="", expected_target="", expected_plan="", user_approved=False)),
        (*base, dict(dry_run=False, **SNAPSHOT, resolutions=None, user_approved=False)),
        (*base, dict(dry_run=False, **SNAPSHOT, resolutions=None, user_approved=True)),
    ]


def test_cli_rejects_workspace_fallback_even_with_env(operation, monkeypatch):
    params, _, _, merge = operation
    monkeypatch.setenv("JWU_WORKSPACE", params.pop("workspace"))
    res = _cli(params)
    assert res.exit_code == 2
    assert "--workspace" in res.stderr
    merge.assert_not_called()


@pytest.mark.parametrize("key", ["path", "source", "target"])
def test_cli_requires_all_operation_arguments(operation, key):
    params, _, _, merge = operation
    del params[key]
    res = _cli(params)
    assert res.exit_code == 2
    assert f"--{key}" in res.stderr
    merge.assert_not_called()


def test_mcp_schema_requires_scope_and_branches():
    tools = asyncio.run(srv.mcp.list_tools())
    schema = next(tool.inputSchema for tool in tools if tool.name == "jwu_git_local_merge")
    assert set(schema["required"]) == {"workspace", "path", "source", "target"}
    assert schema["properties"]["dry_run"]["default"] is True
    assert schema["properties"]["user_approved"]["default"] is False
    assert schema["properties"]["expected_plan"]["default"] == ""


def test_mcp_preview_and_apply_forward_snapshot(operation):
    params, preview, calls, _ = operation
    assert _mcp(**params) == {**preview, "workspace": params["workspace"]}
    assert _mcp(**params, dry_run=False, **SNAPSHOT,
                user_approved=True) == {**preview, "workspace": params["workspace"],
                                        "dry_run": False, "changed": True}
    base = tuple(params.values())
    assert calls == [
        (*base, dict(dry_run=True, resolutions=None, expected_source="", expected_target="", expected_plan="", user_approved=False)),
        (*base, dict(dry_run=False, **SNAPSHOT, resolutions=None, user_approved=True)),
    ]


@pytest.mark.parametrize("key,value", [("workspace", " "), ("path", ""), ("path", "relative"),
                                       ("source", " "), ("target", "")])
def test_adapters_reject_incomplete_scope_before_delegating(operation, key, value):
    params, _, _, merge = operation
    params[key] = value
    assert _cli(params).exit_code == 2
    with pytest.raises(ValueError, match="явный workspace"):
        _mcp(**params)
    merge.assert_not_called()


def test_adapters_do_not_fall_back_for_unknown_workspace(operation):
    params, _, _, merge = operation
    params["workspace"] = "unknown-workspace"
    res = _cli(params)
    assert res.exit_code == 1
    assert "unknown-workspace" in res.stderr
    with pytest.raises(ValueError, match="unknown-workspace"):
        _mcp(**params)
    merge.assert_not_called()


@pytest.mark.parametrize("missing", ["source", "target", "plan"])
def test_apply_requires_all_snapshot_arguments(operation, missing):
    params, _, _, merge = operation
    expected = SNAPSHOT.copy()
    del expected[f"expected_{missing}"]
    flags = [part for name, value in expected.items() for part in ("--" + name.replace("_", "-"), value)]
    res = _cli(params, "--apply", *flags, "--yes")
    assert res.exit_code == 2
    assert f"--expected-{missing}" in res.stderr
    with pytest.raises(ValueError, match=f"expected_{missing}"):
        _mcp(**params, dry_run=False, user_approved=True, **expected)
    merge.assert_not_called()


@pytest.mark.parametrize("level", ["ask", "grant", "deny"])
def test_adapters_preserve_blocked_response(operation, level):
    params, _, _, merge = operation
    blocked = gitops.Blocked("local_merge", level, "rule", "reason", "ask", "retry",
                             grant_id=42 if level == "grant" else None,
                             extra={"expected_source": SOURCE_SHA, "expected_target": TARGET_SHA})
    merge.side_effect = blocked
    expected = {**blocked.to_dict(), "workspace": params["workspace"]}
    res = _cli(params, *APPLY_FLAGS)
    assert res.exit_code == 1
    assert json.loads(res.stdout) == expected
    assert _mcp(**params, dry_run=False, **SNAPSHOT) == expected


def test_adapters_do_not_turn_core_failures_into_success(operation):
    params, _, _, merge = operation
    merge.side_effect = gitops.GitOpError("Снимок изменился: повторите превью")
    res = _cli(params, *APPLY_FLAGS, "--yes")
    assert res.exit_code == 1 and not res.stdout
    assert "Снимок изменился" in res.stderr
    with pytest.raises(ValueError, match="Снимок изменился"):
        _mcp(**params, dry_run=False, **SNAPSHOT, user_approved=True)


@pytest.mark.parametrize("preflight", [
    {"ok": False, "kind": "conflict", "conflicts": ["example.txt"]},
    {"ok": False, "blocked": "target-checked-out", "checkout": "/example/checkout"},
])
def test_adapters_return_core_preflight_refusals(operation, preflight):
    params, _, _, merge = operation
    merge.side_effect = None
    merge.return_value = preflight
    expected = {**preflight, "workspace": params["workspace"]}
    res = _cli(params)
    assert res.exit_code == 1
    assert json.loads(res.stdout) == expected
    assert _mcp(**params) == expected


def test_adapters_pass_exact_resolution(operation):
    params, _, calls, _ = operation
    choice = {"two words.txt": "Согласованный итог\n"}
    assert _cli(params, "--resolutions", json.dumps(choice)).exit_code == 0
    _mcp(**params, resolutions=choice)
    assert [call[-1]["resolutions"] for call in calls] == [choice, choice]


@pytest.mark.parametrize("value", ["null", "[]", "not-json"])
def test_cli_rejects_non_object_resolutions(operation, value):
    params, _, _, merge = operation
    assert _cli(params, "--resolutions", value).exit_code != 0
    merge.assert_not_called()
