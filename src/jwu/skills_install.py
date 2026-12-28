"""Установка клиентских скиллов и субагентов из ресурсов jwu."""

from __future__ import annotations

import importlib.resources as resources
import json
import os
import shutil
import sys
from pathlib import Path

from .install_files import Installation, read_json

# The same inventory limits installation and the source archive. Add-ons have their own roots.
PUBLIC = read_json((resources.files("jwu") / "skill_bundles" / "public.json").read_text(encoding="utf-8"))
EXPECTED_SKILLS = set(PUBLIC["skills"])
OPENCODE_SKILLS = EXPECTED_SKILLS | set(PUBLIC["opencode_skills"])
EXPECTED_AGENTS = set(PUBLIC["agents"])

# Отдельное подтверждение только для этих SKILL.md. Остальное в каталоге сохраняется.
RETIRED_SKILLS = {
    "jwu-create-issue",  # 1.8.0: разъехался на jwu-task-create/comment/status/attach/branches
    # 2.0.0: флоу работ — три скилла start/continue/close
    "jwu-track-job",     # журнал → раздел «Журнал работы» в jwu-start-job
    "jwu-resume-job",    # → jwu-continue-job (плюс переоткрытие закрытой)
    "jwu-wrap-up",       # → jwu-close-job (итог, уборка) / jwu-continue-job (пауза)
    # 2.2.0: у всех скиллов jwu — префикс jwu-
    "build-failure",     # → jwu-build-failure
    "jwu-analyze-day",       # → доска /jwu-todo (двигать дальше, буксует, ответить, закрыть работу)
    "jwu-post-analyze-day",  # → jwu-track-time (план без записи — «покажи, что затрекал бы»)
    "jwu-queue",         # 3.3.0: очередь убрана — её заменили планы (jwu_plan*)
}

def default_dest() -> Path:
    """Каталог скиллов Claude Code по умолчанию."""
    return Path.home() / ".claude" / "skills"


def default_agents_dest() -> Path:
    """Каталог субагентов Claude Code по умолчанию."""
    return Path.home() / ".claude" / "agents"


TARGETS = ("claude", "cursor", "codex", "opencode")


def skill_bundle(target: str):
    """Ресурсы ровно одного клиента; отсутствующий комплект — ошибка."""
    if target not in TARGETS:
        raise ValueError(f"Неизвестный клиент: {target}")
    root = resources.files("jwu") / "skill_bundles" / target
    if not root.is_dir():
        raise FileNotFoundError(f"Нет пакета скиллов {target}")
    return root


def _skill_files(source, target: Path):
    for child in source.iterdir():
        if child.name == "__pycache__":
            continue
        if isinstance(child, Path) and child.is_symlink():
            raise ValueError(f"Ссылка в комплекте скиллов: {child}")
        dest = target / child.name
        if child.is_dir():
            yield from _skill_files(child, dest)
        elif child.is_file():
            yield child, dest


def _sources(root, hook, *, core_only=False):
    from .core import addons

    yield "jwu", root
    if core_only:
        return
    for addon in addons.active():
        folder = addon.call(hook)
        if addon.error:
            raise ValueError(f"Не удалось прочитать ресурсы {addon.name}")
        if folder:
            path = Path(folder)
            if path.is_symlink() or not path.is_dir():
                raise ValueError(f"Недоступен каталог {hook}: {path}")
            yield addon.name, path


def plan_skills(plan, dest, target, *, core_only=False):
    results = []
    required = OPENCODE_SKILLS if target == "opencode" else EXPECTED_SKILLS
    for origin, root in _sources(skill_bundle(target), "skills_dir", core_only=core_only):
        for entry in sorted(root.iterdir(), key=lambda e: e.name):
            if isinstance(entry, Path) and entry.is_symlink():
                raise ValueError(f"Ссылка в комплекте: {entry}")
            if not (entry / "SKILL.md").is_file():
                continue
            if origin == "jwu" and entry.name not in required:
                raise ValueError("В комплекте ядра есть скилл вне публичного списка")
            if entry.name in RETIRED_SKILLS:
                raise ValueError(f"Устаревшее имя в поставке: {entry.name}")
            for source, path in _skill_files(entry, dest / entry.name):
                item = plan.add(path, origin, source.read_bytes(),
                                executable=path.suffix == ".sh" and path.parent.name == "scripts")
                if path == dest / entry.name / "SKILL.md":
                    results.append((entry.name, "обновлён" if item.before[0] is not None else "добавлен"))
        if origin == "jwu" and not required <= {name for name, _ in results}:
            raise FileNotFoundError(f"Неполный комплект скиллов {target}")
    plan.add(dest / "jwu-session-init" / "references" / "jwu-workflow.md", "jwu", workflow_content(target))
    return sorted(results)


