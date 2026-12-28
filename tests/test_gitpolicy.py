"""Политика git (core.gitpolicy): уровни, правила воркспейса и репозитория, допуски, TOML, память."""

import asyncio
import sqlite3
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from jwu.core import gitpolicy as gp
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "s.db")
    s.use_workspace(s.get_workspace_by_slug("work").id)
    yield s
    s.close()


GRANT = dict(remote="example/app", branch="topic", op="tag", head="abc")


def enable_telegram(store):
    policy = gp.load(store)
    policy.grant_via = ["telegram", "cli"]
    return gp.save(store, policy)


def _race(store, fn):
    barrier = Barrier(2, timeout=10)

    def compete(index):
        with Store(store.path, store.workspace_id) as other:
            barrier.wait()
            return fn(other, index)

    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(compete, range(2)))


def test_grant_notification_claim_survives_interruption(store):
    enable_telegram(store)
    req = gp.request_grant(store, **GRANT)

    def interrupted(st, request):
        assert not st.conn.in_transaction
        with Store(st.path, st.workspace_id) as other:
            assert gp.notify_grant(other, request, lambda *_: pytest.fail("duplicate")) == "unknown"
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        gp.notify_grant(store, req, interrupted)
    assert gp.notify_grant(store, req, lambda *_: pytest.fail("replay")) == "unknown"
    assert gp.notify_failures(store, req["id"]) == 0


def test_first_answer_wins_across_channels(store):
    enable_telegram(store)
    requests = _race(store, lambda peer, _: gp.request_grant(peer, **GRANT))
    assert len({r["id"] for r in requests}) == 1 and sum(r["new"] for r in requests) == 1
    gid = requests[0]["id"]

    def answer(peer, index):
        try:
            return gp.answer_grant(peer, gid, allow=bool(index), via=("cli", "telegram")[index])["status"]
        except gp.PolicyError as exc:
            assert "уже" in str(exc)

    answers = _race(store, answer)
    assert answers.count(None) == 1
    winner = gp.grant_status(store, gid)["status"]
    assert answers[0 if winner == "denied" else 1] == winner
    assert [a["decision"] for a in gp.audit_log(store)] == [f"grant:{winner}"]


def test_consumption_and_result_are_separate(store):
    gid = gp.grant_direct(store, **GRANT)["id"]
    assert sum(bool(r) for r in _race(store, lambda peer, _: gp.consume_grant(peer, **GRANT))) == 1
    state = asyncio.run(gp.wait_grant(store, gid, timeout=0))
    assert (state["status"], state["decision"], state["result"]) == ("used", "granted", "unknown")
    assert [r["decision"] for r in gp.audit_log(store)].count("grant:used") == 1


def test_expired_or_disabled_grant_is_not_actionable(store, monkeypatch):
    gid = gp.grant_direct(store, **GRANT)["id"]
    policy = gp.load(store)
    policy.grant_via = ["telegram"]
    gp.save(store, policy)
    assert gp.grant_status(store, gid)["status"] == "revoked"
    assert gp.consume_grant(store, **GRANT) is None
    later = gp._now() + timedelta(seconds=policy.grant_ttl + 1)
    monkeypatch.setattr(gp, "_now", lambda: later)
    state = asyncio.run(gp.wait_grant(store, gid, timeout=0))
    assert state["status"] == "expired" and state["decision"] == "granted"


@pytest.mark.parametrize("stage", ["answer", "consume"])
def test_audit_failure_rolls_back_grant_transition(store, stage):
    gid = gp.request_grant(store, **GRANT)["id"]
    if stage == "consume":
        gp.answer_grant(store, gid, allow=True, via="cli")
    store.conn.execute("CREATE TRIGGER fail_audit BEFORE INSERT ON git_audit "
                       "BEGIN SELECT RAISE(ABORT,'audit unavailable'); END")
    with pytest.raises(sqlite3.IntegrityError, match="audit unavailable"):
        if stage == "answer":
            gp.answer_grant(store, gid, allow=True, via="cli")
        else:
            gp.consume_grant(store, **GRANT)
    assert gp.grant_status(store, gid)["status"] == ("pending" if stage == "answer" else "granted")
    assert not store.conn.in_transaction


