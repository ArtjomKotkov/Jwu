"""Keep the Hermes project skill catalog in step with the bundled catalog."""

import json
import re
import subprocess
import sys
from pathlib import Path

from jwu.skills_install import install_skills, skill_bundle


ROOT = Path(__file__).resolve().parents[1]
PROJECT_SKILLS = ROOT / ".hermes" / "skills"
HERMES_SKILLS = skill_bundle("jwu-hermes")
ENTRY = HERMES_SKILLS / "jwu-orchestrator"


def test_project_discovery_exposes_only_the_canonical_hermes_bundle():
    project = PROJECT_SKILLS / "jwu-hermes"
    assert list(PROJECT_SKILLS.iterdir()) == [project]
    assert project.is_symlink()
    assert project.resolve() == (ROOT / "src/jwu/skill_bundles/jwu-hermes").resolve()
    assert {p.resolve() for p in project.glob("*/SKILL.md")} == {
        p.resolve() for p in project.resolve().glob("*/SKILL.md")
    }


def test_hermes_skill_metadata_matches_directory():
    for path in HERMES_SKILLS.glob("jwu-*/SKILL.md"):
        text = path.read_text(encoding="utf-8")
        metadata = re.match(r"\A---\n(.+?)\n---\n", text, re.DOTALL)
        assert metadata, path
        assert re.search(rf"^name: {re.escape(path.parent.name)}$", metadata[1], re.M), path
        assert re.search(r"^description: \S.+$", metadata[1], re.M), path
        assert text[metadata.end():].strip(), path


def test_draft_skills_do_not_invoke_profile_creation_commands():
    for name in ("4test-message", "qa-triage", "duty", "pr-comment", "voice-rewrite"):
        path = HERMES_SKILLS / f"jwu-{name}" / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        assert not re.search(r"jwu_voice_profile\s*\(|voice show --json", text), path


def test_cleanup_keeps_worktree_removal_groups_report_only():
    text = (HERMES_SKILLS / "jwu-cleanup" / "SKILL.md").read_text(encoding="utf-8")
    for group in ("closed_jobs", "orphan_worktrees"):
        assert re.search(rf"^\s*\| `{group}` \| Только отчёт:", text, re.M), group


def test_native_role_samples_install_with_all_references(tmp_path):
    skill = "jwu-hermes-role-samples"
    roles = {"reviewer-jwu-sample", "review-filter-sample", "voice-writer-sample"}
    assert (skill, "добавлен") in install_skills(tmp_path, target="jwu-hermes")
    project = HERMES_SKILLS / skill
    installed = tmp_path / skill
    assert (installed / "SKILL.md").read_bytes() == (project / "SKILL.md").read_bytes()
    assert {p.stem for p in (installed / "references").glob("*.md")} == roles | {"named-agents"}
    for role in roles:
        ref = f"references/{role}.md"
        assert ref in (installed / "SKILL.md").read_text(encoding="utf-8")
        assert (installed / ref).read_bytes() == (project / ref).read_bytes()


def test_named_sample_delivery_is_explicit_idempotent_and_non_overwriting(tmp_path):
    install_skills(tmp_path / "skills", target="jwu-hermes")
    script = tmp_path / "skills/jwu-hermes-role-samples/scripts/install_named_agents.py"
    args = [sys.executable, str(script), "--hermes-home", str(tmp_path)]
    agents = tmp_path / "agents"
    assert not agents.exists()
    subprocess.run(args, check=True, capture_output=True)
    paths = sorted(agents.glob("*.md"))
    assert {p.stem for p in paths} == {"reviewer-jwu-sample", "review-filter-sample", "voice-writer-sample"}
    times = {p: p.stat().st_mtime_ns for p in paths}
    subprocess.run(args, check=True, capture_output=True)
    assert {p: p.stat().st_mtime_ns for p in paths} == times
    paths[0].write_text("user definition\n")
    assert subprocess.run(args, capture_output=True).returncode == 1
    assert paths[0].read_text() == "user definition\n"


