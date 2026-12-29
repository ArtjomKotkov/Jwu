"""Check CLI installs never fall through to another client's skill inventory."""

from pathlib import Path
import re

import pytest
from typer.testing import CliRunner

from jwu.cli.main import app
from jwu.skills_install import EXPECTED_SKILLS, OPENCODE_SKILLS, install_skills, skill_bundle


@pytest.fixture
def client_homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("OPENCODE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(home / "codex-custom"))
    return home


@pytest.fixture
def core_bundles_only(monkeypatch):
    # Private entry-point addons are not part of the shipped client inventory.
    monkeypatch.setattr("jwu.core.addons.active", lambda: [])


def names(root: Path):
    return {p.parent.name for p in root.glob("*/SKILL.md")}


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_installed_git_workflow(tmp_path, core_bundles_only, target):
    install_skills(tmp_path, target=target)
    texts = {p.parent.name: p.read_text() for p in tmp_path.glob("*/SKILL.md")}
    assert "JWU_GIT_APPROVAL" in texts["jwu-session-init"]
    assert "jwu_git_grant_wait" in texts["jwu-session-init"]
    assert "jwu_git_worktree_remove" in texts["jwu-session-init"]
    for argument in ("resource_id=RID", "delete_branch=False", "preview_token", "user_approved=True"):
        assert argument in texts["jwu-session-init"]
    for command in ("jwu_git diff --cached", "jwu_git commit -m", "jwu_git push origin",
                    "jwu_git_commit_push(", "expected_plan=plan_id", 'approval="commit_and_push"',
                    "expected_remote_sha", "expected_destination", "Закоммитить и запушить"):
        assert command in texts["jwu-start-job"]
    assert "jwu_git diff --cached" in texts["jwu-commit-message"]
    for name, text in texts.items():
        assert not re.search(r"\bjwu_(?:job_push|git_(?:stash|tag|branch_delete|commit|sync|switch))\b", text), name


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_direct_and_linked_workflow_boundaries(tmp_path, core_bundles_only, target):
    install_skills(tmp_path, target=target)
    init = tmp_path / "jwu-session-init"
    workflow = init / "references/jwu-workflow.md"
    shared = workflow.read_text()
    for name, guard in {
        "task-comment": "client_facing=True",
        "track-time": "jwu_worklog_zone(workspace=SLUG)",
        "commit-message": "технический черновик",
        "review-pr": "jwu_job_reviewer",
        "review-queue": "reviewer_agent",
        "job-review": "jwu_job_reviewer",
        "cleanup": "jwu_sweep(apply=False",
        "close-job": "cleanup=False",
        "continue-job": "jwu_job_resources",
    }.items():
        skill = tmp_path / f"jwu-{name}" / "SKILL.md"
        body = skill.read_text()
        assert guard in body, name
        ref = "../jwu-session-init/references/jwu-workflow.md"
        assert ref in body and (skill.parent / ref).samefile(workflow), name
    for guard in ("точный текст, получателя и видимость", "не повторяй полный проход",
                  "наличие браузера", "отдельного согласия на них", "зоне трекера"):
        assert guard in shared.lower()
    for name in ("start-job", "todo"):
        assert "jwu_query" in (tmp_path / f"jwu-{name}/SKILL.md").read_text()


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_board_and_build_progress_contracts(target):
    bundle = skill_bundle(target)
    board = (bundle / "jwu-todo/SKILL.md").read_text()
    start = (bundle / "jwu-start-job/SKILL.md").read_text()
    assert "jwu_board_identity()" in board
    assert "jwu_todo_refresh(workspace=slug)" in board
    assert not re.search(r"jwu_todo\([^)]*refresh\s*=\s*True", board)
    for text in (board, start):
        calls = re.findall(r"`jwu_todo_take\(([^)]*)\)`", text)
        assert calls and "--key KEY --revision REV" in text
        for args in calls:
            assert all(k in args for k in ("keys=", "revisions=", "workspace="))
            assert not re.search(r"\b(numbers|group|for_worker|session)=", args)
    init = (bundle / "jwu-session-init/SKILL.md").read_text()
    for term in ("Build", "jwu_plan(workspace=SLUG, key=PLAN)", "jwu_plan_progress(",
                 "expected_scope=scope_digest", "doing", "review", "done", "evidence"):
        assert term in init


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_update_attachment_and_pr_examples(target):
    bundle = skill_bundle(target)
    update = (bundle / "jwu-update/SKILL.md").read_text()
    commands = re.findall(r"`(jwu install[^`]*)`", update)
    install = f"jwu install --for {target}"
    assert commands == [install + " --preview", install]
    for term in ("подтверждение замены", "бэкап", "--remove-retired", "`jwu update` не вызывает"):
        assert term in update
    for text in (update, (bundle / "jwu-workspace-setup/SKILL.md").read_text()):
        assert "jwu -W <slug> configure" in text and "jwu configure -W" not in text
    attach = (bundle / "jwu-task-attach/SKILL.md").read_text()
    assert attach.index("SHA-256") < attach.index("новое согласие") < attach.index("paths, dry_run=False")
    review = (bundle / "jwu-review-pr/SKILL.md").read_text()
    assert "jwu_pr_attachments(pr_id, download=True" in review
    assert "jwu_pr_diff(pr_id, numbered=True" in review
    assert "jwu_pr_diff(pr_id, path, numbered=True" in (bundle / "jwu-pr-comment/SKILL.md").read_text()


def test_removed_install_target_is_rejected_without_writes(client_homes):
    result = CliRunner().invoke(app, ["install", "--for", "unknown-client"])
    assert result.exit_code == 2, result.output
    assert "unknown-client" in result.output
    assert not list(client_homes.iterdir())


@pytest.mark.parametrize(("mode", "clients"), [
    ("claude", {".claude"}),
    ("cursor", {".cursor"}),
    ("codex", {"codex-custom"}),
    ("opencode", {".config/opencode"}),
    ("both", {".claude", ".cursor"}),
    ("all", {".claude", ".cursor", "codex-custom", ".config/opencode"}),
])
def test_install_targets_write_only_selected_clients(client_homes, core_bundles_only, mode, clients):
    result = CliRunner().invoke(app, ["install", "--for", mode, "--skip-mcp"])
    assert result.exit_code == 0, result.output
    assert {p.name for p in client_homes.iterdir()} == {Path(c).parts[0] for c in clients}
    if ".config/opencode" in clients:
        assert {p.name for p in (client_homes / ".config").iterdir()} == {"opencode"}
    for client in clients:
        root = client_homes / client / "skills"
        assert names(root) == (OPENCODE_SKILLS if client == ".config/opencode" else EXPECTED_SKILLS)
        instruction = (root / "jwu-orchestrator/SKILL.md").read_text()
        assert "session_mailbox" not in instruction


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_exact_bundle_resources_and_installed_file_contents(tmp_path, core_bundles_only, target):
    expected_files = {f"{name}/SKILL.md" for name in EXPECTED_SKILLS}
    expected_files.add("jwu-session-init/references/clarify-menu-russian.md")

    bundle = Path(str(skill_bundle(target)))
    assert not any(p.is_symlink() for p in bundle.rglob("*"))
    source_files = {p.relative_to(bundle).as_posix(): p for p in bundle.rglob("*")
                    if p.is_file() and "__pycache__" not in p.parts}
    assert set(source_files) == expected_files
    dest = tmp_path / "skills"
    assert {name for name, _ in install_skills(dest, target=target)} == EXPECTED_SKILLS
    installed_files = {p.relative_to(dest).as_posix(): p for p in dest.rglob("*") if p.is_file()}
    workflow = "jwu-session-init/references/jwu-workflow.md"
    assert set(installed_files) == expected_files | {workflow}
    shared = bundle.parent / "jwu-workflow.md"
    assert installed_files[workflow].read_bytes() == shared.read_bytes()
    init = installed_files["jwu-session-init/SKILL.md"].read_text()
    assert "references/jwu-workflow.md" in init
    assert "jwu_project_rules(workspace=SLUG, tags=[...])" in init
    for rel, source in source_files.items():
        assert installed_files[rel].read_bytes() == source.read_bytes(), rel
        if source.name == "SKILL.md":
            text = source.read_text(encoding="utf-8")
            assert re.match(rf"\A---\nname: {re.escape(source.parent.name)}\ndescription: \S", text), rel
            for url in re.findall(r"\]\(([^ ):]+\.md)(?:#[^ )]*)?\)", text):
                assert (source.parent / url).is_file(), (rel, url)
    for name in ("jwu-orchestrator", "jwu-session-init", "jwu-close-job", "jwu-review-queue"):
        body = source_files[f"{name}/SKILL.md"].read_text()
        assert not any(token in body for token in ("session_mailbox", "archive_worker", "worker_relay.py"))


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_shared_workflow_is_independent_of_local_installation(tmp_path, monkeypatch, core_bundles_only, target):
    from jwu.core import workspaces
    from jwu.core.store import Store

    rules = []
    for slug in ("synthetic-north", "synthetic-south"):
        root = tmp_path / slug
        root.mkdir()
        monkeypatch.setenv("HOME", str(root))
        monkeypatch.setenv("JWU_DB_PATH", str(root / "state.db"))
        with Store(root / "state.db") as store:
            ws = workspaces.create(store, slug)
            store.use_workspace(ws.id)
            store.add_rule(slug, global_=True)
            store.add_rule(f"{slug}-local")
        dest = root / "skills"
        install_skills(dest, target=target)
        text = (dest / "jwu-session-init/references/jwu-workflow.md").read_text()
        assert slug not in text and str(root) not in text
        rules.append(text)
    assert rules[0] == rules[1]
    assert not re.search(
        r"(?i)https?://|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:/Users/|/home/|~/|[a-z]:\\)"
        r"|\b(?:[a-z0-9-]+\.)+[a-z]{2,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b"
        r"|\b[a-z0-9_.-]+/[a-z0-9_.-]+\b"
        r"|(?:\bses_[a-z0-9]+|\b(?:PLAN|[A-Z]{2,12})-\d+\b|#\d+\b|\b[0-9a-f]{12,40}\b)"
        r"|\b(?:ghp_|sk-|xox[baprs]-)[\w-]+",
        rules[0].replace("План: <полное название> N/M", ""),
    )


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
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
    assert "jwu --workspace SLUG job reconcile ID --resource-id RID" in close
    assert "После согласия на закрытие" in close and "`worktree`" in close
    for doc in bundle.rglob("*.md"):
        body = doc.read_text()
        assert not re.search(r"jwu_job_close\([^)]*cleanup\s*=\s*true|job done[^`\n]*--cleanup(?![\w-])",
                             body, re.IGNORECASE), doc
        for obsolete in ("только при совпадении `source`, `slug`, `cwd`", "MCP только после сверки cwd",
                         "`source`, `slug` и `cwd` должны совпасть", "уборка входит в согласованное закрытие"):
            assert obsolete not in body, doc


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_reconcile_is_documented_and_preserves_attached_resources(target):
    bundle = skill_bundle(target)
    close = (bundle / "jwu-close-job/SKILL.md").read_text()
    cleanup = (bundle / "jwu-cleanup/SKILL.md").read_text()

    for required in ("ID/ref ресурса", "jwu_job_reconcile", "--resource-id RID",
                     "подключённые", "Если просили только уборку, не меняй статус работы",
                     "Согласие на потери не заменяет штатный Git-допуск", "job delete ID"):
        assert required in close, (target, required)
    close_step = close.index("4. **Закрой и проверь.**")
    cleanup_step = close.index("5. **Только если отдельно попросили «и убери».**")
    reconcile = close.index("job reconcile ID --resource-id RID")
    assert close_step < cleanup_step < reconcile
    assert "Покажи оставшиеся записи" in close[close_step:cleanup_step]
    assert "При подтверждённом статусе `done`" in close[cleanup_step:reconcile]
    assert "может удалиться автоматически" not in close
    assert "job cleanup " not in close and "--cleanup-preview" not in close

    assert "jwu_sweep(apply=False, workspace=" in cleanup
    assert "Не применяй sweep" in cleanup
    assert "Повторное одинаковое превью не фиксирует набор" in cleanup
    assert "не сканируй другие контуры" in cleanup
    assert "**jwu-close-job**" in cleanup
    assert "Если согласия нет, снимок изменился или проверка не пройдена, оставь копию по исходному пути" in cleanup
    assert not re.search(r"jwu_sweep\([^)]*apply\s*=\s*true|\bsweep\s+--only", cleanup, re.IGNORECASE)
    for group in ("closed_jobs", "orphan_docker", "orphan_worktrees"):
        assert re.search(rf"^\s*\| `{group}` \| Только отчёт:", cleanup, re.M)


@pytest.mark.parametrize("target", ["claude", "cursor", "codex"])
def test_worktree_cleanup_preserves_uncommitted_data(target):
    bundle = skill_bundle(target)
    close = (bundle / "jwu-close-job/SKILL.md").read_text()
    cleanup = (bundle / "jwu-cleanup/SKILL.md").read_text()
    for required in (
        "Чистую копию убирай только с действующим допуском",
        "проверкой сохранности коммитов и отсутствия локальных изменений",
        "Согласие на потери не заменяет штатный Git-допуск",
        "ветку и историю не удаляй",
    ):
        assert required in close, (target, required)
    assert "--after-close" not in cleanup and "отдельный вопрос не нужен" not in cleanup
    workflow = (Path(str(bundle)).parent / "jwu-workflow.md").read_text()
    assert "для чистой собственной копии без потерь дополнительное согласие не требуется" in workflow
    assert "Новые потери согласуй отдельно" in workflow and "в пределах поручения и политики" in workflow
