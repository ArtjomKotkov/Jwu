"""Check CLI installs never fall through to another client's skill inventory."""

from pathlib import Path
import re

import pytest
from typer.testing import CliRunner

from jwu.cli.main import app
from jwu.skills_install import EXPECTED_SKILLS, install_skills, skill_bundle


HERMES_ONLY = {
    "jwu-review-intake",
    "jwu-hermes-role-samples", "jwu-4test-message", "jwu-duty", "jwu-qa-triage", "jwu-reportbot",
}
ROLE_REFERENCES = {
    "references/review-filter-sample.md", "references/reviewer-jwu-sample.md",
    "references/voice-writer-sample.md", "references/named-agents.md",
    "scripts/install_named_agents.py",
}
ORCHESTRATOR_SUPPORT = {
    "references/hermes-worker-handoff.md", "references/install.md", "scripts/run_with_gateway.sh",
    "scripts/worker_launch.py", "scripts/worker_relay.py",
}


@pytest.fixture
def client_homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex-custom"))
    monkeypatch.setenv("HERMES_HOME", str(home / "hermes-custom"))
    return home


@pytest.fixture
def core_bundles_only(monkeypatch):
    # Private entry-point addons are not part of the shipped client inventory.
    monkeypatch.setattr("jwu.core.addons.active", lambda: [])


def names(root: Path):
    return {p.parent.name for p in root.glob("*/SKILL.md")}


def test_explicit_hermes_install_only_writes_its_bundle(client_homes):
    profile = client_homes / "hermes-custom"
    private = profile / "skills/jwu/jwu-hermes-roles/SKILL.md"
    private.parent.mkdir(parents=True)
    private.write_text("private")
    old = profile / "skills/jwu/jwu-hermes-orchestrator/SKILL.md"
    old.parent.mkdir()
    old.write_text("legacy left for its owner")
    config = profile / "config.yaml"
    config.write_text("unchanged")
    result = CliRunner().invoke(app, ["install", "--for", "jwu-hermes"])
    assert result.exit_code == 0, result.output
    bundle = profile / "skills/jwu-hermes"
    assert names(bundle) == EXPECTED_SKILLS | HERMES_ONLY
    assert private.read_text() == "private"
    assert config.read_text() == "unchanged"
    assert old.read_text() == "legacy left for its owner"
    assert list(client_homes.iterdir()) == [profile]


@pytest.mark.parametrize(("mode", "clients"), [
    ("both", {".claude", ".cursor"}),
    ("all", {".claude", ".cursor", "codex-custom"}),
])
def test_aggregate_targets_preserve_original_clients_without_hermes(client_homes, core_bundles_only, mode, clients):
    result = CliRunner().invoke(app, ["install", "--for", mode, "--skip-mcp"])
    assert result.exit_code == 0, result.output
    assert {p.name for p in client_homes.iterdir()} == clients
    for client in clients:
        root = client_homes / client / "skills"
        assert names(root) == EXPECTED_SKILLS
        instruction = (root / "jwu-orchestrator/SKILL.md").read_text()
        assert "session_mailbox" not in instruction


