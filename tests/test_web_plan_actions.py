import json

import pytest

from jwu.core import plans
from jwu.core.store import Store
from jwu.web import plan_actions, work


@pytest.fixture
def db(tmp_path):
    with Store(tmp_path / "plans.db") as store:
        ws = store.get_workspace_by_slug("work")
        store.use_workspace(ws.id)
        plans.create_plan(store, "Поставка", "Цель", focus=True)
        yield store


def page(db, name="plan"):
    return work.view(db, db.get_workspace(db.workspace_id), name, "PLAN-1" if name == "plan" else "",
                     session="", writable=True)[name]


def send(db, op, **fields):
    payload = {"key": "PLAN-1", "version": page(db)["version"], "op": op, **fields}
    return plan_actions.apply(db, db.get_workspace(db.workspace_id), payload, session="client")


def test_round_trip_and_stale_snapshot(db, monkeypatch):
    monkeypatch.setattr(plans, "_now", lambda: "2026-01-01T00:00:00+00:00")
    assert send(db, "edit", title="Релиз", goal="") == {"ok": True}
    assert page(db)["goal"] == ""
    send(db, "add", title="Проверка", parent="", detail="Стенд")
    version = page(db, "plans")[0]["version"]
    send(db, "add", title="Прогон", parent="1")
    root, child = page(db)["steps"]
    assert (root["key"], child["key"], child["parent"]) == ("1", "2", 0)
    with pytest.raises(ValueError, match="изменился"):
        send(db, "step", version=version, step="1", title="Старое")
    send(db, "step", step="1", detail="")
    version = page(db)["version"]
    send(db, "step", step="1", title="Тест")
    send(db, "step", step="1", title="Проверка")
    assert page(db)["version"] != version
    assert page(db)["steps"][0]["detail"] == ""
    assert plans.events(db, plans.get_plan(db, 1))[-1]["by"] == "client"


def test_dashboard_rpc_permissions_and_explicit_completion(db):
    from jwu.web.server import Dashboard

    plans.add_step(db, "PLAN-1", "Шаг")
    req = dict(ws="work", payload=dict(key="PLAN-1", version=page(db)["version"], op="done",
                                      step="1", confirm="PLAN-1/1"))
    with Dashboard(db.path, ["work"], rpc_only=True) as server:
        with pytest.raises(PermissionError):
            server.dispatch("plan", req)
    with Dashboard(db.path, ["work"], rpc_only=True, plan_management=True) as server:
        result = server.dispatch("view", dict(ws="work", page="plans"))
        assert result["data"]["canManagePlans"] and not result["writable"]
        for action in ("policy", "sync", "take", "avatars", "decide", "reopen"):
            with pytest.raises(PermissionError):
                server.dispatch(action, req)
        with pytest.raises(PermissionError):
            server.dispatch("plan", {**req, "ws": "other"})
        assert server.dispatch("plan", req)["ok"]
        assert not server.dispatch("plan", req)["ok"]
    step = page(db)["steps"][0]
    assert step["state"] == "done" and step["evidence"][0]["kind"] == "owner"


def test_done_respects_evidence_waits_and_children(db):
    plans.add_step(db, "PLAN-1", "Шаг", key="4а", waits=["password=hidden"], needs=["tests"])
    plans.add_step(db, "PLAN-1", "Подшаг", parent="4а")
    with pytest.raises(ValueError):
        send(db, "done", step="4а")
    proof = [{"kind": "tests", "text": "Прогон", "ref": "https://example.org/tests"}]
    plans.update_step(db, "PLAN-1/4а", evidence=proof)
    with pytest.raises(ValueError):
        send(db, "done", step="4а")
    plans.update_step(db, "PLAN-1/1", evidence=proof)
    send(db, "done", step="1")
    with pytest.raises(ValueError) as exc:
        send(db, "done", step="4а")
    assert "hidden" not in str(exc.value)
    plans.update_step(db, "PLAN-1/4а", resolve_waits=[0])
    send(db, "done", step="4а")
    assert page(db)["steps"][0]["state"] == "done"
    with pytest.raises(ValueError):
        send(db, "done", step="4а")


@pytest.mark.parametrize("op,fields", [
    ("edit", {}), ("edit", {"title": " "}), ("edit", {"goal": 3}), ("edit", {"title": "x\nx"}),
    ("add", {"title": "x", "parent": "PLAN-2/1"}), ("add", {"title": "x", "detail": "a" * 2001}),
    ("step", {"step": "PLAN-2/1", "title": "x"}), ("step", {"step": "1", "detail": "token=hidden"}),
    ("done", {"step": "1", "force": True}), ("done", {"step": "1", "force": "true"}),
    ("delete", {}), ("delete", {"confirm": "PLAN-2"}), ("edit", {"workspace": "jwu", "title": "x"}),
    ("edit", {"title": "x", "key": "1"}), ("edit", {"title": "x", "version": ""}), ("other", {}),
])
def test_invalid_request_is_atomic(db, op, fields):
    plans.add_step(db, "PLAN-1", "Шаг")
    plans.create_plan(db, "Другой")
    plans.add_step(db, "PLAN-2", "Другой шаг")
    before = page(db, "plans")
    with pytest.raises(ValueError):
        send(db, op, **fields)
    assert page(db, "plans") == before


def test_workspace_and_snapshot_cannot_be_swapped(db):
    payload = dict(key="PLAN-1", version=page(db)["version"], op="edit", title="Замена")
    other = db.create_workspace("jwu")
    with pytest.raises(ValueError):
        plan_actions.apply(db, other, payload, session="")
    db.use_workspace(other.id)
    plans.create_plan(db, "Поставка", "Цель", focus=True)
    with pytest.raises(ValueError, match="изменился"):
        plan_actions.apply(db, other, payload, session="")
    send(db, "edit", title="Обновлено")
    assert page(db)["title"] == "Обновлено"


