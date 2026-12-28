"""A review launch checks a local snapshot; only the selected worker can claim it."""

import json

import pytest

from jwu.core import syncstate, todo
from jwu.core.job_access import session_key
from jwu.core.models import PR
from jwu.core.store import Store
from jwu.web import board
from jwu.web.server import Dashboard


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr(board, "_launch_paths", lambda *args: {})
    root = tmp_path.resolve() / "demo"
    root.mkdir()
    with Store(tmp_path / "demo.db") as db:
        ws = db.create_workspace("demo", provider="jira", bitbucket_enabled=True)
        db.use_workspace(ws.id)
        db.add_workspace_path(ws.id, str(root))
        run = db.start_sync_run(["prs:review", "prs:mine"])
        for repo, task in [("a", "XX-1"), ("b", "XX-1"), ("c", "")]:
            db.save_pr_snapshot(run, PR(id=7, project="P", repository=repo, state="OPEN",
                                        title=f"{task} private-title".strip(), latest_commit=repo * 40,
                                        my_review_status="UNAPPROVED"), ["review"])
        db.save_pr_snapshot(run, PR(id=8, project="P", repository="a", state="OPEN",
                                    conflicted=True), ["mine"])
        db.finish_sync_run(run, {"prs:review": 3, "prs:mine": 1})
        syncstate.record(db, ws.id)
        with Dashboard(db.path, ["demo"], rpc_only=True, admin=True, manual_jobs=True) as srv:
            cards = srv.dispatch("view", dict(ws="demo", page="tasks"))["data"]["cards"]
            previews = {c["key"]: c["preview"] for c in cards}
            selection = [previews[key] for key in ("P/b#7", "P/a#7", "P/c#7")]
            req = dict(ws="demo", directory=str(root), payload=dict(
                confirmed=True, preview=dict(workspace="demo", reviews=selection)))
            yield db, srv, req, previews["P/a#8"]


def test_reviews_available_after_partial_sync_even_without_full_success(queue):
    db, srv, req, _ = queue
    db.set_workspace_meta("sync:state", "")
    syncstate.record(db, db.workspace_id, failed=["mentions"],
                     sections=["prs:review", "prs:mine", "tasks:mine", "mentions"])
    data = srv.dispatch("view", dict(ws="demo", page="tasks"))["data"]
    reviews = [c["preview"] for c in data["cards"] if c["group"] == "review"]
    assert not data["stale"] and len(reviews) == 3 and all(reviews)
    req["payload"]["preview"]["reviews"] = reviews
    assert srv.dispatch("launch-check", req)["title"]
    syncstate.record(db, db.workspace_id, failed=["prs:review"], sections=["prs:review", "tasks:mine"])
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", req)


def test_launch_checks_subset_then_worker_claims_on_its_own_board(queue):
    db, srv, req, _ = queue
    selected = req["payload"]["preview"]["reviews"]
    selected.pop()
    todo.mark_dirty(db, pr=("P", "c", 7))  # outside the confirmed subset
    initial = srv.dispatch("launch-check", req)
    assert set(initial) == {"title"} and "private-title" not in initial["title"]
    req["sessionID"] = "ses_worker"
    bound = srv.dispatch("launch-check", req)
    assert "private-title" not in json.dumps(bound)
    assert not db.list_jobs()
    who = session_key("opencode", "ses_worker")
    own = {i.key: i for i in todo.build(db, db.workspace_id, "", session=who, remember=False).items}
    keys = [p["key"] for p in selected]
    assert bound["reviews"] == [dict(primary=k, related=[], group="review", task="XX-1",
                                     revision=own[k].revision) for k in keys]
    assert all(own[p["key"]].revision != p["revision"] for p in selected)
    result = todo.take(db, db.workspace_id, "", session=who, keys=keys,
                       revisions=[own[k].revision for k in keys])
    assert not result["skipped"]
    job, = db.list_jobs()
    assert [(i["key"], i["job_id"]) for i in result["taken"]] == [(k, job.id) for k in keys]
    assert {f"{p.project}/{p.repo}#{p.pr_id}" for p in job.prs} == set(keys)
    assert job.assigned_session == who
    current = todo.build(db, db.workspace_id, "", session=who, remember=False)
    assert [i.taken["job_id"] for i in current.items if i.key in keys] == [job.id, job.id]
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", req)


def test_batch_cannot_be_taken_by_dashboard_or_another_source(queue):
    db, srv, req, _ = queue
    with pytest.raises((PermissionError, ValueError)):
        srv.dispatch("take", dict(ws="demo", payload=req["payload"]))
    with pytest.raises(PermissionError):
        srv.dispatch("launch-check", dict(req, directory="/other"))
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", dict(req, payload=dict(req["payload"], confirmed=1)))
    bound = srv.dispatch("launch-check", dict(req, sessionID="ses_worker"))
    assert [b["task"] for b in bound["reviews"]] == ["XX-1", "XX-1", ""]
    req["payload"]["preview"]["reviews"][0]["revision"] = bound["reviews"][0]["revision"]
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", dict(req, sessionID="ses_other"))
    assert not db.list_jobs()


