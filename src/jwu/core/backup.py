"""Штатный бэкап и восстановление: один архив вместо ручного RESTORE.md.

Переезд между машинами повторяется, и каждый раз собирался руками: снять базу так,
чтобы не поймать полузаписанную страницу, не забыть config.toml, вспомнить, какие
проектные субагенты и скиллы в ``~/.claude`` — свои, а какие едут с пакетом. Здесь это
одна команда в обе стороны.

В архиве:

- ``state.db`` — консистентная копия через ``VACUUM INTO`` (можно при работающем jwu);
  ``--no-secrets`` очищает только workspace_secrets и исключает конфиг и дополнения;
- ``config.toml`` — глобальный конфиг полной копии;
- ``claude-extras/`` — проектные субагенты и скиллы из ``~/.claude``, которых нет в
  поставке jwu и которые упоминают jwu (свои ревьюверы и т.п.);
- ``manifest.json``, ``SHA256SUMS``, ``RESTORE.md`` — что внутри и как ставить руками.

Восстановление не смешивает: существующую БД не перезаписывает без ``--force`` (для
слияния есть ``jwu memory import``), а перед перезаписью снимает копию рядом. Путь до
БД в config.toml переписывается под текущего пользователя, если указывал в чужой дом.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import tarfile
import tempfile
import unicodedata
import zlib
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from functools import wraps
from pathlib import Path

from .. import __version__
from ..skills_install import EXPECTED_AGENTS, EXPECTED_SKILLS, default_agents_dest, default_dest
from .config import ConfigError, config_path, data_dir, data_root, db_path
from .update import CLIENT_INSTALL_HINT

try:  # 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover
    import tomli as tomllib  # type: ignore[no-redef]

import tomli_w


class BackupError(RuntimeError):
    pass


NO_SECRETS_NOTE = (
    "Копия не анонимна. Очищена только таблица workspace_secrets, исключены config.toml и "
    "дополнения. Данные всех воркспейсов, тексты, настройки и пути могут содержать секреты. "
    "Храните архив приватно. После восстановления задайте токены заново."
)


def _backup_errors(fn):
    @wraps(fn)
    def checked(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except (tarfile.TarError, EOFError, OSError, sqlite3.Error, ValueError, ConfigError, zlib.error) as exc:
            raise BackupError(f"Ошибка резервной копии: {exc}") from exc
    return checked


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_backup_dir() -> Path:
    """Куда ``jwu backup`` пишет архив без ``--out``: каталог данных jwu, только владельцу."""
    path = data_dir() / "backups"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def default_archive_name() -> str:
    return f"jwu-backup-{datetime.now():%Y-%m-%d-%H%M%S-%f}.tar.gz"


# --------------------------------------------------------------------------- #
# Бэкап
# --------------------------------------------------------------------------- #


def snapshot_db(src: Path, dest: Path, *, with_secrets: bool = True) -> Path:
    """Консистентная копия БД (``VACUUM INTO``); без секретов — вычистить их из копии."""
    if not src.exists():
        raise BackupError(f"БД не найдена: {src}")
    _check_target(dest)
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "snapshot.db"
        with closing(sqlite3.connect(src.absolute().as_uri() + "?mode=ro", uri=True)) as con:
            con.execute("VACUUM INTO ?", (str(stage),))
        stage.chmod(0o600)  # VACUUM INTO требует отсутствующий файл; до публикации каталог 0700
        if not with_secrets:
            with closing(sqlite3.connect(stage)) as copy:
                copy.execute("DELETE FROM workspace_secrets")
                copy.commit()
                copy.execute("VACUUM")
        _check_db(stage, with_secrets)
        os.link(stage, dest)
    return dest


def collect_extras(agents_dir: Path | None = None, skills_dir: Path | None = None) -> list[tuple[Path, str]]:
    """Проектные субагенты и скиллы: не из поставки jwu, но про jwu. (src, arcname)."""
    agents_dir = agents_dir or default_agents_dest()
    skills_dir = skills_dir or default_dest()
    out: list[tuple[Path, str]] = []
    if agents_dir.is_dir():
        for md in sorted(agents_dir.glob("*.md")):
            if md.stem in EXPECTED_AGENTS:
                continue
            _check_target(md)
            if "jwu" in md.read_text(encoding="utf-8", errors="replace").lower():
                out.append((md, f"claude-extras/agents/{md.name}"))
    if skills_dir.is_dir():
        for folder in sorted(p for p in skills_dir.iterdir() if p.is_dir()):
            if folder.name in EXPECTED_SKILLS:
                continue
            skill = folder / "SKILL.md"
            _check_target(skill)
            if skill.is_file() and "jwu" in skill.read_text(encoding="utf-8", errors="replace").lower():
                out.append((skill, f"claude-extras/skills/{folder.name}/SKILL.md"))
    return out


def render_restore_md(manifest: dict) -> str:
    extras = manifest.get("extras") or []
    lines = [
        f"# jwu — бэкап от {manifest['created_at'][:10]} (jwu {manifest['jwu_version']}, "
        f"{manifest['platform']}, пользователь `{manifest['user']}`)",
        "",
        "Из проверенного локального комплекта установите совместимые ядро и аддоны, затем выполните "
        f"`jwu restore {manifest['archive']} --dry-run` и проверьте все назначения.",
        "",
        "## Что внутри",
        "",
        "| Файл | Что это | Куда класть |",
        "|------|---------|-------------|",
        f"| `state.db` | SQLite-база jwu: воркспейсы, настройки{' и СЕКРЕТЫ (токены в открытом виде)' if manifest.get('with_secrets') else ''}, "
        "работы, заметки, правила, фичи, снапшоты | `~/.local/share/jwu/state.db` |",
    ]
    if "config.toml" in manifest["files"]:
        lines.append("| `config.toml` | Глобальный конфиг | `~/.config/jwu/config.toml` |")
    for arc in extras:
        target = "~/.claude/agents/" if arc.startswith("claude-extras/agents/") else "~/.claude/skills/"
        lines.append(f"| `{arc}` | Проектный субагент/скилл, которого нет в поставке jwu | `{target}` |")
    lines += [
        "",
        "## Восстановление",
        "",
        "Остановите писателей. Проверьте источник архива и версию Jwu. Повторите команду",
        "без `--dry-run` только после сверки. При замене файлов нужен `--force`.",
        "Сохраните пути к резервным копиям до проверки результата.",
        "",
        "## После любого способа восстановления",
        "",
        CLIENT_INSTALL_HINT,
        "Затем выполни `jwu doctor`.",
        "",
        "Базу класть только на локальный диск, не в iCloud/Dropbox. Папки воркспейсов привязаны",
        "абсолютными путями — склонируй репозитории туда же или перепривяжи (`jwu workspace add-path`).",
        "Архив передавать только по защищённому каналу и удалить после переноса.",
    ]
    if not manifest["with_secrets"]:
        lines.insert(2, NO_SECRETS_NOTE + "\n")
    return "\n".join(lines) + "\n"


@dataclass
class BackupReport:
    archive: Path
    files: list[str] = field(default_factory=list)
    with_secrets: bool = True
    size: int = 0
    notes: list[str] = field(default_factory=list)


@_backup_errors
def create_backup(dest: Path | None = None, *, with_secrets: bool = True, extras: bool = True,
                  user: str = "") -> BackupReport:
    """Собрать tar.gz: БД (VACUUM INTO), config.toml, проектные субагенты/скиллы, манифест."""
    # По умолчанию — в каталог данных jwu, а не в текущую папку: архив несёт секреты, а
    # запускают его обычно из репозитория — так он однажды уже чуть не уехал в git.
    dest = Path(dest or (default_backup_dir() / default_archive_name())).expanduser()
    # Путь без .tar.gz — это каталог (существующий или нет), имя архива — по дате.
    if dest.is_dir() or not dest.name.endswith(".tar.gz"):
        dest = dest / default_archive_name()
    stem = dest.name[:-7] if dest.name.endswith(".tar.gz") else dest.stem
    _check_target(dest)
    if not _safe_part(stem) or stem.startswith("."):
        raise BackupError("Недопустимое имя архива")
    if dest.exists():
        raise BackupError("Архив уже существует, выберите другое имя")
    work = Path(tempfile.mkdtemp(prefix="jwu-backup-"))
    root = work / stem
    try:
        root.mkdir(mode=0o700)
        files: list[tuple[Path, str]] = []
        files.append((snapshot_db(db_path(), root / "state.db", with_secrets=with_secrets), "state.db"))
        cfg = config_path()
        if with_secrets and cfg.exists():
            _check_target(cfg)
            shutil.copy2(cfg, root / "config.toml")
            files.append((root / "config.toml", "config.toml"))
        extra_list: list[str] = []
        if with_secrets and extras:
            for src, arc in collect_extras():
                if not _payload(arc):
                    raise BackupError("Недопустимое имя дополнения")
                target = root / arc
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, target)
                files.append((target, arc))
                extra_list.append(arc)
        manifest = {
            "format": 2, "jwu_version": __version__, "created_at": _now(),
            "platform": platform.system(), "user": (user or os.environ.get("USER", "")) if with_secrets else "",
            "archive": dest.name, "with_secrets": with_secrets,
            "db_path": str(db_path()) if with_secrets else "", "extras": extra_list,
            "files": [arc for _, arc in files],
        }
        (root / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                            encoding="utf-8")
        (root / "RESTORE.md").write_text(render_restore_md(manifest), encoding="utf-8")
        sums = "".join(f"{_sha256(root / arc)}  {arc}\n" for arc in manifest["files"] + ["manifest.json", "RESTORE.md"])
        (root / "SHA256SUMS").write_text(sums, encoding="utf-8")
        total = 0
        for count, path in enumerate(root.rglob("*"), 2):
            total = _check_size(path.relative_to(root).as_posix(), path.stat().st_size if path.is_file() else 0,
                                total, count)
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        def strip_owner(member):
            member.uid = member.gid = 0
            member.uname = member.gname = ""
            return member

        with tempfile.NamedTemporaryFile(dir=dest.parent) as stage:
            with tarfile.open(fileobj=stage, mode="w:gz") as tar:
                tar.add(root, arcname=stem, filter=strip_owner)
            stage.flush()
            os.fsync(stage.fileno())
            os.link(stage.name, dest)
        return BackupReport(archive=dest, files=[arc for _, arc in files] + ["manifest.json", "RESTORE.md", "SHA256SUMS"],
                            with_secrets=with_secrets, size=dest.stat().st_size,
                            notes=[] if with_secrets else [NO_SECRETS_NOTE])
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Восстановление
# --------------------------------------------------------------------------- #


@dataclass
class RestoreReport:
    archive: str
    dry_run: bool = False
    db: str = ""
    db_backup: str = ""
    backups: dict[str, str] = field(default_factory=dict)
    config: str = ""
    extras: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _safe_part(name):
    return bool(name and name not in (".", "..") and name.isprintable() and "\\" not in name)


def _payload(name):
    return (all(_safe_part(p) for p in name.split("/")) and
            re.fullmatch(r"state\.db|config\.toml|claude-extras/(agents/[^/]+\.md|skills/[^/]+/SKILL\.md)", name))


def _check_size(name, length, total, count):
    if count > 10000 or total + length > 16 * 1024**3 or (name != "state.db" and length > 16 * 1024**2):
        raise BackupError("Превышен лимит размера архива")
    return total + length


def _safe_extract(tar: tarfile.TarFile, dest: Path) -> Path:
    root = None
    seen = set()
    total = 0
    for member in tar:
        first, _, name = member.name.partition("/")
        root = root or first
        key = unicodedata.normalize("NFC", member.name).casefold()
        if (first != root or key in seen or not all(_safe_part(p) for p in member.name.split("/"))
                or len(seen) >= 10000 or member.size < 0):
            raise BackupError("Недопустимый или повторный путь в архиве")
        seen.add(key)
        if member.isdir() and not member.size and re.fullmatch(r"(?:claude-extras(?:/agents|/skills(?:/[^/]+)?)?)?", name):
            continue
        if (member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE) or member.issparse()
                or not (_payload(name) or name in {"SHA256SUMS", "manifest.json", "RESTORE.md"})):
            raise BackupError("Недопустимый объект в архиве")
        total = _check_size(name, member.size, total, len(seen))
        path = dest / first / name
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tar.extractfile(member) as source, path.open("xb") as out:
            shutil.copyfileobj(source, out)
    if not root:
        raise BackupError("Пустой архив")
    return dest / root


def _verify_sums(root: Path) -> list[str]:
    files = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    meta = {"SHA256SUMS", "manifest.json", "RESTORE.md"}
    if not meta <= files or "state.db" not in files:
        raise BackupError("Неполный архив: нужны state.db, manifest.json, RESTORE.md и SHA256SUMS")
    manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or type(manifest.get("format")) is not int or manifest["format"] not in (1, 2):
        raise BackupError("Неизвестный формат архива")
    payload = files - meta
    extras = payload - {"state.db", "config.toml"}
    for key, expected in (("files", payload), ("extras", extras)):
        names = manifest.get(key)
        if (not isinstance(names, list) or len(names) != len(expected)
                or not all(isinstance(n, str) for n in names) or set(names) != expected):
            raise BackupError("Состав архива расходится с манифестом")
    legacy = manifest["format"] == 1
    remaining = payload.copy() if legacy else files - {"SHA256SUMS"}
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, _, name = line.partition("  ")
        if name not in remaining or _sha256(root / name) != digest:
            raise BackupError("Контрольные суммы не сходятся или повторяются")
        remaining.remove(name)
    if remaining:
        raise BackupError("Контрольные суммы неполны")
    private = manifest.get("with_secrets")
    if type(private) is not bool or (not legacy and not private and payload != {"state.db"}):
        raise BackupError("Состав архива не соответствует режиму копирования")
    _check_db(root / "state.db", private)
    if legacy:
        return ["Формат 1: манифест и RESTORE.md без сумм; возможны приватные настройки и дополнения."]
    return [] if private else [NO_SECRETS_NOTE]


def _check_db(path, private):
    from .store import SCHEMA_VERSION

    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as con:
        if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise BackupError("Нарушена целостность state.db")
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"meta", "workspaces", "workspace_secrets"} <= tables:
            raise BackupError("Ожидалась база Jwu")
        version = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not version or not str(version[0]).isdecimal() or not 0 < int(version[0]) <= SCHEMA_VERSION:
            raise BackupError("Несовместимая версия схемы Jwu")
        if not private and con.execute("SELECT 1 FROM workspace_secrets LIMIT 1").fetchone():
            raise BackupError("В копии остались workspace_secrets")


def _rewrite_db_path(config_text: str, target_db: Path) -> str:
    """Переписать [storage].db_path на актуальный путь этой машины."""
    raw = tomllib.loads(config_text)
    if not isinstance(raw.get("storage", {}), dict):
        raise BackupError("Некорректная секция storage в config.toml")
    raw.setdefault("storage", {})["db_path"] = str(target_db)
    return tomli_w.dumps(raw)


def _check_target(path):
    if ".." in path.parts or path.is_symlink() or any(
            p.is_symlink() and p not in (Path("/tmp"), Path("/var"), Path("/etc"))
            for p in path.absolute().parents):
        raise BackupError(f"Недопустимый путь назначения: {path}")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise BackupError(f"Ожидался обычный файл: {path}")


def _offline(db, rollback, cleanup):
    from .maintenance import ensure_db_available

    ensure_db_available(db)
    sidecars = [Path(f"{db}-{s}") for s in ("wal", "shm", "journal")]
    for sidecar in sidecars:
        _check_target(sidecar)
    if db.exists() and db.stat().st_size:
        # На macOS даже после последнего закрытия остаются -wal и -shm.
        # Только SQLite может безопасно убрать их под эксклюзивной блокировкой.
        with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=rw", uri=True, timeout=0)) as con:
            was_wal = con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            if was_wal:
                if con.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                    raise BackupError("Не удалось завершить WAL")
                rollback.callback(_restore_wal, db)
            con.execute("BEGIN EXCLUSIVE")
            wal, shm, _ = sidecars
            if wal.exists() and wal.stat().st_size:
                raise BackupError("После остановки WAL остался непустой журнал")
            if was_wal:
                wal.unlink(missing_ok=True)
                shm.unlink(missing_ok=True)
            con.commit()
        # Отдельное чтение verified_copy разрешено, запись до замены БД запрещена.
        guard = cleanup.enter_context(closing(sqlite3.connect(db.absolute().as_uri() + "?mode=rw",
                                                            uri=True, timeout=0)))
        guard.execute("BEGIN IMMEDIATE")
    if any(p.exists() for p in sidecars):
        raise BackupError("Остановите процессы Jwu и проверьте журналы SQLite перед восстановлением")


def _restore_wal(db):
    with closing(sqlite3.connect(db.absolute().as_uri() + "?mode=rw", uri=True)) as con:
        con.execute("PRAGMA journal_mode=WAL")


def _stage(src, parent, cleanup):
    with tempfile.NamedTemporaryFile(dir=parent, delete=False) as out:
        path = Path(out.name)
        cleanup.callback(path.unlink, missing_ok=True)
        with src.open("rb") as stream:
            shutil.copyfileobj(stream, out)
        out.flush()
        os.fsync(out.fileno())
        if _sha256(path) != _sha256(src):
            raise BackupError("Не совпала контрольная сумма подготовленного файла")
    return path


def _publish(items, db, report, force):
    from .recovery import verified_copy

    with ExitStack() as cleanup, ExitStack() as rollback, ExitStack() as locks:
        staged = {}
        backups = {}
        for target, source in items:
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            staged[target] = _stage(source, target.parent, cleanup)
        _offline(db, rollback, locks)
        for target in staged:
            _check_target(target)
            if not target.exists():
                continue
            if not force:
                raise BackupError(f"Файл уже есть: {target}. Для замены нужен --force")
            prefix = f"{target.name}.pre-restore-{date.today().isoformat()}"
            if target == db and target.stat().st_size:
                keep = verified_copy(target, target.parent, prefix)
            else:
                tmp = _stage(target, target.parent, cleanup)
                keep = target.with_name(f"{prefix}-{tmp.name}")
                os.link(tmp, keep)
            backups[target] = keep
            report.backups[str(target)] = str(keep)
            if target == db:
                report.db_backup = str(keep)
        # БД последняя: при ошибке установки дополнений она ещё не заменена.
        for target, stage in staged.items():
            if target in backups:
                os.replace(stage, target)
                if target != db:
                    rollback.callback(_rollback_file, backups[target], target, cleanup)
            else:
                os.link(stage, target)
                rollback.callback(target.unlink, missing_ok=True)
        rollback.pop_all()


def _rollback_file(backup, target, cleanup):
    os.replace(_stage(backup, target.parent, cleanup), target)


@_backup_errors
def restore_backup(archive: Path, *, db_only: bool = False, force: bool = False,
                   dry_run: bool = False, target_db: Path | None = None,
                   target_config: Path | None = None, agents_dir: Path | None = None,
                   skills_dir: Path | None = None) -> RestoreReport:
    """Разложить архив по местам. Существующую БД трогаем только с ``force`` (копия рядом)."""
    archive = Path(archive).expanduser()
    if not archive.exists():
        raise BackupError(f"Архив не найден: {archive}")
    report = RestoreReport(archive=str(archive), dry_run=dry_run)
    # Канонический локальный путь: env JWU_DB_PATH, иначе каталог данных. Нарочно НЕ
    # db_path() — старый config.toml мог смотреть в облачную папку, туда класть нельзя.
    env_db = os.environ.get("JWU_DB_PATH")
    target_db = target_db or (Path(env_db).expanduser() if env_db else data_root() / "state.db")
    target_config = target_config or config_path()
    agents_dir = agents_dir or default_agents_dest()
    skills_dir = skills_dir or default_dest()
    work = Path(tempfile.mkdtemp(prefix="jwu-restore-"))
    try:
        with gzip.open(archive, "rb") as stream, tarfile.open(fileobj=stream, mode="r:") as tar:
            root = _safe_extract(tar, work)
            # tarfile останавливается на нулевом блоке до проверки CRC и конца gzip.
            stream.seek(tar.offset)
            tail = stream.read(tarfile.RECORDSIZE * 2)
            if len(tail) < 2 * tarfile.BLOCKSIZE or len(tail) == tarfile.RECORDSIZE * 2 or any(tail):
                raise BackupError("Неверное завершение архива")
        report.notes += _verify_sums(root)
        src_db = root / "state.db"
        report.db = str(target_db)
        items = []
        src_cfg = root / "config.toml"
        if not db_only and src_cfg.exists():
            text = _rewrite_db_path(src_cfg.read_text(encoding="utf-8"), target_db)
            report.config = str(target_config)
            src_cfg.write_text(text, encoding="utf-8")
            items.append((target_config, src_cfg))
        extras_root = root / "claude-extras"
        if not db_only:
            for md in sorted((extras_root / "agents").glob("*.md")):
                report.extras.append(f"agents/{md.name}")
                items.append((agents_dir / md.name, md))
            for md in sorted((extras_root / "skills").glob("*/SKILL.md")):
                report.extras.append(f"skills/{md.parent.name}")
                items.append((skills_dir / md.parent.name / "SKILL.md", md))
        items.append((target_db, src_db))
        seen = {archive.resolve(), *(Path(f"{target_db}-{s}").resolve() for s in ("wal", "shm", "journal"))}
        for target, _ in items:
            _check_target(target)
            if target.resolve() in seen:
                raise BackupError("Пути восстановления совпадают")
            seen.add(target.resolve())
            if target.exists() and not force:
                raise BackupError(f"Файл уже есть: {target}. Перезаписать — --force (копия останется рядом)")
        if not dry_run:
            _publish(items, target_db, report, force)
        report.notes.append(f"{CLIENT_INSTALL_HINT} Затем выполни jwu doctor.")
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)
