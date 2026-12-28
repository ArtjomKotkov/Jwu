"""Private, non-rotating recovery points. Never open a restored file with Store."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from .backup import _sha256 as _digest
from .maintenance import _sqlite_copy


def _check_restore(snapshot: Path, directory: Path) -> str:
    restored = directory / "restore.db"
    if snapshot.stat().st_size == 0:
        raise ValueError("Пустая копия БД")
    digest = _digest(snapshot)
    shutil.copyfile(snapshot, restored)
    if _digest(restored) != digest:
        raise ValueError("Не совпала контрольная сумма восстановленной БД")
    with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Нарушена целостность восстановленной БД")
    return digest


def verified_copy(source: Path, directory: Path, prefix: str) -> Path:
    """Use a separate reader: the migration caller holds BEGIN IMMEDIATE."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        stage = Path(tmp).absolute()
        snapshot = stage / "snapshot.db"
        _sqlite_copy(source, snapshot)
        snapshot.chmod(0o600)
        digest = _check_restore(snapshot, stage)
        dest = directory / f"{prefix}-{stage.name}"
        with snapshot.open("rb") as stream:
            os.fsync(stream.fileno())
        if digest != _digest(snapshot):
            raise ValueError("Копия БД изменилась во время проверки")
        # Atomic publication without replacing even a colliding previous backup.
        os.link(snapshot, dest)
        return dest


def _settings_files() -> dict[str, Path]:
    from .config import config_path, data_dir

    voice = data_dir() / "voice"
    files = {"config.toml": config_path(), "addons.json": config_path().with_name("addons.json")}
    if voice.is_symlink():
        raise ValueError("Каталог профилей — ссылка")
    if voice.exists():
        for folder in voice.iterdir():
            if folder.is_symlink():
                raise ValueError("Каталог профиля — ссылка")
            if folder.is_dir():
                for name in ("profile.md", "corpus.jsonl"):
                    files[f"voice/{folder.name}/{name}"] = folder / name
    for source in files.values():
        if source.is_symlink() or (source.exists() and not source.is_file()):
            raise ValueError("Настройки и профили должны быть обычными файлами")
    return {name: path for name, path in files.items() if path.exists()}


def private_settings(directory: Path, version: str, addons: dict, database: Path | None) -> Path:
    """Keep private settings outside portable archives, including on first install."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = _settings_files()
    root = Path(tempfile.mkdtemp(prefix="private-", dir=directory))
    try:
        sums = {}
        for name, source in files.items():
            target = root / name
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            target.chmod(0o600)
            sums[name] = _digest(target)
        manifest = {"jwu": version, "addons": addons, "sha256": sums,
                    "database": database.name if database else None,
                    "database_sha256": _digest(database) if database else None}
        path = root / "manifest.json"
        path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        path.chmod(0o600)
        if sums != {name: _digest(source) for name, source in _settings_files().items()}:
            raise ValueError("Настройки изменились во время резервирования")
        for target in [path, *(root / name for name in sums)]:
            with target.open("rb") as stream:
                os.fsync(stream.fileno())
        return root
    except BaseException:
        shutil.rmtree(root)
        raise
