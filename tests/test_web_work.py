import json

import pytest

from jwu.core import plans
from jwu.core.models import PR, BuildStatus, Issue
from jwu.core.store import Store
from jwu.web import work


@pytest.fixture
def scope(tmp_path):
    store = Store(tmp_path / "work.db")
    try:
        ws = store.get_workspace_by_slug("work")
        store.use_workspace(ws.id)
        yield store, ws
    finally:
        store.close()


def read(scope, page, item="", writable=False):
    store, ws = scope
    store.conn.execute("PRAGMA query_only=ON")
    try:
        return work.view(store, ws, page, item, session="", writable=writable)
    finally:
        store.conn.execute("PRAGMA query_only=OFF")


def test_local_journal_resources_and_plans(scope, monkeypatch):
    store, _ = scope
    assert read(scope, "jobs") == {"jobs": []}
    assert read(scope, "plans") == {"plans": [], "archive": []}
    job = store.create_job("UI-8", "Форма")
    store.add_job_record(job.id, "PLAN-1/1 password=hidden")
    store.add_job_record(job.id, "Нужен ответ", kind="blocker")
    store.add_job_resource(job.id, "port", "8080", {"secret": "hidden"})
    plans.create_plan(store, "Подготовка")
    plans.add_step(store, "PLAN-1", "Макет")
    plans.create_plan(store, "Поставка")
    plans.add_step(store, "PLAN-2", "Сборка", after=["PLAN-1/1"])
    plans.add_step(store, "PLAN-2", "Проверка")
    plans.add_step(store, "PLAN-2", "Браузер", parent="2")
    plans.link_job(store, "PLAN-2/1", job.id)
    assert len(read(scope, "plans")["plans"]) == 2
    assert read(scope, "jobs")["jobs"][0]["task"] == "UI-8"
    monkeypatch.setattr(store, "list_jobs", lambda: pytest.fail("full journal scan"))
    data = read(scope, "job", str(job.id))["job"]
    assert data["blocker"] == ["Нужен ответ"]
    assert data["resources"][0]["ref"] == "8080"
    assert data["checks"] == []
    assert data["plans"][0]["label"] == "План: Поставка 1/2"
    assert "hidden" not in json.dumps(data)
    assert "PLAN-" not in json.dumps(data["journal"])
    monkeypatch.setattr(plans, "list_plans", lambda *_: pytest.fail("all plans"))
    detail = read(scope, "plan", "PLAN-2")
    assert detail["plan"]["title"] == "Поставка"
    assert detail["plan"]["label"] == "План: Поставка"
    assert detail["jobs"][0]["id"] == job.id
    first, second, child = detail["plan"]["steps"]
    assert first["state"] == "blocked"
    assert first["after"][0]["label"] == "План: Подготовка 1/1 · Макет"
    assert second["label"] == child["label"] == "План: Поставка 2/2"
    assert second["position"] == child["position"] == child["main_steps"] == 2
    assert child["parent"] == 1
    assert detail["plan"]["history"]


def test_job_cards(scope):
    store, ws = scope
    with store.job_write():
        job = store.create_assigned_job("private-object", "private-session", "Форма")
    store.link_job_pr(job.id, 7, "private-project", "web")
    plans.create_plan(store, "Поставка")
    for key in ("1", "2", "3"):
        plans.add_step(store, "PLAN-1", "Сборка")
        plans.link_job(store, "PLAN-1/" + key, job.id)
    store.conn.execute("UPDATE plan_steps SET status='done' WHERE key='1'")
    store.conn.execute("UPDATE plan_steps SET status='dropped' WHERE key='3'")
    for branch, removed in (("private-old", "removed"), ("feature/ui", "")):
        store.conn.execute(
            "INSERT INTO job_resources(workspace_id,job_id,kind,ref,meta,created_at,removed_at) "
            "VALUES (?,?,'worktree','/private-tree',?,'',?)",
            (ws.id, job.uid, json.dumps(dict(repo="/private-repo", branch=branch)), removed))
    store.conn.commit()
    card = read(scope, "jobs")["jobs"][0]
    assert card["branch"] == "feature/ui"
    assert card["assignment"] == "assigned"
    assert card["plans"] == [dict(key="PLAN-1", title="Поставка", label="План: Поставка")]
    assert card["prs"] == [dict(repo="web", number=7)]
    assert "private-" not in json.dumps(card)
    assert "lifecycle_token" not in card
    store.conn.execute("UPDATE plan_steps SET status='doing' WHERE key='2'")
    store.conn.commit()
    assert read(scope, "jobs")["jobs"][0]["plans"][0]["label"] == "План: Поставка 2/2"
    store.conn.execute("UPDATE jobs SET num=90 WHERE id=?", (job.uid,))
    store.conn.commit()
    fresh = store.create_job("", "Новая")
    store.conn.execute("UPDATE jobs SET num=? WHERE id=?", (job.id, fresh.uid))
    store.conn.commit()
    card = next(r for r in read(scope, "jobs")["jobs"] if r["id"] == job.id)
    assert card["assignment"] == "manual"
    assert card["branch"] == "" and card["plans"] == card["prs"] == []


def test_worktree_transfer_is_not_physical_removal(scope):
    store, ws = scope
    old, new = store.create_job("A-1"), store.create_job("A-2")
    for owner, previous, removed in [(old, [], "yesterday"), (new, [old.uid], "")]:
        store.conn.execute(
            "INSERT INTO job_resources(workspace_id,job_id,kind,ref,meta,created_at,removed_at) "
            "VALUES (?,?,'worktree','/tree',?,'',?)",
            (ws.id, owner.uid, json.dumps(dict(previous_jobs=previous)), removed))
    store.conn.commit()
    assert read(scope, "job", str(old.id))["job"]["resources"][0]["status"] == "Передана другой работе"
    assert read(scope, "job", str(new.id))["job"]["resources"][0]["status"] == "Унаследована"


