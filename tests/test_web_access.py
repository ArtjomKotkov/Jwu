"""Dashboard shares Git grants with the terminal and optional Telegram channel."""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest

from jwu.core import gitgrant
from jwu.core import gitpolicy as git
from jwu.core import ssh, sshops
from jwu.core.store import Store
from jwu.web import access


@pytest.fixture
def db(tmp_path):
    with Store(tmp_path / "access.db") as store:
        ws = store.get_workspace_by_slug("work")
        store.use_workspace(ws.id)
        yield store, ws


def read(db, page="inbox", writable=True):
    return access.view(*db, page, "", session="owner", writable=writable)


def preview(db, op="tag"):
    return next(x["preview"] for x in read(db, "policies")["operations"] if x["op"] == op)


def request(store):
    return git.request_grant(store, remote="example/app", branch="topic", op="tag",
                             detail="password=never-shown", head="abc")


def test_query_only_expiry_and_workspace(db, monkeypatch):
    store, ws = db
    row = request(store)
    ssh = sshops._authorize_grant(store, "private-fingerprint", "status unit", None)
    now = git._now() + timedelta(seconds=git.load(store).request_ttl)
    monkeypatch.setattr(git, "_now", lambda: now)
    with Store(store.path, ws.id, read_only=True) as reader:
        reader.conn.execute("PRAGMA query_only=ON")
        reader.conn.execute("BEGIN")
        data = read((reader, ws), writable=False)
        assert data["requests"][0]["status"] == "expired"
        assert "never-shown" not in str(data) and "private-fingerprint" not in str(data)
        assert not any(x["preview"] for x in read((reader, ws), "access", False)["operations"])
        assert reader.conn.in_transaction
    assert git._grant_row(store, row["id"])["status"] == "requested"
    with pytest.raises(ValueError, match="истёк"):
        access.decide(*db, {"kind": "git", "id": row["id"], "snapshot": "", "allow": True},
                      session="owner")
    with pytest.raises(ValueError, match="SSH"):
        access.decide(*db, {"kind": "ssh", "id": ssh["grant_id"]}, session="owner")
    assert sshops._grant_row(store, ssh["grant_id"])["status"] == "requested"
    store.use_workspace(ws.id + 100)
    with pytest.raises(ValueError, match="недоступен"):
        read(db)


def test_no_channel_spoof_and_telegram_history(db):
    store, ws = db
    git.save(store, git.Policy(grant_via=["telegram", "cli"]))
    row = request(store)
    item = read(db)["requests"][0]
    assert item["snapshot"] is None and "telegram" in item["reason"]
    answer = {"kind": "git", "id": row["id"], "allow": True,
              "snapshot": git.grant_snapshot(row, git.load(store))}
    for payload in (answer, dict(answer, via="telegram"), dict(answer, allow=False)):
        with pytest.raises(ValueError):
            access.decide(store, ws, payload, session="owner")
    git.answer_grant(store, row["id"], allow=True, via="telegram")
    item = read(db)["requests"][0]
    assert item["via"] == "telegram" and item["decision"] == "granted" and item["result"] is None
    with pytest.raises(ValueError, match="обработан"):
        access.decide(*db, answer, session="owner")

    @git.audited_operation
    def failed():
        assert git.consume_grant(store, op="tag", branch="topic", remote="example/app", head="abc")
        return {"ok": False}

    failed()
    item = read(db)["requests"][0]
    assert item["decision"] == "granted" and item["result"] == "failed"


def test_effective_rules_and_inheritance(db):
    target = json.dumps(dict(branch="main", where="job", remote="example/app", server=""))
    data = access.view(*db, "policies", target, session="owner", writable=True)
    rows = {r["op"]: r for r in data["effective"]["rows"]}
    assert rows["add"]["level"] == rows["commit"]["level"] == "deny"
    assert "прод-ветки" in rows["add"]["source"]
    assert all(r["op"] != "add" for r in data["operations"])
    with pytest.raises(ValueError):
        access.policy(*db, dict(preview(db), op="add"), session="owner")