@pytest.mark.parametrize("target", ["claude", "cursor", "codex", "jwu-hermes"])
def test_exact_bundle_resources_and_installed_file_contents(tmp_path, core_bundles_only, target):
    expected_names = EXPECTED_SKILLS | HERMES_ONLY if target == "jwu-hermes" else EXPECTED_SKILLS
    expected_files = {f"{name}/SKILL.md" for name in expected_names}
    expected_files.add("jwu-session-init/references/clarify-menu-russian.md")
    if target == "jwu-hermes":
        expected_files |= {f"jwu-hermes-role-samples/{ref}" for ref in ROLE_REFERENCES}
        expected_files |= {f"jwu-orchestrator/{ref}" for ref in ORCHESTRATOR_SUPPORT}

    bundle = Path(str(skill_bundle(target)))
    assert not any(p.is_symlink() for p in bundle.rglob("*"))
    source_files = {p.relative_to(bundle).as_posix(): p for p in bundle.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts}
    assert set(source_files) == expected_files
    dest = tmp_path / "skills"
    assert {name for name, _ in install_skills(dest, target=target)} == expected_names
    installed_files = {p.relative_to(dest).as_posix(): p for p in dest.rglob("*") if p.is_file()}
    assert set(installed_files) == expected_files
    for rel, source in source_files.items():
        assert installed_files[rel].read_bytes() == source.read_bytes(), rel
        if source.name == "SKILL.md":
            text = source.read_text(encoding="utf-8")
            assert re.match(rf"\A---\nname: {re.escape(source.parent.name)}\ndescription: \S", text), rel
            for url in re.findall(r"\]\(([^ ):]+\.md)(?:#[^ )]*)?\)", text):
                assert (source.parent / url).is_file(), (rel, url)
    if target == "jwu-hermes":
        assert (dest / "jwu-orchestrator/scripts/run_with_gateway.sh").stat().st_mode & 0o100
    else:
        for name in ("jwu-orchestrator", "jwu-session-init", "jwu-close-job", "jwu-review-queue"):
            body = source_files[f"{name}/SKILL.md"].read_text()
            assert not any(token in body for token in ("session_mailbox", "archive_worker", "worker_relay.py"))


def test_hermes_install_does_not_follow_existing_category_link(client_homes):
    old = client_homes / "hermes-custom/skills/jwu"
    old.mkdir(parents=True)
    (old.parent / "jwu-hermes").symlink_to(old, target_is_directory=True)
    result = CliRunner().invoke(app, ["install", "--for", "jwu-hermes"])
    assert result.exit_code == 1 and "Символическая ссылка" in result.output
    assert list(old.iterdir()) == []


@pytest.mark.parametrize("target", ["claude", "cursor", "codex", "jwu-hermes"])
def test_job_workflow_keeps_scope_snapshot_and_cleanup_separate(target):
    bundle = skill_bundle(target)
    init = (bundle / "jwu-session-init/SKILL.md").read_text()
    for check in ("jwu_workspace_suggest(path=PROJECT)", "already_bound=true",
                  "jwu_workspace_paths(workspace=SLUG)", "workspace/job", "meta.repo",
                  "meta.branch", "project/repo#PR", "staged, unstaged и untracked", "remote ref",
                  "expected_branch=old_branch", "expected_head=head", "expected_state=<из превью>",
                  "При dirty укажи также `pr_id`", "Bitbucket"):
        assert check in init, (target, check)
    for skill in ("start-job", "continue-job"):
        assert "Сверка рабочей копии и результата" in (bundle / f"jwu-{skill}/SKILL.md").read_text()
    close = (bundle / "jwu-close-job/SKILL.md").read_text()
    assert "jwu_job_close(job_id=ID, summary=TEXT, cleanup=False, workspace=SLUG, lifecycle_token=TOKEN)" in close
    assert "jwu --workspace SLUG job cleanup ID --after-close --resource-id RID --json" in close
    assert "После согласия на закрытие" in close and "владельца" in close and "`worktree`" in close
    for doc in bundle.rglob("*.md"):
        body = doc.read_text()
        assert not re.search(r"jwu_job_close\([^)]*cleanup\s*=\s*true|job done[^`\n]*--cleanup(?![\w-])",
                             body, re.IGNORECASE), doc
        for obsolete in ("только при совпадении `source`, `slug`, `cwd`", "MCP только после сверки cwd",
                         "`source`, `slug` и `cwd` должны совпасть", "уборка входит в согласованное закрытие"):
            assert obsolete not in body, doc


