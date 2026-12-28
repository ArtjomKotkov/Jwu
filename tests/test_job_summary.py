"""Synthetic journal cases; no service, Git checkout or session required."""

import json

from jwu.core import handoff
from jwu.core.job_summary import summary
from jwu.core.models import Job, JobRecord
from jwu.core.store import Store


A, B = "a" * 12, "b" * 12


def test_resume_card_uses_only_verified_checkout(monkeypatch):
    from jwu.core import jobgit, local_ops

    with Store(":memory:") as store:
        job = store.create_job("SYN-1")
        store.add_job_record(job.id, "broken", "test-fail", commit=B, suite_id="unit")
        store.add_job_record(job.id, "ok", "test-pass", commit=A, suite_id="unit")
        job = store.get_job(job.id)
        assert local_ops.resume_card(store, job)["resume"]["checks"]["state"] == "unknown"
        monkeypatch.setattr(store, "job_worktree", lambda n: {"ref": "/synthetic"})
        monkeypatch.setattr(jobgit, "checkout_state", lambda path, copy: ("demo", B))
        assert local_ops.resume_card(store, job)["resume"]["checks"]["state"] == "failed"


def test_pending_action_before_long_decision_history():
    job = Job(records=[JobRecord(kind="decision", text=str(i)) for i in range(7)])
    job.records.append(JobRecord(kind="todo", text="recheck"))
    assert "recheck" in handoff.summary_note(handoff.from_job(job))
    assert summary(job)["next_action"]["omitted"] == 2


def test_eight_journals(tmp_path):
    cases = [
        [("phase", "Импорт", "doing"), ("note", "Парсер написан")],
        [("decision", "Только CSV"), ("decision", "Только JSON"), ("constraint", "Без сети")],
        [("todo", "Сверить CSV", "open"), ("todo", "Сверить CSV", "done")],
        [("test-pass", "ok", "", B, "unit"), ("test-fail", "retry", "", B, "unit"), ("note", "конец")],
        [("summary", "Готово", "", A), ("test-pass", "ok", "", A, "unit"), ("phase", "Правка", "done", B)],
        [("test-fail", "bad", "", B, "unit"), ("test-pass", "ok", "", A, "unit"), ("phase", "Правка", "done", B)],
        [("test-fail", "UI"), ("test-pass", "API")],
        [("summary", "x" * 710), ("bug", "STOP"), ("todo", "Проверить")],
    ]
    states = []
    sizes = [0] * 4
    with Store(tmp_path / "synthetic.db") as store:
        for n, events in enumerate(cases, 1):
            job = store.create_job(f"SYN-{n}", "Демо")
            for kind, text, *args in events:
                status, commit, suite = (args + [""] * 3)[:3]
                store.add_job_record(job.id, text, kind, status, commit=commit,
                                     branch="demo" if commit else "", suite_id=suite)
            job = store.get_job(job.id)
            data = handoff.collect(store, job, offline=True)
            markdown, note = handoff.render(data), handoff.summary_note(data)
            state = summary(job, head=B)
            states.append(state)
            for i, value in enumerate((markdown, note, state, job.model_dump())):
                if not isinstance(value, str):
                    value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                sizes[i] += len(value.encode())
            assert len(note) <= 700
            if n == 6:
                assert "bad" in markdown and "ok" in markdown and "актуальность неизвестна" in markdown
            if n == 8:
                assert "STOP" in note and "неполно" in note
    print("journal bytes: markdown, note, summary, full", sizes)
    one, two, three, four, five, six, seven, eight = states
    assert one["result"]["state"] == "unknown" and one["result"]["items"][0]["kind"] == "note"
    assert two["next_action"]["state"] == "unknown"
    assert len(two["next_action"]["items"]) == 2 and two["blocker"]["items"][0]["kind"] == "constraint"
    assert three["next_action"]["state"] == "unknown" and len(three["next_action"]["items"]) == 1
    assert four["checks"]["state"] == "failed" and len(four["checks"]["items"]) == 1
    assert five["result"]["state"] == "partial" and five["result"]["items"][1]["revision"] == "previous"
    assert five["checks"]["state"] == "unknown"
    assert six["checks"]["state"] == "failed"
    assert [i["revision"] for i in six["checks"]["items"]] == ["current", "previous"]
    assert seven["checks"]["state"] == "unknown" and len(seven["checks"]["items"]) == 2
    assert eight["truncated"] and eight["result"]["items"][0]["truncated"]