def test_editor_existing_levels_and_scope(db):
    from jwu.web.server import Dashboard
    store, ws = db
    policy = git.default_policy()
    policy.ops["commit"] = "deny"
    policy.repos.append(git.Repo(remote="P/r", ops={"tag": "deny"},
                        rules=[git.Rule(name="main", branch=["main"], ops={"push": "deny"})]))
    original = git.save(store, policy)
    with Dashboard(store.path, ["work"], admin=True, rpc_only=True, policy_editor=True) as srv:
        def view():
            return srv.dispatch("view", {"page":"policies", "ws":"work"})["data"]
        def write(payload):
            return srv.dispatch("policy", {"ws":"work", "payload":payload})
        change = dict(target="workspace", op="commit", before="deny", after="allow", snapshot=view()["editor"])
        for patch in (dict(after="bad"), dict(before="ask"), dict(op="remote_delete"),
                      dict(target="rule:19"), dict(guard=False), dict(snapshot="bad")):
            with pytest.raises(ValueError):
                write({**change, **patch})
        for admin, editor in [(True, False), (False, True)]:
            with Dashboard(store.path, ["work"], admin=admin, rpc_only=True, policy_editor=editor) as other:
                assert not other.dispatch("view", {"page":"policies", "ws":"work"})["data"]["editor"]
                with pytest.raises((ValueError, PermissionError)):
                    other.dispatch("policy", {"ws":"work","payload":change})
        assert write(change)["ok"]
        with pytest.raises(ValueError):
            write(dict(change, target="repo:0", op="tag"))
        for target, op, level in [("rule:0", "push", "grant"), ("repo:0", "tag", "ask"),
                                  ("rule:1", "commit", "ask"), ("workspace", "commit", "deny")]:
            assert write(dict(target=target, op=op, before="deny" if level!="deny" else "allow",
                              after=level, snapshot=view()["editor"]))["ok"]
        original.repos[0].rules[0].ops["push"] = "grant"
        original.repos[0].ops["tag"] = "ask"
        original.rules[0].ops["commit"] = "ask"
        assert git.load(store) == original
        assert len([r for r in git.audit_log(store) if r["decision"].startswith("policy:")]) == 5


def test_editor_can_change_unpersisted_default_rule(db):
    store, ws = db
    data = access.view(*db, "access", "", session="owner", writable=True, editor=True)
    assert not git.has_policy(store, ws.id)
    access.policy(*db, dict(target="rule:0", op="push", before="deny", after="grant",
                            snapshot=data["editor"]), session="owner", editor=True)
    assert git.decide(git.load(store), "push", branch="main").level == "grant"


def test_policy_only_restricts_and_keeps_rules(db):
    store, ws = db
    change = preview(db)
    for invalid in (dict(change, after="allow"), dict(change, op="add"), dict(change, guard=False)):
        with pytest.raises(ValueError):
            access.policy(*db, invalid, session="owner")
    for session in ("", "another"):
        with pytest.raises(ValueError):
            access.policy(*db, change, session=session)
    access.policy(*db, change, session="owner")
    current = git.load(store)
    assert current.ops["tag"] == "deny"
    assert git.decide(current, "push", branch="main").level == "deny"
    with pytest.raises(ValueError):
        access.policy(*db, change, session="owner")
    change = preview(db, "push")
    current.rules[0].name = "updated"
    git.save(store, current)
    with pytest.raises(ValueError):
        access.policy(*db, change, session="owner")
    fresh = preview(db, "push")
    store.update_workspace(ws.id, archived=True)
    with pytest.raises(ValueError):
        access.policy(*db, fresh, session="owner")


def test_concurrent_previews_cannot_overwrite(db):
    store, ws = db
    git.ensure(store)
    changes = [preview(db, op) for op in ("tag", "push")]
    barrier = Barrier(2, timeout=10)

    def apply(change):
        with Store(store.path, ws.id) as other:
            barrier.wait()
            try:
                return access.policy(other, ws, change, session="owner")["ok"]
            except ValueError:
                return False

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(apply, changes)) == [False, True]
    assert sum(git.load(store).ops[c["op"]] == "deny" for c in changes) == 1
    assert len([r for r in git.audit_log(store) if r["decision"] == "policy:deny"]) == 1


def enabled(db):
    store, _ = db
    config = git.load(store)
    config.grant_via.append("telegram")
    git.save(store, config)
    return git.request_grant(store, remote="example/app", branch="topic", op="tag",
                             detail="v1.0", head="abc")


def answer(db, allow=True):
    row = read(db)["requests"][0]
    assert row["snapshot"]
    return {"kind": "git", "id": row["id"], "snapshot": row["snapshot"], "allow": allow}


