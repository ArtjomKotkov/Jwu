"""Workspace freshness is independent of the daemon schedule and point reads."""

from __future__ import annotations

import json
import math
import os
from datetime import datetime, timezone
from uuid import uuid4

LAST_PASS_META = "daemon:last_pass"
LAST_PASS_SUMMARY_META = "daemon:last_summary"
SILENT_META = "daemon:silent_requested"
PASSING_META = "daemon:passing"
PASS_OWNER_META = "daemon:pass_owner"
SYNC_REQUEST_META = "daemon:sync_requested"
TASKS_META = "daemon:tasks"


def task_status(store):
    try:
        states = json.loads(store.get_meta(TASKS_META) or "{}")
    except ValueError:
        return {}
    return states if isinstance(states, dict) else {}


def save_task_status(store, states):
    store.set_meta(TASKS_META, json.dumps(states))


def last_pass(store):
    return store.get_meta(LAST_PASS_META)


def last_summary(store):
    return store.get_meta(LAST_PASS_SUMMARY_META)


def finish_pass(store, report):
    store.set_meta(LAST_PASS_META, report.finished_at)
    store.set_meta(LAST_PASS_SUMMARY_META, report.summary())


def passing(store):
    return store.get_meta(PASSING_META) or ""


def pass_snapshot(store):
    """Read the start and owner in one SQLite snapshot, including legacy passes."""
    rows = dict(store.conn.execute("SELECT key,value FROM meta WHERE key IN (?,?)",
                                   (PASSING_META, PASS_OWNER_META)))
    return rows.get(PASSING_META, "").strip(), rows.get(PASS_OWNER_META)


def start_pass(store):
    # Leave requests durable until the matching report has been saved.
    with store.job_write():
        pending = requests(store)
        silent = bool(store.get_meta(SILENT_META))
        _put(store, PASSING_META, datetime.now(timezone.utc).isoformat())
        _put(store, PASS_OWNER_META, str(os.getpid()))
        if silent:
            _put(store, SILENT_META, "")
        return silent, pending


def end_pass(store):
    with store.job_write():
        _put(store, PASSING_META, "")
        _put(store, PASS_OWNER_META, "")


def silence(store, at):
    store.set_meta(SILENT_META, at)


def _put(store, key, value):
    if key == SYNC_REQUEST_META:
        # All writers (including notify) replace the queue under the same writer lock.
        _, damaged = _request_rows(store)
        if damaged is not None:
            _put(store, f"daemon:held_request:{uuid4().hex}", damaged)
    store.conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                       (key, value))


def _object(raw):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _binding(row):
    return (isinstance(row, dict) and type(row.get("wid")) is int and row["wid"] > 0
            and row.get("role") in ("main", "backup")
            and all(isinstance(row.get(k), str) and row[k] for k in ("id", "chat", "route")))


def _request_rows(store):
    raw = store.get_meta(SYNC_REQUEST_META)
    if raw is None:
        return {}, None
    pending = _object(raw)
    if pending is None:
        return {}, raw
    valid, damaged = {}, {}
    for slug, row in pending.items():
        # Legacy timestamps and unbound requests become held reports, never sends.
        legacy = isinstance(row, str) or (isinstance(row, dict) and not row.get("route")
                                          and type(row.get("wid")) is int and row["wid"] > 0)
        target = valid if slug and not any(0xD800 <= ord(c) <= 0xDFFF for c in slug) and (
            legacy or _binding(row)) else damaged
        target[slug] = row
    return valid, json.dumps(damaged) if damaged else None


def requests(store):
    return _request_rows(store)[0]


def enqueue(store, slug, chat_id, role):
    with store.job_write():
        ws = store.get_workspace_by_slug(slug)
        if not ws or ws.archived:
            raise ValueError("Неизвестный workspace для /sync")
        pending = requests(store)
        pending[slug] = {"id": uuid4().hex, "wid": ws.id, "chat": str(chat_id), "role": role}
        _put(store, SYNC_REQUEST_META, json.dumps(pending))


def complete_requests(store, batch, reports):
    with store.job_write():
        pending = requests(store)
        for slug, request in batch.items():
            if pending.get(slug) == request:
                del pending[slug]
        for key, report in reports.items():
            store.conn.execute("INSERT INTO meta(key,value) VALUES(?,?)", (key, json.dumps(report)))
        _put(store, SYNC_REQUEST_META, json.dumps(pending))


def reports(store):
    return {k: _object(v) or {"held": True} for k, v in store.conn.execute(
        "SELECT key,value FROM meta WHERE key GLOB 'w[0-9]*:sync:report:*' ORDER BY rowid")}


def deliverable(row):
    retry = row.get("retry_at", 0)
    return (_binding(row) and not row.get("held") and row.get("unknown", False) is False
            and isinstance(row.get("text"), str) and bool(row["text"])
            and isinstance(row.get("scopes"), dict)
            and (type(retry) is int or (type(retry) is float and math.isfinite(retry))))


def queue_status(store):
    pending, damaged = _request_rows(store)
    rows = reports(store).values()
    unknown = sum(row.get("unknown") is True for row in rows)
    awaiting = sum(deliverable(row) for row in rows)
    held = len(store.meta_items("daemon:held_request:")) + int(damaged is not None)
    unconfirmed = store.conn.execute(
        "SELECT count(*) FROM meta WHERE key GLOB 'w[0-9]*:notify:backlog:unknown:*'").fetchone()[0]
    return {"requests": len(pending), "awaiting_delivery": awaiting,
            "held": held + len(rows) - unknown - awaiting,
            "delivery_unknown": unknown, "notifications_unknown": unconfirmed}


def claim_report(store, key, report):
    # An interruption after this commit has an unknown delivery outcome.
    with store.job_write():
        return store.conn.execute("UPDATE meta SET value=? WHERE key=? AND value=?",
                                  (json.dumps({**report, "unknown": True}), key, json.dumps(report))).rowcount == 1


def finish_report(store, key, report, *, retry=False):
    with store.job_write():
        if retry:
            store.conn.execute("UPDATE meta SET value=? WHERE key=?", (json.dumps(report), key))
        else:
            store.conn.execute("DELETE FROM meta WHERE key=?", (key,))


def read(store, workspace_id: int) -> dict:
    return json.loads(store.get_meta(f"w{workspace_id}:sync:state") or "{}")


def record(store, workspace_id: int, *, failed=(), sections=(), full=True, daemon=False) -> dict:
    """Persist section results and keep the previous successful times through failures."""
    with store.job_write():
        state = read(store, workspace_id)
        now = datetime.now(timezone.utc).isoformat()
        errors = sorted(set(failed))
        for key in sections:
            section = state.setdefault("sections", {}).setdefault(key, {})
            section.update(attempt=now, ok=key not in errors)
            if section["ok"]:
                section["success"] = now
        if full:
            state.update(attempt=now, failed=errors)
            if not errors:
                state["success"] = now
        elif sections:
            state["failed"] = sorted((set(state.get("failed", [])) - set(sections)) | set(errors))
        if daemon:
            state["daemon"] = {"id": uuid4().hex, "failed": errors,
                               "started": store.get_meta("daemon:passing") or ""}
        _put(store, f"w{workspace_id}:sync:state", json.dumps(state))
    return state


def response(failed, how: str, **details) -> dict:
    out = {"ok": not failed, "how": how, "failed_sections": list(failed), **details}
    if failed:
        out["error"] = "Не обновились: " + ", ".join(failed)
    return out
