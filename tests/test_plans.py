"""Планы: шаги, зависимости, ожидания, доказательства, связь с работами, сводки."""

import subprocess

import pytest

from jwu.core import plans
from jwu.core.plans import PlanError
from jwu.core.store import Store


@pytest.fixture
def store(tmp_path):
    st = Store(tmp_path / "s.db")
    st.use_workspace(st.get_workspace_by_slug("work").id)
    yield st
    st.close()


@pytest.fixture
def plan(store):
    p = plans.create_plan(store, "Граф стола", "вся механика — графом", rules=["агенты на opus"])
    plans.add_step(store, p.key, "Сервер книги", key="4а")
    plans.add_step(store, p.key, "Фронт книги", key="4б", after=["4а"])
    plans.add_step(store, p.key, "Перевод пака", key="5", after=["4б"], waits=[{"kind": "question", "text": "записью или настройкой?"}])
    return p


def _ok_evidence(tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"x")
    return [{"kind": "screenshot", "text": "экран книги", "ref": str(shot)}]


def test_keys_order_and_cycle(store, plan):
    st = plans.add_step(store, plan.key, "без ключа")
    assert st.key == "6"                                   # после числового «5»
    with pytest.raises(PlanError, match="круг"):
        plans.update_step(store, f"{plan.key}/4а", add_after=["5"])
    with pytest.raises(PlanError, match="уже есть"):
        plans.add_step(store, plan.key, "дубль", key="4а")


def test_cli_edits_dependencies_atomically_and_separately_from_progress(store, plan, monkeypatch):
    from typer.testing import CliRunner
    from jwu.cli.main import app

    monkeypatch.setenv("JWU_DB_PATH", str(store.path))
    other = plans.create_plan(store, "Другой", "Внешняя зависимость")
    external = plans.add_step(store, other.key, "Подготовка")
    args = ["-W", "work", "plan", "step", "PLAN-1/4б"]
    runner = CliRunner()
    result = runner.invoke(app, args + ["--remove-after", "4а", "--add-after", "PLAN-2/1"])
    assert result.exit_code == 0, result.output
    digest = plans.view(store, plan.key)["scope_digest"]
    for options in (["--remove-after", "PLAN-2/1", "--add-after", "4а", "--add-after", "5"],
                    ["--remove-after", "PLAN-2/1", "--expected-scope", digest]):
        assert runner.invoke(app, args + options).exit_code == 1
        assert plans.get_step(store, "PLAN-1/4б")[1].after == [external.id]
    assert runner.invoke(app, args + ["--remove-after", "PLAN-2/1"]).exit_code == 0
    assert not plans.get_step(store, "PLAN-1/4б")[1].after


def test_dependencies_block_and_free(store, plan, tmp_path):
    assert plans.effective(store, plans.get_step(store, "PLAN-1/4б")[1]) == "blocked"
    with pytest.raises(PlanError, match="ещё ждёт"):
        plans.update_step(store, "PLAN-1/4б", status="doing")
    plans.update_step(store, "PLAN-1/4а", status="doing")
    res = plans.update_step(store, "PLAN-1/4а", status="done", evidence=_ok_evidence(tmp_path))
    assert res.freed == ["4б"]
    plans.update_step(store, "PLAN-1/4б", status="doing")


def test_done_needs_evidence_refs_and_no_leftovers(store, plan, tmp_path):
    ref = "PLAN-1/4а"
    with pytest.raises(PlanError, match="только с доказательством"):
        plans.update_step(store, ref, status="done")
    with pytest.raises(PlanError, match="нужна ref"):
        plans.update_step(store, ref, evidence=[{"kind": "tests", "text": "ok"}])
    with pytest.raises(PlanError, match="файла .* нет"):
        plans.update_step(store, ref, evidence=[{"kind": "screenshot", "text": "x", "ref": "/nope/x.png"}])
    plans.update_step(store, ref, leftovers=["не сделал экспорт"], evidence=_ok_evidence(tmp_path))
    with pytest.raises(PlanError, match="остаток не разобран"):
        plans.update_step(store, ref, status="done")
    plans.update_step(store, ref, leftovers=[], status="done")