def test_default_channels_no_direct_dashboard_or_self_enable(db):
    store, _ = db
    for config in (git.Policy(), git.default_policy(), git.load(store), git.from_toml("[git]")):
        assert config.grant_via == ["cli", "dashboard"]
    assert git.DEFAULT_SETTINGS["grant_via"] == ["cli", "dashboard"]
    with pytest.raises(git.PolicyError):
        git.from_toml("[git.grant.via]\ndashboard = false")
    with pytest.raises(ValueError):
        access.policy(*db, dict(preview(db), grant_via=["dashboard"]), session="owner")
    assert not git.has_policy(store, store.workspace_id)
    config = git.from_toml('[git.grant]\nvia = ["telegram", "cli", "dashboard"]')
    assert git.from_toml(git.to_toml(config)).grant_via == config.grant_via
    git.save(store, config)
    with pytest.raises(git.PolicyError):
        git.grant_direct(store, via="dashboard", remote="example/app", branch="topic", op="tag")
    assert not git.pending_grants(store)
    row = request(store)
    assert not read(db)["requests"][0]["snapshot"]  # redacted detail
    with pytest.raises(git.PolicyError):
        git.answer_grant(store, row["id"], allow=True, via="dashboard")


@pytest.mark.parametrize("allow", [True, False])
def test_dashboard_uses_shared_request_and_one_shot_grant(db, allow):
    store, _ = db
    row = enabled(db)
    assert not read(db, writable=False)["requests"][0]["snapshot"]
    payload = answer(db, allow)
    for bad_session in ("", "other"):
        with pytest.raises(ValueError):
            access.decide(*db, payload, session=bad_session)
    with pytest.raises(ValueError):
        access.decide(*db, dict(payload, via="cli"), session="owner")
    result = access.decide(*db, payload, session="owner")
    assert result["status"] == ("granted" if allow else "denied")
    assert git.grant_status(store, row["id"])["decision"] == result["status"]
    assert read(db)["requests"][0]["via"] == "dashboard"
    with pytest.raises(ValueError):
        access.decide(*db, payload, session="owner")
    with pytest.raises(git.PolicyError):
        git.answer_grant(store, row["id"], allow=not allow, via="telegram")
    target = dict(remote="example/app", branch="topic", op="tag")
    assert not git.consume_grant(store, **target, head="other")
    assert bool(git.consume_grant(store, **target, head="abc")) is allow
    assert not git.consume_grant(store, **target, head="abc")


def test_snapshot_checked_inside_writer_lock(db, monkeypatch):
    store, ws = db
    row = enabled(db)
    payload = answer(db)
    original = git.answer_grant

    def change_then_answer(*args, **kwargs):
        with Store(store.path, ws.id) as other:
            current = git.load(other)
            current.grant_ttl += 60
            git.save(other, current)
        return original(*args, **kwargs)

    monkeypatch.setattr(git, "answer_grant", change_then_answer)
    with pytest.raises(git.PolicyError, match="изменились"):
        access.decide(*db, payload, session="owner")
    assert git.grant_status(store, row["id"])["status"] == "pending"
    config = git.load(store)
    config.rules.insert(0, git.Rule(where="job", ops={"tag": "deny"}))
    git.save(store, config)
    assert not read(db)["requests"][0]["snapshot"]
    with pytest.raises(git.PolicyError, match="deny"):
        original(store, row["id"], via="dashboard", allow=True,
                 expected_snapshot=git.grant_snapshot(row, git.load(store)))


def test_dashboard_expiry_and_revocation(db, monkeypatch):
    store, _ = db
    row = enabled(db)
    payload = answer(db)
    config = git.load(store)
    with monkeypatch.context() as clock:
        later = git._now() + timedelta(seconds=config.request_ttl)
        clock.setattr(git, "_now", lambda: later)
        with pytest.raises(ValueError, match="истёк"):
            access.decide(*db, payload, session="owner")
        assert read(db)["requests"][0]["status"] == "expired"
    access.decide(*db, payload, session="owner")
    config.grant_via.remove("dashboard")
    git.save(store, config)
    assert git.grant_status(store, row["id"])["status"] == "revoked"
    assert not git.consume_grant(store, remote="example/app", branch="topic", op="tag", head="abc")


