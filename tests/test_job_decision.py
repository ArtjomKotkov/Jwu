"""The caller cannot manufacture an owner answer by passing an approval flag or chat text."""
import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from jwu import mcp_server as mcp, opencode_cleanup
from jwu.core import job_access
from tests.test_manual_cleanup import legacy


@pytest.fixture
def decision(legacy, monkeypatch):
    store, job, _ = legacy
    monkeypatch.setattr(mcp, "db_path", lambda: Path(store.path))
    def call(fn, sid="ses_build", **kw):
        monkeypatch.setattr(mcp, "_request_session_fields", lambda: {"ai.opencode/sessionID":sid})
        return asyncio.run(fn(workspace="work", **kw))
    params = dict(job_id=job.id, lifecycle_token=job.lifecycle_token, action="manual")
    monkeypatch.setenv("JWU_OPENCODE_CLI", "/fake/opencode")
    preview = call(mcp.jwu_closed_cleanup_step, **params)
    assert preview["can_apply"] and not preview.get("access_only")
    params.update(dry_run=False,preview_token=preview["preview_token"])
    def submit(**kwargs):
        return call(mcp.jwu_closed_cleanup_step, **params, **kwargs)
    prompt = submit()
    assert prompt["pending"] and prompt["requires_question"] and not prompt["applied"]
    assert not prompt["restored"] and not prompt["removed"]
    question = prompt["question"]
    label = question["questions"][0]["options"][0]["label"]
    now = int(time.time()*1000)
    record = dict(type="tool", name="question", time=dict(ran=now, completed=now+900000),
                  state=dict(status="completed",input=question,metadata=dict(answers=[[label]])))
    messages = [dict(type="assistant", agent="build",time=dict(created=now),content=[record])]
    def read(cmd, **kwargs):
        assert cmd[:3] == ["/fake/opencode","api","get"]
        assert cmd[-1].startswith("/api/session/ses_build/message?")
        assert not store.conn.in_transaction
        return 0, json.dumps(dict(data=messages)).encode(), b""
    monkeypatch.setattr(opencode_cleanup.bounded_process,"run",read)
    return store, job.id, submit, record, messages


def test_native_question_survives_long_wait(decision):
    store, number, submit, _, _ = decision
    result = submit()
    assert result["complete"] and len(result["removed"]) == 2
    assert not store.job_resources(number)
    with pytest.raises(ValueError):
        submit()


@pytest.mark.parametrize("case",["other-chat","free-text","cancel","different","other-agent","forged","multiple","old",
                                  "missing","expired","changed","refusal"])
def test_never_applies_unconfirmed_question(decision,case):
    store, number, submit, record, messages = decision
    if case == "other-chat":
        with pytest.raises(ValueError):
            submit(sid="ses_other")
    elif case == "changed":
        with store.job_write():
            store.conn.execute("UPDATE job_resources SET ref=ref||'changed'")
        with pytest.raises(ValueError):
            submit()
    else:
        if case == "free-text":
            record["state"]["metadata"]["answers"] = [["yes"]]
        if case == "cancel":
            record["state"]["status"] = "error"
        if case == "different":
            record["state"]["input"]["questions"][0]["question"] = "Something else"
        if case == "other-agent":
            messages[0]["agent"] = "reviewer"
        if case == "forged":
            messages[0]["type"] = "user"
        if case == "multiple":
            messages[0]["content"].append(record.copy())
        if case == "old":
            record["time"]["ran"] -= 300000
        if case == "missing":
            messages.clear()
        if case == "expired":
            with store.job_write():
                store.conn.execute("UPDATE job_cleanup_previews SET expires_at=0")
        if case == "refusal":
            record["state"]["metadata"]["answers"] = [["Оставить как есть"]]
        result = submit()
        assert not result["restored"]
        assert bool(result.get("requires_question")) == (case in ("other-agent", "forged", "old", "missing"))
        if case in ("refusal","free-text","cancel","multiple"):
            assert result["declined"] and submit()["consumed"]
    assert not job_access.cleanup_session(store,store.get_job(number))
    assert len(store.job_resources(number)) == 2


def test_lost_offer_reissues_same_question_and_running_does_not_duplicate(decision):
    _, _, submit, record, messages = decision
    original = messages.pop()
    assert submit()["question"] == record["state"]["input"]
    record["state"]["status"]="running"
    messages.append(original)
    result = submit()
    assert result["pending"] and not result.get("requires_question")


def test_late_earlier_answer_cannot_approve_reissued_question(decision):
    store, _, submit, record, _ = decision
    with store.job_write():
        store.conn.execute("UPDATE job_cleanup_previews SET expires_at=0")
    assert submit()["changed"]
    prompt = submit()
    assert prompt["question"] != record["state"]["input"]
    record["time"]["ran"] += 5000
    assert submit()["requires_question"]


def test_failed_registration_does_not_spend_approval(decision, monkeypatch):
    store, number, submit, _, _ = decision
    def fail(*args, **kw):
        raise RuntimeError("crash before registration")
    with monkeypatch.context() as patch:
        patch.setattr(type(store), "_insert_job_record", fail)
        with pytest.raises(RuntimeError, match="crash before registration"):
            submit()
    assert not job_access.cleanup_session(store,store.get_job(number))
    assert submit()["complete"]


def test_answer_on_older_page(decision,monkeypatch):
    _, _, submit, record, messages = decision
    def read(cmd,**kwargs):
        if "cursor=" not in cmd[-1]:
            return 0,json.dumps(dict(data=[dict(type="user",time=dict(created=record["time"]["ran"]))],
                                     cursor=dict(next="a:b"))).encode(),b""
        assert cmd[-1].endswith("cursor=a%3Ab")
        return 0,json.dumps(dict(data=messages)).encode(),b""
    monkeypatch.setattr(opencode_cleanup.bounded_process,"run",read)
    assert submit()["complete"]


def test_timeout_explained_without_approval(monkeypatch):
    async def elicit(*args):
        raise asyncio.TimeoutError()
    ctx = SimpleNamespace(elicit=elicit,session=SimpleNamespace(check_client_capability=lambda _:True))
    monkeypatch.setattr(mcp.mcp,"get_context",lambda:ctx)
    with pytest.raises(ValueError,match="150 секунд"):
        asyncio.run(mcp._job_decision("fixture"))
