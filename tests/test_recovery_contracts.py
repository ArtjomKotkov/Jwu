"""Static recovery contracts; no client, model or user configuration is required."""

from pathlib import Path

import pytest


BUNDLES = Path(__file__).resolve().parents[1] / "src/jwu/skill_bundles"


@pytest.fixture(params=["shared", "claude", "codex", "cursor", "opencode"])
def instructions(request):
    client = request.param
    path = BUNDLES / "jwu-workflow.md" if client == "shared" else (
        BUNDLES / client / "jwu-continue-job/SKILL.md"
    )
    return path.read_text(encoding="utf-8")


def test_inspect_offline_before_assignment(instructions):
    inspect = instructions.index("jwu_job_inspect")
    assert instructions.index("офлайн, без сохранения") < inspect
    assert inspect < instructions.index("assign_current")
    if "jwu_job_reopen" in instructions:
        assert inspect < instructions.index("jwu_job_reopen")
    if "jwu_builds" in instructions:
        assert inspect < instructions.index("jwu_builds")
        assert "offline=True, save=False" in instructions


def test_recovery_checks_executor_and_checkout_separately(instructions):
    assert "checkout.state" in instructions or 'checkout["state"]' in instructions
    for term in (
        "executor_state", "mine", "other", "unassigned", "manual", "unknown", "closed",
        "verified", "absent", "blocked", "dirty",
        "Не восстанавливай по пути workspace", "Не назначай по таймауту",
        "передавай исходный `lifecycle_token`", "исход неизвестен, не повторяй",
    ):
        assert term in instructions


def test_owner_only_operations_and_separate_closure(instructions):
    for term in (
        "job transfer", "job copy-changes", "только владелец в отдельном терминале",
        "агент эти команды не выполняет", "не передавай секреты",
        "публикация, остановка стенда и уборка — отдельные решения",
    ):
        assert term in instructions.lower()