def workflow_content(target):
    """Reuse the common workflow with the client-specific close and cleanup protocol."""
    root = resources.files("jwu") / "skill_bundles"
    source = (root / "jwu-workflow.md").read_bytes()
    if target != "opencode":
        return source
    before, start, rest = source.decode().partition("\n6. При завершении")
    _, end, after = rest.partition("\nСверка реестра не удаляет")
    if not start or not end:
        raise ValueError("Проверьте границы раздела уборки в регламенте Jwu")
    cleanup = (root / "opencode_profile" / "cleanup.md").read_text(encoding="utf-8")
    return (before + "\n" + cleanup.rstrip() + "\n" + end + after).encode()


def install_skills(dest: Path, *, target: str = "claude", confirmed=False) -> list[tuple[str, str]]:
    plan = Installation()
    results = plan_skills(plan, dest, target)
    plan.apply(confirmed=confirmed)
    return results


# Куда ставить под каждого клиента. Cursor (2.4+) понимает те же SKILL.md и те же
# markdown-субагенты, что Claude Code, но ищет их в своих каталогах.
def cursor_skills_dest() -> Path:
    return Path.home() / ".cursor" / "skills"


def cursor_agents_dest() -> Path:
    return Path.home() / ".cursor" / "agents"


def cursor_mcp_path() -> Path:
    return Path.home() / ".cursor" / "mcp.json"


try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 — бэкпорт tomli (зависимость jwu)
    import tomli as tomllib  # type: ignore[no-redef]


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))


def codex_skills_dest() -> Path:
    return codex_home() / "skills"


def codex_agents_dest() -> Path:
    return codex_home() / "agents"


def _frontmatter(text: str) -> tuple[dict, str]:
    """Простой frontmatter агента (``key: value`` построчно) и тело."""
    if not text.startswith("---\n"):
        return {}, text
    head, sep, body = text[4:].partition("\n---\n")
    if not sep:
        return {}, text
    meta = {}
    for line in head.splitlines():
        key, colon, value = line.partition(":")
        if colon and key.strip():
            meta[key.strip()] = value.strip().strip('"')
    return meta, body.lstrip("\n")


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)  # базовая строка JSON — валидная базовая строка TOML


_TRIPLE = "'" * 3


def _for_codex(text: str) -> str:
    """Субагент для Codex: TOML с name, description, developer_instructions (тело агента).
    Поля Claude Code (tools, color) Codex не знает — их нет."""
    meta, body = _frontmatter(text)
    name, description = meta.get("name", ""), meta.get("description", "")
    if not (name and description):
        raise ValueError("у агента нет name или description во frontmatter")
    instructions = body.rstrip() + "\n"
    value = (_TRIPLE + "\n" + instructions + _TRIPLE) if _TRIPLE not in instructions else _toml_str(instructions)
    out = ("# Поставлено jwu install --for codex.\n"
           f"name = {_toml_str(name)}\ndescription = {_toml_str(description)}\n"
           f"developer_instructions = {value}\n")
    tomllib.loads(out)  # сломанный TOML не пишем
    return out


def codex_config_path() -> Path:
    return codex_home() / "config.toml"


def codex_mcp_entry(path: Path | None = None) -> dict:
    """Секция [mcp_servers.jwu] из config.toml Codex (пустой dict — нет)."""
    path = path or codex_config_path()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return (data.get("mcp_servers") or {}).get("jwu") or {}


def _check_server_names(servers):
    for name, entry in servers.items():
        if name == "jwu":
            continue
        if not isinstance(entry, dict) or not isinstance(entry.get("args", []), list):
            raise ValueError("Некорректная запись сервера MCP")
        parts = [entry.get("command", ""), *entry.get("args", [])]
        if name.casefold() in {"jwu", "jwulive"} or any(
            Path(str(part)).name in {"jwu-mcp", "jwu.mcp_server", "readonly314.py", "live314.py"}
            for part in parts
        ):
            raise ValueError("Обнаружена другая регистрация Jwu MCP. Проверьте настройки.")


