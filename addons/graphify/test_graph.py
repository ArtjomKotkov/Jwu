import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu_graphify import index, lookup, query_graph


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "app"
    root.mkdir()
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    (root / "pay.py").write_text("def total(xs): return sum(xs)\n")
    (root / "cart.py").write_text(
        "from pay import total\ndef checkout(xs): return total(xs)\n"
    )
    (root / "test_cart.py").write_text(
        "from cart import checkout\ndef test_checkout(): assert checkout([])==0\n"
    )
    (root / "client.ts").write_text(
        "export function request() {return 1}\nexport function display(){return request()}\n"
    )
    (root / "other.js").write_text("export function trigger(){return 1}\n")
    (root / "start.sh").write_text("hello(){ echo hi; }\nhello\n")

    def files(*args):
        return "\0".join(p.name for p in root.iterdir()) + "\0"

    return SimpleNamespace(root=str(root), branch="main", head="abc", files=files)


def test_missing_status_never_scans_or_creates_cache(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(repo, "files", lambda: pytest.fail("unexpected scan"))
    meta, graph = index.get_graph(lambda: repo, status=True, expected_head="abc")
    assert graph is None and not meta["built"] and not meta["current"]
    assert meta["bytes"] == 0 and meta["fingerprint"] is None
    with pytest.raises(ValueError, match="checkout"):
        index.get_graph(lambda: repo, status=True, expected_head="def")
    assert not (tmp_path / "data").exists()


def test_missing_status_rechecks_head(repo):
    changed = SimpleNamespace(**{**vars(repo), "head": "def"})
    with pytest.raises(ValueError, match="changed"):
        index.get_graph(iter([repo, changed]).__next__, status=True, expected_head="abc")


def test_status_existing_index_read_only(repo, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(index, "python", lambda: Path(__file__))
    graph = {"nodes": [["total()", "pay.py", 1]], "edges": []}
    monkeypatch.setattr(index, "extract", lambda *_: graph)
    monkeypatch.setattr(repo, "files", Mock(wraps=repo.files))
    index.get_graph(lambda: repo)
    assert repo.files.call_count == 4
    repo.files.reset_mock()
    cache = index.home() / "indexes"
    assert index.get_graph(lambda: repo, status=True)[0]["current"]
    assert repo.files.call_count == 2
    repo.files.reset_mock()
    next(cache.glob("*.lock")).unlink()
    saved = next(cache.glob("*.json"))
    before = saved.stat().st_mtime_ns
    meta, _ = index.get_graph(lambda: repo, status=True)
    assert meta["current"] and not meta["built"] and repo.files.call_count == 2
    (Path(repo.root) / "pay.py").write_text("def total(xs): return max(xs)\n")
    assert not index.get_graph(lambda: repo, status=True)[0]["current"]
    assert list(cache.iterdir()) == [saved] and saved.stat().st_mtime_ns == before
    assert lookup(graph, "tot", "search")["matches"] == ["pay.py:1 total()"]


def test_sensitive_and_links(repo, tmp_path):
    root = Path(repo.root)
    (root / "hidden.py").symlink_to(root / "cart.py")
    (root / ".env.py").write_text("hidden=1")
    (root / "private.py").write_text('API_KEY="not-for-the-graph"')
    (root / "secrets.py").write_text("secret=42")
    _sig, files, excluded = index.snapshot(repo, tmp_path / "snapshot")
    assert len(files) == 6 and excluded == 4
    assert set(files) == {p.name for p in (tmp_path / "snapshot").iterdir()}


def test_lock_and_change(repo, monkeypatch):
    monkeypatch.setattr(index, "python", lambda: Path(__file__))

    def extract(tmp, manifest):
        with pytest.raises(BlockingIOError):
            index.get_graph(lambda: repo)
        (Path(repo.root) / "new.py").write_text("new=1")
        return {"nodes": [1], "edges": []}

    monkeypatch.setattr(index, "extract", extract)
    with pytest.raises(ValueError, match="changed"):
        index.get_graph(lambda: repo)
    assert not list(index.home().rglob("*.json"))


def test_reuse(repo, monkeypatch, tmp_path):
    monkeypatch.setattr(index, "python", lambda: Path(__file__))
    monkeypatch.setattr(index, "extract", lambda *_: {"nodes": [1], "edges": []})

    def get():
        return index.get_graph(lambda: repo)[0]

    assert get()["built"] and not get()["built"]
    repo.head = "def"
    assert get()["built"]
    repo.branch = "test"
    assert get()["built"]
    root = Path(repo.root)
    (root / "cart.py").write_text("x=123")
    assert get()["built"]
    (root / "cart.py").rename(tmp_path / "removed.py")
    assert get()["built"]
    (root / "fork.py").write_text("fork=1")
    assert get()["built"]
    next(index.home().rglob("*.json")).write_text("bad")
    assert get()["built"]
    with pytest.raises(ValueError):
        index.get_graph(lambda: repo, expected_head="abc")
    other = tmp_path / "worktree"
    other.mkdir()
    (other / "pay.py").write_text("a=1")
    repo.root = str(other)
    assert get()["built"] and len(list(index.home().rglob("*.json"))) == 2


def test_real(repo, monkeypatch):
    if not os.environ.get("GRAPHIFY_TEST_PYTHON"):
        pytest.skip("set GRAPHIFY_TEST_PYTHON to isolated venv interpreter")
    monkeypatch.setattr(
        index, "python", lambda: Path(os.environ["GRAPHIFY_TEST_PYTHON"])
    )
    cold, g = index.get_graph(lambda: repo)
    warm, _ = index.get_graph(lambda: repo)
    print(
        "cold",
        cold["seconds"],
        "warm",
        warm["seconds"],
        "bytes",
        cold["bytes"],
        "formats",
        sorted({Path(n[1]).suffix for n in g["nodes"]}),
    )
    assert not warm["built"]
    assert lookup(g, "checkout", "tests")["paths"][0][0] == [
        "test_reference",
        "INFERRED",
        "test_cart.py:2",
    ]
    for mode, a, b in [
        ("callers", "total", "checkout"),
        ("tests", "total", "test_cart"),
        ("callees", "display", "request"),
        ("path", "test_checkout", "total"),
    ]:
        assert b in json.dumps(lookup(g, a, mode, b))
    assert not list(index.home().rglob("graphify-out"))


def test_invalid():
    assert "fallback" in query_graph(None, ".", "", mode="impact")
    assert "fallback" in query_graph(None, ".", "abc", limit=900)