def test_documented_desktop_handoff_checks_worker_before_sending():
    doc = (ENTRY / "references/install.md").read_text()
    assert "--create-only" in doc and "--brief-file" not in doc
    assert doc.index("--create-only") < doc.index("worker_relay.py send")
    before_create = doc.split("--create-only", 1)[0]
    assert "Совместимость шлюза" in before_create and "Совместимость Python payload" in before_create
    assert "Canary" in before_create and "MailboxRepository.worker_parent" in before_create
    assert '--key' not in doc[doc.index('"$S/run_with_gateway.sh" "$S/worker_relay.py" send'):].split('```', 1)[0]


def test_delegated_look_is_tracked_work_even_without_code_changes():
    # These are executable agent instructions: both the entry and the handoff
    # must teach the same interpretation, even when read independently.
    for path in (ENTRY / "SKILL.md", ENTRY / "references/hermes-worker-handoff.md"):
        text = path.read_text(encoding="utf-8")
        assert re.search(r"[«\"]Глянь PROJ-123, отдай воркеру[»\"]", text), path
        assert "Возьми PROJ-123 в работу через Jwu" in text, path
        assert "без подтверждённого `job_id` не приступай к разбору" in text, path
        assert "«Без правок» не означает «без работы Jwu»" in text, path
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text(encoding="utf-8")
    assert "прямого запроса без делегирования" in start
    assert "без подтверждённого `job_id` не приступай к разбору" in start
    assert "Просьба только посмотреть или объяснить не требует взятия" not in start


def test_worker_first_brief_defaults_to_start_unless_explicitly_transferred():
    for path in (ENTRY / "SKILL.md", ENTRY / "references/hermes-worker-handoff.md"):
        text = path.read_text()
        for marker in ("по умолчанию", "`jwu-start-job`", "`jwu-continue-job`", "точным `job_id`"):
            assert marker in text.lower(), (path, marker)
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    resume = (HERMES_SKILLS / "jwu-continue-job/SKILL.md").read_text()
    assert "запросить уточнение, а не перейти в `jwu-continue-job` или создать дубль" in start
    assert "Сам ID без поручения продолжить не считается передачей" in resume


def test_blocked_publication_keeps_sending_the_pr_as_the_goal():
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    blocked = start.split("**Если публикация упёрлась в инструмент.**", 1)[1].split("\n\n", 1)[0]
    assert "сначала проверь доступный разрешённый способ" in blocked
    assert "паузу не рекомендуй" in blocked
    assert "ту же работу и рабочую копию" in blocked
    assert "не подменяй" in blocked
    examples = (HERMES_SKILLS / "jwu-session-init/references/clarify-menu-russian.md").read_text()
    example = examples.split("## Пример — PR ещё не обновлён", 1)[1].split("\n## ", 1)[0]
    assert "PR #42 ещё не обновлён" in example
    assert "Отправить правки в PR #42" in example


def test_all_client_bundles_keep_publication_as_the_goal():
    for client in ("claude", "codex", "cursor", "jwu-hermes"):
        bundle = skill_bundle(client)
        menu = (bundle / "jwu-session-init/references/clarify-menu-russian.md").read_text()
        start = (bundle / "jwu-start-job/SKILL.md").read_text()
        close = (bundle / "jwu-close-job/SKILL.md").read_text()
        assert "Оставить исправление только на машине" not in menu, client
        assert "Не предлагай хранение правок на машине как вариант" in menu, client
        assert "**Если публикация упёрлась в инструмент.**" in start, client
        assert "паузу не рекомендуй" in start, client
        assert "Если цель — публикация, вернись к отправке через `jwu-start-job`" in close, client


