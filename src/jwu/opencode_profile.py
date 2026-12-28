"""Portable OpenCode defaults. No imports of the owner's profile or live workspace data."""
from __future__ import annotations

import hashlib
from importlib import resources
import json
import os
from pathlib import Path
import re
import shutil

from . import opencode_install as oc
from .core import codemode
from .install_files import read_json


RULES = "jwu-rules.md"
MANIFEST = "jwu-installed.json"
LOCAL_HEADERS = "jwu-local-headers.json"
PROFILE = "opencode_profile"

# Query forces several arguments to read-only values. Direct tools do not.
QUERY = tuple(sorted(m.tool for m in codemode.API if m.name in {
    "paths", "rules", "guides", "guide", "task", "attachments", "similar", "task_branches",
    "branches", "prs", "pr", "pr_diff", "pr_tasks", "pr_people", "review_queue", "builds",
    "build", "jobs", "job", "job_resources", "notes", "context", "features", "plans", "plan_now",
    "plan_next", "worklogs", "confluence_search", "confluence_page", "zephyr_search", "zephyr_case", "disk",
}))
READS = (set(QUERY) - {"jwu_attachments", "jwu_job_handoff", "jwu_review_queue"}) | {"jwu_" + name for name in """
    addons version resolve_workspace workspaces project_rules board_identity job_inspect job_reviewer
    job_handoff_preview job_reconcile_preview git_diff git_log git_policy git_status git_patches_preview
    attachments_list pr_attachments_list pr_review_history_cached sweep_preview voice_profile_read
    query query_help todo todo_refresh comment_preview confluence_create_preview confluence_update_preview
    issue_attach_preview issue_create_preview pr_comment_preview pr_create_preview pr_head pr_reviewers_preview
    confluence_children issue_create_meta issue_transitions worklog_links worklog_preview worklog_zone
    zephyr_context zephyr_folders voice_examples cleanup_instructions
""".split()}
BUILD = {"jwu_" + name for name in """
    feature_add feature_edit feature_status job_add job_close job_link job_ports job_reconcile job_reopen
    job_resource job_start job_status job_worktree job_worktree_rebind closed_cleanup_step note
    plan_create plan_edit plan_progress plan_step_add todo_take
""".split()}


def profile_file(filename):
    return (resources.files("jwu") / "skill_bundles" / PROFILE / filename).read_bytes()


def _fingerprint(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def with_local_header(target, source, current, headers):
    """Only reuse an explicitly pinned header already in the local file. Never import a body."""
    if target not in headers:
        return source
    if not re.fullmatch(r"(?:skills/[\w-]+/SKILL|agents/[\w-]+)\.md", target):
        raise ValueError("Заголовок допустим только для скилла или агента")
    header, sep, _ = (current or b"").partition(b"\n---\n")
    if not sep or not header.startswith(b"---\n") or _fingerprint(header) != headers[target]:
        raise ValueError(f"Проверьте локальный заголовок {target} и {LOCAL_HEADERS}")
    _, sep, body = source.partition(b"\n---\n")
    if not sep or not body.strip():
        raise ValueError(f"Нет общего текста: {target}")
    return header + sep + body


def plan_files(plan, root, *, goal=False, replace_custom=False):
    """Adopt identical files. Preserve unrecognized local edits on subsequent updates."""
    plan.add(root / RULES, "jwu", profile_file(RULES))
    if goal:
        plan.add(root / "plugins" / "session-goal.ts", "jwu", profile_file("session-goal.ts"))
    headers = {}
    if os.path.lexists(root / LOCAL_HEADERS):
        item = plan.add(root / LOCAL_HEADERS, "local", lambda text: text)
        headers = read_json(item.before[0].decode())
        if not isinstance(headers, dict):
            raise ValueError(f"Проверьте {LOCAL_HEADERS}")
    manifest = plan.add(root / MANIFEST, "jwu", b"")
    known = read_json(manifest.before[0].decode()) if manifest.before[0] is not None else {}
    if not isinstance(known, dict) or not all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v)
                                              for v in known.values()):
        raise ValueError(f"Не удалось сверить {MANIFEST}")
    for item in plan.files.values():
        if item is manifest or item.path in (root / "opencode.json", root / LOCAL_HEADERS) or not item.path.is_relative_to(root):
            continue
        rel = item.path.relative_to(root).as_posix()
        if item.source == "jwu" and rel in headers:
            item.after = (with_local_header(rel, item.after[0], item.before[0], headers), item.after[1])
        old = _fingerprint(item.before[0])
        new = _fingerprint(item.after[0])
        if old and old not in (known.get(rel), new) and not replace_custom:
            if rel.startswith(("skills/", "agents/")) or rel == "plugins/session-goal.ts":
                plan.notices.append(f"Сохранены локальные изменения: {rel} (сравните перед --replace-custom)")
                item.after = item.before
                continue
            raise ValueError(f"Изменён файл интеграции: {rel}. Проверьте перед --replace-custom")
        if new:
            known[rel] = new
    manifest.after = ((json.dumps(known, sort_keys=True, ensure_ascii=False, indent=2) + "\n").encode(),
                      manifest.after[1])


