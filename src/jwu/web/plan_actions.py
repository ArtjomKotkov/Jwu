"""Dashboard plan commands. The HTTP boundary authorizes the caller."""
from graphlib import CycleError, TopologicalSorter
import re
import sqlite3

from ..core import plans
from . import work


_FIELDS = {
    "edit": {"title", "goal"},
    "add": {"title", "detail", "parent"},
    "step": {"step", "title", "detail"},
    "done": {"step", "confirm"},
    "delete": {"confirm"},
    "restore": {"confirm"},
    "finish": {"confirm", "cancel_open"},
}


def _validate(payload):
    if not isinstance(payload, dict) or not all(isinstance(v, str) for v in payload.values()):
        raise ValueError("Неверный формат запроса")
    op = payload.get("op")
    if op == "create" and "title" in payload and set(payload) <= {"op", "title", "goal"}:
        return
    if (op not in _FIELDS or set(payload) - {"key", "version", "op"} - _FIELDS[op]
            or not re.fullmatch(r"PLAN-[1-9][0-9]{0,17}", payload.get("key", ""))
            or not re.fullmatch(r"[0-9a-f]{64}", payload.get("version", ""))):
        raise ValueError("Проверьте параметры операции с планом")
    if op in ("delete", "restore", "finish") and payload.get("confirm") != payload["key"]:
        raise ValueError("Подтвердите действие ключом плана")
    if op == "add" and "title" not in payload:
        raise ValueError("Укажите название шага")


def _changes(store, payload, current=None):
    changes = {}
    for field in ("title", "goal", "detail"):
        if field not in payload:
            continue
        limit = 2000 if field == "detail" else 500
        raw = payload[field]
        if len(raw) > limit or re.search(r"[\x00-\x08\x0b-\x1f\x7f\ud800-\udfff]", raw):
            raise ValueError("Проверьте длину и символы в тексте")
        value = raw.strip()
        if field == "title" and (not value or "\n" in value or "\t" in value):
            raise ValueError("Укажите название в одну строку")
        old = getattr(current, field, "")
        if (work._message(store, old, limit) != old or work._message(store, value, limit) != value
                or value in ("[назначение скрыто]", "[скрыты чувствительные данные]")):
            raise ValueError("Скрытый, сокращённый или преобразованный текст нельзя редактировать здесь")
        if value != old:
            changes[field] = value
    if not changes:
        raise ValueError("Укажите изменения")
    return changes


def _step(store, items, key):
    for item in items:
        if key and item.key == key and work._local_key(store, key):
            return item
    raise ValueError("Шаг недоступен в этом плане")


def _finish(store, plan, items, payload, by):
    pending = {s.id: s for s in items if s.status in plans.OPEN}
    if pending:
        if payload.get("cancel_open") != str(len(pending)):
            raise ValueError("Подтвердите отмену открытых шагов и подшагов: " + str(len(pending)))
        # Cancel dependents first. Core still checks each source for external dependents.
        graph = {sid: pending.keys() & step.after for sid, step in pending.items()}
        try:
            order = list(TopologicalSorter(graph).static_order())
        except CycleError:
            raise ValueError("Нельзя завершить план: в шагах есть циклическая зависимость.") from None
        for sid in reversed(order):
            plans._update_step_locked(store, f"{plan.key}/{pending[sid].key}", status="dropped", by=by)
    plans.edit_plan.__wrapped__(store, plan.key, status="done", by=by)


def _apply_locked(store, payload, by):
    op = payload["op"]
    if op == "create":
        return plans.create_plan(store, by=by, **_changes(store, payload)).key
    plan = plans.get_plan(store, payload["key"])
    items = plans.steps(store, plan)
    if (plan.status == "dropped") != (op == "restore") or payload["version"] != work._plan_version(store, plan, items):
        raise ValueError("План изменился. Обновите карточку.")
    # _serialized opens a non-nestable job_write. Use the same core bodies
    # under the writer lock already taken for the snapshot check.
    if op == "delete":
        plans.edit_plan.__wrapped__(store, plan.key, status="dropped", focus=False, by=by)
    elif op == "finish":
        _finish(store, plan, items, payload, by)
    elif op == "restore":
        plans.edit_plan.__wrapped__(store, plan.key, status="active", by=by)
    elif op == "edit":
        plans.edit_plan.__wrapped__(store, plan.key, by=by, **_changes(store, payload, plan))
    elif op == "add":
        parent = payload.get("parent", "")
        if parent:
            _step(store, items, parent)
        plans.add_step.__wrapped__(store, plan.key, parent=parent, by=by, **_changes(store, payload))
    else:
        step = _step(store, items, payload.get("step"))
        ref = f"{plan.key}/{step.key}"
        if op == "done":
            if step.status not in plans.OPEN:
                raise ValueError("Шаг уже закрыт")
            evidence = None
            if payload.get("confirm") == ref:
                evidence = [{"kind": "owner", "text": "Выполнение подтверждено через Dashboard OpenCode"}]
            plans._update_step_locked(store, ref, status="done", evidence=evidence, by=by)
        else:
            plans._update_step_locked(store, ref, by=by, **_changes(store, payload, step))
            plans._event(store, plan, step, "step", "Изменён текст шага", by)


def apply(store, ws, payload, *, session):
    _validate(payload)
    try:
        with store.job_write():
            work._scope(store, ws)
            if store.get_workspace(ws.id).created_at != ws.created_at:
                raise ValueError("Воркспейс изменился")
            created = _apply_locked(store, payload, session or "dashboard")
    except plans.PlanError:
        message = {
            "delete": "Нельзя удалить план. Проверьте зависимости других планов.",
            "finish": "Не удалось завершить план. Проверьте зависимости других планов. Шаги не изменены.",
            "done": "Проверьте доказательства, ожидания, остатки и открытые подшаги.",
        }.get(payload["op"], "Проверьте состояние плана и шага")
        raise ValueError(message) from None
    except (sqlite3.Error, UnicodeError, OverflowError):
        raise ValueError("Не удалось изменить план. Обновите карточку.") from None
    return {"ok": True, "key": created} if created else {"ok": True}
