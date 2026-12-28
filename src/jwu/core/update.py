"""Обновление jwu: проверить релиз и переставить jwu вместе с аддонами.

Проверка — последний релиз GitHub-репозитория jwu против исполняемой версии. Обновление —
теми же руками, что и скилл jwu-update, но одной командой:

1. проверенная копия БД и отдельная приватная копия настроек и профилей;
2. ``pipx install --force`` — из тега релиза на GitHub, а если jwu стоит из папки (разработка),
   то из той же папки;
3. аддоны, вколотые в venv jwu (``pipx inject``), — обратно, с теми же источниками и ``-e``:
   переустановка venv их теряет;
4. перезапуск установленного демона с прежним интервалом и проверка запуска CLI.

Запущенные MCP-серверы в сессиях остаются на старом коде до ``/mcp``.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import unquote, urlsplit

from .. import __version__

CLIENT_INSTALL_HINT = (
    "Для обновления скиллов, агентов и настроек MCP отдельно выполни jwu install --for <клиент>. "
    "Выбери claude, cursor, codex, opencode, both (claude + cursor) или all (все четыре)."
)
CHECK_META = "update:checked"         # когда последний раз смотрели релиз (дата) — глобальный meta
NOTIFIED_META = "update:notified"     # о какой версии уже сказали в бот
SNOOZE_META = "update:snooze_until"   # «отложить на 3 дня» — до какой даты молчим
SNOOZE_DAYS = 3
CALLBACK_PREFIX = "upd:"

Runner = Callable[[list[str]], tuple[int, str]]


class UpdateError(RuntimeError):
    pass


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def repo() -> str:
    value = os.environ.get("JWU_UPDATE_REPO", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_.-]+", value) or value.split("/")[-1] in {".", ".."}:
        raise UpdateError("Для проверки релизов укажите JWU_UPDATE_REPO в формате owner/repository")
    return value


# --------------------------------------------------------------------------- #
# Версии: 3.0.0 > 3.0.0.dev2 > 3.0.0.dev1 > 2.15.0
# --------------------------------------------------------------------------- #

_VER = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:\.?(dev|a|b|rc)(\d*))?")
_PRE = {"dev": 0, "a": 1, "b": 2, "rc": 3}


def version_key(text: str) -> tuple:
    m = _VER.match((text or "").strip())
    if not m:
        return (0, 0, 0, 9, 0)
    major, minor, patch, pre, num = m.groups()
    return (int(major), int(minor or 0), int(patch or 0), _PRE.get(pre, 9), int(num or 0))


def is_newer(candidate: str, current: str) -> bool:
    return version_key(candidate) > version_key(current)


# --------------------------------------------------------------------------- #
# Проверка
# --------------------------------------------------------------------------- #


@dataclass
class Release:
    version: str
    tag: str
    url: str = ""
    notes: str = ""


def latest_release(client=None) -> Release:
    """Последний релиз на GitHub (без черновиков и пре-релизов)."""
    from .http import new_client

    source = repo()
    own = client is None
    client = client or new_client(timeout=15)
    try:
        resp = client.get(f"https://api.github.com/repos/{source}/releases/latest",
                          headers={"Accept": "application/vnd.github+json"})
    except Exception as exc:  # noqa: BLE001
        raise UpdateError(f"GitHub недоступен: {exc}") from exc
    finally:
        if own:
            client.close()
    if resp.status_code >= 400:
        raise UpdateError(f"GitHub ответил {resp.status_code} на запрос релиза {source}")
    data = resp.json()
    tag = str(data.get("tag_name") or "")
    if not tag:
        raise UpdateError("В ответе GitHub нет тега релиза")
    return Release(version=tag.lstrip("v"), tag=tag, url=str(data.get("html_url") or ""),
                   notes=str(data.get("body") or "").strip())


def check(client=None, *, current: str = __version__) -> dict:
    rel = latest_release(client)
    return {"current": current, "latest": rel.version, "tag": rel.tag, "newer": is_newer(rel.version, current),
            "url": rel.url, "notes": rel.notes}


# --------------------------------------------------------------------------- #
# Как стоит jwu (pipx)
# --------------------------------------------------------------------------- #


@dataclass
class Install:
    source: str                      # путь до папки или URL, откуда ставили jwu
    injected: list[dict] = field(default_factory=list)   # [{name, source, editable}]
    editable: bool = False

    @property
    def folder(self) -> Optional[Path]:
        if self.source.startswith("file:"):
            url = urlsplit(self.source)
            if url.netloc not in ("", "localhost"):
                raise UpdateError("Ожидался локальный путь установки jwu")
            path = Path(unquote(url.path))
        elif "://" in self.source or self.source.lower() == "jwu":
            return None
        elif self.source:
            path = Path(self.source).expanduser()
        else:
            raise UpdateError("pipx не сообщил источник установки jwu")
        if not path.is_dir() or not os.access(path, os.R_OK | os.X_OK):
            raise UpdateError("Исходная папка jwu недоступна. Восстановите её перед обновлением.")
        return path.absolute()

    @property
    def from_folder(self) -> bool:
        return self.folder is not None

    def release_repo(self) -> str:
        source = repo()
        if self.source.lower() != "jwu" and not re.fullmatch(
            rf"(?:git\+)?(?:https://|ssh://git@)github\.com/{re.escape(source)}(?:\.git)?/?(?:@[^#]+)?",
            self.source, re.IGNORECASE,
        ):
            raise UpdateError("Источник установки не совпадает с JWU_UPDATE_REPO. Смена источника отменена.")
        return source


def _editable(pkg: dict) -> bool:
    return any(arg in ("-e", "--editable") for arg in pkg.get("pip_args") or [])


def current_install(runner: Runner = _run) -> Install:
    code, out = runner(["pipx", "list", "--json"])
    if code != 0:
        raise UpdateError(f"pipx не ответил: {out[-300:]}")
    try:
        meta = json.loads(out)["venvs"]["jwu"]["metadata"]
    except (ValueError, KeyError) as exc:
        raise UpdateError("jwu не найден среди пакетов pipx — ставили не через pipx?") from exc
    main = meta.get("main_package") or {}
    injected = []
    for name, pkg in (meta.get("injected_packages") or {}).items():
        injected.append({"name": name, "source": str(pkg.get("package_or_url") or name),
                         "version": pkg.get("package_version"),
                         "editable": _editable(pkg)})
    return Install(source=str(main.get("package_or_url") or ""), injected=injected, editable=_editable(main))


# --------------------------------------------------------------------------- #
# Обновление
# --------------------------------------------------------------------------- #


def _backup_db(version: str, db: Optional[Path] = None) -> Optional[Path]:
    from .config import data_dir, db_path
    from .maintenance import ensure_db_available
    from .recovery import verified_copy

    db = db or db_path()
    ensure_db_available(db)
    if not db.exists():
        return None
    return verified_copy(db, data_dir() / "backups", f"{db.name}.pre-update-{version}-{date.today()}")


def _prepare_update(inst: Install) -> tuple[Optional[Path], Path]:
    import sqlite3
    from contextlib import ExitStack

    from .config import data_dir, db_path
    from .recovery import private_settings

    db = db_path()
    with ExitStack() as stack:
        existed = db.exists()
        if existed:
            guard = sqlite3.connect(db.absolute().as_uri() + "?mode=rw", uri=True)
            stack.callback(guard.close)
            guard.execute("BEGIN IMMEDIATE")
        backup = _backup_db(__version__, db)
        settings = private_settings(data_dir() / "backups", __version__,
                                    {p["name"]: p.get("version") for p in inst.injected}, backup)
        if db != db_path() or db.exists() != existed or existed != (backup is not None):
            raise UpdateError("Путь или наличие БД изменились при подготовке")
        return backup, settings


def daemon_interval() -> Optional[int]:
    """Интервал установленной службы демона (из plist/unit) или None — демона нет."""
    from . import daemon

    path = daemon.plist_path() if daemon.is_macos() else daemon.systemd_unit_path()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return None
    m = re.search(r"--interval(?:</string>\s*<string>|\s+)(\d+)", text)
    return int(m.group(1)) if m else daemon.DEFAULT_INTERVAL


def plan(target: Optional[Release], inst: Install) -> list[list[str]]:
    """Команды обновления по порядку (без бэкапа — его делает run)."""
    folder = inst.folder
    if folder is not None:
        spec = str(folder)
    elif target is not None:
        spec = f"git+https://github.com/{inst.release_repo()}.git@{target.tag}"
    else:
        raise UpdateError("Нет ни папки, откуда стоит jwu, ни релиза — ставить нечего")
    cmds = [["pipx", "install", "--force", *(["-e"] if folder and inst.editable else []), spec]]
    for pkg in inst.injected:
        cmds.append(["pipx", "inject", "--force", "jwu", *(["-e"] if pkg["editable"] else []), pkg["source"]])
    interval = daemon_interval()
    if interval is not None:
        jwu = shutil.which("jwu") or "jwu"
        cmds.append([jwu, "daemon", "install", "--interval", str(interval)])
    return cmds


def run(target: Optional[Release], *, runner: Runner = _run, log: Callable[[str], None] = print,
        inst: Optional[Install] = None) -> dict:
    """Обновить: бэкап → pipx → аддоны → демон → проверка CLI. Ошибка шага — стоп с UpdateError."""
    inst = inst or current_install(runner)
    cmds = plan(target, inst)
    try:
        backup, settings = _prepare_update(inst)
    except Exception as exc:
        raise UpdateError(f"Обновление остановлено: не удалось проверить точку возврата: {exc}") from exc
    log(f"приватная копия настроек: {settings}")
    if backup:
        log(f"копия БД: {backup}")
    for cmd in cmds:
        log("$ " + " ".join(cmd))
        code, out = runner(cmd)
        if code != 0:
            raise UpdateError(f"{' '.join(cmd[:3])} упал: {out[-600:]}")
    code, out = runner([shutil.which("jwu") or "jwu", "--help"])
    if code != 0:
        raise UpdateError(f"jwu после обновления не запускается: {out[-600:]}")
    log(CLIENT_INSTALL_HINT)
    return {"ok": True, "from": __version__, "source": inst.source if inst.from_folder else (target.tag if target else ""),
            "addons": [p["name"] for p in inst.injected], "backup": str(backup or ""),
            "settings_backup": str(settings), "steps": len(cmds)}


# --------------------------------------------------------------------------- #
# Демон: раз в день проверить и спросить в боте
# --------------------------------------------------------------------------- #


def keyboard() -> dict:
    return {"inline_keyboard": [[{"text": "⬆️ Обновить", "callback_data": CALLBACK_PREFIX + "go"},
                                 {"text": f"⏰ Отложить на {SNOOZE_DAYS} дн.", "callback_data": CALLBACK_PREFIX + "snooze"}]]}


def _notes_short(notes: str, limit: int = 1500) -> str:
    text = notes.strip()
    return text if len(text) <= limit else text[:limit].rsplit("\n", 1)[0] + "\n…"


def offer_text(info: dict) -> str:
    lines = [f"⬆️ <b>Вышел jwu {html.escape(info['latest'])}</b> · у тебя {html.escape(info['current'])}"]
    lines += ["", html.escape(CLIENT_INSTALL_HINT)]
    if info.get("notes"):
        lines += ["", html.escape(_notes_short(info["notes"]))]
    if info.get("url"):
        lines += ["", f'<a href="{html.escape(info["url"])}">Релиз на GitHub</a>']
    return "\n".join(lines)


def due_offer(store, *, today: Optional[date] = None, client=None) -> Optional[dict]:
    """Пора ли предложить обновление: раз в день смотрим релиз; о версии говорим один раз,
    «отложить» — молчим SNOOZE_DAYS дней. → info для offer_text или None."""
    if not os.environ.get("JWU_UPDATE_REPO", "").strip():
        return None
    today = today or date.today()
    if (store.get_meta(CHECK_META) or "") == today.isoformat():
        return None
    snooze = store.get_meta(SNOOZE_META) or ""
    if snooze and today.isoformat() < snooze:
        return None
    inst = current_install()
    if inst.from_folder:
        return None
    inst.release_repo()
    info = check(client)
    store.set_meta(CHECK_META, today.isoformat())
    if not info["newer"]:
        return None
    if (store.get_meta(NOTIFIED_META) or "") == info["latest"] and not snooze:
        return None                     # уже сказали и не откладывали — второй раз не надоедаем
    store.set_meta(NOTIFIED_META, info["latest"])
    store.set_meta(SNOOZE_META, "")
    return info


def snooze(store, *, today: Optional[date] = None) -> str:
    from datetime import timedelta

    until = (today or date.today()) + timedelta(days=SNOOZE_DAYS)
    store.set_meta(SNOOZE_META, until.isoformat())
    store.set_meta(CHECK_META, "")
    return until.isoformat()


def start_detached(*, notify: bool = True) -> int:
    """Запустить ``jwu update --yes`` отдельным процессом: он перезапустит и сам демон."""
    from .config import data_dir

    jwu = shutil.which("jwu") or "jwu"
    log_file = open(data_dir() / "update.log", "a", encoding="utf-8")   # noqa: SIM115 — живёт с процессом
    proc = subprocess.Popen([jwu, "update", "--yes", *(["--notify"] if notify else [])],
                            stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                            start_new_session=True)
    return proc.pid


def handle_callback(store, data: str) -> tuple[str, dict]:
    action = data[len(CALLBACK_PREFIX):]
    if action == "snooze":
        until = snooze(store)
        return f"⏰ Ок, напомню не раньше {date.fromisoformat(until).strftime('%d.%m')}.", {}
    if action == "go":
        pid = start_detached()
        return (f"⬆️ Обновляю (процесс {pid}). Итог пришлю сюда.\n"
                f"После успешного обновления: {html.escape(CLIENT_INSTALL_HINT)}\n"
                "В сессиях агента переподключи jwu (/mcp)."), {}
    return "Эта кнопка устарела.", {}


def announce(store, text: str, *, markup: Optional[dict] = None) -> int:
    """Сообщение во все чаты ботов (каждый чат — один раз, даже если он у нескольких контуров)."""
    from .daemon import _bot_senders

    seen: set[str] = set()
    for _ws, _cfg, sender, _login in _bot_senders(store):
        try:
            if str(sender.chat_id) in seen:
                continue
            seen.add(str(sender.chat_id))
            sender.send(text, markup=markup)
        except Exception:  # noqa: BLE001 — один чат лёг, остальным всё равно скажем
            pass
        finally:
            sender.close()
    return len(seen)


def offer_if_due(store) -> bool:
    """Задача демона: вышла новая версия — спросить в боте кнопками."""
    info = due_offer(store)
    if info is None:
        return False
    announce(store, offer_text(info), markup=keyboard())
    return True
