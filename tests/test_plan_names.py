from jwu.core import plans
from jwu.core.store import Store


def test_display_resolves_references_without_rewriting_scope(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from jwu.cli.main import app
    from jwu.core import handoff

    db = tmp_path / "plans.db"
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    with Store(db) as s:
        other = plans.create_plan(s, "Расход контекста")
        plans.add_step(s, other.key, "Замеры", key="4а")
        p = plans.create_plan(s, "Приёмка", rules=["Учесть PLAN-1"])
        raw = "Проверить экономию по PLAN-1 и plan-1/4а"
        expected = "Проверить экономию по «Расход контекста» и «Расход контекста» (шаг «Замеры»)"
        plans.add_step(s, p.key, raw)
        ref = p.key + "/1"
        job = s.create_job("SYN-1")
        plans.link_job(s, ref, job.id)
        view = plans.view(s, p.key)
        assert view["steps"][0]["title"] == raw
        assert view["steps"][0]["step_title"] == expected
        assert plans.next_steps(s, p.key)[0]["step_title"] == expected
        assert expected in handoff.render(handoff.collect(s, s.get_job(job.id), offline=True))
        for md in (view["markdown"], plans.now(s, p.key)["markdown"]):
            assert expected in md and "PLAN-" not in md.upper()
        for args in (["next", p.key], ["step", ref]):
            result = CliRunner().invoke(app, ["-W", "work", "plan", *args])
            assert result.exit_code == 0, result.exception
            assert expected in result.stdout and "PLAN-" not in result.stdout.upper()
        plans.edit_plan(s, other.key, title="Новые замеры")
        updated = plans.view(s, p.key)
        assert updated["scope_digest"] == view["scope_digest"]
        assert "«Новые замеры»" in updated["steps"][0]["step_title"]
        assert plans.get_step(s, ref)[1].title == raw
        foreign = s.create_workspace("another")
        s.use_workspace(foreign.id)
        assert plans._display_refs(s, raw).count("план не найден") == 2


def test_label_uses_display_order_not_key_or_done_count(tmp_path):
    with Store(tmp_path / "plans.db") as s:
        p = plans.create_plan(s, "Загрузка отчётов")
        for k in ("20", "30", "40", "50"):
            plans.add_step(s, p.key, "Основной " + k, key=k)
        plans.update_step(s, p.key + "/30", status="dropped")
        plans.add_step(s, p.key, "Проверка", key="a", parent="40")
        plans.add_step(s, p.key, "Детали", key="b", parent="a")
        ref = p.key + "/b"
        label = "План: Загрузка отчётов 2/3"
        before = plans.view(s, p.key)
        assert before["main_done"] == 0 and before["plan_label"] == "План: Загрузка отчётов"
        assert next(x for x in before["steps"] if x["key"] == "30")["step_position"] is None
        assert next(x for x in plans.next_steps(s) if x["step"] == ref)["plan_label"] == label
        result = plans.record_progress(s, ref, "example", expected_scope=before["scope_digest"], status="doing")
        assert result["step"] == ref and result["plan_label"] == label
        assert plans.summaries(s)[0]["plan_label"] == label
        assert label in plans.now(s)["markdown"] and p.key not in plans.now(s)["markdown"]
        plans.update_step(s, p.key + "/50", status="doing")
        view = plans.now(s)
        assert view["plans"][0]["plan_label"] == "План: Загрузка отчётов"
        assert label in view["markdown"] and "План: Загрузка отчётов 3/3" in view["markdown"]
        plans.edit_plan(s, p.key, title="Приёмка")
        assert plans.step_display(s, ref)["plan_label"] == "План: Приёмка 2/3"


def test_cross_plan_titles_distinguish_steps(tmp_path):
    with Store(tmp_path / "plans.db") as s:
        for title in ("Первый", "Второй"):
            p = plans.create_plan(s, title)
            plans.add_step(s, p.key, "Проверка")
        assert [x["plan_label"] for x in plans.next_steps(s)] == [
            "План: Первый 1/1", "План: Второй 1/1"]