def test_cards_batch_plan_references(scope):
    store, _ = scope
    counts = []
    for i in range(1, 4):
        plans.create_plan(store, f"План {i}")
        plans.add_step(store, f"PLAN-{i}", "Макет")
        job = store.create_job("", f"PLAN-{i}/1")
        plans.link_job(store, f"PLAN-{i}/1", job.id)
        queries = []
        store.conn.set_trace_callback(queries.append)
        try:
            cards = read(scope, "jobs")["jobs"]
        finally:
            store.conn.set_trace_callback(None)
        counts.append(len(queries))
        assert all("Макет" in row["title"] for row in cards)
    assert len(set(counts)) == 1


def test_job_task_snapshot_and_last_record_time(scope, monkeypatch):
    store, ws = scope
    job = store.create_job("UI-9", "Форма")
    store.add_job_record(job.id, "Готово")
    store.set_job_status(job.id, "done")
    monkeypatch.setattr(store, "latest_issues", lambda: [
        Issue(key="UI-9", summary="Задача", assignee="Ира", description="Проверить форму"),
        Issue(key="UI-8", assignee="Другой"),
    ])
    row = read(scope, "jobs")["jobs"][0]
    assert row["assignee"] == "Ира"
    assert "description" not in row
    detail = read(scope, "job", str(job.id))
    assert detail["provider"] == ws.provider
    assert detail["job"]["description"] == "Проверить форму"
    assert row["title"] == detail["job"]["title"] == "Форма"
    assert row["last_time"] == detail["job"]["journal"][0]["time"]


def test_untitled_job_uses_current_safe_issue_summary(scope, monkeypatch):
    store, _ = scope
    job = store.create_job("UI-9", "")
    issues = []
    monkeypatch.setattr(store, "latest_issues", lambda: issues)
    for summary, expected in [("Новая форма", "Новая форма"),
                              ("password=example", "[скрыты чувствительные данные]")]:
        issues[:] = [Issue(key="UI-9", summary=summary, description="Описание")]
        assert read(scope, "jobs")["jobs"][0]["title"] == expected
        assert read(scope, "job", str(job.id))["job"]["title"] == expected
    assert store.get_job(job.id).title == ""


def test_owner_confirmation_and_original_generation(scope):
    store, ws = scope
    job = store.create_job("", "Форма")
    store.set_job_status(job.id, "paused")
    assert "lifecycle_token" not in read(scope, "job", str(job.id))["job"]
    token = read(scope, "job", str(job.id), True)["job"]["lifecycle_token"]
    payload = dict(job_id=job.id, lifecycle_token=token, user_approved=True)
    for overrides in ({"user_approved": 1}, {"lifecycle_token": "other"}, {"job_id": True}):
        with pytest.raises(ValueError):
            work.reopen(store, ws, payload | overrides, session="browser")
    assert store.get_job(job.id).status == "paused"
    assert work.reopen(store, ws, payload, session="")["status"] == "active"
    assert store.get_job(job.id).assignment == "manual"
    store.set_job_status(job.id, "paused")
    with pytest.raises(ValueError):
        work.reopen(store, ws, payload, session="browser")


def test_checks_are_historical(scope, monkeypatch):
    store, _ = scope
    job = store.create_job("", "Проверки")
    store.add_job_record(job.id, "Браузер", kind="test-fail")
    store.link_job_pr(job.id, 3, "UI", "web")
    monkeypatch.setattr(store, "latest_prs", lambda: [
        PR(id=3, project="UI", repository="web", builds=[BuildStatus(key="test", state="FAILED")]),
        PR(id=3, project="UI", repository="other", title="Чужой PR"),
    ])
    data = read(scope, "job", str(job.id))["job"]
    assert data["checks"] == [{"kind": "test-fail", "text": "Браузер"}]
    assert data["prs"][0]["snapshot"]["ci"][0]["state"] == "FAILED"


def test_no_browser_assignment(scope):
    store, ws = scope
    with store.job_write():
        job = store.create_assigned_job("object-key", "private-session", "Форма")
    for status in ("active", "paused"):
        store.set_job_status(job.id, status)
        data = read(scope, "job", str(job.id), True)["job"]
        assert data["assignment"] == ("assigned" if status == "active" else "unassigned")
        assert "lifecycle_token" not in data
        assert "private-session" not in json.dumps(data)
        payload = dict(job_id=job.id, lifecycle_token=store.get_job(job.id).lifecycle_token,
                       user_approved=True, assign_current=True)
        with pytest.raises(ValueError):
            work.reopen(store, ws, payload, session="browser")
        assert store.get_job(job.id).status == status
    store.set_job_status(job.id, "done")
    assert read(scope, "job", str(job.id))["job"]["assignment"] == "closed"
    with store.job_write():
        vacant = store.create_assigned_job("vacant", "", "Без исполнителя")
    assert read(scope, "job", str(vacant.id))["job"]["assignment"] == "unassigned"


@pytest.mark.parametrize("page,item", [("jobs", "1"), ("job", "-1"), ("job", "1"), ("plan", "PLAN-1")])
def test_invalid_or_missing_address(scope, page, item):
    with pytest.raises(ValueError, match="не найден"):
        read(scope, page, item)