def test_explicit_links_and_unknown_head():
    job = Job(id=8, assigned_session="secret", records=[
        JobRecord(id=1, kind="todo", text="same"),
        JobRecord(id=2, kind="todo", text="same"),
        JobRecord(id=3, kind="blocker", text="wait"),
        JobRecord(id=4, kind="next", text="old"),
        JobRecord(id=5, kind="decision", text="old"),
        JobRecord(id=6, kind="note", text="Взято сессией secret"),
    ])
    assert summary(job)["blocker"]["state"] == "open"
    job.records.extend([
        JobRecord(id=7, kind="todo", resolves_id=1, status="done"),
        JobRecord(id=8, kind="blocker", resolves_id=3, status="done"),
        JobRecord(id=9, kind="next", supersedes_id=4, text="check", commit=B, event_id="stable"),
        JobRecord(id=10, kind="decision", supersedes_id=5, text="new"),
    ])
    assert summary(job)["next_action"]["state"] == "unknown"
    data = summary(job, head=B)
    assert data["next_action"]["state"] == "recorded"
    assert [i["id"] for i in data["next_action"]["items"]] == [9, 2, 10]
    assert data["next_action"]["items"][0]["event_id"] == "stable"
    assert data["blocker"]["state"] == "unknown" and not data["blocker"]["items"]
    for text in (json.dumps(data), handoff.render(handoff.from_job(job)), handoff.summary_note(handoff.from_job(job))):
        assert "secret" not in text and "old" not in text and "wait" not in text


def test_failures_before_success_and_bounded_evidence():
    job = Job(records=[JobRecord(id=i, kind="test-pass", suite_id=f"s{i}", commit=B) for i in range(1, 10)])
    job.records.append(JobRecord(id=10, kind="test-fail", suite_id="other", commit=B))
    data = summary(job, head=B)
    assert data["truncated"] and data["checks"]["omitted"] == 4
    assert data["checks"]["items"][0]["id"] == 10


def test_schema_25_links_survive_reopen(tmp_path):
    db = tmp_path / "journal.db"
    with Store(db) as store:
        assert int(store.get_meta("schema_version")) >= 25
        job = store.create_job("SYN-25")
        original = {k: store.add_job_record(job.id, f"obsolete-{k}", k, commit=A)
                    for k in ("todo", "blocker", "decision", "next")}
        before = summary(store.get_job(job.id), head=B)
        assert before["blocker"]["state"] == "open"
        assert before["next_action"]["state"] == "unknown"
        for kind in ("todo", "blocker"):
            store.add_job_record(job.id, "closed", kind, status="done", resolves_id=original[kind].id)
        for kind in ("decision", "next"):
            store.add_job_record(job.id, f"new-{kind}", kind, commit=B, supersedes_id=original[kind].id)
    with Store(db) as store:
        loaded = store.get_job(job.id)
        data = summary(loaded, head=B)
        assert not data["blocker"]["items"]
        assert data["next_action"]["state"] == "recorded"
        assert [i["text"] for i in data["next_action"]["items"]] == ["new-next", "new-decision"]
        assert summary(loaded, head=A)["next_action"]["state"] == "unknown"
        transfer = handoff.collect(store, loaded, offline=True)
        for text in (handoff.render(transfer), handoff.summary_note(transfer)):
            assert "obsolete-" not in text and "new-next" in text and "new-decision" in text


def test_invalid_resolution_does_not_clear_blocker():
    job = Job(records=[
        JobRecord(id=1, kind="blocker", text="STOP"),
        JobRecord(id=2, kind="blocker", resolves_id=1, status="pending"),
        JobRecord(id=3, kind="todo", resolves_id=1, status="done"),
    ])
    assert summary(job)["blocker"]["items"][0]["id"] == 1
