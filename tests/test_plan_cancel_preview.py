"""Предпросмотр отмены и повторная сверка зависимостей при записи."""

import pytest

from jwu.core import plans
from jwu.core.store import Store


@pytest.fixture
def stores(tmp_path):
    a, b = (Store(tmp_path / "plans.db") for _ in range(2))
    try:
        for store in (a, b):
            store.use_workspace(store.get_workspace_by_slug("work").id)
        for title in ("Источник", "Получатель"):
            plans.create_plan(a, title)
        plans.add_step(a, "PLAN-1", "Основа")
        plans.add_step(a, "PLAN-2", "Поставка", after=["PLAN-1/1"])
        yield a, b
    finally:
        a.close()
        b.close()


@pytest.mark.parametrize("ref,change", [("PLAN-1", plans.edit_plan), ("PLAN-1/1", plans.update_step)])
def test_confirm_once_and_preserve_history(stores, ref, change):
    store, _ = stores
    plan = plans.get_plan(store, "PLAN-1")
    before = plans.events(store, plan)
    preview = plans.cancellation_preview(store, ref)
    assert preview["affected"] == ["PLAN-2/1 зависит от PLAN-1/1"]
    token = preview["preview_token"]
    assert token
    for options in ({}, {"user_approved": True}, {"preview_token": token}):
        with pytest.raises(plans.PlanError, match="Получатель"):
            change(store, ref, status="dropped", **options)
    assert plans.events(store, plan) == before
    change(store, ref, status="dropped", preview_token=token, user_approved=True, by="owner")
    history = plans.events(store, plan)
    assert history[:len(before)] == before
    assert any(e["by"] == "owner" and preview["affected_labels"][0] in e["text"] for e in history)
    dep = plans.view(store, "PLAN-2")["steps"][0]
    assert dep["after"] == ["PLAN-1/1"]
    assert "отменённый шаг «Основа» плана «Источник»" in dep["waiting_for"][0]
    assert plans.cancellation_preview(store, ref)["affected"] == []
    change(store, ref, status="active" if ref == "PLAN-1" else "todo")
    with pytest.raises(plans.PlanError, match="устарело"):
        change(store, ref, status="dropped", preview_token=token, user_approved=True)


@pytest.mark.parametrize("ref,change", [("PLAN-1", plans.edit_plan), ("PLAN-1/1", plans.update_step)])
@pytest.mark.parametrize("remove", [True, False])
def test_stale_after_other_writer(stores, ref, change, remove):
    store, writer = stores
    token = plans.cancellation_preview(store, ref)["preview_token"]
    if remove:
        plans.update_step(writer, "PLAN-2/1", remove_after=["PLAN-1/1"])
    else:
        plans.add_step(writer, "PLAN-2", "Ещё один", after=["PLAN-1/1"])
    with pytest.raises(plans.PlanError, match="устарело"):
        change(store, ref, status="dropped", preview_token=token, user_approved=True)
    assert plans.get_plan(store, "PLAN-1").status == "active"
    assert plans.get_step(store, "PLAN-1/1")[1].status == "todo"
    if remove:
        change(store, ref, status="dropped")


def test_group_sources_and_skip_unchanged_edges(stores, tmp_path):
    store, _ = stores
    for title in ("Внутренний", "Готов", "Отменён"):
        plans.add_step(store, "PLAN-1", title)
    plans.update_step(store, "PLAN-1/2", add_after=["1"])
    proof = tmp_path / "shot.png"
    proof.write_bytes(b"x")
    plans.update_step(store, "PLAN-1/3", status="done",
                      evidence=[{"kind": "screenshot", "text": "экран", "ref": str(proof)}])
    plans.update_step(store, "PLAN-1/4", status="dropped")
    plans.update_step(store, "PLAN-2/1", add_after=["PLAN-1/2", "PLAN-1/3", "PLAN-1/4"])
    plans.add_step(store, "PLAN-2", "Закрытый", after=["PLAN-1/1"])
    plans.update_step(store, "PLAN-2/2", status="dropped")
    plans.edit_plan(store, "PLAN-2", status="paused")
    assert plans.cancellation_preview(store, "PLAN-1")["affected"] == [
        "PLAN-2/1 зависит от PLAN-1/1, PLAN-1/2"]
    assert plans.cancellation_preview(store, "PLAN-1/1")["affected"] == [
        "PLAN-1/2 зависит от PLAN-1/1", "PLAN-2/1 зависит от PLAN-1/1"]
    assert plans.cancellation_preview(store, "PLAN-1/3")["affected"] == ["PLAN-2/1 зависит от PLAN-1/3"]


def test_no_force_or_progress_bypass(stores):
    store, _ = stores
    ref = "PLAN-1/1"
    with pytest.raises(plans.PlanError, match="Подтверди"):
        plans.update_step(store, ref, status="dropped", force=True)
    token = plans.cancellation_preview(store, ref)["preview_token"]
    with pytest.raises(plans.PlanError, match="прогресса"):
        plans.update_step(store, ref, status="dropped", preview_token=token, user_approved=True,
                          expected_scope=plans.view(store, "PLAN-1")["scope_digest"])
    plans.edit_plan(store, "PLAN-2", status="dropped")
    assert plans.cancellation_preview(store, ref)["affected"] == []
    plans.update_step(store, ref, status="dropped")