def test_needs_aliases(store, tmp_path):
    p = plans.create_plan(store, "П", needs=["code"])
    plans.add_step(store, p.key, "шаг", key="1", needs=["ui"])
    with pytest.raises(PlanError, match="code"):
        plans.update_step(store, f"{p.key}/1", status="done", evidence=_ok_evidence(tmp_path))
    job = store.create_job("", "работа")
    with pytest.raises(PlanError, match="test-pass"):
        plans.update_step(store, f"{p.key}/1", evidence=[{"kind": "tests", "text": "ok", "ref": f"job:{job.id}"}])
    store.add_job_record(job.id, "pytest 10 passed", kind="test-pass", commit="a" * 40)
    with pytest.raises(PlanError, match="ui"):
        plans.update_step(store, f"{p.key}/1", status="done",
                          evidence=[{"kind": "tests", "text": "ok", "ref": f"job:{job.id}"}])
    assert plans.get_step(store, f"{p.key}/1")[1].evidence == []    # из отказанного вызова не сохранилось
    plans.update_step(store, f"{p.key}/1", status="done",
                      evidence=[{"kind": "tests", "text": "ok", "ref": f"job:{job.id}"}, *_ok_evidence(tmp_path)])


def test_job_number_reused(store, plan):
    job = store.create_job("", "old")
    ref = "PLAN-1/4а"
    plans.link_job(store, ref, job.id)
    assert store.delete_job(job.id)
    new = store.create_job("", "new")
    assert new.id == job.id and new.uid != job.uid
    with pytest.raises(PlanError, match="до привязки"):
        plans.link_job(store, "PLAN-1/4б", new.id, expected_uid=job.uid)
    assert plans.steps_for_job(store, new.id) == []
    with pytest.raises(PlanError, match="сверка"):
        plans.link_job(store, ref, new.id)
    store.add_job_record(new.id, "ok", kind="test-pass", commit="a" * 40)
    with pytest.raises(PlanError, match="сверка"):
        plans.update_step(store, ref, evidence=[{"kind": "tests", "text": "ok", "ref": f"job:{new.id}"}])
    assert not plans.next_steps(store)


@pytest.mark.parametrize("decision", ["confirm", "reject"])
def test_manual_legacy_link_review(store, plan, decision):
    import json

    job = store.create_job("A-1", "old")
    ref = "PLAN-1/4а"
    step = plans.get_step(store, ref)[1]
    evidence = [{"kind": "tests", "ref": f"job:{job.id}", "text": "legacy"}]
    with store.conn:
        store.conn.execute("UPDATE plan_steps SET links=?, evidence=? WHERE id=?",
                           (json.dumps({"jobs": [job.id]}), json.dumps(evidence), step.id))
    before = store.conn.total_changes
    preview = plans.review_link(store, ref, job.id, decision)
    assert not preview["applied"] and store.conn.total_changes == before
    assert preview["candidate"]["task_key"] == "A-1"
    args = dict(preview_token=preview["preview_token"], apply=True)
    with pytest.raises(PlanError, match="согласие"):
        plans.review_link(store, ref, job.id, decision, **args)
    args["user_approved"] = True
    with pytest.raises(PlanError, match="Снимок"):
        plans.review_link(store, ref, job.id, "reject" if decision == "confirm" else "confirm", **args)
    with Store(store.path, store.workspace_id) as peer:
        plans.update_step(peer, ref, detail="changed")
    with pytest.raises(PlanError, match="Снимок"):
        plans.review_link(store, ref, job.id, decision, **args)
    args["preview_token"] = plans.review_link(store, ref, job.id, decision)["preview_token"]
    assert plans.review_link(store, ref, job.id, decision, **args)["applied"]
    with pytest.raises(PlanError):
        plans.review_link(store, ref, job.id, decision, **args)
    reviewed = plans.get_step(store, ref)[1]
    assert reviewed.links["job_reviews"][0]["decision"] == decision
    assert reviewed.evidence == evidence
    assert bool(plans.steps_for_job(store, job.id)) == (decision == "confirm")
    assert not plans.blockers(store, reviewed)
    with pytest.raises(PlanError, match="доказательством"):
        plans.update_step(store, ref, status="done")


