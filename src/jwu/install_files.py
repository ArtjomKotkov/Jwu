"""Preflight and publish one explicitly selected set of client files."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .core.config import data_root


def read_json(text):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Повтор ключа в JSON")
        return result

    def invalid(_):
        raise ValueError("Недопустимое число в JSON")

    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)


def _check_parents(path):
    for parent in path.parents:
        if parent.is_symlink() or (parent.exists() and not parent.is_dir()):
            raise ValueError(f"Нужен обычный каталог без ссылок: {parent}")
        if parent.exists() and not os.access(parent, os.W_OK | os.X_OK):
            raise ValueError(f"Нет доступа на запись: {parent}")
        if parent.exists():
            break
    if any(parent.is_symlink() for parent in path.parents):
        raise ValueError(f"Ссылка в пути установки: {path}")


def _snapshot(path):
    _check_parents(path)
    try:
        st = path.lstat()
    except FileNotFoundError:
        return None, None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ValueError(f"Нужен обычный файл без ссылок: {path}")
    return path.read_bytes(), stat.S_IMODE(st.st_mode)


def publish(path, data, mode, *, expected=None):
    if data is None:
        if expected is not None and _snapshot(path) != expected:
            raise ValueError(f"Файл изменился перед удалением: {path}")
        path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        stage = Path(tmp.name)
        try:
            tmp.write(data)
            tmp.flush()
            os.fchmod(tmp.fileno(), mode)
            os.fsync(tmp.fileno())
            tmp.close()
            if expected is None or expected[0] is None:
                os.link(stage, path)
            else:
                if _snapshot(path) != expected:
                    raise ValueError(f"Файл изменился перед заменой: {path}")
                os.replace(stage, path)
        finally:
            stage.unlink(missing_ok=True)


@dataclass
class Change:
    path: Path
    source: str
    before: tuple
    after: tuple

    @property
    def action(self):
        if self.before == self.after:
            return "без изменений"
        if self.after[0] is None:
            return "удаление"
        return "замена" if self.before[0] is not None else "добавление"

    def check(self):
        if _snapshot(self.path) != self.before:
            raise ValueError(f"Файл изменился после просмотра: {self.path}. Повторите установку.")


class Installation:
    def __init__(self):
        self.files = {}
        self.notices = []

    def add(self, path, source, data, *, executable=False):
        path = Path(os.path.abspath(path))
        key = unicodedata.normalize("NFC", str(path)).casefold()
        if key in self.files or any(p in self.files for p in map(str, Path(key).parents)):
            raise ValueError(f"Пересекаются файлы установки: {path}")
        if any(k.startswith(key + os.sep) for k in self.files):
            raise ValueError(f"Пересекаются пути установки: {path}")
        old, mode = _snapshot(path)
        if callable(data):
            data = data((old or b"").decode("utf-8")).encode("utf-8")
        new_mode = None if data is None else (mode if mode is not None else 0o600)
        if executable:
            new_mode |= 0o100
        item = Change(path, source, (old, mode), (data, new_mode))
        self.files[key] = item
        return item

    def changes(self):
        return [item for item in self.files.values() if item.before != item.after]

    def _backup(self, items):
        folder = data_root() / "backups"
        _check_parents(folder / "manifest.json")
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        root = Path(tempfile.mkdtemp(prefix="install-", dir=folder))
        manifest = []
        for n, item in enumerate(items):
            data, mode = item.before
            record = {"path": str(item.path), "source": item.source, "mode": mode}
            if data is not None:
                copy = root / str(n)
                publish(copy, data, 0o600)
                if copy.read_bytes() != data:
                    raise ValueError(f"Не удалось проверить копию {item.path}")
                record.update(file=copy.name, sha256=hashlib.sha256(data).hexdigest())
            manifest.append(record)
        index = root / "manifest.json"
        publish(index, json.dumps(manifest, ensure_ascii=False, indent=2).encode(), 0o600)
        if json.loads(index.read_bytes()) != manifest:
            raise ValueError("Не удалось проверить список резервных копий")
        return root

    def apply(self, *, confirmed=False):
        items = self.changes()
        replacing = any(item.before[0] is not None for item in items)
        if replacing and not confirmed:
            raise ValueError("Требуется подтверждение замены файлов")
        for item in self.files.values():
            item.check()
        backup = self._backup(items) if replacing else None
        done = []
        try:
            for item in items:
                item.check()
                publish(item.path, *item.after, expected=item.before)
                done.append(item)
            for item in self.files.values():
                if _snapshot(item.path) != item.after:
                    raise ValueError(f"Проверка установки не прошла: {item.path}")
        except BaseException as exc:
            failed = []
            for item in reversed(done):
                try:
                    if _snapshot(item.path) != item.after:
                        failed.append(str(item.path))
                        continue
                    publish(item.path, *item.before, expected=item.after)
                    if _snapshot(item.path) != item.before:
                        failed.append(str(item.path))
                except (OSError, ValueError):
                    failed.append(str(item.path))
            if failed:
                raise ValueError(f"Нужна ручная сверка: {failed}. Резервная копия: {backup}") from exc
            raise
        return backup