def test_defaults_written_on_first_access(store):
    assert not gp.has_policy(store, store.workspace_id)
    pol = gp.ensure(store)
    assert gp.has_policy(store, store.workspace_id)
    assert pol.ops["commit"] == "allow" and pol.ops["push"] == "ask" and pol.ops["tag"] == "grant"
    assert [r.name for r in pol.rules] == ["прод-ветки", "общие ветки", "основная папка"]


def test_decide_by_branch_and_where(store):
    pol = gp.ensure(store)
    d = gp.decide(pol, "push", remote="proj/app", branch="master", where="job")
    assert d.level == "deny" and "прод-ветки" in d.rule
    assert gp.decide(pol, "push", branch="release-5.2", where="job").level == "grant"
    assert gp.decide(pol, "force_push", branch="develop").level == "deny"
    assert gp.decide(pol, "push", branch="PROJ-1-fix", where="job").level == "ask"
    assert gp.decide(pol, "commit", branch="PROJ-1-fix", where="job").level == "allow"
    assert gp.decide(pol, "commit", branch="PROJ-1-fix", where="main").level == "ask"


def test_repo_rules_win_over_workspace(store):
    pol = gp.ensure(store)
    pol.repos.append(gp.Repo(remote="proj/app", sync="rebase", target="develop", rules=[
        gp.Rule(name="свои", key=["PROJ"], where="job", ops={"push": "allow"}),
        gp.Rule(name="чужие", key=["*"], ops={"push": "deny"}),
    ]))
    pol.repos.append(gp.Repo(remote="proj/legacy", ops={"push": "deny", "commit": "deny"}))
    pol = gp.save(store, pol)
    assert gp.decide(pol, "push", remote="proj/app", branch="PROJ-1-x", where="job").level == "allow"
    assert gp.decide(pol, "push", remote="proj/app", branch="OTHER-2-x", where="job").level == "deny"
    # правил под ветку без ключа в репо нет → правила воркспейса, потом ops воркспейса
    assert gp.decide(pol, "push", remote="proj/app", branch="develop").level == "grant"
    assert gp.decide(pol, "push", remote="proj/app", branch="hotfix").level == "ask"
    # ops репозитория — после правил воркспейса, до ops воркспейса
    d = gp.decide(pol, "commit", remote="proj/legacy", branch="x", where="job")
    assert d.level == "deny" and "proj/legacy" in d.rule
    assert gp.decide(pol, "commit", remote="proj/legacy", branch="master").rule.startswith("воркспейс")
    assert gp.sync_mode(pol, "proj/app") == "rebase" and gp.sync_mode(pol, "proj/legacy") == "merge"
    assert gp.target_branch(pol, "proj/app") == "develop"


def test_legacy_push_protected_becomes_grant_rule(store):
    store.set_workspace_settings(store.workspace_id, {"push.protected": "master,develop,rc-*"})
    pol = gp.ensure(store)
    shared = next(r for r in pol.rules if r.name == "общие ветки")
    assert shared.branch == ["develop", "rc-*"] and shared.ops["push"] == "grant"