def test_review_cli_mcp_same_snapshot(store, plan, monkeypatch):
    import asyncio
    import json
    from typer.testing import CliRunner
    from jwu import mcp_server as srv
    from jwu.cli import main
    from jwu.core import link_review

    job = store.create_job("A-1")
    ref = "PLAN-1/4а"
    with store.conn:
        store.conn.execute("UPDATE plan_steps SET links=? WHERE key='4а'", (json.dumps({"jobs": [job.id]}),))
    monkeypatch.setattr(link_review, "db_path", lambda: store.path)
    cli = CliRunner().invoke(main.app, ["--workspace", "work", "plan", "review-link", ref, str(job.id), "confirm"])
    assert cli.exit_code == 0, cli.exception
    preview = asyncio.run(srv.jwu_plan_review_link(ref, job.id, "confirm", "work"))
    assert json.loads(cli.stdout) == preview
    assert not plans.steps_for_job(store, job.id)
    result = asyncio.run(srv.jwu_plan_review_link(ref, job.id, "confirm", "work", dry_run=False,
                                                user_approved=True, preview_token=preview["preview_token"]))
    assert result["applied"] and plans.steps_for_job(store, job.id)[0]["step"] == ref


def test_review_known_wrong_cycle_never_confirms(store, plan):
    ref = "PLAN-1/4а"
    job = store.create_job("A-1")
    plans.link_job(store, ref, job.id)
    assert store.delete_job(job.id)
    preview = plans.review_link(store, ref, job.id, "reject")
    assert preview["candidate"] is None
    assert store.create_job("B-1").id == job.id
    with pytest.raises(PlanError, match="другому циклу"):
        plans.review_link(store, ref, job.id, "confirm")
    with pytest.raises(PlanError, match="Снимок"):
        plans.review_link(store, ref, job.id, "reject", apply=True, user_approved=True,
                          preview_token=preview["preview_token"])


def test_evidence_bound_to_run(store, plan):
    job = store.create_job("", "test")
    ref = "PLAN-1/4а"
    ev = {"kind": "tests", "text": "suite", "ref": f"job:{job.id}"}
    store.add_job_record(job.id, "unknown", kind="test-pass")
    with pytest.raises(PlanError, match="ревизией"):
        plans.check_evidence(store, ev)
    store.add_job_record(job.id, "A", kind="test-pass", commit="a" * 40)
    plans.update_step(store, ref, evidence=[ev])
    store.add_job_record(job.id, "changed", commit="b" * 40)
    with pytest.raises(PlanError, match="ревизией"):
        plans.check_evidence(store, ev)
    store.add_job_record(job.id, "B", kind="test-fail", commit="b" * 40)
    with pytest.raises(PlanError, match="test-pass"):
        plans.check_evidence(store, ev)
    with pytest.raises(PlanError, match="доказательством"):
        plans.update_step(store, ref, status="done")
    store.add_job_record(job.id, "C", kind="test-pass", commit="c" * 40)
    with pytest.raises(PlanError, match="доказательством"):
        plans.update_step(store, ref, status="done")
    plans.update_step(store, ref, status="done", evidence=[ev])


def test_dropped_focus_keeps_cross_plan_blocker_but_not_other_steps(store, plan):
    other = plans.create_plan(store, "Другой", "Проверить зависимости")
    waiting = plans.add_step(store, other.key, "Зависимый", after=[f"{plan.key}/4а"])
    free = plans.add_step(store, other.key, "Свободный")
    plans.edit_plan(store, plan.key, focus=True)
    preview = plans.cancellation_preview(store, plan.key)
    plans.edit_plan(store, plan.key, status="dropped", preview_token=preview["preview_token"], user_approved=True)
    assert [item["step"] for item in plans.next_steps(store)] == [f"{other.key}/{free.key}"]
    with pytest.raises(PlanError, match="отменённый шаг"):
        plans.update_step(store, f"{other.key}/{waiting.key}", status="doing")