def test_routine_worker_updates_are_neither_sent_nor_echoed():
    for path in (ENTRY / "SKILL.md", ENTRY / "references/hermes-worker-handoff.md"):
        text = path.read_text()
        assert "Не отправляй промежуточные статусы" in text
        assert "не пересказывай письмо пользователю" in text
        assert "не проси регулярных отчётов" in text
        for required in ('«разошли всем»', '[JWU-BROADCAST]', 'Принял, делаю',
                         'reply_to', 'request_id', 'не печатай `[SILENT]`'):
            assert required in text, (path, required)
        for obsolete in ('после однократного подтверждения взятия', 'отправь номер оркестратору',
                         'отправь вопрос оркестратору', 'отправь оркестратору вопрос', 'разовый вопрос'):
            assert obsolete not in text.lower(), (path, obsolete)
        assert "при необходимости отправь рабочее сообщение" not in text.lower()
        assert "при необходимости сообщи оркестратору остаток" not in text.lower()


def test_worker_domain_entrypoints_do_not_reintroduce_progress_mail():
    obsolete = {
        'jwu-start-job': 'сообщай ход работы',
        'jwu-session-init': 'рабочие вопросы передавай связанному оркестратору',
        'jwu-close-job': 'сообщи остаток обычным рабочим сообщением',
        'jwu-review-queue': 'перечисли остаток рабочим сообщением',
    }
    for skill, instruction in obsolete.items():
        assert instruction not in (HERMES_SKILLS / skill / 'SKILL.md').read_text().lower(), skill


def test_broadcast_receipt_retries_the_same_reply_to_the_same_letter():
    handoff = (ENTRY / 'references/hermes-worker-handoff.md').read_text()
    receipt, = [json.loads(line) for line in handoff.splitlines() if line.startswith('{"action"')
                and json.loads(line).get('kind') == 'reply']
    assert receipt == {'action': 'send', 'kind': 'reply', 'recipient': 'ORCHESTRATOR_ID',
                       'reply_to': 'MESSAGE_ID', 'request_id': 'broadcast-ack-MESSAGE_ID',
                       'text': 'Принял, делаю'}


def test_worker_handoff_uses_typed_mailbox_actions_in_order():
    handoff = (ENTRY / "references/hermes-worker-handoff.md").read_text()
    commands = [json.loads(line) for line in handoff.split("## Отчёт и архивирование", 1)[1].splitlines()
                if line.startswith('{"action"')]
    report, confirm, request, archive = commands
    assert set(report) == {"action", "kind", "recipient", "request_id", "text"}
    assert report["action"] == "send" and report["kind"] == "report"
    assert report["recipient"] == "ORCHESTRATOR_ID"
    assert not any(value in report["text"] for value in (report["recipient"], report["request_id"]))
    assert confirm == {"action": "confirm_report", "request_id": "confirm-1", "report_id": "REPORT_ID"}
    assert request == {"action": "request_archive", "request_id": "request-archive-1", "confirmation_id": "CONFIRMATION_ID"}
    assert archive == {"action": "archive_worker", "request_id": "archive-1", "archive_request_id": "ARCHIVE_REQUEST_ID"}
    assert len({command["request_id"] for command in commands}) == 4
    for token in ("message.id", "message.kind=report_confirmation", "message.reply_to=REPORT_ID",
                  "message.kind=archive_request", "message.reply_to=CONFIRMATION_ID", "archived: true",
                  "session.info", 'worker_relay.py" check', "не ждёт завершения хода воркера"):
        assert token in handoff


def test_worker_domain_skills_use_handoff_instead_of_requesting_archive():
    handoff = "../jwu-orchestrator/references/hermes-worker-handoff.md"
    for name in ("jwu-close-job", "jwu-review-queue"):
        file = HERMES_SKILLS / name / "SKILL.md"
        text = file.read_text()
        assert handoff in text and (file.parent / handoff).is_file()
        assert not any(token in text for token in ("archive_worker", "request_archive", "session_mailbox"))
    entry = (ENTRY / "SKILL.md").read_text()
    assert "не загружает рабочие скиллы закрытия или ревью" in entry
    assert "не аудирует работу, Jira, код или файлы" in entry
    assert "оставь чат открытым" in entry
    for md in HERMES_SKILLS.rglob("*.md"):
        assert not re.search(r"архив.{0,24}вручную|\bMain\b|archive_self|worker_archive|jwu-hermes-orchestrator",
                             md.read_text()), md


