"""`jwu doctor`: что не так с окружением и доступами — одной командой.

Безголовая установка (облачная сессия, новая машина) ломается в десятке мест, и каждое
раньше выяснялось отдельной командой: БД не там, папка воркспейса не склонирована,
токен не задан, MCP не прописан, скиллы отстали, демон не стоит. Здесь всё это — список
проверок с одним из четырёх статусов и подсказкой, что делать.

Сетевые проверки (доступы к сервисам, Telegram) включаются флагом ``network``; всё
остальное читает только диск и БД.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
from dataclasses import dataclass
from importlib import resources
from importlib.metadata import PackageNotFoundError, version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from . import daemon, memory, workspaces as ws_mod
from .config import db_path
from .maintenance import warn_if_cloud_path
from .. import __version__
from ..skills_install import EXPECTED_AGENTS, EXPECTED_SKILLS, default_agents_dest, default_dest, skill_bundle

if TYPE_CHECKING:
    from .store import Store


@dataclass
class Check:
    name: str
    status: str      # ok | warn | fail | skip
    detail: str
    hint: str = ""


def _human(n: int) -> str:
    size = float(max(0, n))
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{int(size)} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} Б"


def _installed_version() -> str:
    try:
        return _pkg_version("jwu")
    except PackageNotFoundError:
        return "dev"


def check_db(store: "Store") -> list[Check]:
    out: list[Check] = []
    path = db_path()
    if not path.exists():
        out.append(Check("БД", "fail", f"{path} не существует", "jwu init / jwu configure создадут её"))
        return out
    size = path.stat().st_size
    out.append(Check("БД", "ok", f"{path} · {_human(size)} · схема v{store.get_meta('schema_version') or '?'}"))
    cloud = warn_if_cloud_path(path)
    if cloud:
        out.append(Check("БД в облаке", "fail", cloud[0],
                         "jwu configure --db-path ~/.local/share/jwu/state.db"))
    mode = path.stat().st_mode & 0o777
    if mode & 0o077:
        out.append(Check("Права на БД", "warn", f"{oct(mode)} — читаема другими пользователями",
                         f"chmod 600 {path}"))
    if size > 512 * 1024 * 1024:
        out.append(Check("Размер БД", "warn", f"{_human(size)} — снапшоты разрослись",
                         "jwu db prune (или подожди ежедневной чистки)"))
    return out


def check_workspace(store: "Store", explicit: Optional[str]) -> tuple[list[Check], Optional[object]]:
    out: list[Check] = []
    try:
        res = ws_mod.resolve(store, explicit=explicit)
    except ws_mod.WorkspaceError as exc:
        out.append(Check("Воркспейс", "fail", str(exc), "jwu init . --provider jira|github|local"))
        return out, None
    ws = res.workspace
    out.append(Check("Воркспейс", "ok", f"{ws.label} · провайдер {ws.provider} · выбран по {res.source}"))
    missing = [p.path for p in ws.paths if not Path(p.path).exists()]
    if missing:
        out.append(Check("Папки воркспейса", "warn",
                         f"нет на диске: {', '.join(missing[:5])}" + (" …" if len(missing) > 5 else ""),
                         "склонируй репозитории туда же или перепривяжи: jwu workspace add-path/remove-path"))
    elif ws.paths:
        out.append(Check("Папки воркспейса", "ok", f"{len(ws.paths)} на месте"))
    else:
        out.append(Check("Папки воркспейса", "warn", "ни одной папки не привязано",
                         "jwu workspace add-path <DIR> --tag <тег>"))
    return out, ws


def check_config(store: "Store", ws) -> tuple[list[Check], object]:
    """Полнота конфига под провайдера контура — без сети."""
    out: list[Check] = []
    cfg = ws_mod.config_for_workspace(store, ws)
    from .config import get_slot

    def has(slot: str) -> bool:
        try:
            return bool(get_slot(cfg, slot))
        except Exception:  # noqa: BLE001
            return False

    if ws.provider == "jira":
        need = [("jira.base_url", cfg.jira.base_url), ("jira.username", cfg.jira.username)]
        missing = [k for k, v in need if not v]
        token_ok = has("jira.token") or has("jira.password")
        if missing or not token_ok:
            out.append(Check("Конфиг Jira", "fail",
                             "нет: " + ", ".join(missing + ([] if token_ok else ["jira.token/password"])),
                             "jwu configure … или переменные JWU_JIRA_URL / JWU_JIRA_USER / JIRA_TOKEN"))
        else:
            out.append(Check("Конфиг Jira", "ok", f"{cfg.jira.base_url} как {cfg.jira.username}"))
        if ws.bitbucket_enabled:
            from .bitbucket import BitbucketError, validate_basic_login

            if cfg.bitbucket.username:
                try:
                    validate_basic_login(cfg.bitbucket.base_url, cfg.bitbucket.username)
                    if not has("bitbucket.password"):
                        raise BitbucketError("нет пароля для этого хоста и логина")
                except BitbucketError as exc:
                    out.append(Check("Конфиг Bitbucket", "fail", str(exc),
                                     "jwu configure --bitbucket-host https://… --bitbucket-user LOGIN "
                                     "--bitbucket-password '?'"))
                else:
                    out.append(Check("Конфиг Bitbucket", "ok", f"{cfg.bitbucket.base_url} · Basic"))
            elif not cfg.bitbucket.base_url or not has("bitbucket.token"):
                out.append(Check("Конфиг Bitbucket", "fail", "нет хоста или токена",
                                 "jwu configure --bitbucket-host … --bitbucket-token … / BITBUCKET_TOKEN"))
            else:
                out.append(Check("Конфиг Bitbucket", "ok", cfg.bitbucket.base_url))
        if cfg.jenkins.username and not has("jenkins.token"):
            out.append(Check("Конфиг Jenkins", "warn", "логин есть, токена нет — разбор сборок недоступен",
                             "jwu configure --jenkins-token … / JENKINS_TOKEN"))
        queue_error = store.get_meta(f"ci:queue_error:{ws.id}")
        if queue_error:
            out.append(Check("Очередь Jenkins", "warn", queue_error,
                             "дай токену право Read на папки задач в Jenkins — иначе «в очереди» не видно"))
    elif ws.provider == "github":
        if not has("github.token"):
            out.append(Check("Конфиг GitHub", "fail", "нет токена", "GITHUB_TOKEN или jwu configure --github-token …"))
        elif not cfg.github.owner:
            out.append(Check("Конфиг GitHub", "warn", "owner не задан — выборка задач уедет на весь GitHub",
                             "jwu configure --github-owner …"))
        else:
            out.append(Check("Конфиг GitHub", "ok", f"{cfg.github.owner} · {cfg.github.repos or 'все репозитории'}"))
    else:
        out.append(Check("Конфиг", "ok", "локальный контур — внешних доступов не требуется"))
    out.append(_disk_check(store, ws))
    out += _jobflow_checks(store, ws)
    out += _integration_checks(store, ws)
    out += _addon_checks(store, ws)
    return out, cfg


def _integration_checks(store, ws) -> list["Check"]:
    """Confluence и Zephyr: настроены ли так, чтобы работали без лишних вопросов."""
    from . import confluence as conf_mod, zephyr

    out: list[Check] = []
    settings = store.workspace_settings(ws.id)
    if (settings.get(conf_mod.BASE_URL_SETTING) or "").strip():
        space = (settings.get(conf_mod.SPACE_SETTING) or "").strip()
        if space:
            out.append(Check("Confluence", "ok", f"{settings[conf_mod.BASE_URL_SETTING]} · пространство {space}"))
        else:
            out.append(Check("Confluence", "warn", "пространство по умолчанию не задано — страницу без "
                             "родителя создать не получится", "jwu confluence setup --space KEY"))
    key = zephyr.project(store, ws.id)
    if key:
        out.append(Check("Zephyr Scale", "ok", f"проект кейсов {key} · агент {zephyr.agent(store, ws.id)}"))
    return out


def _addon_checks(store, ws) -> list["Check"]:
    from . import addons
    from ..addon_api import WorkspaceState

    out: list[Check] = []
    for addon in addons.load():
        if addon.state == addons.DISABLED:
            out.append(Check(f"Аддон {addon.name}", "ok", "выключен (jwu addons enable — включить)"))
            continue
        if not addon.active:
            out.append(Check(f"Аддон {addon.name}", "fail", addon.error))
            continue
        if addon.error:
            out.append(Check(f"Аддон {addon.name}", "warn", addon.error))
        else:
            out.append(Check(f"Аддон {addon.name}", "ok", addon.version or "загружен"))
        for name, status, detail in addon.call("doctor", WorkspaceState(store), ws, default=[]) or []:
            out.append(Check(name, status, detail))
    return out


def _jobflow_checks(store, ws) -> list["Check"]:
    """Флоу работ: папка рабочих копий и живые сессии."""
    from . import jobspace

    out: list[Check] = []
    folder = jobspace.jobs_dir(store, ws.id)
    if folder:
        out.append(Check("Рабочие копии", "ok", str(folder)))
    else:
        out.append(Check("Рабочие копии", "warn", "папка не задана — работа с правками кода остановится",
                         "jwu workspace jobs-dir ~/jwu-jobs/<воркспейс>"))
    return out


def _disk_check(store, ws) -> "Check":
    """Свободное место там, где работы заводят копии и стенды."""
    from . import jobspace

    try:
        report = jobspace.check_space(store, ws.id, with_docker=False)
    except OSError as exc:
        return Check("Место на диске", "warn", str(exc))
    where = "" if jobspace.jobs_dir(store, ws.id) else " · папка рабочих копий не задана (jwu workspace jobs-dir <путь>)"
    if report.ok:
        return Check("Место на диске", "ok", report.summary() + where)
    return Check("Место на диске", "fail", report.summary() + where, "jwu disk · jwu job resources ID · jwu job reconcile ID --resource-id RID")


def check_access(ws, cfg) -> list[Check]:
    """Доступы к сервисам контура — сеть."""
    from .service import Service

    out: list[Check] = []
    if ws.provider == "local":
        return out
    try:
        svc = Service.for_workspace(ws, cfg)
    except Exception as exc:  # noqa: BLE001
        return [Check("Доступы", "fail", f"клиенты не создались: {exc}", "см. проверки конфига выше")]
    try:
        for name, res in svc.auth_check().items():
            if res.get("ok"):
                who = f" ({res.get('name') or res.get('user')})" if res.get("name") or res.get("user") else ""
                out.append(Check(f"Доступ {name}", "ok", f"есть{who}"))
            else:
                out.append(Check(f"Доступ {name}", "fail", res.get("error", "?"),
                                 "проверь токен/пароль и сеть (VPN?); 401 — креды, таймаут — сеть"))
    finally:
        svc.close()
    return out


def check_daemon(store: "Store") -> list[Check]:
    try:
        info = daemon.status(store)
    except Exception as exc:  # noqa: BLE001
        return [Check("Демон", "warn", f"не удалось проверить: {exc}")]
    if info["running"]:
        return [Check("Демон", "ok", f"работает (pid {info['pid']}), последний проход {info['last_pass'] or '—'}")]
    if info["installed"]:
        return [Check("Демон", "warn", "служба установлена, но процесс не работает",
                      f"launchctl/systemctl: см. {info['log']}; либо jwu daemon install заново")]
    return [Check("Демон", "skip", "фоновый синк не установлен", "jwu daemon install")]


def check_ssh(store: "Store", ws) -> list[Check]:
    """Проверить локальную готовность встроенного SSH, без подключения к стендам."""
    from . import ssh, sshops

    servers = ssh.list_servers(store, ws.id)
    if not servers:
        return [Check("SSH-стенды", "skip", "стендов нет")]
    settings = store.workspace_settings(ws.id)
    enabled = [server for server in servers if (server.private_key or server.agent)
               and any(rule["level"] != "deny" for rule in sshops.describe_rules(store, server, settings))]
    if not shutil.which("ssh"):
        checks = [Check("SSH-стенды", "fail", "OpenSSH не найден в PATH")]
    elif len(enabled) < len(servers):
        checks = [Check("SSH-стенды", "warn", f"jwu_ssh настроен для {len(enabled)} из {len(servers)} стендов",
                        "jwu ssh list; jwu ssh policy <стенд>")]
    else:
        checks = [Check("SSH-стенды", "ok", f"{len(enabled)} шт. · встроенный jwu_ssh")]
    return checks + _check_legacy_ssh(ws, len(servers))


def _check_legacy_ssh(ws, count: int) -> list[Check]:
    """Проверяем прежний ssh-mcp, если он зарегистрирован хотя бы в одной папке."""
    from . import ssh as ssh_mod

    try:
        projects = json.loads(_claude_json().read_text(encoding="utf-8")).get("projects") or {}
    except (OSError, ValueError):
        return []
    name = ssh_mod.mcp_name(ws.slug)
    missing = [p.path for p in ws.paths
               if name not in ((projects.get(p.path) or {}).get("mcpServers") or {})]
    if len(missing) == len(ws.paths):
        return []
    label = "SSH-стенды (ssh-mcp)"
    if not ssh_mod.find_binary():
        return [Check(label, "fail", "ssh-mcp зарегистрирован, бинарник не найден")]
    if not ssh_mod.config_path(ws.slug).exists():
        return [Check(label, "warn", "конфиг ssh-mcp не выдан", "jwu ssh config")]
    if missing:
        return [Check(label, "warn", f"MCP {name} не зарегистрирован в: {', '.join(missing)}",
                      "jwu ssh install")]
    return [Check(label, "ok", f"{count} шт. · MCP {name}")]


def _claude_json() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_PATH") or (Path.home() / ".claude.json"))


def check_mcp() -> list[Check]:
    path = _claude_json()
    if not path.exists():
        return [Check("MCP в Claude Code", "skip", f"{path} нет — Claude Code на этой машине не настроен")]
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return [Check("MCP в Claude Code", "warn", f"{path} не читается: {exc}")]
    entry = (cfg.get("mcpServers") or {}).get("jwu")
    if not entry:
        return [Check("MCP в Claude Code", "fail", "сервер jwu не зарегистрирован",
                      "jwu install --for claude")]
    cmd = entry.get("command", "")
    if cmd and not Path(cmd).expanduser().exists():
        return [Check("MCP в Claude Code", "fail", f"команда {cmd} не существует",
                      "pipx install --force … и claude mcp add … заново")]
    return [Check("MCP в Claude Code", "ok", cmd or "зарегистрирован")]


def check_ffmpeg() -> list[Check]:
    """ffmpeg нужен, чтобы резать видео из вложений на кадры (jwu video-frames)."""
    import shutil

    if shutil.which("ffmpeg") and shutil.which("ffprobe"):
        return [Check("ffmpeg", "ok", shutil.which("ffmpeg") or "")]
    return [Check("ffmpeg", "skip", "не установлен — видео из вложений не нарезать на кадры",
                  "brew install ffmpeg")]


def check_cursor() -> list[Check]:
    """Cursor: есть ли на машине и выдан ли ему jwu (MCP в ~/.cursor/mcp.json)."""
    from ..skills_install import cursor_mcp_path

    path = cursor_mcp_path()
    if not path.parent.exists():
        return []  # Cursor не ставился — молчим
    try:
        entry = (json.loads(path.read_text(encoding="utf-8")).get("mcpServers") or {}).get("jwu") if path.exists() else None
    except (OSError, ValueError) as exc:
        return [Check("MCP в Cursor", "warn", f"{path} не читается: {exc}")]
    if not entry:
        return [Check("MCP в Cursor", "warn", "сервер jwu не зарегистрирован", "jwu install --for cursor")]
    return [Check("MCP в Cursor", "ok", entry.get("command", "зарегистрирован"))]


def check_codex() -> list[Check]:
    """Codex: есть ли на машине и выдан ли ему jwu — скиллы, секция [mcp_servers.jwu], путь к jwu-mcp."""
    from ..skills_install import codex_config_path, codex_home, codex_mcp_entry, codex_skills_dest

    if not codex_home().exists():
        return []  # Codex не ставился — молчим
    out: list[Check] = []
    root = skill_bundle("codex")
    names = [e.name for e in root.iterdir() if (e / "SKILL.md").is_file()]
    missing = [n for n in names if not (codex_skills_dest() / n / "SKILL.md").exists()]
    stale = [n for n in names if n not in missing and
             (codex_skills_dest() / n / "SKILL.md").read_text(encoding="utf-8") != (root / n / "SKILL.md").read_text(encoding="utf-8")]
    if missing or stale:
        out.append(Check("Скиллы в Codex", "warn",
                         f"нет {len(missing)}, устарели {len(stale)}", "jwu install --for codex"))
    else:
        out.append(Check("Скиллы в Codex", "ok", f"{len(names)} в {codex_skills_dest()}"))
    from ..skills_install import _for_codex, codex_agents_dest

    agents_root = resources.files("jwu") / "agents"
    agent_files = [e for e in agents_root.iterdir() if e.name.endswith(".md")]
    bad = []
    for e in agent_files:
        target = codex_agents_dest() / f"{e.name[:-3]}.toml"
        if not target.exists() or target.read_text(encoding="utf-8") != _for_codex(e.read_text(encoding="utf-8")):
            bad.append(e.name[:-3])
    if bad:
        out.append(Check("Субагенты в Codex", "warn", f"нет или устарели: {len(bad)}", "jwu install --for codex"))
    else:
        out.append(Check("Субагенты в Codex", "ok", f"{len(agent_files)} в {codex_agents_dest()}"))
    entry = codex_mcp_entry()
    if not entry:
        out.append(Check("MCP в Codex", "warn", f"в {codex_config_path()} нет [mcp_servers.jwu]",
                         "jwu install --for codex"))
    elif not Path(entry.get("command", "")).exists():
        out.append(Check("MCP в Codex", "fail", f"jwu-mcp не найден: {entry.get('command')}",
                         "jwu install --for codex"))
    else:
        out.append(Check("MCP в Codex", "ok", entry["command"]))
    return out


def check_opencode() -> list[Check]:
    """Только глобальные файлы. Эффективные права конкретного проекта проверяет аудит."""
    from ..opencode_install import bundled_agents, home, parse_config, shared
    from ..opencode_profile import LOCAL_HEADERS, RULES, profile_file, with_local_header
    from ..install_files import read_json
    from ..skills_install import _skill_files, workflow_content

    root = home()
    if not root.exists() and not shutil.which("opencode"):
        return [Check("OpenCode", "skip", "не найден")]
    out = []
    label = "MCP в OpenCode"
    path = root / "opencode.json"
    audit = "Проверьте каталог и права Build: scripts/check_opencode_jwu.py с утверждённым --baseline"
    try:
        if path.with_suffix(".jsonc").exists():
            out.append(Check(label, "warn", "opencode.jsonc требует ручной проверки", audit))
        elif not path.is_file():
            out.append(Check(label, "warn", "нет opencode.json", audit))
        else:
            config = parse_config(path.read_text(encoding="utf-8"))
            entry = config["mcp"]["servers"].get("jwu")
            if not entry:
                out.append(Check(label, "warn", "нет mcp.servers.jwu", audit))
            elif not shutil.which(entry["command"][0]):
                out.append(Check(label, "fail", "исполняемый jwu-mcp не найден"))
            elif not shared(entry):
                out.append(Check(label, "warn", "Не подтверждён общий MCP OpenCode V2", audit))
            else:
                out.append(Check(label, "ok", "один jwu-mcp в opencode.json", audit))
    except (OSError, ValueError):
        out.append(Check(label, "fail", "ошибка opencode.json или конфликт регистрации Jwu", audit))

    def compare(name, candidates):
        try:
            path = root / LOCAL_HEADERS
            if path.is_symlink():
                raise ValueError("Небезопасный файл заголовков")
            headers = read_json(path.read_text(encoding="utf-8")) if path.exists() else {}
            if not isinstance(headers, dict):
                raise ValueError("Неверный формат заголовков")
            changed = []
            for target, content in candidates:
                rel = target.relative_to(root).as_posix()
                data = target.read_bytes() if target.is_file() and not target.is_symlink() else None
                if data is None or data != with_local_header(rel, content, data, headers):
                    changed.append(rel)
        except (OSError, ValueError):
            return Check(name, "fail", "не удалось сверить файлы с поставкой")
        if changed:
            return Check(name, "warn", "нет или отличаются: " + ", ".join(changed))
        return Check(name, "ok", "совпадают с поставкой")

    def skills():
        dest = root / "skills"
        for folder in skill_bundle("opencode").iterdir():
            if (folder / "SKILL.md").is_file():
                for source, target in _skill_files(folder, dest / folder.name):
                    yield target, source.read_bytes()
        yield dest / "jwu-session-init" / "references" / "jwu-workflow.md", workflow_content("opencode")
        yield root / RULES, profile_file(RULES)

    out.append(compare("Скиллы в OpenCode", skills()))

    def agents():
        for name, content in bundled_agents():
            yield root / "agents" / name, content
    out.append(compare("Субагенты в OpenCode", agents()))
    return out


def check_skills() -> list[Check]:
    out: list[Check] = []
    dest = default_dest()
    root = skill_bundle("claude")
    missing: list[str] = []
    stale: list[str] = []
    for name in sorted(EXPECTED_SKILLS):
        installed = dest / name / "SKILL.md"
        if not installed.exists():
            missing.append(name)
            continue
        try:
            if installed.read_text(encoding="utf-8") != (root / name / "SKILL.md").read_text(encoding="utf-8"):
                stale.append(name)
        except (OSError, FileNotFoundError):
            stale.append(name)
    if missing or stale:
        parts = []
        if missing:
            parts.append(f"нет: {', '.join(missing[:6])}" + (" …" if len(missing) > 6 else ""))
        if stale:
            parts.append(f"устарели: {', '.join(stale[:6])}" + (" …" if len(stale) > 6 else ""))
        out.append(Check("Скиллы Claude", "warn", "; ".join(parts), "jwu install-claude-skills"))
    else:
        out.append(Check("Скиллы Claude", "ok", f"{len(EXPECTED_SKILLS)} на месте и актуальны ({dest})"))
    agents = default_agents_dest()
    lost = [a for a in sorted(EXPECTED_AGENTS) if not (agents / f"{a}.md").exists()]
    if lost:
        out.append(Check("Субагенты Claude", "warn", f"нет: {', '.join(lost)}", "jwu install-claude-skills"))
    return out


def check_version() -> list[Check]:
    installed = _installed_version()
    if installed not in ("dev", __version__):
        return [Check("Версия", "warn", f"код {__version__}, метаданные пакета {installed}",
                      "после обновления перезапусти сессию Claude Code (MCP-сервер живёт на старом "
                      "коде); при editable-установке метаданные обновляет `pipx install --force -e .`")]
    return [Check("Версия", "ok", f"jwu {__version__} · {platform.system()} · Python {platform.python_version()}")]


def check_memory(store: "Store") -> list[Check]:
    repo = store.get_meta(memory.MEMORY_REPO_META)
    if not repo:
        return [Check("Память (git)", "skip", "синк памяти не настроен", "jwu memory sync --repo <приватный git-каталог>")]
    if not (Path(repo) / ".git").exists():
        return [Check("Память (git)", "warn", f"{repo} больше не git-репозиторий", "jwu memory sync --repo …")]
    return [Check("Память (git)", "ok", f"{repo} · последний синк {store.get_meta(memory.LAST_SYNC_META) or '—'}")]


def run(store: "Store", *, explicit_workspace: Optional[str] = None, network: bool = True) -> list[Check]:
    checks: list[Check] = []
    checks += check_version()
    checks += check_db(store)
    ws_checks, ws = check_workspace(store, explicit_workspace)
    checks += ws_checks
    if ws is not None:
        cfg_checks, cfg = check_config(store, ws)
        checks += cfg_checks
        if network:
            checks += check_access(ws, cfg)
        else:
            checks.append(Check("Доступы", "skip", "--offline: сеть не проверялась"))
        checks += check_ssh(store, ws)
    checks += check_daemon(store)
    checks += check_mcp()
    checks += check_cursor()
    checks += check_codex()
    checks += check_opencode()
    checks += check_ffmpeg()
    checks += check_skills()
    checks += check_memory(store)
    return checks