def test_evidence_for_shared_job_is_not_propagated_to_other_steps(store, plan):
    job = store.create_job("A-1", "Два шага")
    for key in ("4а", "4б"):
        plans.link_job(store, f"{plan.key}/{key}", job.id)
    store.add_job_record(job.id, "pytest", kind="test-pass", commit="a" * 40)
    plans.update_step(store, f"{plan.key}/4а", evidence=[
        {"kind": "tests", "text": "pytest", "ref": f"job:{job.id}"}])
    assert plans.get_step(store, f"{plan.key}/4а")[1].evidence
    assert not plans.get_step(store, f"{plan.key}/4б")[1].evidence


def test_plan_guards(store, plan):
    with pytest.raises(PlanError, match="открытые"):
        plans.edit_plan(store, plan.key, status="done")
    with pytest.raises(PlanError, match="ещё ждёт"):
        plans.update_step(store, "PLAN-1/4б", status="review")
    with pytest.raises(PlanError, match="круг"):
        plans.add_step(store, plan.key, "цикл", parent="4а", after=["4а"])
    for status in ("paused", "dropped"):
        plans.edit_plan(store, plan.key, status=status)
        assert plans.next_steps(store, plan.key) == []
        with pytest.raises(PlanError, match="не активен"):
            plans.update_step(store, "PLAN-1/4а", status="doing")