def test_local_merge_inherits_effective_sync_until_explicitly_configured(store):
    pol = gp.ensure(store)
    repo = gp.Repo(remote="proj/app", rules=[gp.Rule(name="frozen", branch=["frozen/*"], ops={"sync": "deny"})])
    pol.repos.append(repo)
    pol.ops["sync"] = "grant"
    gp.save(store, pol)

    def decision(branch, where="main", op="local_merge"):
        saved = gp.from_toml(gp.to_toml(gp.load(store)))
        return gp.decide(saved, op, remote=repo.remote, branch=branch, where=where)

    for branch, where, expected in [("topic", "job", "grant"), ("topic", "main", "ask"),
                                    ("master", "main", "deny"), ("frozen/custom", "job", "deny")]:
        d = decision(branch, where)
        assert (d.op, d.level) == ("local_merge", expected)
        assert decision(branch, where, "sync").rule in d.rule
    assert "local_merge" not in gp.load(store).ops

    repo.rules.append(gp.Rule(branch=["frozen/custom"], where="main", ops={"local_merge": "ask"}))
    gp.save(store, pol)
    assert decision("frozen/custom").level == "ask"
    assert decision("frozen/custom", "job").level == decision("frozen/other").level == "deny"
    assert decision("frozen/custom", op="sync").level == "deny"

    pol.ops["local_merge"] = "allow"
    repo.ops["local_merge"] = "deny"
    pol.rules.insert(0, gp.Rule(branch=["frozen/*"], ops={"local_merge": "grant"}))
    gp.save(store, pol)
    assert decision("frozen/custom").level == "ask"  # repo rule
    assert decision("frozen/other").level == "grant"  # workspace rule
    assert decision("topic").level == "deny"  # repo ops
    assert gp.decide(gp.load(store), "local_merge", remote="other/repo", branch="topic").level == "allow"


def test_add_inherits_effective_commit_without_changing_it(store):
    policy = gp.ensure(store)
    repo = gp.Repo(remote="proj/app", rules=[gp.Rule(branch=["locked/*"], ops={"commit": "deny"})])
    policy.repos.append(repo)
    gp.save(store, policy)
    loaded = gp.from_toml(gp.to_toml(gp.load(store)))
    assert "add" not in loaded.ops
    for branch, where in [("topic", "job"), ("topic", "main"), ("locked/a", "job"), ("main", "main")]:
        commit = gp.decide(loaded, "commit", remote=repo.remote, branch=branch, where=where)
        add = gp.decide(loaded, "add", remote=repo.remote, branch=branch, where=where)
        assert add.op == "add" and add.level == commit.level and commit.rule in add.rule
    repo.rules.append(gp.Rule(branch=["topic"], where="job", ops={"add": "grant"}))
    gp.save(store, policy)
    loaded = gp.load(store)
    assert gp.decide(loaded, "add", remote=repo.remote, branch="topic", where="job").level == "grant"
    assert gp.decide(loaded, "commit", remote=repo.remote, branch="topic", where="job").level == "allow"


def test_validation_errors():
    with pytest.raises(gp.PolicyError, match="уровня"):
        gp.Rule(branch=["x"], ops={"push": "maybe"}).validate()
    with pytest.raises(gp.PolicyError, match="операции"):
        gp.Rule(branch=["x"], ops={"rm": "deny"}).validate()
    with pytest.raises(gp.PolicyError, match="ничего не решает"):
        gp.Rule(branch=["x"]).validate()
    with pytest.raises(gp.PolicyError, match="where"):
        gp.Rule(where="cloud", ops={"push": "deny"}).validate()
    with pytest.raises(gp.PolicyError, match="дважды"):
        gp.Policy(repos=[gp.Repo(remote="a/b"), gp.Repo(remote="a/b")]).validate()


def test_toml_roundtrip_and_errors(store):
    pol = gp.ensure(store)
    pol.repos.append(gp.Repo(remote="proj/app", target="develop", rules=[gp.Rule(branch=["develop"],
                                                                            ops={"push": "grant"})]))
    text = gp.to_toml(pol)
    back = gp.from_toml(text)
    assert gp.to_toml(back) == text
    with pytest.raises(gp.PolicyError, match="Неизвестные поля"):
        gp.from_toml("[git]\nfoo = 1\n")
    with pytest.raises(gp.PolicyError, match="TOML"):
        gp.from_toml("[git\n")
    with pytest.raises(gp.PolicyError, match="Нет секции"):
        gp.from_toml("x = 1\n")