def _codex_text(text, cmd):
    """Добавить/обновить [mcp_servers.jwu] в config.toml Codex, НЕ трогая остальной файл.

    Файл правится текстом, а не пересборкой TOML: чужие секции, комментарии и порядок (плагины,
    доверенные проекты, другие серверы) остаются байт в байт. Заменяется только своя секция —
    от заголовка [mcp_servers.jwu] до следующего заголовка.
    """
    import re

    block = f'[mcp_servers.jwu]\ncommand = {json.dumps(cmd)}\nargs = []\n'
    previous = tomllib.loads(text)
    entry = {"command": cmd, "args": []}
    servers = previous.setdefault("mcp_servers", {})
    if not isinstance(servers, dict):
        raise ValueError("Некорректная секция mcp_servers")
    _check_server_names(servers)
    if servers.get("jwu") == entry:
        return text
    servers["jwu"] = entry
    pattern = re.compile(r"^\[mcp_servers\.jwu\][^\n]*\n(?:(?!^\[).*\n?)*", re.M)
    if pattern.search(text):
        new = pattern.sub(lambda _: block + "\n", text, count=1)
    else:
        new = (text.rstrip("\n") + "\n\n" if text.strip() else "") + block
    if tomllib.loads(new) != previous:
        raise ValueError("Не удалось однозначно заменить только запись MCP Jwu")
    return new


def _register(path, command, render, confirmed):
    plan = Installation()
    item = plan.add(path, "MCP jwu", lambda text: render(text, command or mcp_command()))
    plan.apply(confirmed=confirmed)
    return {"добавление": "добавлен", "замена": "обновлён"}.get(item.action, item.action)


def register_mcp_codex(path=None, command=None, *, confirmed=False):
    return _register(path or codex_config_path(), command, _codex_text, confirmed)


def _for_cursor(text: str) -> str:
    """Субагент для Cursor: без строки ``tools:`` — там имена инструментов Claude Code,
    которых в Cursor нет (у Cursor свой набор; ограничение прав — поле readonly)."""
    head, sep, body = text.partition("\n---\n") if text.startswith("---\n") else ("", "", text)
    if not sep:
        return text
    head = "\n".join(ln for ln in head.splitlines() if not ln.startswith("tools:"))
    return head + sep + body


def mcp_command() -> str:
    """Путь к jwu-mcp: рядом с текущим интерпретатором (pipx-venv) или в PATH."""
    near = Path(sys.executable).parent / "jwu-mcp"
    if near.exists():
        return str(near)
    return shutil.which("jwu-mcp") or str(Path.home() / ".local" / "bin" / "jwu-mcp")


def _mcp_json(text, command):
    try:
        data = read_json(text or "{}")
    except ValueError as exc:
        raise ValueError("Конфигурация MCP — не JSON") from exc
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise ValueError("Ожидается объект mcpServers")
    servers = data.setdefault("mcpServers", {})
    _check_server_names(servers)
    entry = {"command": command, "args": []}
    if servers.get("jwu") in (entry, {"command": command}):
        return text
    servers["jwu"] = entry
    return json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def register_mcp_cursor(path=None, command=None, *, confirmed=False):
    return _register(path or cursor_mcp_path(), command, _mcp_json, confirmed)


def _claude_path():
    return Path(os.environ.get("CLAUDE_CONFIG_PATH") or (Path.home() / ".claude.json"))


def register_mcp_claude(command: str | None = None, *, confirmed=False) -> str:
    """Зарегистрировать сервер jwu в пользовательском конфиге."""
    if not shutil.which("claude"):
        return "пропущен: CLI claude не найден (добавь сам: claude mcp add --scope user jwu -- jwu-mcp)"
    return _register(_claude_path(), command, _mcp_json, confirmed)


def plan_agents(plan, dest, target, *, core_only=False):
    """Подготовить агентов ядра и аддонов в формате выбранного клиента."""
    results: list[tuple[str, str]] = []
    for origin, root in _sources(resources.files("jwu") / "agents", "agents_dir", core_only=core_only):
        if origin == "jwu" and target == "opencode":
            from .opencode_install import bundled_agents
            for filename, content in bundled_agents():
                item = plan.add(dest / filename, origin, content)
                results.append((filename[:-3], "обновлён" if item.before[0] is not None else "добавлен"))
            continue
        for entry in sorted(root.iterdir(), key=lambda e: e.name):
            if isinstance(entry, Path) and entry.is_symlink():
                raise ValueError(f"Ссылка в комплекте: {entry}")
            if not entry.is_file() or not entry.name.endswith(".md"):
                continue
            name, content = entry.name[:-3], entry.read_text(encoding="utf-8")
            if origin == "jwu" and name not in EXPECTED_AGENTS:
                raise ValueError("В комплекте ядра есть агент вне публичного списка")
            target_name = entry.name
            if target == "cursor":
                content = _for_cursor(content)
            elif target == "codex":
                content, target_name = _for_codex(content), f"{name}.toml"
            elif target == "opencode":
                from .opencode_install import agent_text
                content = agent_text(content)
            item = plan.add(dest / target_name, origin, content.encode())
            results.append((name, "обновлён" if item.before[0] is not None else "добавлен"))
        if origin == "jwu" and not EXPECTED_AGENTS <= {name for name, _ in results}:
            raise FileNotFoundError("Неполный комплект агентов")
    return sorted(results)