def test_commit_evidence_checked_in_workspace_repos(store, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a").write_text("1")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "i"], check=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    store.add_workspace_path(store.workspace_id, str(repo))
    p = plans.create_plan(store, "П")
    plans.add_step(store, p.key, "шаг", key="1")
    plans.update_step(store, f"{p.key}/1", evidence=[{"kind": "build", "text": "собрано", "ref": f"commit:{sha[:10]}"}])
    with pytest.raises(PlanError, match="коммита"):
        plans.update_step(store, f"{p.key}/1", evidence=[{"kind": "build", "text": "x", "ref": "deadbeef1"}])


def test_waits_owner_and_resolve(store, plan, tmp_path):
    st = plans.get_step(store, "PLAN-1/5")[1]
    assert plans.effective(store, st) == "waiting_owner"
    now = plans.now(store)
    assert now["plans"][0]["owner"][0]["step"] == "5"
    plans.update_step(store, "PLAN-1/5", resolve_waits=[0])
    assert plans.effective(store, plans.get_step(store, "PLAN-1/5")[1]) == "blocked"   # ещё ждёт 4б


def test_rollback_of_done_needs_force_and_dropped_hangs(store, plan, tmp_path):
    plans.update_step(store, "PLAN-1/4а", status="done", evidence=_ok_evidence(tmp_path))
    plans.update_step(store, "PLAN-1/4б", status="doing")
    with pytest.raises(PlanError, match="уже строят"):
        plans.update_step(store, "PLAN-1/4а", status="doing")
    plans.update_step(store, "PLAN-1/4а", status="doing", force=True)
    preview = plans.cancellation_preview(store, "PLAN-1/4б")
    res = plans.update_step(store, "PLAN-1/4б", status="dropped",
                            preview_token=preview["preview_token"], user_approved=True)
    assert res.hanging == ["5"]
    assert "отменённый шаг" in plans.blockers(store, plans.get_step(store, "PLAN-1/5")[1])[0]


def test_children_and_cross_plan(store, plan, tmp_path):
    other = plans.create_plan(store, "Перевод пака")
    plans.add_step(store, other.key, "переводить", key="1", after=["PLAN-1/4б"])
    assert "«Фронт книги» плана «Граф стола»" in plans.blockers(store, plans.get_step(store, "PLAN-2/1")[1])[0]
    plans.add_step(store, plan.key, "подшаг", key="4а1", parent="4а")
    with pytest.raises(PlanError, match="подшаги"):
        plans.update_step(store, "PLAN-1/4а", status="done", evidence=_ok_evidence(tmp_path))


def test_next_focus_files_and_owner(store, plan, tmp_path):
    p2 = plans.create_plan(store, "Второй")
    plans.add_step(store, p2.key, "a", key="1")
    plans.update_step(store, "PLAN-2/1", links={"files": ["x.py"]})
    plans.add_step(store, p2.key, "b", key="2")
    plans.update_step(store, "PLAN-2/2", links={"files": ["x.py"]})
    plans.add_step(store, p2.key, "владелец", key="3", executor="owner")
    got = [x["step"] for x in plans.next_steps(store, slots=10)]
    assert got == ["PLAN-1/4а", "PLAN-2/1"]                 # 2 — те же файлы, 3 — владельцу, 4б/5 ждут
    plans.edit_plan(store, p2.key, focus=True)
    assert [x["step"] for x in plans.next_steps(store, slots=10)] == ["PLAN-2/1"]


def test_jobs_link_and_handoff(store, plan):
    from jwu.core import handoff

    job = store.create_job("", "сервер книги")
    plans.link_job(store, "PLAN-1/4а", job.id)
    plans.update_step(store, "PLAN-1/4а", links={"job_id": job.id})          # повтор — без дубля
    assert plans.get_step(store, "PLAN-1/4а")[1].links["jobs"] == [job.id]
    assert plans.steps_for_job(store, job.id)[0]["step"] == "PLAN-1/4а"
    md = handoff.render(handoff.collect(store, store.get_job(job.id), offline=True))
    assert "План: Граф стола 1/3" in md and "Сервер книги" in md and "агенты на opus" in md
    with pytest.raises(PlanError, match="работы #999"):
        plans.update_step(store, "PLAN-1/4а", links={"jobs": [999]})


def test_view_now_and_events(store, plan, tmp_path):
    plans.update_step(store, "PLAN-1/4а", status="doing")
    v = plans.view(store, plan.key)
    assert "## План: Граф стола 1/3" in v["markdown"] and "🔄 1. Сервер книги" in v["markdown"]
    assert any("статус: todo → doing" in e["text"] for e in v["events"])
    md = plans.now(store, plan.key)["markdown"]
    assert "Идёт:** Сервер книги" in md and "Ждёт тебя" in md and "Стоит" in md


def test_step_json_when_dependency_freed(store, plan, monkeypatch, capsys, tmp_path):
    import json
    from contextlib import nullcontext
    from jwu.cli import main

    monkeypatch.setattr(main, "_store", lambda: nullcontext(store))
    shot = _ok_evidence(tmp_path)[0]["ref"]
    digest = plans.view(store, plan.key)["scope_digest"]
    main.plan_step("PLAN-1/4а", status="done", add_after=[], remove_after=[],
                   evidence=[f"screenshot:ok@{shot}"], job=[], where=None, force=False,
                   expected_scope=digest, as_json=True)
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "done" and result["freed"] == ["4б"]


def test_progress_scope(store, plan, tmp_path):
    digest = plans.view(store, plan.key)["scope_digest"]
    evidence = _ok_evidence(tmp_path)
    ref = "PLAN-1/4а"
    with pytest.raises(PlanError):
        plans.update_step(store, "PLAN-1/4б", evidence=evidence, expected_scope=digest)
    plans.update_step(store, ref, status="review", evidence=evidence, expected_scope=digest)
    assert plans.view(store, plan.key)["scope_digest"] == digest
    for args in (dict(force=True), dict(status="doing"), dict(title="new"), dict(evidence=evidence),
                 dict(evidence=[dict(evidence[0], kind="owner")])):
        with pytest.raises(PlanError):
            plans.update_step(store, ref, expected_scope=digest, **args)
    plans.update_step(store, "PLAN-1/5", detail="new scope")
    with pytest.raises(PlanError, match="объём"):
        plans.update_step(store, ref, status="done", expected_scope=digest)
    assert plans.get_step(store, ref)[1].status == "review"


def test_progress_not_an_edit_permission(store, plan):
    import asyncio
    from jwu import mcp_server as srv

    digest = plans.view(store, plan.key)["scope_digest"]
    steps = ["PLAN-1/4а", "PLAN-1/4б"]
    with pytest.raises(ValueError, match="метаданные"):
        asyncio.run(srv.jwu_plan_progress("work", steps[0], digest, status="doing"))
    with pytest.raises(PlanError, match="недоступен"):
        plans.record_progress(store, steps[1], "a", expected_scope=digest, status="doing")
    ev = [{"kind": "review", "text": "ok", "ref": "https://example.invalid/check"}]
    plans.record_progress(store, steps[0], "a", expected_scope=digest, status="done", evidence=ev)
    assert plans.record_progress(store, steps[1], "a", expected_scope=digest, status="doing")["status"] == "doing"
    plans.update_step(store, steps[1], executor="owner")
    with pytest.raises(PlanError):
        plans.record_progress(store, steps[1], "a", expected_scope=digest, status="review")


def test_mcp_tools(store, monkeypatch):
    import asyncio

    from jwu import mcp_server as srv

    # MCP caches writes by workspace ID, while snapshot reads open JWU_DB_PATH.
    monkeypatch.setenv("JWU_DB_PATH", str(store.path))
    monkeypatch.setattr(srv, "_base_store", store)
    monkeypatch.setattr(srv, "_stores", {store.workspace_id: store})
    created = asyncio.run(srv.jwu_plan_create(title="MCP-план", workspace="work"))
    asyncio.run(srv.jwu_plan_step_add(plan=created["key"], title="шаг", workspace="work"))
    got = asyncio.run(srv.jwu_plan_step(step=f"{created['key']}/1", workspace="work"))
    assert got["state"] == "todo"
    with pytest.raises(ValueError, match="доказательством"):
        asyncio.run(srv.jwu_plan_step(step=f"{created['key']}/1", status="done", workspace="work"))
    job = asyncio.run(srv.jwu_job_start(title="по шагу", step=f"{created['key']}/1", workspace="work"))
    assert job["plan_step"] == f"{created['key']}/1"
    assert store.get_job(job["id"]).title == "по шагу"
    assert "MCP-план" in asyncio.run(srv.jwu_plan_now(workspace="work"))["markdown"]


def test_cli_cancel_step_preserves_dependency(store, plan, monkeypatch):
    import json
    from typer.testing import CliRunner
    from jwu.cli.main import app

    monkeypatch.setenv("JWU_DB_PATH", str(store.path))
    args = ["-W", "work", "plan", "step", "PLAN-1/4а", "--status", "dropped", "--json"]
    runner = CliRunner()
    refused = runner.invoke(app, args, input="n\n")
    assert refused.exit_code == 1 and "Фронт книги" in refused.output
    assert plans.get_step(store, "PLAN-1/4а")[1].status == "todo"
    accepted = runner.invoke(app, args, input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert json.loads(accepted.stdout)["hanging"] == ["4б"]


def test_mcp_cancel_plan_requires_approval(store, plan, monkeypatch):
    import asyncio
    from jwu import mcp_server as srv

    monkeypatch.setattr(srv, "_store_only", lambda workspace: store)
    monkeypatch.setattr(srv, "_resolve", lambda workspace: store.get_workspace(store.workspace_id))
    other = plans.create_plan(store, "Другой", "зависит от первого")
    step = plans.add_step(store, other.key, "Зависимый", after=["PLAN-1/4а"])
    args = dict(plan=plan.key, status="dropped", workspace="work")
    preview = asyncio.run(srv.jwu_plan_edit(**args))
    assert preview["affected"] and not preview["applied"]
    assert plans.get_plan(store, plan.key).status == "active"
    asyncio.run(srv.jwu_plan_edit(**args, preview_token=preview["preview_token"], user_approved=True))
    assert plans.get_plan(store, plan.key).status == "dropped"
    assert plans.blockers(store, step, other)