def test_grant_flow_one_shot_and_head_bound(store):
    pol = enable_telegram(store)
    req = gp.request_grant(store, remote="proj/app", branch="develop", op="push", head="abc", detail="3 коммита")
    assert req["new"] and gp.request_grant(store, remote="proj/app", branch="develop", op="push",
                                           head="abc")["new"] is False
    assert gp.consume_grant(store, remote="proj/app", branch="develop", op="push", head="abc") is None
    gp.answer_grant(store, req["id"], allow=True, via="telegram", policy=pol)
    with pytest.raises(gp.PolicyError, match="уже"):
        gp.answer_grant(store, req["id"], allow=True, via="cli", policy=pol)
    assert gp.consume_grant(store, remote="proj/app", branch="develop", op="push", head="other") is None
    assert gp.consume_grant(store, remote="proj/app", branch="develop", op="push", head="abc") is not None
    assert gp.consume_grant(store, remote="proj/app", branch="develop", op="push", head="abc") is None
    decisions = [a["decision"] for a in gp.audit_log(store)]
    assert "grant:granted" in decisions


@pytest.mark.parametrize("partial", [
    {"where": "main"}, {"server": "git.test"}, {"where": "any", "server": "git.test"},
    {"where": "job", "server": "git.test"}, {"where": "main", "server": "https://user:password@git.test"},
])
def test_incomplete_or_invalid_context_is_never_persisted(store, partial):
    with pytest.raises(gp.PolicyError):
        gp.request_grant(store, **GRANT, **partial)
    assert not gp.pending_grants(store)


def test_bound_grant_is_revoked_if_policy_changed_even_with_same_channel(store):
    target = dict(GRANT, where="main", server="git.test")
    req = gp.request_grant(store, **target)
    current = gp.load(store)
    gp.answer_grant(store, req["id"], allow=True, via="cli", expected_snapshot=gp.grant_snapshot(req, current))
    assert gp.available_grant(store, **target)
    current.repos.append(gp.Repo("@git.test/*", ops={"tag": "deny"}))
    gp.save(store, current)
    assert gp.grant_status(store, req["id"])["status"] == "revoked"
    assert not gp.consume_grant(store, **target)


@pytest.mark.parametrize("op", ["unknown", "", "git:", "git:!command", "git:status --help", None])
def test_unknown_operation_cannot_create_a_request(store, op):
    for create in (gp.request_grant, gp.grant_direct):
        with pytest.raises(gp.PolicyError):
            create(store, **dict(GRANT, op=op))
    assert not store.conn.execute("SELECT 1 FROM git_grants").fetchone()
    assert not gp.audit_log(store)


def test_git_extension_uses_policy_operation_syntax(store):
    req = gp.request_grant(store, **dict(GRANT, op="git:my-extension"))
    assert req["op"] == "git:my-extension"


@pytest.mark.parametrize("op, detail", [
    ("sync", "merge origin/main → topic"),
    ("git:merge", "jwu_git: git:merge abc"),
    ("commit", "jwu_git: commit abc\none file"),
    ("push", "push_origin: server=git.test url_sha256=abc"),
    ("worktree_create", "работа #1: создать копию"),
])
def test_bound_grant_is_invisible_to_legacy_matching(store, op, detail):
    from jwu.core import gitgrant

    gp.save(store, gp.Policy(ops={op: "grant"}, grant_bind="none"))
    job_id = store.create_job("APP-1", "test").id if op == "worktree_create" else None
    target = dict(GRANT, op=op, detail=detail, job_id=job_id, where="main", server="git.test")
    req = gp.request_grant(store, **target)
    assert gp.request_grant(store, **target)["id"] == req["id"]
    pending, = gp.pending_grants(store)
    assert req["detail"] == pending["detail"] == detail
    assert "[grant-" not in gitgrant._text(pending)
    gp.answer_grant(store, req["id"], via="cli", allow=True,
                    expected_snapshot=gp.grant_snapshot(pending, gp.load(store)))
    raw = store.conn.execute("SELECT * FROM git_grants WHERE id=?", (req["id"],)).fetchone()
    # 4.4.2: even a branch-wide operation and grant_bind=none require an
    # exact detail match if either side starts with the native proxy prefix.
    assert raw["detail"].startswith("jwu_git: [grant-v1:")
    for candidate in (detail, "", "rebase origin/other → topic", f"jwu_git: {op} abc"):
        assert gp._exact_grant(op, raw["detail"]) and candidate != raw["detail"]
    with pytest.raises(gp.PolicyError, match="Зарезервированный"):
        gp.request_grant(store, **dict(target, detail=raw["detail"]))
    assert not gp.consume_grant(store, **dict(target, detail=raw["detail"]))
    assert not gp.consume_grant(store, **dict(target, detail="rebase origin/other → topic"))
    assert gp.consume_grant(store, **target)["id"] == req["id"]
    assert gp._grant_row(store, req["id"])["detail"] == detail


