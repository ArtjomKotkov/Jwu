"""Явные наборы тестов в доказательствах плана."""

import pytest

from jwu.core import plans
from jwu.core.plans import PlanError
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path / "s.db")
    db.use_workspace(db.get_workspace_by_slug("work").id)
    db.create_job("", "synthetic")
    plan = plans.create_plan(db, "План", needs=["tests:api", "code"])
    plans.add_step(db, plan.key, "API", key="1")
    plans.add_step(db, plan.key, "Оба", key="2", needs=["tests:web"])
    yield db
    db.close()


def run(store, suite, result="pass", commit="a" * 40):
    return store.add_job_record(1, "api web", kind=f"test-{result}", suite_id=suite, commit=commit)


def ev(ref="job:1:api"):
    return {"kind": "tests", "text": "api web", "ref": ref}


def test_separate_steps_and_suites(store):
    api = run(store, "api")
    run(store, "web", "fail")
    plans.update_step(store, "PLAN-1/1", evidence=[ev()])
    with pytest.raises(PlanError, match="test-pass"):
        plans.check_evidence(store, ev("job:1"))
    run(store, "web")
    step = plans.update_step(store, "PLAN-1/1", status="done").step
    assert step.evidence[0]["record_id"] == api.id
    plans.update_step(store, "PLAN-1/2", evidence=[ev("job:1:web")])
    with pytest.raises(PlanError, match="tests:api"):
        plans.update_step(store, "PLAN-1/2", status="done")
    plans.update_step(store, "PLAN-1/2", status="done", evidence=[ev()])


def test_no_inference_or_fallback(store):
    run(store, "")
    with pytest.raises(PlanError, match="test-pass"):
        plans.check_evidence(store, ev())
    run(store, "api", "fail")
    run(store, "API")
    with pytest.raises(PlanError, match="test-pass"):
        plans.check_evidence(store, ev())
    run(store, "api")
    for ref in ("job:1", "job:1:API", "https://example.invalid/job:1:api"):
        with pytest.raises(PlanError, match="tests:api"):
            plans.update_step(store, "PLAN-1/1", status="done", evidence=[dict(ev(ref), suite_id="api")])
    with pytest.raises(PlanError):
        plans.check_evidence(store, dict(ev(), kind="build"))


def test_progress_recheck_and_rerun(store):
    digest = plans.view(store, "PLAN-1")["scope_digest"]

    def progress(**kwargs):
        return plans.record_progress(store, "PLAN-1/1", "agent", expected_scope=digest, **kwargs)

    run(store, "api")
    progress(evidence=[ev("job:1")])
    progress(evidence=[ev()])
    with pytest.raises(PlanError):
        progress(evidence=[dict(ev(), text="другая фраза")])
    with pytest.raises(PlanError):
        progress(evidence=[dict(ev(), suite_id="api")])
    run(store, "api", "fail")
    run(store, "web")
    with pytest.raises(PlanError):
        progress(status="done")
    latest = run(store, "api")
    with pytest.raises(PlanError):
        progress(status="done")
    assert progress(status="done", evidence=[ev()])["status"] == "done"
    assert plans.get_step(store, "PLAN-1/1")[1].evidence[-1]["record_id"] == latest.id


def test_revision_and_scope(store):
    run(store, "api", commit="")
    with pytest.raises(PlanError, match="ревизией"):
        plans.check_evidence(store, ev())
    run(store, "api")
    plans.update_step(store, "PLAN-1/1", evidence=[ev()])
    run(store, "web", commit="b" * 40)
    view = plans.view(store, "PLAN-1")
    assert view["steps"][0]["unverified_evidence"] == ["job:1:api"]
    with pytest.raises(PlanError):
        plans.update_step(store, "PLAN-1/1", status="done")
    plans.update_step(store, "PLAN-1/1", needs=["tests:web"])
    with pytest.raises(PlanError, match="объём"):
        plans.record_progress(store, "PLAN-1/1", "agent", expected_scope=view["scope_digest"], status="doing")


def test_deleted_and_reused_job(store):
    plans.link_job(store, "PLAN-1/1", 1)
    run(store, "api")
    old = plans.update_step(store, "PLAN-1/1", evidence=[ev()]).step.evidence[0]
    assert store.delete_job(1)
    assert not plans._current_evidence(store, old)
    assert store.create_job("", "new").id == 1
    run(store, "api")
    assert not plans._current_evidence(store, old)
    with pytest.raises(PlanError, match="сверка"):
        plans.update_step(store, "PLAN-1/1", evidence=[ev()])


@pytest.mark.parametrize("suite", ["", ".api", "-api", "а", "a:b", "a/b", "a ", "a" * 65])
def test_invalid_suite(store, suite):
    run(store, "a")
    with pytest.raises(PlanError):
        plans.add_step(store, "PLAN-1", "bad", needs=[f"tests:{suite}"])
    with pytest.raises(PlanError):
        plans.check_evidence(store, ev(f"job:1:{suite}"))


def test_valid_suite_boundary(store):
    suite = "0.A-" + "_" * 60
    run(store, suite)
    plans.update_step(store, "PLAN-1/1", needs=[f"tests:{suite}"])
    run(store, "api")
    plans.update_step(store, "PLAN-1/1", status="done", evidence=[ev(), ev(f"job:1:{suite}")])
