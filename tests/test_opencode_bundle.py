"""Static contracts of the OpenCode V2 skill sources. No client or installation."""

import ast
from pathlib import Path
import re
import runpy
import sys

import pytest

from jwu.skills_install import OPENCODE_SKILLS as EXPECTED_SKILLS, skill_bundle, workflow_content


ROOT = Path(str(skill_bundle("opencode")))
SERVER = ROOT.parents[1] / "mcp_server.py"


def body(name):
    return (ROOT / f"jwu-{name}" / "SKILL.md").read_text(encoding="utf-8")


def test_complete_standalone_sources():
    assert ROOT.name == "opencode" and not ROOT.is_symlink()
    assert len(EXPECTED_SKILLS) == 32
    agents = {p.stem for folder in (ROOT.parent / "opencode_agents", ROOT.parents[1] / "agents")
              for p in folder.glob("*.md")}
    assert {p.name for p in ROOT.iterdir()} == EXPECTED_SKILLS
    assert not any(p.is_symlink() for p in ROOT.rglob("*"))
    assert not (ROOT / "jwu-session-init/references/jwu-workflow.md").exists()
    assert (ROOT.parent / "jwu-workflow.md").is_file()
    descriptions = set()
    for name in EXPECTED_SKILLS:
        text = body(name.removeprefix("jwu-"))
        header, content = text.split("\n---\n", 1)
        start = f"---\nname: {name}\ndescription: "
        assert header.startswith(start), name
        description = header[len(start):]
        assert description.strip() and "\n" not in description and ": " not in description
        assert description not in descriptions
        descriptions.add(description)
        if name not in {"jwu-review-summary", "jwu-ui-qa"}:
            assert "tools.jwu." in content and "question" in content, name
        else:
            assert "доказательств" in content and re.search(r"сним(?:ок|к[аеу])", content), name
        if name != "jwu-session-init":
            assert "jwu-session-init" in content, name
        references = content.replace("jwu-job<job_id>-<суффикс>", "")
        for other in re.findall(r"(?<![\w-])jwu-[a-z]+(?:-[a-z]+)*", references):
            assert other in EXPECTED_SKILLS | agents | {"jwu-workflow"}, (name, other)


def test_operations_exist_in_shipped_server_and_use_v2_namespace():
    tree = ast.parse(SERVER.read_text(encoding="utf-8"))
    registered = {
        node.name for node in tree.body
        if isinstance(node, ast.AsyncFunctionDef)
        and any(isinstance(d, ast.Call) and ast.unparse(d.func) == "mcp.tool"
                for d in node.decorator_list)
    }
    for name in EXPECTED_SKILLS:
        text = body(name.removeprefix("jwu-"))
        mentioned = set(re.findall(r"\bjwu_[a-z][a-z_0-9]*\b", text))
        assert not mentioned - registered, (name, mentioned - registered)
        assert not re.search(
            r"jwulive|mcp__|AskUserQuestion|tools\.jwu_|jwu_jwu_|"
            r"\bplan_progress\b|plan-progress|```(?:bash|shell)|"
            r"\bjwu (?!install --for opencode|update)[a-z]+|/Users/", text
        ), name


def test_entry_and_state_transitions():
    init = body("session-init")
    assert init.index("global_only:true") < init.index("jwu_resolve_workspace") < init.index("workspace, tags")
    for token in ("next_offset", "component_path", "references/jwu-workflow.md",
                  "Build", "tools.jwu.jwu_plan_progress", "expected_scope: scope_digest", "draft"):
        assert token in init
    board = body("todo")
    assert "tools.jwu.jwu_todo_refresh" in board
    assert "jwu_todo_take({workspace, keys, revisions})" in board
    assert "skipped" in board and "refresh:true" not in board
    for name in ("todo", "start-job", "continue-job", "orchestrator"):
        assert "jwu-task-goal" in body(name)
    assert "set_session_goal" in body("task-goal")
    for name in ("continue-job", "close-job"):
        assert "lifecycle_token" in body(name)
    assert "cleanup:false" in body("close-job")
    assert "preview_token" in body("cleanup")
    git = body("continue-job")
    for token in ("jwu_git_commit_push", "Закоммитить и запушить", 'approval:"commit_and_push"',
                  "expected_plan: plan_id", "expected_head", "expected_remote_sha",
                  "expected_destination", "jwu_git_grant_wait", "expected_state"):
        assert token in git


def test_external_writes_and_editor_contracts():
    for name in ("task-create", "task-comment", "pr-comment", "pr-task", "review-pr",
                 "review-queue", "commit-message", "voice-rewrite", "confluence", "track-time"):
        assert "draft" in body(name), name
    assert "expected_plan: check.plan_id" in body("task-create")
    assert "client_facing:true" in body("task-comment")
    assert "jwu_worklog_preview" in body("track-time")
    zephyr = body("zephyr-testcase")
    for token in ("zephyr-testcase-rules", "jwu-testing-agent", "jwu_zephyr_context",
                  "jwu_zephyr_folder_create", "jwu_zephyr_create", "jwu_zephyr_update",
                  "jwu_zephyr_link", "issue_links", "user_approved:true", "expectedResult"):
        assert token in zephyr
    update = body("update")
    assert "jwu update" in update and "не ставит файлы" in update
    assert "jwu install --for opencode --preview" in update


