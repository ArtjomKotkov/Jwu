"""Cross-workspace read model; decisions stay bound to the original request."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from jwu.core import gitpolicy
from jwu.core.store import Store
from jwu.web.server import Dashboard


@pytest.fixture
def db(tmp_path):
    with Store(tmp_path / "inbox.db") as store:
        store.create_workspace("atlas", name="Atlas")
        store.create_workspace("other", name="Other")
        yield store


def request(store, slug, detail="v1"):
    store.use_workspace(store.get_workspace_by_slug(slug).id)
    return gitpolicy.request_grant(store, remote="example/app", branch="topic", op="tag",
                                   detail=detail, head="abc")


def view(server, page="inbox-all"):
    return server.dispatch("view", {"page": page})["data"]


def status(server):
    return view(server, "inbox-status")


def answer(server, row, slug):
    return server.dispatch("decide", {"ws": slug, "payload": {
        "kind": "git", "id": row["id"], "allow": True, "snapshot": row["snapshot"]}})


@pytest.mark.parametrize("rpc", [True, False])
def test_cross_workspace_refresh_and_decision(db, rpc):
    with Dashboard(db.path, ["work", "atlas"], True, rpc_only=rpc) as server:
        empty = status(server)
        assert empty.keys() == {"version", "pending"} and empty["pending"] == 0
        request(db, "other", "hidden")
        assert status(server) == empty
        request(db, "work")
        first = status(server)
        request(db, "atlas")
        data = view(server)
        assert "hidden" not in json.dumps(data)
        assert [s["slug"] for s in data["spaces"]] == ["work", "atlas"]
        assert {r["ws"] for r in data["requests"]} == {"work", "atlas"}
        assert status(server) == {"version": data["version"], "pending": 2}
        assert data["version"] != first["version"]
        atlas = next(r for r in data["requests"] if r["ws"] == "atlas")
        assert atlas["workspaceName"] == "Atlas" and atlas["snapshot"]
        with pytest.raises((ValueError, gitpolicy.PolicyError)):
            answer(server, atlas, "work")
        with pytest.raises(PermissionError):
            answer(server, atlas, "other")
        assert answer(server, atlas, "atlas")["status"] == "granted"
        assert status(server)["pending"] == 1
        assert status(server)["version"] not in {first["version"], data["version"]}
        assert len(server.dispatch("view", {"page": "inbox", "ws": "work"})["data"]["requests"]) == 1
        with pytest.raises(ValueError):
            answer(server, atlas, "atlas")


def test_read_only_and_archive_scope(db):
    request(db, "atlas")
    with Dashboard(db.path, [], rpc_only=True, all_active=True) as server:
        row, = view(server)["requests"]
        assert row["snapshot"] is None and status(server)["pending"] == 1
        with pytest.raises(PermissionError):
            answer(server, row, "atlas")
        for page in ("inbox-all", "inbox-status"):
            with pytest.raises(ValueError):
                server.dispatch("view", {"page": page, "ws": "atlas"})
        db.update_workspace(db.get_workspace_by_slug("atlas").id, archived=True)
        assert status(server)["pending"] == 0 and view(server)["requests"] == []
        db.create_workspace("fresh", name="New")
        request(db, "fresh")
        assert [r["ws"] for r in view(server)["requests"]] == ["fresh"]


def test_legacy_unknown_operation_does_not_break_other_requests(db):
    req = request(db, "atlas")
    with db.conn:
        db.conn.execute("UPDATE git_grants SET op='unknown' WHERE id=?", (req["id"],))
    request(db, "work")
    with Dashboard(db.path, ["atlas", "work"], True, rpc_only=True) as server:
        rows = {r["ws"]: r for r in view(server)["requests"]}
        assert rows["work"]["snapshot"]
        assert not rows["atlas"]["snapshot"] and rows["atlas"]["reason"]
        with pytest.raises(ValueError):
            answer(server, rows["atlas"], "atlas")


def test_unavailable_channel_and_external_decision(db):
    req = request(db, "atlas")
    with Dashboard(db.path, ["atlas"], True, rpc_only=True) as server:
        initial = status(server)
        previous, = view(server)["requests"]
        policy = gitpolicy.load(db)
        policy.grant_via = ["cli"]
        gitpolicy.save(db, policy)
        changed = status(server)
        assert changed["version"] != initial["version"] and changed["pending"] == 1
        blocked, = view(server)["requests"]
        assert blocked["reason"] and not blocked["snapshot"]
        with pytest.raises(ValueError):
            answer(server, previous, "atlas")
        gitpolicy.answer_grant(db, req["id"], allow=False, via="cli")
        denied, = view(server)["requests"]
        assert denied["status"] == "denied" and status(server)["pending"] == 0


def test_expiry_without_database_write(db, monkeypatch):
    from jwu.web import inbox

    req = request(db, "atlas")
    start = datetime.fromisoformat(req["created_at"])
    ttl = gitpolicy.load(db).request_ttl
    with Dashboard(db.path, ["atlas"], True, rpc_only=True) as server:
        initial = status(server)
        assert initial["pending"] == 1

        class Later(datetime):
            @classmethod
            def now(cls, tz=timezone.utc):
                return start + timedelta(seconds=ttl + 1)

        monkeypatch.setattr(inbox, "datetime", Later)
        monkeypatch.setattr(gitpolicy, "_now", Later.now)
        expired = status(server)
        assert expired["pending"] == 0 and expired["version"] != initial["version"]
        assert view(server)["requests"][0]["status"] == "expired"
        assert gitpolicy._grant_row(db, req["id"])["status"] == "requested"
