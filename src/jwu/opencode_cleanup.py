"""Directory use in the owner's OpenCode service. No session writes."""
import json
import os
import re
from pathlib import Path
import subprocess
import time
from datetime import datetime
from urllib.parse import quote

from .core import bounded_process, job_access, resource_paths


class MissingCloseResult(ValueError):
    """Older clients saved inputs but not the exact outcome of the close."""


def question_answer(session, caller, question, issued):
    """Only the native tool's structured answer in this session counts. Never parse assistant prose."""
    from .opencode_log import _client

    cli = _client(session, caller)
    base = url = f"/api/session/{session}/message?limit=40"
    deadline = time.monotonic() + 30
    seen = set()
    matched = []
    try:
        while True:
            if url in seen or time.monotonic() >= deadline:
                raise ValueError("Не удалось сверить историю решения.")
            seen.add(url)
            code, out, err = bounded_process.run([cli, "api", "get", url], cwd="/", timeout=deadline-time.monotonic())
            if code or err:
                raise ValueError("Клиент не подтвердил историю решения.")
            page = json.loads(out)
            for msg in page["data"]:
                if msg["type"] != "assistant" or msg.get("agent") != "build":
                    continue
                for call in msg.get("content", []):
                    if call["type"] != "tool" or call["name"] != "question":
                        continue
                    state, stamp = call["state"], call["time"]
                    if stamp.get("ran", 0) < issued:
                        continue
                    if state["input"] != question:
                        if any(q.get("header") == question["questions"][0]["header"]
                               for q in state["input"].get("questions", ())):
                            return False
                        continue
                    if state["status"] == "running":
                        return None
                    matched.append(state["status"] == "completed" and stamp["completed"] >= stamp["ran"]
                                   and state["metadata"].get("answers") == [[question["questions"][0]["options"][0]["label"]]])
            cursor = (page.get("cursor") or {}).get("next")
            if not cursor or any(m["time"]["created"] < issued for m in page["data"]):
                break
            url = base + "&cursor=" + quote(cursor, safe="")
    except (OSError, subprocess.SubprocessError, TypeError, KeyError, AttributeError, json.JSONDecodeError) as exc:
        raise ValueError("Не удалось прочитать решение OpenCode. Не повторяйте вопрос, сверьте ответ.") from exc
    if not matched:
        return "missing"
    return len(matched) == 1 and matched[0]


def cleaner_result(session, caller, mid, workspace, number):
    """Verify a server-generated completion, without copying the helper's answer into the journal."""
    from .opencode_log import _client, _message

    cli = _client(session, caller)
    data = _message(cli, session, mid)
    meta = data.get("metadata") or {}
    if (data.get("type") != "synthetic" or meta.get("source") != "subagent"
            or meta.get("agent") != "jwu-job-cleaner" or meta.get("state") != "completed"
            or not re.fullmatch(r"ses_[A-Za-z0-9_-]+", meta.get("childID", ""))):
        raise ValueError("Нужен системный результат завершённого jwu-job-cleaner в этом чате.")
    url = base = f"/api/session/{meta['childID']}/message?limit=60"
    probes, seen = [], set()
    deadline = time.monotonic() + 20
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or url in seen:
            raise ValueError("Не удалось дочитать историю сверки.")
        seen.add(url)
        code, out, err = bounded_process.run([cli, "api", "get", url], cwd="/", timeout=remaining)
        if code or err:
            raise ValueError("Не удалось проверить инвентаризацию помощника.")
        page = json.loads(out)
        probes.extend(call["state"]["input"] for message in page["data"]
                      for call in message.get("content", ()) if call.get("type") == "tool"
                      and call["name"] == "jwu_jwu_job_resources" and call["state"]["status"] == "completed"
                      and call["time"]["completed"] <= data["time"]["created"])
        cursor = (page.get("cursor") or {}).get("next")
        if not cursor:
            break
        url = base + "&cursor=" + quote(cursor, safe="")
    if not probes or any(p.get("workspace") != workspace or p.get("job_id") != number for p in probes):
        raise ValueError("Нет однозначной сверки этой работы помощником.")
    return data["time"]["created"]


def job_history(session, caller, workspace, job, previous, messages):
    """Use only server tool events of this Build. Text in a prompt or tool output cannot grant access."""
    from .opencode_log import _client, _message

    cli = _client(session, caller)
    if not previous or len(messages) != 2 or messages[0] == messages[1]:
        raise ValueError("Нужны два разных сообщения начала и закрытия работы.")

    def event(mid, operation, stamp):
        message = _message(cli, session, mid)
        if message["type"] != "assistant" or message["agent"] != "build":
            raise ValueError("Нужны исходные операции Build.")
        calls = [record for call in message["content"]
                 if call["type"] == "tool" and call["name"] == "execute" and call["state"]["status"] == "completed"
                 and call["time"]["ran"] <= stamp * 1000 < call["time"]["completed"] + 1
                 for record in call["state"]["metadata"]["toolCalls"]
                 if record["tool"] == "jwu." + operation and record["status"] == "completed"
                 and record["input"].get("workspace") == workspace]
        if len(calls) != 1:
            raise ValueError("Не подтверждено время или единственный вызов " + operation)
        return calls[0]

    try:
        creation = event(messages[0], "jwu_job_start", datetime.fromisoformat(job.created_at).timestamp())
        start = creation["input"]
        summary = next(record for record in reversed(job.records) if record.kind == "summary")
        record = event(messages[1], "jwu_job_close", datetime.fromisoformat(summary.ts).timestamp())
        close = record["input"]
        if ((start.get("task_key") or "").strip() != job.task_key or close.get("job_id") != job.id
                or (start.get("title") or "").strip() != job.title
                or (start.get("feature") or "") not in ((job.feature_key, job.feature_id, str(job.feature_id)) if job.feature_id else ("",))
                or close.get("lifecycle_token") != previous or close.get("cleanup", False) is not False
                or close.get("summary", "").strip() != summary.text):
            raise ValueError("События Build не совпадают с задачей, поколением или итогом закрытия.")
        # Code Mode can transform the returned text. Only a per-call result
        # from the server distinguishes the original close from a successful retry.
        result = record.get("result")
        initial = creation.get("result")
        if result is None or initial is None:
            raise MissingCloseResult("Клиент не сохранил полные результаты старта и закрытия. Нужна одна форма в текущем чате.")
        if (not isinstance(initial, dict) or initial.get("workspace") != workspace or initial.get("id") != job.id
                or initial.get("lifecycle_token") != previous):
            raise ValueError("Не подтверждён исходный старт этой работы.")
        if (not isinstance(result, dict) or result.get("workspace") != workspace or result.get("job_id") != job.id
                or result.get("ok") is not True or result.get("closed") is not True
                or result.get("already_closed", False) is not False or "context_notes" not in result):
            raise ValueError("Нет подтверждения первичного закрытия. Получите разовое решение владельца здесь через manual.")
    except (OSError, subprocess.SubprocessError, KeyError, TypeError, StopIteration, AttributeError) as exc:
        raise ValueError("Не подтверждены исходные операции Build.") from exc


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
        times = chat.get("time") or {}
        if not same and times.get("idle") and times["idle"] >= (times.get("busy") or 0):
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
