"""Контракты входа и результата штатных ролей без запуска клиента."""

from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1] / "src/jwu"


@pytest.mark.parametrize("role,inputs", [
    ("jenkins-build-analyst", ("SHA", "failures", "console_tail", "недостаточно данных")),
    ("review-filter-sample", ("SHA базы и HEAD", "нумерованный дифф", "made-reachable")),
    ("reviewer-jwu-sample", ("список файлов", "полный дифф", "не выдавай положительное")),
    ("jwu-testing-agent", ("существующие кейсы", "обязательных значений", "Не выбирай значения наугад")),
])
def test_evidence_only_roles(role, inputs):
    text = (ROOT / "agents" / f"{role}.md").read_text(encoding="utf-8")
    assert "без инструментов" in text and "пробелы" in text
    for token in inputs:
        assert token in text
    for command in ("jwu_git ", "jwu_pr_diff", "jwu builds ", "jwu_build(", "git checkout"):
        assert command not in text


def test_review_rules_status_and_anchor():
    workflow = (ROOT / "skill_bundles/jwu-workflow.md").read_text()
    skill = (ROOT / "skill_bundles/opencode/jwu-review-pr/SKILL.md").read_text()
    reviewer = (ROOT / "agents/reviewer-jwu-sample.md").read_text()
    for text in (workflow, skill):
        assert "правил установки и компонента" in text
        assert "фактический статус pr" in text.lower() and "сервера" in text
        assert "без номера" in text and "сторон" in text
    for term in ("неполную передачу", "Вердикт — рекомендация", "без номера строки"):
        assert term in reviewer


def test_voice_with_no_tools():
    text = (ROOT / "agents/voice-writer-sample.md").read_text(encoding="utf-8")
    for token in ("без полного текста остановись", "обновлённый полный `draft`", "profile_md",
                  "Без инструментов", "обезличенные примеры", "не запрашивай их повторно"):
        assert token in text


def test_shared_workflow_delegation_and_scope():
    text = (ROOT / "skill_bundles/jwu-workflow.md").read_text(encoding="utf-8")
    for guard in ("План: <полное название> N/M", "Служебные номера", "адресного чтения",
                  "полностью, включая все страницы", "все файлы и весь дифф",
                  "Не спрашивай повторно", "изменённого превью", "только при разрешении",
                  "сведения о полноте", "точный список пробелов", "полный `draft`", "profile_md"):
        assert guard in text