def test_context_required_for_server_rule_and_checked_on_consumption(db):
    store, _ = db
    policy = git.Policy(grant_bind="none", repos=[
        git.Repo(remote="@git.*/example/*", rules=[git.Rule(where="job", ops={"tag": "deny"})]),
    ])
    git.save(store, policy)
    target = dict(remote="example/app", branch="topic", op="tag", head="abc",
                  detail='jwu_git: tag 123\nserver=git.test where=main')
    legacy = git.request_grant(store, **target)
    current = dict(target, where="main", server="git.test")
    row = git.request_grant(store, **current)
    another = git.request_grant(store, **dict(current, server="git.other"))
    assert git.request_grant(store, **current)["id"] == row["id"]
    items = {r["id"]: r for r in read(db)["requests"]}
    assert len(items) == 3
    old = items[legacy["id"]]
    assert not old["snapshot"] and "сервер" in old["reason"]
    assert not old["where"] and not old["server"]
    assert items[another["id"]]["server"] == "git.other"
    payload = dict(kind="git", id=row["id"], allow=True, snapshot=items[row["id"]]["snapshot"])
    access.decide(*db, payload, session="owner")
    for changed in (dict(where="job"), dict(server="git.other"), dict(detail="other"), dict(head="def")):
        assert not git.consume_grant(store, **{**current, **changed})
    assert not git.consume_grant(store, **target)
    assert git.consume_grant(store, **current)["id"] == row["id"]
    assert not git.consume_grant(store, **current)


@pytest.mark.parametrize("change", ["before", "after", "deleted", "deleted_before"])
def test_context_cannot_be_replaced_during_or_after_decision(db, monkeypatch, change):
    store, ws = db
    target = dict(remote="example/app", branch="topic", op="tag", head="abc", where="main", server="git.test")
    row = git.request_grant(store, **target)
    key = f"grant.context.{row['id']}"
    payload = answer(db)
    original = git.answer_grant

    def replace_context():
        with Store(store.path, ws.id) as other, other.job_write():
            if change.startswith("deleted"):
                other.conn.execute("DELETE FROM meta WHERE key=?", (other.workspace_meta_key(key),))
            else:
                other.write_workspace_meta_locked(key, other.get_workspace_meta(key).replace("git.test", "other.test"))

    if change.endswith("before"):
        def replace_then_answer(*args, **kwargs):
            replace_context()
            return original(*args, **kwargs)

        monkeypatch.setattr(git, "answer_grant", replace_then_answer)
        with pytest.raises(git.PolicyError, match="изменились"):
            access.decide(*db, payload, session="owner")
        assert not read(db)["requests"][0]["snapshot"]
        assert git.grant_status(store, row["id"])["status"] == "pending"
    else:
        access.decide(*db, payload, session="owner")
        replace_context()
        assert git.grant_status(store, row["id"])["status"] == "revoked"
    assert not git.consume_grant(store, **target)
    assert not git.consume_grant(store, **dict(target, server="other.test"))


def test_changed_server_policy_blocks_existing_request_on_all_channels(db):
    store, _ = db
    config = git.Policy(grant_via=["cli", "dashboard", "telegram"])
    git.save(store, config)
    row = git.request_grant(store, remote="example/app", branch="topic", op="tag",
                            head="abc", where="main", server="git.test")
    payload = answer(db)
    config.repos.append(git.Repo("@git.test/*", rules=[
        git.Rule(name="production", where="main", ops={"tag": "deny"})]))
    current = git.save(store, config)
    item, = read(db)["requests"]
    assert "production: deny" in item["rule"] and "deny" in item["reason"] and not item["snapshot"]
    with pytest.raises(ValueError):
        access.decide(*db, payload, session="owner")
    for via in current.grant_via:
        with pytest.raises(git.PolicyError, match="deny"):
            git.answer_grant(store, row["id"], allow=True, via=via,
                             expected_snapshot=git.grant_snapshot(row, current))


def test_default_channels_cannot_both_answer_the_same_request(db):
    store, ws = db
    row = git.request_grant(store, remote="example/app", branch="topic", op="tag",
                            head="abc", where="main", server="git.test")
    snapshot = git.grant_snapshot(row, git.load(store))
    payload = answer(db)
    barrier = Barrier(2, timeout=10)

    def decide(channel):
        with Store(store.path, ws.id) as other:
            barrier.wait()
            try:
                if channel == "cli":
                    return git.answer_grant(other, row["id"], via=channel, allow=False,
                                            expected_snapshot=snapshot)["status"]
                return access.decide(other, ws, payload, session="owner")["status"]
            except ValueError:
                return None

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(decide, ["cli", "dashboard"]))
    assert results in (["denied", None], [None, "granted"])
    current = git._grant_row(store, row["id"])
    assert current["via"] == ("cli" if results[0] else "dashboard")
    assert [entry["decision"] for entry in git.audit_log(store)] == [f"grant:{current['status']}"]