def test_legacy_answer_or_tampered_header_cannot_activate_bound_request(store):
    target = dict(GRANT, where="main", server="git.test", detail="v1")
    req = gp.request_grant(store, **target)
    with store.job_write():
        store.conn.execute("UPDATE git_grants SET status='granted', via='cli', expires_at='2999' WHERE id=?",
                           (req["id"],))
    assert gp.grant_status(store, req["id"])["status"] == "revoked"
    assert not gp.consume_grant(store, **target)
    fresh = gp.request_grant(store, **target)
    with store.job_write():
        store.conn.execute("UPDATE git_grants SET detail=? WHERE id=?", ("v1", fresh["id"]))
    with pytest.raises(gp.PolicyError, match="Контекст"):
        gp.answer_grant(store, fresh["id"], via="cli", allow=True)
    assert gp.request_grant(store, **target)["id"] != fresh["id"]


def test_grant_expires_and_via_restricted(store):
    pol = gp.ensure(store)
    g = gp.grant_direct(store, remote="proj/app", branch="develop", op="push", policy=pol)
    past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE git_grants SET expires_at = ? WHERE id = ?", (past, g["id"]))
    assert gp.consume_grant(store, remote="proj/app", branch="develop", op="push") is None
    pol.grant_via = ["telegram"]
    pol = gp.save(store, pol)
    req = gp.request_grant(store, remote="proj/app", branch="develop", op="push")
    with pytest.raises(gp.PolicyError, match="выключен"):
        gp.answer_grant(store, req["id"], allow=True, via="cli", policy=pol)


def _age(store, grant_id, minutes):
    old = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    store.conn.execute("UPDATE git_grants SET created_at = ? WHERE id = ?", (old, grant_id))
    store.conn.commit()


def test_request_expires_without_answer(store):
    from jwu.core import gitgrant

    pol = gp.ensure(store)
    assert pol.request_ttl == 900
    req = gp.request_grant(store, remote="proj/app", branch="develop", op="push", head="h")
    _age(store, req["id"], 10)
    assert [r["id"] for r in gp.pending_grants(store)] == [req["id"]]     # ещё живой
    _age(store, req["id"], 16)
    assert gp.pending_grants(store) == []
    with pytest.raises(gp.PolicyError, match="истёк"):
        gp.answer_grant(store, req["id"], allow=True, via="cli", policy=pol)
    assert gp.grant_status(store, req["id"])["status"] == "expired"
    again = gp.request_grant(store, remote="proj/app", branch="develop", op="push", head="h")
    assert again["new"] and again["id"] != req["id"]                      # агент спросит заново
    assert "grant:expired" in [a["decision"] for a in gp.audit_log(store)]


def test_request_ttl_setting_and_old_schema(store):
    pol = gp.ensure(store)
    pol.request_ttl = 3600
    gp.save(store, pol)
    assert gp.load(store).request_ttl == 3600
    assert gp.from_toml(gp.to_toml(gp.load(store))).request_ttl == 3600
    with pytest.raises(gp.PolicyError, match="request_ttl"):
        gp.Policy(request_ttl=5).validate()
    # база до 3.0.2 — без колонки: добавляется сама, политика читается
    store.conn.execute("ALTER TABLE git_policy DROP COLUMN request_ttl")
    gp.ensure_schema(store.conn)
    assert gp.load(store).request_ttl == 900


