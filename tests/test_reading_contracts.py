"""Static contracts for the four independent skill bundles; no client required."""

from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1] / "src/jwu/skill_bundles"
CLIENTS = ("claude", "cursor", "codex", "opencode")


def body(client, skill):
    return (ROOT / client / f"jwu-{skill}/SKILL.md").read_text(encoding="utf-8")


@pytest.fixture(params=CLIENTS)
def client(request):
    return request.param


def test_plan_position_and_targeted_reading(client):
    init = body(client, "session-init")
    assert "План: <название> N/M" in init
    assert "позици" in init and "завершённых" in init
    assert "Технические ключи" in init and "на план: x/y" not in init
    assert "сигнатур" in init and "Shell" in init
    graph = next(p for p in init.split("\n\n") if "Graphify" in p)
    assert "исходникам" in graph and "пуст" in graph
    assert "тест" in graph and "символ" in graph


def test_read_only_query_never_implies_complete_data(client):
    start = body(client, "start-job")
    for field in ("brief", "Jira/Support", "comments_offset", "next", "comments_incomplete"):
        assert field in start
    assert "20 000" in start and "строк" in start
    for name in ("start-job", "todo"):
        text = body(client, name)
        assert "**одним** `jwu_query`" not in text
        for paragraph in text.split("\n\n"):
            if "`jwu_query`" in paragraph:
                assert "jwu_query_help" in paragraph
                assert "truncated" in paragraph and "ошиб" in paragraph
    assert "`jwu_query`" in start


def test_empty_activity_page_and_partial_diff(client):
    review = body(client, "review-pr")
    for term in (
        "Bitbucket", "brief", "threads", "commits", "pages", "comments",
        "next_start", "complete=true", "retry_start", "error",
        "весь дифф", "files", "skipped", "truncated_jwu", "truncated_upstream",
        "path", "HEAD",
    ):
        assert term in review
    assert "~60 КБ" not in review


def test_build_evidence_survives_output_reduction(client):
    build = body(client, "build-failure")
    for term in ("независимые ошибки", "контекст", "traceback", "exit code",
                 "сигнал", "таймаут", "полный лог"):
        assert term in build
