"""Проверки исходников без установки клиента, чтения профиля или обращения к провайдеру."""

from pathlib import Path

import pytest


ROOT = Path(__file__).parents[1] / "src/jwu"
BUNDLES = ROOT / "skill_bundles"


def read(path):
    assert path.is_file() and not path.is_symlink()
    return path.read_text(encoding="utf-8")


@pytest.fixture(params=["claude", "cursor", "codex"])
def bundle(request):
    return BUNDLES / request.param


def test_voice_never_composes_from_facts():
    text = read(ROOT / "agents/voice-writer-sample.md")
    for old in ("`facts`", "с нуля пишет", "напиши по ним", "Фактов мало", "`source`",
                "верни или впиши", "Что я предположил", "jwu_workspace_current"):
        assert old not in text
    for guard in ("обязательный полный технический черновик", "без полного текста остановись",
                  "`commit` и `pr_task`", "обновлённый полный `draft`", "исходный запрос",
                  "оговорки", "степень уверенности", "следующий шаг", "Проверь приватность",
                  "Никаких обещаний", "Что ушло при сжатии", "```text"):
        assert guard in text
    tools = next(line for line in text.splitlines() if line.startswith("tools:"))
    assert tools == "tools: mcp__jwu__jwu_voice_examples"
    assert "workspace=SLUG" in text and "чужие аудитории" in text


def test_shared_workflow_preserves_meaning_and_visibility():
    text = read(BUNDLES / "jwu-workflow.md").split("## Текст от имени пользователя")[1].split("\n## ")[0]
    for token in ("полный `draft`", "исходный запрос", "`channel`", "`audience`", "profile_md",
                  "оговорки", "следующий шаг", "проверь снова", "точный текст, получателя и видимость"):
        assert token in text
    assert not any(client in text.lower() for client in ("claude", "codex", "cursor", "opencode"))


def test_voice_skills_keep_profile_and_examples_scoped(bundle):
    rewrite = read(bundle / "jwu-voice-rewrite/SKILL.md")
    profile = read(bundle / "jwu-voice-profile/SKILL.md")
    for text in (rewrite, profile):
        assert "jwu_voice_profile_read(workspace=SLUG)" in text
        assert "полный `draft`" in text and "`facts`" not in text
        assert "jwu_voice_examples(" in text and "аудитори" in text
    assert "исходный запрос" in rewrite and "оговорки" in rewrite
    assert "полный `draft`" in rewrite.split("Не похоже на меня")[1]
    assert "jwu_voice_collect(workspace=SLUG)" in profile
    assert "jwu_voice_analysis_save(markdown, channels=[…], workspace=SLUG)" in profile
    assert "отдельного согласия" in profile and "Удали секреты" in profile


def test_review_queue_keeps_drafts_separate_from_evidence(bundle):
    agent = read(ROOT / "agents/review-filter-sample.md")
    assert "Черновик: <полный `draft`" in agent and "возвращает ФАКТЫ" not in agent
    queue = read(bundle / "jwu-review-queue/SKILL.md")
    assert "полный `draft`" in queue.split("«Править»")[1]
    for old in ("по фактам и правке", "voice agent drafts", "SendUserFile", "jwu_pr_review_history("):
        assert old not in queue
    for guard in ("prepare_directory=True", "reviewer_agent", "без тредов", "jwu_pr_review_history_cached",
                  "проверь приватность", "исходный запрос", "оговорки", "следующий шаг",
                  "pr_review_body", 'side="FROM"', "anchored: false", "full_pass=False",
                  "GitHub `NEEDS_WORK` требует `text`", "только черновик"):
        assert guard.lower() in queue.lower()