@pytest.mark.parametrize("url, slug", [
    ("ssh://git@git.example:7999/proj/app.git", "proj/app"),
    ("https://git.example/scm/PROJ/app.git", "proj/app"),
    ("git@github.com:me/demo.git", "me/demo"),
    ("https://github.com/me/demo", "me/demo"),
    ("", ""),
])
def test_remote_slug(url, slug):
    assert gp.remote_slug(url) == slug


def test_branch_key():
    assert gp.branch_key("feature/PROJ-12-fix") == "PROJ"
    assert gp.branch_key("develop") == ""


def test_memory_export_import_keeps_local_policy(store, tmp_path):
    from jwu.core import memory

    pol = gp.ensure(store)
    pol.ops["push"] = "deny"
    gp.save(store, pol)
    memory.export_memory(store, tmp_path / "mem")
    assert (tmp_path / "mem" / "work" / "git-policy.toml").exists()
    other = Store(tmp_path / "o.db")
    try:
        rep = memory.import_memory(other, tmp_path / "mem")
        other.use_workspace(other.get_workspace_by_slug("work").id)
        assert rep.skipped.get("git_policy") == 1
        assert not gp.has_policy(other, other.workspace_id)
        gp.save(other, gp.from_toml((tmp_path / "mem/work/git-policy.toml").read_text()))
        assert gp.load(other).ops["push"] == "deny"
        rep = memory.import_memory(other, tmp_path / "mem")
        assert rep.skipped.get("git_policy") == 1
    finally:
        other.close()


def test_bot_buttons_answer_grant(store, monkeypatch):
    from jwu.core import gitgrant

    enable_telegram(store)
    req = gp.request_grant(store, remote="proj/app", branch="develop", op="push", head="h", detail="2 коммита")
    monkeypatch.setattr(gitgrant, "_sender", lambda _: SimpleNamespace(chat_id=42, close=lambda: None))
    mk = gitgrant.markup(req, 600, gp.grant_snapshot(req, gp.load(store)))
    ok, no = [b["callback_data"] for b in mk["inline_keyboard"][0]]
    assert ok.startswith(f"git:ok:{store.workspace_id}:{req['id']}:") and len(ok) <= 64
    assert "Нужен допуск" in gitgrant._text(req) and "2 коммита" in gitgrant._text(req)
    text, _ = gitgrant.handle_callback(store, ok, owner_chat="42")
    assert text.startswith("✅ Разрешено")
    text, _ = gitgrant.handle_callback(store, no, owner_chat="42")
    assert "уже" in text
    req2 = gp.request_grant(store, remote="proj/app", branch="develop", op="push", head="h2")
    assert "устарела" in gitgrant.handle_callback(store, f"git:no:{req2['id']}", owner_chat="42")[0]
    deny = gitgrant.markup(req2, 600, gp.grant_snapshot(req2, gp.load(store)))["inline_keyboard"][0][1]
    assert gitgrant.handle_callback(store, deny["callback_data"], owner_chat="42")[0].startswith("⛔")
    assert gitgrant.handle_callback(store, "git:zzz", owner_chat="42")[0] == "Кнопка допуска устарела."