def test_changed_request_and_disabled_channel_reject_old_confirmation(db):
    store, ws = db
    row = enabled(db)
    payload = answer(db)
    with store.job_write():
        store.conn.execute("UPDATE git_grants SET detail=? WHERE workspace_id=? AND id=?",
                           ("different tag", ws.id, row["id"]))
    with pytest.raises(ValueError, match="изменился"):
        access.decide(*db, payload, session="owner")
    fresh = answer(db)
    config = git.load(store)
    config.grant_via = ["telegram"]
    git.save(store, config)
    with pytest.raises(ValueError, match="выключен"):
        access.decide(*db, fresh, session="owner")
    with pytest.raises(git.PolicyError, match="выключен"):
        git.answer_grant(store, row["id"], allow=True, via="dashboard",
                         expected_snapshot=git.grant_snapshot(git._grant_row(store, row["id"]), config))
    assert git.grant_status(store, row["id"])["status"] == "pending"


@pytest.mark.parametrize("bound", [False, True])
def test_telegram_callback_races_dashboard(db, monkeypatch, bound):
    store, ws = db
    if bound:
        git.save(store, git.Policy(grant_via=["cli", "dashboard", "telegram"]))
        row = git.request_grant(store, remote="example/app", branch="topic", op="tag",
                                head="abc", where="main", server="git.test")
    else:
        row = enabled(db)
    payload = answer(db, allow=False)
    messages = []
    sender = SimpleNamespace(chat_id="42", token="fixture", close=lambda: None,
                             send=lambda text, markup=None: messages.append(markup))
    monkeypatch.setattr(gitgrant, "_sender", lambda _: sender)
    assert gitgrant.notify(store, row)
    button = messages[0]["inline_keyboard"][0][0]["callback_data"]
    barrier = Barrier(2, timeout=10)
    original = git.answer_grant

    def simultaneous(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(git, "answer_grant", simultaneous)

    def compete(channel):
        with Store(store.path, ws.id) as other:
            if channel == "telegram":
                message, _ = gitgrant.handle_callback(other, button, owner_chat="42", sender=sender)
                return message.startswith("✅")
            try:
                return access.decide(other, ws, payload, session="owner")["ok"]
            except git.PolicyError as exc:
                assert "уже" in str(exc)
                return False

    with ThreadPoolExecutor(2) as pool:
        telegram, dashboard = pool.map(compete, ("telegram", "dashboard"))
    assert telegram != dashboard
    final = read(db)["requests"][0]
    assert final["via"] == ("telegram" if telegram else "dashboard")
    assert final["decision"] == ("granted" if telegram else "denied")
    assert len([r for r in git.audit_log(store) if r["decision"] in ("grant:granted", "grant:denied")]) == 1


def test_ssh_tracks_native_approval_without_granting_dashboard_access(db, monkeypatch):
    store, ws = db
    server = ssh.SshServer("test", "test.example", "deploy", agent="env")
    ssh.save_server(store, ws.id, server)
    sshops.set_rule(store, server, "logs", "docker", "api", "grant")
    calls = []

    async def offline(argv):
        calls.append(argv)
        return {"ok": True}

    monkeypatch.setattr(sshops, "_run_ssh", offline)
    args = (store, "test", "logs", "docker", "api")
    gid = asyncio.run(sshops.execute(*args))["grant_id"]
    assert read(db, "policies")["ssh"][0]["level"] == "grant"
    row = read(db)["requests"][0]
    assert row["id"] == gid and row["status"] == "pending"
    with pytest.raises(ValueError, match="SSH"):
        access.decide(*db, {"kind": "ssh", "id": gid, "allow": True}, session="owner")
    assert not calls
    sshops.answer_grant(store, gid, allow=True)
    assert read(db)["requests"][0]["status"] == "granted"
    assert asyncio.run(sshops.execute(*args, grant_id=gid))["ok"]
    used = read(db)["requests"][0]
    assert used["status"] == "used" and used.get("result") is None
    assert len(calls) == 1
