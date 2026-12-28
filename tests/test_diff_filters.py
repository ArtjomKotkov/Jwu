"""PR diff: synthetic provider payloads only."""
import asyncio
import importlib
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from typer.testing import CliRunner

from jwu.core import diffmap
from jwu.core.bitbucket import BitbucketClient
from jwu.core.github import GitHubClient
from jwu.core.service import Service


RENAME = ("diff --git a/old name.py b/src/new name.py\nrename from old name.py\n"
          "rename to src/new name.py\n@@ -11 +15 @@\n-old\n+новый\n")
BINARY = "diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n"
DELETED = "diff --git a/gone.py b/gone.py\n--- a/gone.py\n+++ /dev/null\n@@ -7 +0,0 @@\n-gone\n"
RAW = BINARY + RENAME + DELETED


def service(client):
    svc = object.__new__(Service)
    svc._require_prs = lambda: client
    svc.default_pr_ref = lambda: ("P", "r")
    return svc


@pytest.fixture
def github():
    gh = Mock(spec=GitHubClient)
    gh.pr_diff.return_value = RAW
    return gh


def test_full_and_filtered(github):
    svc = service(github)
    assert svc.pr_diff(None, None, 1) == RAW
    result = svc.pr_diff_view(None, None, 1, include=["old*", "*.png"], exclude=["img.*"])
    assert result["files"] == ["src/new name.py"]
    assert result["skipped"] == ["img.png", "gone.py"]
    assert result["diff"] == RENAME
    assert result["truncated_upstream"] is None
    assert not result["truncated_jwu"]
    assert svc.pr_diff(None, None, 1, include=["src/*"], exclude=["old*"]) == ""
    assert svc.pr_diff(None, None, 1, path="old name.py") == RENAME
    assert svc.pr_diff(None, None, 1, path="gone.py") == DELETED


def test_filter_before_limit_and_numbering(github):
    svc = service(github)
    result = svc.pr_diff_view(None, None, 1, include=["*.py"], numbered=True, max_chars=80)
    assert result["files"] == ["src/new name.py", "gone.py"]
    assert result["truncated_jwu"] and "обрезано jwu" in result["diff"]
    assert "=== src/new name.py (было old name.py)" in result["diff"]
    assert "   11       │-old" in result["diff"]
    assert "         15 │+новый" in result["diff"]
    assert github.pr_diff.call_count == 1
    assert "Binary files" in svc.pr_diff_view(None, None, 1, numbered=True)["diff"]


def test_quoted_and_ambiguous_paths():
    quoted = 'diff --git "a/\\320\\260.py" "b/\\320\\260.py"\n@@ -1 +1 @@\n-a\n+b\n'
    assert diffmap.view(quoted, include=["а.py"], numbered_lines=True)["files"] == ["а.py"]
    assert diffmap.view("diff --git a/a b/x b/a b/x\n")["files"] == ["a b/x"]
    assert not diffmap.view(RENAME + "+ b/fake.py\n", exact="fake.py")["files"]


def test_markers_stay_at_the_gap_and_reset_offsets():
    marker = "\\ ... (сегмент обрезан Bitbucket)"
    rendered = diffmap.numbered(RENAME + marker + "\n+unknown\n@@ -30 +40 @@\n+known\n" + BINARY)
    assert marker + "\n            │+unknown\n        ⋮\n         40 │+known" in rendered
    assert rendered.index("=== img.png") < rendered.index("Binary files")


@pytest.mark.parametrize("options", [{"context": 0}, {"ignore_whitespace": True}, {"context": -1},
                                     {"max_chars": -1}, {"include": "*.py"}, {"exclude": [""]}])
def test_reject_unsupported_before_fetch(github, options):
    with pytest.raises(ValueError):
        service(github).pr_diff_view(None, None, 1, **options)
    github.pr_diff.assert_not_called()


def test_bitbucket_options_and_independent_truncation():
    bb = object.__new__(BitbucketClient)
    data = {"whiteSpace": "IGNORE_ALL", "diffs": [
        {"destination": {"toString": "img.png"}, "binary": True, "truncated": True},
        {"destination": {"toString": "later.py"}}]}
    bb._get = Mock(return_value=data)
    svc = service(bb)
    result = svc.pr_diff_view(None, None, 1, context=0, ignore_whitespace=True, numbered=True)
    assert bb._get.call_args.kwargs["params"] == {"contextLines": 0, "whitespace": "ignore-all"}
    assert result["truncated_upstream"] and not result["truncated_jwu"]
    assert "Binary files differ" in result["diff"] and "обрезан Bitbucket" in result["diff"]
    result = svc.pr_diff_view(None, None, 1, exclude=["*.png"], max_chars=0)
    assert bb._get.call_args.kwargs["params"] == {"contextLines": 3}
    assert result["files"] == ["later.py"] and result["truncated_jwu"] and result["truncated_upstream"]
    assert "обрезано jwu" in result["diff"] and "обрезан Bitbucket" in result["diff"]
    del data["whiteSpace"]
    with pytest.raises(ValueError, match="не подтвердил"):
        svc.pr_diff_view(None, None, 1, ignore_whitespace=True)


def test_cli_mcp_and_query(monkeypatch, github):
    from jwu import mcp_server as m
    cli = importlib.import_module("jwu.cli.main")
    svc = service(github)
    monkeypatch.setattr(cli, "_service_with_prs", lambda: nullcontext(svc))
    monkeypatch.setattr(m, "_full_svc", lambda workspace: svc)
    monkeypatch.setattr(m, "_snapshot", lambda workspace: nullcontext((None, SimpleNamespace(id=1, slug="fake"))))
    expected = asyncio.run(m.jwu_pr_diff(1, include=["*.py", "*.png"], exclude=["gone.*"], numbered=True))
    assert expected["files"] == ["img.png", "src/new name.py"]
    for args in (["pr-diff", "1"], ["pr", "1", "--diff"]):
        result = CliRunner().invoke(cli.app, args + ["--include", "*.py", "--include", "*.png",
                                                   "--exclude", "gone.*", "-n", "--json"])
        assert result.exit_code == 0, (result.output, result.exception)
        assert json.loads(result.stdout) == expected
    query = asyncio.run(m.jwu_query(
        "jwu.pr_diff(1, include=['*.py', '*.png'], exclude=['gone.*'], numbered=True)", "fake"))
    assert query["ok"] and query["result"] == expected
    assert len(query["calls"]) == 1