def test_grant_button_only_for_private_recipient(store, monkeypatch):
    from jwu.core import bot, gitgrant

    enable_telegram(store)
    calls = []
    sender = SimpleNamespace(chat_id="42", token="fixture", close=lambda: None, answer_callback=lambda *args: calls.append(args),
                             edit=lambda *args, **kw: None, send=lambda *args, **kw: None)
    monkeypatch.setattr(gitgrant, "_sender", lambda _: sender)
    req = gp.request_grant(store, **GRANT)
    assert gitgrant.notify(store, req)
    data = gitgrant.markup(req, 600, gp.grant_snapshot(req, gp.load(store)))["inline_keyboard"][0][0]["callback_data"]

    def press(uid=42, kind="private", is_bot=False):
        cq = {"id": "fixture", "from": {"id": uid, "is_bot": is_bot}, "data": data,
              "message": {"chat": {"id": 42, "type": kind}, "message_id": 1}}
        return bot.handle_callback({"callback_query": cq}, store=store, sender=sender, cfg=None)

    assert press(43) is None and press(kind="group") is None and press(is_bot=True) is None
    assert not calls
    assert "изменился" in gitgrant.handle_callback(store, data, owner_chat="43")[0]
    sender.token = "replacement"
    assert "изменился" in press()["reply"]
    assert not gitgrant.notify(store, req)
    sender.token = "fixture"
    assert gp.grant_status(store, req["id"])["status"] == "pending"
    assert "Разрешено" in press()["reply"]
    assert "уже" in press()["reply"]


def test_private_grant_delivery_and_lost_reply(store, monkeypatch):
    from jwu.core import bot, gitgrant, notify

    enable_telegram(store)
    deliveries = []
    req = gp.request_grant(store, **GRANT, detail="fixture")

    def lost(*args, **kw):
        raise notify.NotifyError("offline")

    sender = SimpleNamespace(chat_id="-42", token="fixture", close=lambda: None, answer_callback=lambda *a: None,
                             edit=lost, send=lambda text, markup=None: deliveries.append((text, markup)))
    monkeypatch.setattr(notify, "notifier_from_config", lambda cfg: sender)
    assert not gitgrant.notify(store, req) and not deliveries
    sender.chat_id = "42"
    assert gitgrant.notify(store, req)
    text, markup = deliveries.pop()
    assert req["head_sha"] in text and req["detail"] in text
    data = markup["inline_keyboard"][0][0]["callback_data"]
    cq = {"id": "fixture", "from": {"id": 42, "is_bot": False}, "data": data,
          "message": {"chat": {"id": 42, "type": "private"}, "message_id": 1}}
    for _ in range(2):
        bot.handle_callback({"callback_query": cq}, store=store, sender=sender, cfg=None)
    assert gp.grant_status(store, req["id"])["status"] == "granted"
    assert sum(r["decision"] == "grant:granted" for r in gp.audit_log(store)) == 1
    assert gp.consume_grant(store, **GRANT)
    assert not gp.consume_grant(store, **GRANT)