def test_six_previews_fit_socket_frame_and_bind_in_request_order(queue):
    db, srv, req, _ = queue
    run = db.start_sync_run(["prs:review"])
    for n in range(1, 7):
        db.save_pr_snapshot(run, PR(id=n, project="P", repository="fixture", state="OPEN",
                                    title=f"ZZ-{n} " + "я" * 500, latest_commit=str(n) * 40,
                                    my_review_status="UNAPPROVED"), ["review"])
    db.finish_sync_run(run, {"prs:review": 6})
    syncstate.record(db, db.workspace_id)
    cards = srv.dispatch("view", dict(ws="demo", page="tasks"))["data"]["cards"]
    selected = [c["preview"] for c in reversed(cards) if c["group"] == "review"]
    assert len(selected) == 6
    req["payload"]["preview"]["reviews"] = selected
    req["sessionID"] = "ses_" + "x" * 128
    frame = json.dumps(dict(action="launch-check", body=req), ensure_ascii=False, separators=(",", ":")) + "\n"
    assert len(frame.encode()) <= 65536
    result = srv.dispatch("launch-check", req)
    assert [b["primary"] for b in result["reviews"]] == [p["key"] for p in selected]
    assert not db.list_jobs()


def test_invalid_or_mixed_batch_is_rejected_as_a_whole(queue):
    db, srv, req, mine = queue
    preview = req["payload"]["preview"]
    first, second, _ = preview["reviews"]
    for invalid in [dict(preview, workspace="elsewhere"), dict(preview, key=first["key"]),
                    *(dict(preview, reviews=r) for r in (
                        [], None, first, [first, None], [first, first], [first, mine],
                        [first, dict(mine, group="review")], [first, dict(second, workspace="elsewhere")],
                        [first, dict(second, title="changed")], [first, dict(second, prs=first["prs"])],
                        [first, dict(second, heads="b" * 64)], [first, dict(second, extra=True)]))]:
        with pytest.raises(ValueError):
            srv.dispatch("launch-check", dict(req, payload=dict(confirmed=True, preview=invalid)))
    assert not db.list_jobs()


def test_custom_columns_require_one_common_section(queue):
    from jwu.core import board_groups

    db, srv, req, _ = queue
    pr = next(p for p in db.latest_prs("review") if p.repository == "c")
    pr.title = "YY-2"
    db.save_pr_snapshot(db.start_sync_run(["point"]), pr, ["review"])
    groups = [dict(name=p, rules=[dict(source="review", prefixes=[p])]) for p in ["XX", "YY"]]
    db.set_workspace_settings(db.workspace_id, {board_groups.SETTING: json.dumps(groups)})
    cards = srv.dispatch("view", dict(ws="demo", page="tasks"))["data"]["cards"]
    selected = [c["preview"] for c in cards if c["group"] == "review"]
    assert len(selected) == 3
    req["payload"]["preview"]["reviews"] = selected
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", req)
    req["payload"]["preview"]["reviews"] = [p for p in selected if p["task"] == "XX-1"]
    assert srv.dispatch("launch-check", req)["title"]
    assert not db.list_jobs()


@pytest.mark.parametrize("change", ["busy", "dirty", "stale", "head", "source"])
def test_recheck_refuses_any_changed_selection(queue, change, monkeypatch):
    db, srv, req, _ = queue
    assert srv.dispatch("launch-check", req)["title"]
    if change == "busy":
        job = db.create_job("", "busy")
        db.link_job_pr(job.id, 7, "P", "c")
    elif change == "dirty":
        todo.mark_dirty(db, pr=("P", "c", 7))
    elif change == "stale":
        db.set_workspace_meta("sync:state", json.dumps({"success": "2000-01-01T00:00:00+00:00"}))
    elif change == "head":
        pr = next(p for p in db.latest_prs("review") if p.repository == "c")
        pr.latest_commit = "d" * 40
        db.save_pr_snapshot(db.start_sync_run(["point"]), pr, ["review"])
    else:
        build = todo.build

        def swapped(*args, **kwargs):
            snapshot = build(*args, **kwargs)
            if snapshot.session != board.MANUAL:
                snapshot.session = "unrelated"
            return snapshot

        monkeypatch.setattr(todo, "build", swapped)
    with pytest.raises(ValueError):
        srv.dispatch("launch-check", dict(req, sessionID="ses_worker"))
    assert len(db.list_jobs()) == int(change == "busy")
