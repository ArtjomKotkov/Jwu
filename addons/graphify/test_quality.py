"""Only synthetic canaries. Check both the pre-extraction boundary and persisted data."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu_graphify import index
from quality_cases import score_review

CASES = {
    "auth.py": 'header = "Bearer fixtureCANARY123"',
    "session.py": 'session_id = "CANARY"',
    "pass.py": 'passphrase: str = "CANARY"',
    "cookie.js": "const cookie = `CANARY`",
    "link.ts": 'export const u="https://example.invalid/?access_token=CANARY"',
    "demo@client.invalid.py": "x=0",
    "canary_1234567890123456.py": "x=0",
    "contact.py": 'email="CANARY@example.invalid"',
    "number.py": "def canary_1234567890123456(): pass",
    "dsn.py": 'url="db://user:CANARY@example.invalid/db"',
    "key.py": 'key="-----BEGIN PRIVATE KEY-----"',
    "alt.py": 'api_key="CANARY"',
    "excluded.py": "# jwu:no-index\ndef CANARY(): pass",
    "credentials.py": 'x="CANARY"',
    ".hidden.py": 'x="CANARY"',
    "binary.py": 'x="\x00CANARY"',
    "pat.py": 'x="github_pat_CANARY123456789"',
}


def test_sensitive_boundaries(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "private"))
    for file, body in CASES.items():
        (root / file).write_text(body)
    (root / "ok.py").write_text(
        'def visible():\n    # COMMENT_MARKER\n    return "STRING_MARKER"\n'
    )
    ctx = SimpleNamespace(
        root=str(root),
        head="a",
        branch="main",
        git=lambda *a: "\0".join([*CASES, "ok.py"]),
    )
    _, manifest, count = index.snapshot(ctx, tmp_path / "snapshot")
    assert count == len(CASES) - 1 and set(manifest) == {"contact.py", "ok.py"}
    assert (tmp_path / "snapshot/contact.py").read_text() == 'email="REDACTED"'
    assert {f.name for f in (tmp_path / "snapshot").iterdir()} == set(manifest)
    if not os.getenv("GRAPHIFY_TEST_PYTHON"):
        pytest.skip("need isolated Graphify to verify persistent graph")
    monkeypatch.setattr(
        index, "python", lambda: Path(os.environ["GRAPHIFY_TEST_PYTHON"])
    )
    meta, _ = index.get_graph(lambda: ctx)
    assert meta["files"] == 2 and meta["excluded"] == len(CASES) - 1
    saved = next(index.home().rglob("*.json")).read_text()
    assert "visible" in saved
    for marker in [
        *set(CASES).difference({"contact.py"}),
        "CANARY",
        "COMMENT_MARKER",
        "STRING_MARKER",
        "1234567890123456",
    ]:
        assert marker not in saved
    assert not any(p.is_dir() for p in (index.home() / "indexes").iterdir())


def test_review_oracle():
    answer = {
        "path": ["settle", "charge", "payable", "calculate", "cents"],
        "defects": [
            {"line": 8, "row": {"price": 7, "count": 0}, "expected": 0, "actual": 7},
            {"line": 12, "row": {"count": 1}, "expected": "KeyError", "actual": 0},
        ],
        "simplify": [{"line": 3, "remove": "PriceDelegate", "use": "cents"}],
    }
    assert all(score_review(json.dumps(answer)).values())
    answer["defects"][0]["actual"] = 42
    answer["path"].reverse()
    answer["simplify"][0]["use"] = "charge"
    result = score_review(json.dumps(answer))
    assert not (
        result["zero"] or result["precision"] or result["path"] or result["simplify"]
    )
    assert not any(score_review("zero charge cents PriceDelegate").values())