def test_build_goal_wait_and_simulator_contracts():
    goal = body("task-goal")
    for item in ("jwu-ui-qa", "HEAD", "нейроревью", "/goal pause", "tools.automation.list",
                 "tools.automation.create", "5 minutes", "2 часа", "done:true", "один раз"):
        assert item in goal, item
    assert "jwu-ui-qa" in body("orchestrator")
    assert "Согласовать и установить Goal" in goal and "штатной Goal нет" in goal
    qa = body("ui-qa")
    for item in ("Safari", "Xcode Simulator", "simctl list", "simctl bootstatus", "simctl openurl",
                 "Connect Hardware Keyboard", "screenshot", "recordVideo", "не проверен"):
        assert item in qa, item


def test_pr_goal_and_build_autonomy_across_entry_points():
    goal = body("task-goal")
    for text in ("проверки уборки и факта архивации", "Закрыть работу, убрать и архивировать",
                 "Дождаться CI", "Оставить открытой", "Обновить цель и продолжить",
                 "Оставить текущую цель", "не начинай расширение", "без меню", "не разрешает закрытие"):
        assert text in goal
    for name in ("start-job", "continue-job", "orchestrator", "cleanup", "close-job"):
        assert "архив" in body(name) and "jwu-task-goal" in body(name)
    orchestrator = body("orchestrator")
    assert "Build отправляет отчёт" not in orchestrator
    assert "Одна конкретная просьба на причину" in orchestrator
    assert "не транслирует промежуточные отчёты" in orchestrator
    qa = body("ui-qa")
    assert "до и после поворота" in qa and "повтори поворот с открытой клавиатурой" in qa
    assert "при поручении только проверить не меняй код" in qa.lower()


def test_restore_approved_outputs_and_supporting_files():
    for item in ("«Сборка»", "«Тесты»", "«Упало»", "«Причина»", "«Вердикт»", "«Как чинить»"):
        assert item in body("build-failure")
    assert "jwu_git_commit_push" in body("commit-message")
    assert "Что я предположил" in body("voice-rewrite")
    for name, filename in (("prompt-refine", "references/prompt-template.md"),
                           ("session-init", "references/clarify-menu-russian.md"),
                           ("orchestrator", "sessions.py")):
        assert (ROOT / f"jwu-{name}" / filename).is_file()
    workflow = workflow_content("opencode").decode()
    for token in ("без повторного вопроса", "jwu_job_close", "jwu_closed_cleanup_step",
                  "preview_token", "complete:true", "time.archived"):
        assert token in workflow
    assert "отдельное согласие на конкретное удаление даже при чистом дереве" not in workflow
    assert "Новые потери согласуй отдельно" in workflow_content("claude").decode()
    assert "cleanup_executor" in workflow and "archive_ready" in workflow
    menu = (ROOT / "jwu-session-init/references/clarify-menu-russian.md").read_text()
    assert "точное превью покажи перед меню" in menu and "Закоммитить и запушить" in menu
    rules = (ROOT.parent / "opencode_profile/jwu-rules.md").read_text()
    assert "с теми же критериями" in rules and "Не дублируй системный запрос" in rules


def test_worker_result_requires_origin_and_latest_success(monkeypatch):
    main = runpy.run_path(str(ROOT / "jwu-orchestrator/sessions.py"))["main"]
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_owner")
    monkeypatch.setattr(sys, "argv", ["sessions.py", "result", "ses_worker"])
    origin = {"sessionID": "ses_other"}
    last = {"type": "idle", "outcome": "succeeded"}
    replies = {
        "/ses_worker": {"id": "ses_worker", "title": "Jwu · demo", "location": {"directory": "/demo"}},
        "/ses_worker/message?type=user&order=asc&limit=1": [{"metadata": {"sessionOrigin": origin}}],
    }
    monkeypatch.setitem(main.__globals__, "get", replies.__getitem__)
    with pytest.raises(SystemExit, match="independent session"):
        main()
    origin["sessionID"] = "ses_owner"
    replies["/ses_worker/message?order=desc&limit=1"] = [last]
    messages = [{"type": "user"}, {"type": "assistant", "content": [
        {"type": "reasoning", "text": "internal"}, {"type": "text", "text": "done"}]}]
    replies["/ses_worker/message?order=desc&limit=12"] = messages
    with pytest.raises(SystemExit, match="latest turn"):
        main()
    messages[0] = last
    assert main()["answer"] == "done"