def _rules(names):
    return [dict(action="jwu_" + name, resource="*", effect="allow") for name in sorted(names)]


def _defaults(data):
    # Never append an allow after an existing user denial (last match wins).
    data["permissions"] = [dict(action="jwu_jwu_*", resource="*", effect="ask"), *_rules(READS)]
    data["agents"] = {"build": {"permissions": _rules(BUILD)}}
    data["policies"] = [dict(action="experimental.tool.auto", resource=resource, effect="deny")
                        for resource in ("jwu_jwu_*:*", "shell:jwu *", "shell:jwu_git *")]


def configure(text, command, root, *, jsonc, bridge, local_progress, notices):
    rules = str(root / RULES)
    if jsonc:
        oc.verified_jsonc(text, command)
        data = oc.parse_config("\n".join(s for s in text.splitlines() if not s.lstrip().startswith("//")))
        if local_progress and data["mcp"]["servers"]["jwu"]["environment"].get("JWU_LOCAL_PLAN_PROGRESS") != "1":
            raise ValueError("Сохраните JWU_LOCAL_PLAN_PROGRESS=1 в opencode.jsonc вручную или уберите --local-progress")
        if rules not in data.get("instructions", []):
            notices.append(f"opencode.jsonc сохранён: для общих правил добавьте {rules} в instructions.")
        if bridge and bridge.as_uri() not in data.get("plugins", []):
            notices.append(f"opencode.jsonc сохранён: после установки добавьте {bridge.as_uri()} в plugins.")
        return text
    rendered = oc.mcp_text(text, command)
    data = oc.parse_config(rendered)
    entry = data["mcp"]["servers"]["jwu"]
    env = entry["environment"]
    # A fixed cwd keeps shared MCP out of temporary worktrees. Never replace an
    # existing user's environment or widen their Query allowlist.
    entry.setdefault("cwd", str(root))
    entry.setdefault("timeout", {"startup": 60000, "catalog": 60000, "execution": 180000})
    env.setdefault("JWU_QUERY_TOOLS", ",".join(QUERY))
    binary = shutil.which("opencode")
    if binary and Path(binary).is_absolute():
        env.setdefault("JWU_OPENCODE_CLI", binary)
    elif not env.get("JWU_OPENCODE_CLI"):
        notices.append("OpenCode CLI не найден. Повторите установку после добавления opencode в PATH для сверки открытых чатов.")
    if local_progress:
        if env.get("JWU_LOCAL_PLAN_PROGRESS", "1") != "1":
            raise ValueError("Существующая настройка запрещает локальный прогресс без формы")
        env["JWU_LOCAL_PLAN_PROGRESS"] = "1"
    if not any(key in data for key in ("permissions", "agents", "policies")):
        _defaults(data)
        notices.append("Профиль Jwu: чтение и локальные действия Build, подтверждение остальных инструментов Jwu.")
    else:
        notices.append("Сохранены существующие правила OpenCode. Сверьте права Jwu и Build перед запуском.")
    instructions = data.setdefault("instructions", [])
    if not isinstance(instructions, list) or not all(isinstance(x, str) for x in instructions):
        raise ValueError("Проверьте instructions в opencode.json")
    if rules not in instructions:
        instructions.append(rules)
    if bridge:
        plugins = data.setdefault("plugins", [])
        if not isinstance(plugins, list):
            raise ValueError("Проверьте plugins в opencode.json")
        names = [item.get("package") if isinstance(item, dict) else item for item in plugins]
        if not all(isinstance(name, str) for name in names):
            raise ValueError("Неоднозначный плагин OpenCode")
        if any(name != bridge.as_uri() and ("jwu-dashboard" in name or "dashboard-4." in name) for name in names):
            raise ValueError("Уже подключён другой Dashboard Jwu. Проверьте plugins перед заменой.")
        if bridge.as_uri() not in names:
            plugins.append(bridge.as_uri())
    if data == read_json(rendered):
        return rendered
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
