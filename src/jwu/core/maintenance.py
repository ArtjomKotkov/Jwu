"""Обслуживание БД: защита от облака, ежедневный бэкап и чистка снапшотов.

Три задачи:
- ``ensure_db_available`` — не дать открыть БД, которую iCloud выгрузил в плейсхолдер
  (иначе sqlite создал бы поверх пустую базу, и облако затёрло бы реальную).
- ``run_daily_maintenance`` — раз в день проверять целостность и делать ЛОКАЛЬНЫЙ бэкап
  (не в облаке — чтобы пережить порчу синхронизации).
- ``run_daily_prune`` — раз в день сносить старые снапшоты, если база разрослась.
  Идёт СТРОГО после бэкапа: чистка необратима, и откатываться должно быть куда.
"""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import sqlite3
import tempfile
from contextlib import closing, contextmanager
from functools import lru_cache
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from .config import ConfigError, data_dir

if TYPE_CHECKING:  # только для аннотаций: core.store импортирует config, не наоборот
    from .store import Store


def ensure_db_available(db_file: Path) -> None:
    """Бросить ConfigError, если БД отсутствует, но рядом лежит iCloud-плейсхолдер."""
    if db_file.exists():
        return
    placeholder = db_file.parent / f".{db_file.name}.icloud"
    if placeholder.exists():
        raise ConfigError(
            f"БД выгружена из iCloud (плейсхолдер {placeholder.name}). "
            "Открой файл в Finder, чтобы iCloud скачал его, и повтори команду — "
            "иначе будет создана пустая база поверх реальной."
        )
    # файла нет вовсе — это первый запуск; Store создаст новую БД (это ок)


# Папки файловых облаков: БД с секретами в открытом виде им отдавать не стоит.
_CLOUD_MARKERS = (
    "Mobile Documents", "iCloud Drive", "iCloudDrive",
    "Dropbox", "Google Drive", "GoogleDrive", "OneDrive", "YandexDisk", "Яндекс.Диск",
)


def warn_if_cloud_path(db_file: Path) -> list[str]:
    """Предупреждения, если БД (а в ней — секреты плайнтекстом) лежит в облачной папке."""
    parts = set(Path(db_file).expanduser().parts)
    hit = next((m for m in _CLOUD_MARKERS if m in parts), None)
    if not hit:
        return []
    return [
        f"БД лежит в облачной папке ({hit}): {db_file}. В ней хранятся токены и пароли "
        "в открытом виде — они уедут в облако. Перенеси БД локально "
        "(jwu configure --db-path ~/.local/share/jwu/state.db) либо держи секреты "
        "в переменных окружения."
    ]


def backup_before_migration(
    db_file: Path, *, to_version: int, backups_dir: Path | None = None
) -> Path | None:
    """Снять копию БД перед структурной миграцией схемы; вернуть путь копии или None.

    Копия делается через sqlite backup API (консистентно даже при активном WAL) и НЕ попадает
    под ротацию ежедневных бэкапов (другое имя) — она должна пережить любые последующие
    проблемы. Пустую только что созданную БД не копируем.
    """
    if not db_file.exists() or db_file.stat().st_size == 0:
        return None
    from .recovery import verified_copy

    bdir = backups_dir or (data_dir() / "backups")
    bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    size = _database_bytes(db_file)
    if shutil.disk_usage(bdir).free < 2 * size or shutil.disk_usage(db_file.parent).free < 2 * size:
        raise OSError("Недостаточно места для проверенной копии и миграции БД")
    return verified_copy(db_file, bdir, f"{db_file.name}.pre-v{to_version}-{date.today().isoformat()}")


# Сколько ежедневных копий БД держать. Каждая — полный размер БД (сотни МБ), поэтому
# немного: неделя копий однажды съела почти 2 ГБ на забитом диске.
DAILY_BACKUPS_KEEP = 3


def _database_bytes(path):
    wal = Path(f"{path}-wal")
    size = path.stat().st_size
    try:
        return size + wal.stat().st_size
    except FileNotFoundError:
        return size


