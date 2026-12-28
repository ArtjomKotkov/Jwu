"""Local publication of verified attachment bytes. Clients own HTTP and credentials."""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
from itertools import count
from pathlib import Path

MAX_ITEMS = 10_000
MAX_UNPACK = 1024 ** 3
BLOCK = 64 * 1024


def reserve_bytes(store, low_disk_ok=False):
    from . import jobspace

    threshold = jobspace.hard_min_free_gb if low_disk_ok else jobspace.min_free_gb
    return int(threshold(store, store.workspace_id) * 1024 ** 3)


def _space(directory, size, reserve):
    if shutil.disk_usage(directory).free < size + reserve:
        raise ValueError(f"Недостаточно места в {directory}: нужно сохранить резерв {reserve / 1024**3:g} ГиБ")


def _prepare(directory):
    base = Path(tempfile.gettempdir())
    if directory.is_relative_to(base / "jwu" / "attachments"):
        current = base
        for part in directory.relative_to(base).parts:
            current /= part
            current.mkdir(mode=0o700, exist_ok=True)
            info = current.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise ValueError("Временный каталог вложений не принадлежит пользователю или доступен для записи другим")
    else:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)


def save(response, dest: Path, *, expected=None, reserve=0) -> Path:
    if response.status_code != 200 or "content-range" in response.headers:
        raise ValueError("Нужен полный ответ с вложением")
    length = response.headers.get("content-length")
    if length is not None and response.headers.get("content-encoding", "identity").lower() == "identity":
        if not length.isascii() or not length.isdecimal():
            raise ValueError("Некорректный размер вложения")
        if expected is not None and expected != int(length):
            raise ValueError("Не совпадает размер вложения")
        expected = int(length)
    directory = dest.parent
    _prepare(directory)
    _space(directory, expected or 0, reserve)
    out = tempfile.NamedTemporaryFile(dir=directory, prefix=".jwu-", delete=False)
    stage = Path(out.name)
    try:
        size = 0
        with out:
            for chunk in response.iter_bytes(chunk_size=BLOCK):
                size += len(chunk)
                if expected is not None and size > expected:
                    raise ValueError("Превышен размер вложения")
                _space(directory, len(chunk), reserve)
                out.write(chunk)
        if expected is not None and size != expected:
            raise ValueError("Не совпадает размер вложения")
        for i in count():
            target = dest if not i else dest.with_name(f"{dest.stem}-{i}{dest.suffix}")
            try:
                os.link(stage, target)
            except FileExistsError:
                continue
            except OSError as exc:
                raise ValueError("Не удалось создать жёсткую ссылку без перезаписи. Выберите другой каталог.") from exc
            return target
    finally:
        stage.unlink(missing_ok=True)


def _entries(path):
    import tarfile
    import zipfile

    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for entry in archive.infolist():
                kind = stat.S_IFMT(entry.external_attr >> 16)
                if kind not in (0, stat.S_IFREG, stat.S_IFDIR):
                    raise ValueError("Архив содержит ссылку или специальный файл")
                yield entry.filename, entry.file_size, entry.is_dir(), archive.open, entry
    else:
        with tarfile.open(path, "r|*") as archive:
            for entry in archive:
                if not (entry.isdir() or entry.isfile()):
                    raise ValueError("Архив содержит ссылку или специальный файл")
                yield entry.name, entry.size, entry.isdir(), archive.extractfile, entry


def extract(path: Path, *, reserve=0) -> list[Path]:
    """Extract only regular files into a fresh private directory beside the archive."""
    import tarfile
    import zipfile
    import zlib

    _space(path.parent, 0, reserve)
    root = Path(tempfile.mkdtemp(dir=path.parent, prefix=path.name[:40] + ".extracted-"))
    files = []
    total = 0
    try:
        for n, (name, size, folder, reader, entry) in enumerate(_entries(path), 1):
            if n > MAX_ITEMS or size < 0 or total + size > MAX_UNPACK:
                raise ValueError("Превышен лимит распаковки: 10 000 элементов или 1 ГиБ")
            member = Path(name)
            if member.is_absolute() or ".." in member.parts or "\\" in name:
                raise ValueError("Недопустимый путь файла в архиве")
            target = root / member
            _space(root, size, reserve)
            if folder:
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with reader(entry) as source, target.open("xb") as out:
                while chunk := source.read(BLOCK):
                    total += len(chunk)
                    if total > MAX_UNPACK:
                        raise ValueError("Превышен объём распаковки")
                    _space(root, len(chunk), reserve)
                    out.write(chunk)
                if out.tell() != size:
                    raise ValueError("Не совпадает размер файла в архиве")
            files.append(target)
        return sorted(files)
    except (tarfile.TarError, zipfile.BadZipFile, zlib.error, RuntimeError, EOFError) as exc:
        shutil.rmtree(root)
        raise ValueError("Архив повреждён, зашифрован или имеет неподдерживаемый формат") from exc
    except BaseException:
        shutil.rmtree(root)
        raise