def install_agents(dest: Path, *, cursor=False, codex=False, confirmed=False):
    plan = Installation()
    results = plan_agents(plan, dest, "codex" if codex else "cursor" if cursor else "claude")
    plan.apply(confirmed=confirmed)
    return results


def _hook_text(text):
    from .core.gitguard import configure_hook
    settings = read_json(text or "{}")
    configure_hook(settings)
    return json.dumps(settings, ensure_ascii=False, indent=2, allow_nan=False) + "\n"


def prepare(target, *, skip_mcp=False, git_guard=True, dest=None, agents_dest=None, skip_agents=False,
            dashboard=False, goal=False, local_progress=False, replace_custom=False, core_only=False):
    """Prepare the entire selection, including add-ons, before the first write."""
    from .core.statusline import settings_path

    plan, retired = Installation(), Installation()
    if (dashboard or goal or local_progress or replace_custom or core_only) and target != "opencode":
        raise ValueError("Параметры профиля требуют --for opencode")
    if skip_mcp and (dashboard or local_progress):
        raise ValueError("Для Dashboard и локального прогресса нужна настройка MCP без --skip-mcp")
    clients = {"all": TARGETS, "both": ("claude", "cursor")}.get(target, (target,))
    for client in clients:
        if client == "opencode":
            from . import opencode_install as oc
            root = oc.home()
            skills, agents = root / "skills", root / "agents"
            config = root / "opencode.json"
            if not skip_mcp and ((root / "opencode.jsonc").exists() or (root / "opencode.jsonc").is_symlink()):
                if config.exists() or config.is_symlink():
                    # A separate plugin-only document has no MCP entry to merge.
                    other = plan.add(config, "opencode: проверка plugins", lambda text: text)
                    document = read_json(other.before[0].decode())
                    if (not isinstance(document, dict) or set(document) - {"$schema", "plugins"}
                            or not isinstance(document.get("plugins"), list) or dashboard):
                        raise ValueError("Найдены opencode.json и opencode.jsonc: проверьте MCP вручную или укажите --skip-mcp")
                config = root / "opencode.jsonc"
        elif client == "codex":
            skills, agents = codex_skills_dest(), codex_agents_dest()
            config, render = codex_config_path(), _codex_text
        elif client == "cursor":
            skills, agents = cursor_skills_dest(), cursor_agents_dest()
            config, render = cursor_mcp_path(), _mcp_json
        elif client == "claude":
            skills, agents = dest or default_dest(), agents_dest or default_agents_dest()
            config, render = _claude_path(), _mcp_json
        else:
            raise ValueError(f"Неизвестный клиент: {client}")
        plan_skills(plan, skills, client, core_only=core_only)
        if not skip_agents:
            plan_agents(plan, agents, client, core_only=core_only)
        if client == "opencode":
            from . import opencode_profile as profile
            bridge = None
            if dashboard:
                from .dashboard_install import plan_dashboard
                bridge = plan_dashboard(plan, root)
            profile.plan_files(plan, root, goal=goal, replace_custom=replace_custom)
        for name in (() if core_only else sorted(RETIRED_SKILLS)):
            path = skills / name / "SKILL.md"
            if path.exists() or path.is_symlink():
                retired.add(path, client, None)
        if not skip_mcp:
            if client != "claude" or shutil.which("claude"):
                command = mcp_command()
                if client == "opencode":
                    item = plan.add(config, f"{client}: MCP jwu", lambda text: profile.configure(
                        text, command, root, jsonc=config.suffix == ".jsonc", bridge=bridge,
                        local_progress=local_progress, notices=plan.notices))
                else:
                    item = plan.add(config, f"{client}: MCP jwu", lambda text: render(text, command))
                if item.action != "без изменений":
                    item.source += f" → {command}"
                    if item.before[0] is not None and client != "opencode":
                        item.source += "; запись jwu заменяется целиком, включая env, аргументы и ограничения"
            if client == "claude" and git_guard:
                plan.add(settings_path(), "claude: git-guard", _hook_text)
    return plan, retired