@lru_cache(maxsize=8)
def _verified(path, identity):
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            return frozenset()
        return frozenset(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'"))


def _valid_copy(path):
    try:
        if path.is_symlink() or not path.is_file():
            return False
        st = path.stat()
        tables = _verified(path, (st.st_dev, st.st_ino, st.st_size, st.st_ctime_ns))
        return bool(tables)
    except (OSError, sqlite3.Error):
        return False


def _database_id(path, *, snapshot=False):
    uri = path.absolute().as_uri() + "?mode=ro" + ("&immutable=1" if snapshot else "")
    try:
        with closing(sqlite3.connect(uri, uri=True)) as backup:
            row = backup.execute("SELECT value FROM meta WHERE key='storage:database_id'").fetchone()
            return row[0] if row else None
    except sqlite3.Error:
        return None


def _owned(path, identity):
    return (bool(identity) and _valid_copy(path) and path.stat().st_nlink == 1
            and not any(os.path.lexists(f"{path}-{s}") for s in ("wal", "shm", "journal"))
            and _database_id(path, snapshot=True) == identity)


def can_prune(store, bdir=None):
    bdir = bdir or data_dir() / "backups"
    marker = bdir / f"{Path(store.path).name}.bak-{date.today().isoformat()}"
    return not bdir.is_symlink() and _owned(marker, store.get_meta("storage:database_id"))


@contextmanager
def _daily_lock(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
        else:
            yield True
    finally:
        os.close(fd)


def _prune_backups(bdir: Path, name: str, keep: int, identity: str) -> int:
    daily = re.compile(re.escape(name) + r"\.bak-\d{4}-\d{2}-\d{2}")
    old = sorted(p for p in bdir.iterdir() if daily.fullmatch(p.name)
                 and p.name[-10:] <= date.today().isoformat() and _owned(p, identity))[:-keep] if keep > 0 else []
    for path in old:
        path.unlink(missing_ok=True)
    return len(old)


def run_daily_maintenance(
    db_file: Path, *, backups_dir: Path | None = None, keep: int = DAILY_BACKUPS_KEEP
) -> list[str]:
    """Раз в день: quick_check + локальный бэкап БД, чистка старше ``keep`` копий.

    Бэкапы кладутся в ЛОКАЛЬНЫЙ каталог (по умолчанию ``data_dir()/backups``), а не рядом
    с БД — чтобы они не уезжали в iCloud и пережили порчу синка. Возвращает короткие
    сообщения для вывода (или []). Битую БД не бэкапит (чтобы не плодить мусор).

    ВНИМАНИЕ: копия содержит секреты воркспейсов в открытом виде (они хранятся в БД),
    поэтому каталог и файлы закрываются правами 700/600.
    """
    if not db_file.exists():
        return []
    bdir = backups_dir or (data_dir() / "backups")
    bdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    with _daily_lock(bdir) as acquired:
        if not acquired:
            return []
        return _backup_locked(db_file, bdir, keep)


def _backup_locked(db_file, bdir, keep):
    marker = bdir / f"{db_file.name}.bak-{date.today().isoformat()}"
    if marker.exists() or marker.is_symlink():
        identity = _database_id(db_file)
        if not _owned(marker, identity):
            return ["⚠ Сегодняшний бэкап БД не прошёл проверку. Ротация и чистка остановлены."]
        _prune_backups(bdir, db_file.name, keep, identity)
        return []  # сегодня уже делали

    try:
        con = sqlite3.connect(db_file.absolute().as_uri() + "?mode=ro", uri=True)
        try:
            rows = [ln for r in con.execute("PRAGMA quick_check").fetchall() for ln in str(r[0]).splitlines()]
        finally:
            con.close()
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc) or "busy" in str(exc):
            return [f"⚠ БД занята другим процессом ({exc}); бэкап — в следующий проход"]
        return [f"⚠ БД не читается ({exc}); бэкап не делаю — проверь iCloud-синк"]
    except sqlite3.DatabaseError as exc:
        return [f"⚠ БД повреждена ({exc}); бэкап не делаю — проверь iCloud-синк"]
    notes = []
    problems = [r for r in rows if r != "ok" and not _HEADER.match(r)]
    if problems and all(_LEAKED.match(r) for r in problems):
        # страницы, которые никто не использует, — место, а не данные: копия годная
        notes.append(f"⚠ в БД {len(problems)} потерянных пустых страниц (не данные); "
                     "уберёт jwu db vacuum")
    elif problems or not rows:
        return [f"⚠ integrity_check: {'; '.join(problems[:5]) or '?'}; бэкап пропущен"]

    if shutil.disk_usage(bdir).free < _database_bytes(db_file):
        return ["⚠ Недостаточно места для ежедневной копии БД. Чистка остановлена."]
    with tempfile.TemporaryDirectory(dir=bdir) as tmp:
        staged = Path(tmp) / "snapshot.db"
        _sqlite_copy(db_file, staged)
        staged.chmod(0o600)
        valid = _valid_copy(staged)
        if not valid and not problems:
            return ["⚠ Новый бэкап БД не прошёл проверку. Чистка остановлена."]
        with staged.open("rb") as stream:
            os.fsync(stream.fileno())
        try:
            os.link(staged, marker)
        except FileExistsError:
            return []
    if not valid:
        return notes + [f"⚠ бэкап БД: {marker.name}; ротация и чистка остановлены"]
    identity = _database_id(db_file)
    if _owned(marker, identity):
        _prune_backups(bdir, db_file.name, keep, identity)
    return notes + [f"бэкап БД: {marker.name}"]


_HEADER = re.compile(r"^\*\*\* in database \w+ \*\*\*$")
_LEAKED = re.compile(r"^Page \d+: never used$")


def _sqlite_copy(db_file: Path, dest: Path) -> None:
    """Консистентная копия БД через API бэкапа SQLite (в WAL свежее лежит в ``-wal``,
    копия одного файла его бы потеряла)."""
    src = sqlite3.connect(db_file.absolute().as_uri() + "?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
            dst.execute("PRAGMA journal_mode=DELETE")     # копия — один самодостаточный файл
        finally:
            dst.close()
    finally:
        src.close()
    # свежие SQLite оставляют пустой «-shm» и после перехода в DELETE — копии он не нужен,
    # а чистка бэкапов приняла бы его за ещё одну копию
    for suffix in ("-wal", "-shm"):
        Path(f"{dest}{suffix}").unlink(missing_ok=True)


# Порог, ниже которого чистку не запускаем вовсе: на маленькой базе снапшоты никому
# не мешают, а необратимая операция без нужды — плохой размен.
AUTO_PRUNE_MIN_BYTES = 64 * 1024 * 1024
# Синк пишет полный снапшот каждой задачи и PR на каждом проходе, а читаются только
# свежайший по сущности и защищённые прогоны (их чистка не трогает): история старше пары
# дней никому не нужна, а за 30 дней набегал гигабайт.
AUTO_PRUNE_DAYS = 3
# VACUUM пересобирает файл целиком (для гигабайта — десятки секунд и двойной объём
# на диске), поэтому только когда освободилось действительно много.
VACUUM_MIN_FREE_RATIO = 0.25
_PRUNE_META_KEY = "last_prune"


def _human_bytes(n: int) -> str:
    size = float(max(0, n))
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if size < 1024 or unit == "ГБ":
            return f"{int(size)} {unit}" if unit == "Б" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} Б"


def run_daily_prune(
    store: "Store",
    db_file: Path,
    *,
    backups_dir: Path | None = None,
    min_bytes: int = AUTO_PRUNE_MIN_BYTES,
    days: int = AUTO_PRUNE_DAYS,
) -> list[str]:
    """Serialize the daily pass across CLI and daemon, including their worker threads."""
    bdir = backups_dir or (data_dir() / "backups")
    if store.db_size() < min_bytes:
        return []
    if not bdir.is_dir():
        return ["чистку снапшотов пропустил: сегодняшнего бэкапа БД нет"]
    with _daily_lock(bdir) as acquired:
        if not acquired:
            return []
        return _prune_verified(store, db_file, bdir, days)


def _prune_verified(store, db_file, bdir, days):
    """Раз в день снести старые снапшоты, если база переросла порог. Сообщения — наружу.

    Порядок здесь важнее самой чистки:

    1. база меньше порога — не трогаем ничего (обычный случай, выходим молча);
    2. сегодня уже чистили — выходим;
    3. **сегодняшнего бэкапа нет — не чистим**. Удаление снапшотов необратимо, а бэкап
       делает ``run_daily_maintenance``; его же он пропускает на битой БД — значит
       отсутствие копии это ещё и сигнал «с базой что-то не так, не усугубляй».

    VACUUM зовём только если после чистки освободилась заметная доля файла.
    """
    today = date.today().isoformat()
    stamp = f"{today}:{days}"                   # срок поменялся — сегодня чистим ещё раз
    if store.get_meta(_PRUNE_META_KEY) == stamp:
        return []
    if not can_prune(store, bdir):
        return ["чистку снапшотов пропустил: нет проверенного сегодняшнего бэкапа БД"]
    if not enough_space(store, db_file):
        return ["чистку снапшотов пропустил: недостаточно места для журнала SQLite"]

    reports = store.prune_all_workspaces(days=days, dry_run=False)
    store.set_meta(_PRUNE_META_KEY, stamp)
    removed = sum(r.total for r in reports.values())
    if not removed:
        return []
    msgs = [f"чистка снапшотов старше {days} дн.: удалено {removed} записей"]
    if store.free_ratio() >= VACUUM_MIN_FREE_RATIO and enough_space(store, db_file, copies=2):
        freed = store.vacuum()
        msgs.append(f"VACUUM: файл БД похудел на {_human_bytes(freed)}")
    return msgs


def enough_space(store, db_file, *, copies=1):
    from .jobspace import hard_min_free_gb

    reserve = max((hard_min_free_gb(store, ws.id) for ws in store.list_workspaces()), default=0)
    return shutil.disk_usage(db_file.parent).free >= copies * _database_bytes(db_file) + reserve * 1024**3