def test_worker_final_report_is_not_a_progress_message():
    handoff = (ENTRY / "references/hermes-worker-handoff.md").read_text()
    entry = (ENTRY / "SKILL.md").read_text()
    assert 'До подтверждённого закрытия и уборки не отправляй `kind=report`' in handoff
    assert '`kind="text"`' in handoff.split('## Отчёт и архивирование')[1]
    assert 'не `report`' in entry


def test_delegated_close_requires_user_decision_after_publication():
    close = (HERMES_SKILLS / "jwu-close-job/SKILL.md").read_text()
    queue = (HERMES_SKILLS / "jwu-review-queue/SKILL.md").read_text()
    assert 'Закрыть работу №…, убрать её ресурсы и отправить итог оркестратору?' in close
    assert 'отдельный вопрос о стандартном закрытии или уборке не нужен' not in close
    assert 'стандартное закрытие и безопасная уборка не требуют' not in queue


def test_post_push_close_menu_distinguishes_review_from_autotests():
    close = (HERMES_SKILLS / "jwu-close-job/SKILL.md").read_text()
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    assert '«Закрыть и отправить итог» / «Дождаться ревью» / «Ничего не делать»' in close
    assert 'не предлагай «Дождаться автотестов»' in close
    assert 'не жди автотестов после пуша' in start


def test_applicable_4test_is_verified_before_work_can_close():
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    close = (HERMES_SKILLS / "jwu-close-job/SKILL.md").read_text()
    assert '**коммит → пуш → PR → 4TEST (если нужен)**' in start
    assert 'актуальный 4TEST не дублируй' in start
    assert 'неопубликованный или устаревший обязательный 4TEST' in close


def test_install_checks_mailbox_availability_in_each_chat():
    doc = (ENTRY / "references/install.md").read_text()
    assert 'отдельно в чате оркестратора' in doc and 'в связанном чате воркера' in doc
    assert 'без запасного маршрута' in doc


def test_local_review_requires_scope_brief_and_target_comparison_before_verdict():
    skill = (HERMES_SKILLS / "jwu-job-review/SKILL.md").read_text()
    brief, gate = skill.split("**Сверка границ перед вердиктом.**", 1)
    for field in ("критерии готовности", "существенные договорённости", "что не меняем", "точный SHA базы"):
        assert field in brief
    assert "передай этот бриф каждому" in brief
    for marker in ("тот же сценарий на базе", "Вне задачи", "не запускают новый круг", "сделала достижимым"):
        assert marker in gate.split("## Обязательная запись", 1)[0]


def test_every_review_round_checks_the_whole_pr_not_just_latest_fixes():
    for client in ("jwu-hermes", "claude", "codex", "cursor"):
        for name in ("jwu-job-review", "jwu-review-pr"):
            skill = (skill_bundle(client) / name / "SKILL.md").read_text()
            assert "Каждый круг, включая повторный" in skill, (client, name)
            assert "цели всего PR" in skill, (client, name)
            assert "не даёт зелёный свет" in skill, (client, name)
        queue = (skill_bundle(client) / "jwu-review-queue/SKILL.md").read_text()
        assert "весь дифф и цель каждого PR" in queue, client
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    assert "известные риски для цели всего PR" in start