@pytest.mark.parametrize("target", ["claude", "cursor", "codex", "jwu-hermes"])
def test_cleanup_requires_scoped_token_and_preserves_unsupported_resources(target):
    bundle = skill_bundle(target)
    close = (bundle / "jwu-close-job/SKILL.md").read_text()
    cleanup = (bundle / "jwu-cleanup/SKILL.md").read_text()

    for required in (
        "ID/ref ресурса", "JWU_SESSION_NAME", "Общий MCP не подтверждает владельца клиента",
        "--apply TOKEN --json` без вопроса", "--apply TOKEN --yes --json",
        "--apply TOKEN --yes --discard-local-changes --json", "Без требуемого согласия ничего не применяй",
        "Если в `planned` только резерв порта", "после согласия на освобождение именно этого резерва",
        "--apply TOKEN --yes --json`. Без согласия оставь резерв; `--discard-local-changes` для порта не нужен",
        "исходные байты, режим, ignored и untracked",
        "исходный путь, репозиторий, ветку и HEAD копии", "`git worktree remove` без `--force`",
        "Проверь незапушенные коммиты", "Локальный remote ref сам по себе не доказывает",
        "При замках, открытых файлах, активных зависимостях", "неподтверждённом владельце",
        "копия остаётся по исходному пути", "Ветка и коммиты не удаляются",
        "`deny`/`grant` не обходи", "Согласие на потери не заменяет штатный Git-допуск",
        "Ветку, историю и PR не удаляй",
        "точные записи резервов свободных портов", "Стенды, сети, контейнеры, тома, образы и прочие каталоги не убираются",
        "--after-close", "--cleanup-preview TOKEN",
        "Если закрытие без уборки уже согласовано, выполни его отдельно",
        "Если просили только уборку, не меняй статус работы",
    ):
        assert required in close, (target, required)
    assert re.findall(r"(?m)^`([a-z]+)` —", close) == ["removed", "kept"]
    assert set(re.findall(r"`git worktree ([^`]+)`", close)) == {"remove"}
    for required in ("job delete ID", "только локальную запись", "действующие ресурсы или бронь",
                     "не запускает уборку", "получи отдельное согласие"):
        assert required in close
    assert "jwu_git_worktree_remove(" not in close
    assert "preview_token=TOKEN, user_approved=True" not in close and "cleanup_preview_token=TOKEN" not in close

    assert "jwu_sweep(apply=False, workspace=" in cleanup
    assert "Не применяй sweep" in cleanup
    assert "Повторное одинаковое превью не фиксирует набор" in cleanup
    assert "не сканируй другие контуры" in cleanup
    assert "**jwu-close-job**" in cleanup
    assert "Если согласия нет, снимок изменился или проверка не пройдена, оставь копию по исходному пути" in cleanup
    assert not re.search(r"jwu_sweep\([^)]*apply\s*=\s*true|\bsweep\s+--only", cleanup, re.IGNORECASE)
    for group in ("closed_jobs", "orphan_docker", "orphan_worktrees"):
        assert re.search(rf"^\s*\| `{group}` \| Только отчёт:", cleanup, re.M)


@pytest.mark.parametrize("target", ["claude", "cursor", "codex", "jwu-hermes"])
def test_worktree_cleanup_asks_only_for_exact_local_losses(target):
    bundle = skill_bundle(target)
    close = (bundle / "jwu-close-job/SKILL.md").read_text()
    cleanup = (bundle / "jwu-cleanup/SKILL.md").read_text()
    for required in (
        "Автоматическая уборка после подтверждённого закрытия",
        "При `allow` чистая копия не требует отдельного вопроса",
        "Обычное содержимое чистой восстановимой копии — не такие потери",
        "изменения в индексе и в файлах, untracked и ignored",
        "Удалить эту копию вместе с перечисленными данными",
        "Оставить копию без изменений", "не ко всему воркспейсу",
        "политика `allow` не заменяют этого `ask`",
        "Без явного ответа или если изменился снимок либо перечень потерь — не удаляй",
        "новое точное превью и новое согласие", "Не подделывай подтверждение",
        "не запускай `--force` по одному ID",
    ):
        assert required in close, (target, required)
    assert "Для проверенной чистой копии при разрешающей политике отдельный вопрос не нужен" in cleanup
