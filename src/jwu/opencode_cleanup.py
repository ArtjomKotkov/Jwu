"""Directory use in the owner's OpenCode service. No session writes."""
import json
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import quote

from .core import bounded_process, job_access, resource_paths


def check_sessions(caller, paths, *, closing_id=None):
    executable = os.environ.get("JWU_OPENCODE_CLI")
    if not executable:
        return
    if not os.path.isabs(executable) or not caller or not caller.startswith("oc-"):
        raise ValueError("Не подтверждён сервер OpenCode или текущий чат")
    deadline = time.monotonic() + 20
    roots = [Path(p).resolve(strict=False) for p in paths]

    def read(url):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ValueError("Не удалось дочитать список чатов OpenCode")
        try:
            code, out, _ = bounded_process.run([executable, "api", "get", url], cwd="/", timeout=remaining)
            if not code:
                return json.loads(out)
        except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
            raise ValueError("Не удалось проверить чаты OpenCode") from exc
        raise ValueError("Не удалось проверить чаты OpenCode")

    def check_directory(chat, same):
        directory = Path(chat["location"]["directory"])
        if not directory.is_absolute():
            raise ValueError("Не подтверждена папка чата OpenCode")
        if not same and chat.get("parentID") and chat["time"].get("idle", 0) >= chat["time"].get("busy", 0):
            return
        actual = directory.resolve(strict=False)
        for root in roots:
            if len(actual.parts) >= len(root.parts) and resource_paths.overlaps(root, actual):
                if same:
                    raise ValueError("Сначала перенесите текущий чат в основную папку через session.move")
                raise ValueError("Каталог занят другим открытым чатом OpenCode")

    seen = set()
    cursor = ""
    found = False
    while True:
        url = "/api/session?archived=false&limit=500"
        if cursor:
            url += "&cursor=" + quote(cursor, safe="")
        try:
            page = read(url)
            if not isinstance(page.get("data"), list):
                raise ValueError("Не удалось проверить чаты OpenCode")
            for chat in page["data"]:
                same = job_access.session_key("opencode", chat["id"]) == caller
                found |= same
                check_directory(chat, same)
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor:
                # OpenCode can resume an archived chat without unarchiving it.
                # Only the original closing request may identify it, never tool arguments.
                if (not found and closing_id and closing_id.startswith("ses_")
                        and job_access.session_key("opencode", closing_id) == caller):
                    chat = read("/api/session/" + quote(closing_id, safe=""))["data"]
                    if chat["id"] == closing_id and chat["time"].get("archived") and not chat.get("parentID"):
                        check_directory(chat, True)
                        found = True
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise ValueError("Список чатов OpenCode неполон")
            seen.add(cursor)
        except (OSError, subprocess.SubprocessError, KeyError, TypeError, AttributeError, json.JSONDecodeError) as exc:
            raise ValueError("Не удалось проверить активные чаты OpenCode") from exc
    if not found:
        raise ValueError("Исполнитель не найден на текущем сервере OpenCode")