def test_changed_owner_preview_and_agent_terminal(store, monkeypatch):
    from jwu.cli import main

    monkeypatch.setattr(main.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(main.sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("OPENCODE_SESSION_ID", "fixture")
    assert not main._owner_terminal()
    req = gp.request_grant(store, **GRANT)
    with pytest.raises(gp.PolicyError, match="терминал"):
        main._answer_git_request(store, req["id"], deny=False)
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)

    def change(*args, **kwargs):
        with Store(store.path, store.workspace_id) as peer:
            policy = gp.load(peer)
            policy.grant_ttl += 60
            gp.save(peer, policy)
        return True

    monkeypatch.setattr(main.typer, "confirm", change)
    with pytest.raises(gp.PolicyError, match="изменились"):
        main._answer_git_request(store, req["id"], deny=False)
    assert gp.grant_status(store, req["id"])["status"] == "pending"
    monkeypatch.setattr(main.typer, "confirm", lambda *a, **k: True)
    assert main._answer_git_request(store, req["id"], deny=False)["status"] == "granted"


def test_cli_policy_rules_and_check(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from jwu.cli import main as cli

    monkeypatch.setenv("JWU_DB_PATH", str(tmp_path / "c.db"))
    run = lambda *a: CliRunner().invoke(cli.app, ["-W", "work", "git", *a])  # noqa: E731
    r = run("policy", "show")
    assert r.exit_code == 0 and "встроенная" in r.output
    assert run("policy", "init", "--no-discover").exit_code == 0
    assert run("repo", "set", "PROJ/App", "--target", "develop", "--sync", "rebase").exit_code == 0
    r = run("rule", "add", "--repo", "proj/app", "--key", "PROJ", "--where", "job", "--op", "push=allow")
    assert r.exit_code == 0, r.output
    r = run("policy", "check", "push", "--repo", "proj/app", "--branch", "PROJ-1-x", "--where", "job")
    assert "allow" in r.output and "proj/app" in r.output
    assert run("rule", "add", "--op", "push=sometimes").exit_code == 2
    assert run("rule", "rm", "9").exit_code == 2
    r = run("policy", "show", "--toml")
    assert 'remote = "proj/app"' in r.output and 'sync = "rebase"' in r.output
    assert run("grant", "1").exit_code == 2                 # не терминал — допуска нет


def test_bot_button_answers_grant_of_other_workspace(store, monkeypatch):
    """Запрос без своего бота не пересылается и не подтверждается из чужого чата."""
    from jwu.core import gitgrant, notify, workspaces

    other = store.create_workspace("lab", name="Лаборатория")
    home = store.workspace_id
    store.use_workspace(other.id)
    enable_telegram(store)
    req = gp.request_grant(store, remote="proj/lab", branch="develop", op="push")
    monkeypatch.setattr(workspaces, "config_for_workspace", lambda store, ws: ws.id)
    foreign = SimpleNamespace(chat_id=42, token="fixture", close=lambda: None)
    monkeypatch.setattr(notify, "notifier_from_config", lambda wid: foreign if wid == home else None)
    assert gitgrant._sender(store) is None
    assert not gitgrant.notify(store, req)
    ok = gitgrant.markup(req, 600, gp.grant_snapshot(req, gp.load(store)))["inline_keyboard"][0][0]["callback_data"]
    store.use_workspace(home)                       # нажали в боте «чужого» контура
    text, _ = gitgrant.handle_callback(store, ok, owner_chat="42")
    assert "устарела" in text and store.workspace_id == home
    store.use_workspace(other.id)
    assert gp.consume_grant(store, remote="proj/lab", branch="develop", op="push") is None


def test_bot_start_message_lists_local_contours(store, monkeypatch):
    from jwu.core import daemon

    work = store.get_workspace_by_slug("work")
    lab = store.create_workspace("lab", name="Лаборатория")
    monkeypatch.setattr("socket.gethostname", lambda: "synthetic-host.local")
    text = daemon.start_message(store, [work], 900, [lab])
    assert "synthetic-host" not in text and "Лаборатория" not in text and "work" not in text


def test_wait_grant_returns_when_answered(tmp_path):
    import asyncio

    from jwu.core import gitpolicy as gp
    from jwu.core.store import Store

    st = Store(tmp_path / "s.db")
    st.use_workspace(st.get_workspace_by_slug("work").id)
    gp.ensure_schema(st.conn)
    req = gp.request_grant(st, remote="proj/app", branch="main", op="tag")
    gid = int(req["id"])
    assert gp.grant_status(st, gid)["status"] == "pending"
    assert gp.grant_status(st, gid)["expires_in"] > 0

    calls = []

    async def fake_sleep(_):
        calls.append(1)
        if len(calls) == 2:
            gp.answer_grant(st, gid, allow=True, via="cli")

    out = asyncio.run(gp.wait_grant(st, gid, 60, step=1, sleep=fake_sleep))
    assert out["status"] == "granted" and len(calls) == 2

    req2 = gp.request_grant(st, remote="proj/app", branch="main", op="push")
    out = asyncio.run(gp.wait_grant(st, int(req2["id"]), 3, step=1, sleep=lambda _: asyncio.sleep(0)))
    assert out["status"] == "pending" and out["waited"] == 3

    async def deny(_):
        gp.answer_grant(st, int(req2["id"]), allow=False, via="cli")

    assert asyncio.run(gp.wait_grant(st, int(req2["id"]), 60, step=1, sleep=deny))["status"] == "denied"
    st.close()
