"""Fingerprint a Jira upload; on apply retain exactly the bytes that passed the check."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryFile
from typing import BinaryIO


@dataclass
class Upload:
    path: Path
    stream: BinaryIO

    @property
    def name(self):
        return self.path.name

    def __str__(self):
        return str(self.path)

    @contextmanager
    def open(self, mode):
        # JiraClient reopens on authentication retry. Never reopen the original path.
        if mode != "rb":
            raise ValueError("Вложение доступно только для чтения")
        self.stream.seek(0)
        yield self.stream


def capture(svc, key, paths, stack=None):
    files, uploads = [], []
    for name in paths:
        path = Path(name).expanduser().absolute()
        if not path.is_file():
            files.append(dict(path=str(path), exists=False, size=0))
            continue
        digest = sha256()
        size = 0
        target = stack.enter_context(TemporaryFile()) if stack is not None else None
        with path.open("rb") as src:
            while block := src.read(1024 * 1024):
                digest.update(block)
                size += len(block)
                if target is not None:
                    target.write(block)
        if target is not None:
            target.flush()
            uploads.append(Upload(path, target))
        files.append(dict(path=str(path), exists=True, size=size, sha256=digest.hexdigest()))
    plan = dict(key=key, files=files, client_facing=svc.key_is_client_facing(key))
    client = None
    if files and all(f["exists"] for f in files):
        client = svc._client_for_key(key)
        plan["plan_id"] = svc._preview_id(getattr(client, "base_url", None) or client.api_url, plan)
    return plan, uploads, client