def test_masked_and_truncated_fields_are_preserved(db):
    plans.edit_plan(db, "PLAN-1", goal="password=hidden")
    plans.add_step(db, "PLAN-1", "Шаг", detail="а" * 2001)
    plans.add_step(db, "PLAN-1", "Секрет", key="token=hidden")
    assert "hidden" not in json.dumps(page(db))
    assert page(db)["steps"][1]["key"] == ""
    with pytest.raises(ValueError):
        send(db, "step", step="token=hidden", title="Замена")
    with pytest.raises(ValueError):
        send(db, "edit", goal="Новая")
    with pytest.raises(ValueError):
        send(db, "step", step="1", detail="")
    send(db, "edit", title="Новое")
    assert plans.get_plan(db, 1).goal == "password=hidden"


def test_create_finish_archive_and_restore(db):
    ws = db.get_workspace(db.workspace_id)
    result = plan_actions.apply(db, ws, {"op":"create", "title":"Новый"}, session="")
    assert result == {"ok": True, "key": "PLAN-2"}
    send(db, "finish", confirm="PLAN-1")
    assert page(db)["status"] == "done"
    send(db, "delete", confirm="PLAN-1")
    assert work.view(db, ws, "plans", "", session="", writable=True)["archive"][0]["key"] == "PLAN-1"
    send(db, "restore", confirm="PLAN-1")
    assert page(db)["status"] == "active"


def test_delete_keeps_history_and_can_be_reversed(db):
    send(db, "add", title="Шаг")
    old = page(db)
    send(db, "delete", confirm="PLAN-1")
    assert page(db, "plans") == []
    assert page(db)["status"] == "dropped"
    assert len(page(db)["history"]) > len(old["history"])
    with pytest.raises(ValueError):
        send(db, "edit", title="Замена")
    plans.edit_plan(db, "PLAN-1", status="active")
    assert page(db, "plans")[0]["steps"] == old["steps"]
    with pytest.raises(ValueError):
        send(db, "delete", confirm="PLAN-1", version=old["version"])


def test_delete_refuses_new_dependents(db):
    send(db, "add", title="Шаг")
    version = page(db)["version"]
    plans.create_plan(db, "Зависимый")
    plans.add_step(db, "PLAN-2", "password=hidden", after=["PLAN-1/1"])
    with pytest.raises(ValueError) as exc:
        send(db, "delete", confirm="PLAN-1", version=version)
    assert "hidden" not in str(exc.value)
    assert page(db)["status"] == "active"


def test_finish_confirms_only_open_steps_and_keeps_history(db):
    send(db, "add", title="Готово")
    send(db, "done", step="1", confirm="PLAN-1/1")
    plans.add_step(db, "PLAN-1", "Источник", waits=["Ответ"])
    plans.add_step(db, "PLAN-1", "Подшаг", parent="2")
    plans.add_step(db, "PLAN-1", "Зависимый", after=["2"])
    plans.add_step(db, "PLAN-1", "Отменён")
    plans.update_step(db, "PLAN-1/5", status="dropped")
    before = page(db)
    assert [s["open"] for s in before["steps"]] == [False, True, True, True, False]
    for fields in ({}, {"cancel_open": "1"}):
        with pytest.raises(ValueError, match="Подтвердите отмену"):
            send(db, "finish", confirm="PLAN-1", **fields)
        assert page(db) == before
    send(db, "finish", confirm="PLAN-1", cancel_open="3")
    result = page(db)
    assert result["status"] == "done"
    assert [s["state"] for s in result["steps"]] == ["done"] + ["dropped"] * 4
    assert result["steps"][0]["evidence"] == before["steps"][0]["evidence"]
    assert result["history"][4:] == before["history"]


def test_finish_rechecks_dependencies_and_rolls_back(db):
    send(db, "add", title="Источник")
    send(db, "add", title="Другой шаг")
    before = page(db)
    send(db, "step", step="2", title="Замена")
    with pytest.raises(ValueError, match="изменился"):
        send(db, "finish", confirm="PLAN-1", version=before["version"], cancel_open="2")
    before = page(db)
    plans.create_plan(db, "Зависимый")
    plans.add_step(db, "PLAN-2", "password=hidden", after=["PLAN-1/1"])
    with pytest.raises(ValueError, match="зависимости") as exc:
        send(db, "finish", confirm="PLAN-1", version=before["version"], cancel_open="2")
    assert "hidden" not in str(exc.value)
    assert page(db) == before


@pytest.mark.parametrize("op,fields,status", [("delete", {}, "dropped"), ("finish", {"cancel_open": "1"}, "done")])
def test_preserves_assigned_job(db, op, fields, status):
    send(db, "add", title="Шаг")
    with db.job_write():
        job = db.create_assigned_job("item", "owner", "Работа")
    plans.link_job(db, "PLAN-1/1", job.id)
    before = db.get_job(job.id)
    send(db, op, confirm="PLAN-1", **fields)
    assert db.get_job(job.id) == before
    assert page(db)["status"] == status
    assert page(db)["steps"][0]["jobs"] == [job.id]


def test_rollback_on_history_failure(db, monkeypatch):
    send(db, "add", title="Шаг")
    before = page(db)

    def fail(*args):
        assert db.conn.in_transaction
        raise plans.PlanError("password=hidden")

    monkeypatch.setattr(plans, "_event", fail)
    with pytest.raises(ValueError) as exc:
        send(db, "step", step="1", title="Замена")
    assert "hidden" not in str(exc.value)
    assert page(db) == before
