"""Snapshot ignored build directories without following links or buffering their contents."""
import hashlib
import json
import os
import stat
import time
from pathlib import Path

from . import jobremoval as probe


def roots(raw, tracked):
    """Only whole ignored directories. A tracked child must never disappear from the normal comparison."""
    if raw and not raw.endswith("\0"):
        raise probe.Keep("неполный список игнорируемых каталогов")
    directories = {s[:-1] for s in raw.split("\0") if s.endswith("/")}
    if directories:
        for name in tracked:
            directories.discard(name)
            directories.difference_update(map(str, Path(name).parents))
    return directories


def snapshot(parent, name, native, mount, deadline, *, receipt=None):
    """Bind every entry, including link text. Reject hard links leaving this directory."""
    digest = hashlib.sha256()
    links = {}
    count = size = 0

    def tick():
        if time.monotonic() >= deadline:
            raise probe.Keep("истекло время проверки содержимого")

    def walk(fd, prefix, depth):
        nonlocal count, size
        if depth > 64:
            raise probe.Keep("превышена глубина проверки содержимого")
        entries = sorted(os.listdir(fd))
        names = {leaf.casefold() for leaf in entries}
        if {"head", "objects"} <= names:
            raise probe.Keep("данные Git в игнорируемом каталоге")
        for leaf in entries:
            tick()
            if leaf.casefold() == ".git":
                raise probe.Keep("вложенная рабочая копия Git")
            if receipt is not None and (leaf.casefold().startswith(".env") or leaf.casefold() in {
                    ".npmrc", ".pypirc", ".ssh", ".aws", ".minio.sys", "id_rsa", "id_ed25519"
            } or leaf.casefold().endswith((".key", ".p12", ".pfx", ".sqlite", ".sqlite3"))):
                raise probe.Keep("в каталоге есть потенциально личные данные")
            path = prefix + leaf
            node = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
            stamp = probe._stamp(node)
            count += 1
            if node.st_uid != os.geteuid() or node.st_dev != os.fstat(fd).st_dev or getattr(node, "st_flags", 0):
                raise probe.Keep("не подтверждены владелец, флаги или устройство игнорируемого пути")
            metadata = None
            content = ""
            if stat.S_ISLNK(node.st_mode):
                if node.st_nlink != 1:
                    raise probe.Keep("неподдерживаемая жёсткая ссылка")
                content = os.readlink(leaf, dir_fd=fd)
            elif stat.S_ISDIR(node.st_mode):
                with probe._open_node(fd, leaf, native, mount, directory=True) as (child, _, metadata):
                    walk(child, path + "/", depth + 1)
            elif stat.S_ISREG(node.st_mode):
                if receipt is not None and node.st_nlink != 1:
                    raise probe.Keep("для выборочной уборки нужна независимая копия файлов")
                if node.st_nlink > 1:
                    key = node.st_dev, node.st_ino
                    links[key] = links.get(key, node.st_nlink) - 1
                # uv's .venv/.lock may be mode 0666 even in a private 0700 directory.
                if node.st_mode & 0o022 and not (leaf == ".lock" and not os.fstat(fd).st_mode & 0o077):
                    raise probe.Keep("файл доступен для чужой записи")
                handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
                try:
                    if probe._stamp(os.fstat(handle)) != stamp or native.mount(handle) != mount:
                        raise probe.Keep("файл или монтирование изменились")
                    metadata = native.plain_metadata(handle, node, leaf, internal_links=True)
                    h = hashlib.sha256()
                    remaining = node.st_size
                    size += remaining
                    while remaining:
                        tick()
                        data = os.read(handle, min(remaining, 256 * 1024))
                        if not data:
                            raise probe.Keep("файл изменился")
                        remaining -= len(data)
                        h.update(data)
                    if os.read(handle, 1) or probe._stamp(os.fstat(handle)) != stamp:
                        raise probe.Keep("файл изменился")
                    content = h.hexdigest()
                finally:
                    os.close(handle)
            else:
                raise probe.Keep("специальный файл в игнорируемом каталоге")
            if probe._stamp(os.stat(leaf, dir_fd=fd, follow_symlinks=False)) != stamp:
                raise probe.Keep("игнорируемый путь изменился")
            if receipt is not None:
                receipt[path] = stamp, metadata, content
            digest.update(json.dumps([path, stamp, metadata, content], ensure_ascii=True).encode("ascii"))

    with probe._open_node(parent, name, native, mount, directory=True) as (fd, node, metadata):
        if receipt is not None:
            receipt[""] = probe._stamp(node), metadata, ""
        digest.update(json.dumps([probe._stamp(node), metadata]).encode())
        walk(fd, "", 0)
    if any(links.values()):
        raise probe.Keep("жёсткая ссылка выходит за пределы игнорируемого каталога")
    tick()
    return digest.hexdigest(), count, size