def test_ci_minor_findings_are_not_filtered_as_local_nits():
    skills = {n: (HERMES_SKILLS / n / "SKILL.md").read_text() for n in
              ("jwu-start-job", "jwu-job-review", "jwu-build-failure")}
    for text in skills.values():
        assert "`minor`" in text and "#56" in text and "#63" in text
    start = skills["jwu-start-job"]
    for marker in ("решением по каждому", "исправляем", "не правим — почему",
                   "нужно согласовать расширение", "без отдельного широкого прогона"):
        assert marker in start
    assert "относится к находкам **локального ревью**" in skills["jwu-job-review"]


def test_own_pr_findings_pass_through_intake_before_action():
    for name in ("start-job", "continue-job", "job-review", "build-failure", "pr-comment"):
        text = (HERMES_SKILLS / f"jwu-{name}/SKILL.md").read_text()
        assert "`jwu-review-intake`" in text, name
        assert "Блокеры/важные → собрать правки" not in text
    for name in ("review-pr", "review-queue"):
        assert "jwu-review-intake" not in (HERMES_SKILLS / f"jwu-{name}/SKILL.md").read_text()


def test_review_intake_checks_the_goal_before_the_diff():
    intake = (HERMES_SKILLS / "jwu-review-intake/SKILL.md").read_text()
    assert intake.index("Сначала определи ожидаемый результат") < intake.index("Затем сравни")
    assert "проверь его, даже если код не менялся" in intake
    assert "Подтвердился тот же сбой в согласованных границах — исправь его в этом PR" in intake
    assert "Другой старый дефект рядом — вне объёма" in intake
    assert "Оцени дефект отдельно от предложенного патча" in intake
    assert "**Не проверено**" in intake


def test_review_rounds_do_not_trigger_full_test_reruns():
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    review = (HERMES_SKILLS / "jwu-job-review/SKILL.md").read_text()
    resume = (HERMES_SKILLS / "jwu-continue-job/SKILL.md").read_text()
    assert "3 — правки и проверки" not in start
    assert "один согласованный набор на готовом кандидате, затем выполни финальное независимое ревью всего диффа" in start
    assert "того же упавшего теста на чистой базе" in start
    assert "новый круг сам по себе не запускает тесты" in review
    assert "сверь в журнале снимок, базу, окружение" in resume


def test_work_target_merge_is_a_publication_step_not_a_test_trigger():
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    before, finish = start.split("## 5 — финиш и публикация", 1)
    assert "не вливай target при старте" in before
    assert "если поручено разрешить конфликт" in before
    assert "Если ветка не отстала, merge не нужен" in finish
    assert "чистый merge не запускает повторные тесты" in finish
    assert "после разрешения конфликтов" in finish
    assert "ревью всего итогового диффа" in finish
    assert "коммит правок → merge target → проверки разрешённых конфликтов → ревью всего итогового диффа → пуш" in finish


def test_closed_jobs_are_context_not_a_resume_target():
    start = (HERMES_SKILLS / "jwu-start-job/SKILL.md").read_text()
    resume = (HERMES_SKILLS / "jwu-continue-job/SKILL.md").read_text()
    qa = (HERMES_SKILLS / "jwu-qa-triage/SKILL.md").read_text()
    assert "Новые замечания после закрытия — новый цикл даже на том же PR" in start
    assert "бери её штатным `todo_take`" in start
    assert "Только `paused` можно возобновить" in resume
    assert "закрытую не переоткрывай" in qa
    assert not any("jwu_job_reopen" in text or "job reopen" in text for text in (start, resume, qa))


def test_native_review_and_voice_callers_do_not_require_a_private_role_catalog():
    for name in ("job-review", "review-pr", "review-queue", "pr-comment", "voice-rewrite"):
        path = HERMES_SKILLS / f"jwu-{name}" / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        assert 'skill_view(name="jwu-hermes-roles")' not in text, path
        dependency = "jwu-voice-rewrite" if name == "pr-comment" else "jwu-hermes-role-samples"
        assert f"jwu-hermes/{dependency}" in text, path
        assert "agent_profile" in text, path
