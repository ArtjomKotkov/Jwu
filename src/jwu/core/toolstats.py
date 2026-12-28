"""Метрики MCP-инструментов: что агент зовёт, сколько весят ответы, где помог jwu_query.

Пишет обёртка инструментов в ``mcp_server`` — без аргументов и содержимого (там ключи задач и
рабочие тексты), только имя, сессия, воркспейс, время, размер ответа и успех. Для jwu_query —
ещё число внутренних вызовов и размер их ответов. Дельта описывает только сериализацию на сервере.

Записи копятся в памяти сервера и раз в минуту ложатся в БД своим соединением; хранятся
``KEEP_DAYS`` дней (чистит демон). Отчёт — ``jwu stats tools``.
"""

from __future__ import annotations

import os
import sqlite3
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import reduce
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from .store import Store

KEEP_DAYS = 30
FLUSH_EVERY = 60          # с
CHAIN_WINDOW = 60         # с: чтения одной сессии ближе этого — одна цепочка
CHAIN_MIN = 3             # столько читающих вызовов подряд мимо jwu_query — «упущенная цепочка»

SCHEMA = """
CREATE TABLE IF NOT EXISTS tool_usage (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    ts           TEXT NOT NULL,
    session      TEXT NOT NULL DEFAULT '',
    workspace    TEXT NOT NULL DEFAULT '',
    tool         TEXT NOT NULL,
    ms           INTEGER NOT NULL DEFAULT 0,
    chars        INTEGER NOT NULL DEFAULT 0,
    ok           INTEGER NOT NULL DEFAULT 1,
    inner_calls  INTEGER NOT NULL DEFAULT 0,
    raw_chars    INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_tool_usage_ts ON tool_usage(ts);
"""

_buffer: list[tuple] = []
_lock = threading.Lock()
_flusher_started = False


def ensure_schema(conn) -> None:
    from .schema_sql import execute_schema

    execute_schema(conn, SCHEMA)


def _iso(dt: Optional[datetime] = None) -> str:
    return (dt or datetime.now(timezone.utc)).isoformat(timespec="seconds")


def enabled() -> bool:
    """``JWU_TOOLSTATS=0`` выключает метрики (так делают тесты: их вызовы не пишутся в настоящую БД)."""
    return os.environ.get("JWU_TOOLSTATS", "1") != "0"


def database_identity(path):
    try:
        info = os.stat(path)
        return info.st_dev, info.st_ino
    except OSError:
        return ()


def record(tool: str, *, session: str, workspace: str, ms: int, chars: Optional[int], ok: bool,
           inner_calls: Optional[int] = None, raw_chars: Optional[int] = None, database=None, workspace_id=None) -> None:
    """Запомнить вызов (в памяти; в БД — при сбросе)."""
    if not enabled():
        return
    # Существующие столбцы NOT NULL: -1 означает отсутствие замера.
    if tool != "jwu_query":
        inner_calls = raw_chars = 0
    with _lock:
        _buffer.append((_iso(), session, workspace, tool, int(ms), -1 if chars is None else int(chars),
                        int(ok), -1 if inner_calls is None else int(inner_calls),
                        -1 if raw_chars is None else int(raw_chars), workspace_id, database))


def flush(store: "Store") -> int:
    """Записать накопленное в БД. → сколько строк."""
    return _flush(store.conn, _take_rows(), database_identity(store.path))


def _take_rows():
    with _lock:
        rows, _buffer[:] = list(_buffer), []
    return rows


def _flush(conn, rows, identity) -> int:
    # При переключении или восстановлении БД безопаснее потерять метрику, чем сменить адресата.
    rows = [r[:-1] for r in rows if r[-1] is None or (identity and r[-1] == identity)]
    if not rows:
        return 0
    count = conn.executemany(
        "INSERT INTO tool_usage (ts, session, workspace, tool, ms, chars, ok, inner_calls, raw_chars)"
        " SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9 WHERE ?3='' OR EXISTS"
        " (SELECT 1 FROM workspaces WHERE slug=?3 AND (?10 IS NULL OR id=?10))", rows).rowcount
    conn.commit()
    return count


def start_flusher(db_path) -> None:
    """Фоновый сброс раз в минуту через отдельное соединение."""
    global _flusher_started
    if _flusher_started:
        return
    _flusher_started = True

    def loop() -> None:
        while True:
            time.sleep(FLUSH_EVERY)
            flush_now(db_path)

    threading.Thread(target=loop, name="jwu-toolstats", daemon=True).start()


def flush_now(db_path) -> None:
    """Сбросить буфер своим соединением. Пустой буфер — БД не открывается вовсе (иначе выход
    любого процесса, хоть тестового, открывал бы БД по пути из окружения на тот момент)."""
    rows = _take_rows()
    if not rows:
        return
    try:
        # Метрики не должны создавать базу или запускать миграции после просмотра.
        path = db_path().absolute()
        identity = database_identity(path)
        own = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        try:
            if identity and database_identity(path) == identity:
                _flush(own, rows, identity)
        finally:
            own.close()
    except Exception:  # noqa: BLE001 — метрики не критичны
        pass


def prune(store: "Store", days: int = KEEP_DAYS) -> int:
    cur = store.conn.execute("DELETE FROM tool_usage WHERE ts < ?",
                             (_iso(datetime.now(timezone.utc) - timedelta(days=days)),))
    store.conn.commit()
    return cur.rowcount or 0


def clear(store: "Store") -> int:
    """Начать замер с нуля: удалить все записи."""
    cur = store.conn.execute("DELETE FROM tool_usage")
    store.conn.commit()
    return cur.rowcount or 0


def _is_read(tool: str) -> bool:
    """Читающий инструмент — то, что jwu_query может заменить (его белый список)."""
    from .codemode import API

    return tool in {m.tool for m in API}


def _add(total, value):
    return None if total is None or value < 0 else total + value


def report(store: "Store", days: int = 7, workspace: str = "") -> dict:
    """Сводка за ``days`` дней: топ инструментов, jwu_query, упущенные цепочки, сессии."""
    since = _iso(datetime.now(timezone.utc) - timedelta(days=days))
    rows = store.conn.execute(
        "SELECT ts, session, workspace, tool, ms, chars, ok, inner_calls, raw_chars FROM tool_usage"
        " WHERE ts >= ? AND (? = '' OR workspace = ?) ORDER BY session, ts, id",
        (since, workspace, workspace)).fetchall()
    tools: dict[str, dict] = defaultdict(lambda: {"calls": 0, "chars": 0, "ms": 0, "errors": 0})
    sessions: dict[str, dict] = defaultdict(lambda: {"calls": 0, "chars": 0, "query": 0})
    query = {"calls": 0, "errors": 0, "inner_calls": 0, "raw_chars": 0, "chars": 0}
    for r in rows:
        t = tools[r["tool"]]
        t["calls"] += 1
        t["chars"] = _add(t["chars"], r["chars"])
        t["ms"] += r["ms"]
        t["errors"] += 0 if r["ok"] else 1
        s = sessions[r["session"] or "?"]
        s["calls"] += 1
        s["chars"] = _add(s["chars"], r["chars"])
        if r["tool"] == "jwu_query":
            s["query"] += 1
            query["calls"] += 1
            query["errors"] += 0 if r["ok"] else 1
            for key in ("inner_calls", "raw_chars", "chars"):
                query[key] = _add(query[key], r[key])
    query["saved_chars"] = (None if None in (query["raw_chars"], query["chars"])
                            else query["raw_chars"] - query["chars"])

    # упущенные цепочки: ≥ CHAIN_MIN читающих вызовов одной сессии подряд, без jwu_query между
    missed: Counter = Counter()
    missed_examples: list[dict] = []
    run: list = []

    def close_run() -> None:
        if len(run) >= CHAIN_MIN:
            key = " → ".join(dict.fromkeys(r["tool"] for r in run))
            missed[key] += 1
            if len(missed_examples) < 10:
                missed_examples.append({"session": run[0]["session"], "at": run[0]["ts"], "calls": len(run),
                                        "chars": reduce(_add, (r["chars"] for r in run), 0), "tools": key})
        run.clear()

    prev = None
    for r in rows:
        ts = datetime.fromisoformat(r["ts"])
        same = (prev is not None and r["session"] == prev["session"]
                and (ts - datetime.fromisoformat(prev["ts"])).total_seconds() <= CHAIN_WINDOW)
        if not same or not _is_read(r["tool"]):
            close_run()
        if _is_read(r["tool"]):
            run.append(r)
        prev = r
    close_run()

    def by_size(item):
        return (item["chars"] is None, -(item["chars"] or 0))

    top = sorted(({"tool": k, **v} for k, v in tools.items()), key=by_size)
    return {"days": days, "calls": len(rows), "chars": reduce(_add, (r["chars"] for r in rows), 0),
            "tools": top, "query": query,
            "missed_chains": [{"tools": k, "times": n} for k, n in missed.most_common(10)],
            "missed_examples": missed_examples,
            "sessions": sorted(({"session": k, **v} for k, v in sessions.items()), key=by_size)}


def render(rep: dict, limit: int = 15) -> str:
    """Отчёт текстом (markdown) — для CLI."""
    def size(n):
        return "неизвестно" if n is None else f"{n:,}".replace(",", " ")

    L = [f"## Инструменты jwu за {rep['days']} дн.: {rep['calls']} вызовов, "
         f"ответы сервера: {size(rep['chars'])} симв.", ""]
    if not rep["calls"]:
        return L[0] + "\n\nЗаписей нет: метрики пишет MCP-сервер jwu 3.2.1+ (перезапусти сессии)."
    L += ["| инструмент | вызовов | ответы, симв. | ср. мс | ошибок |", "|---|---:|---:|---:|---:|"]
    for t in rep["tools"][:limit]:
        L.append(f"| {t['tool']} | {t['calls']} | {size(t['chars'])} | {t['ms'] // max(1, t['calls'])} | {t['errors']} |")
    q = rep["query"]
    if q["calls"]:
        delta = "неизвестно" if q["saved_chars"] is None else f"{q['saved_chars']:+d}"
        L += ["", f"**jwu_query:** {q['calls']} скриптов ({q['errors']} с ошибкой), "
              f"внутренних вызовов: {size(q['inner_calls'])}; ответы внутри: {size(q['raw_chars'])}, "
              f"клиенту: {size(q['chars'])}, разница (внутри − клиенту): {delta} симв."]
    if rep["missed_chains"]:
        L += ["", f"**Упущенные цепочки** ({CHAIN_MIN}+ чтений подряд мимо jwu_query):"]
        L += [f"- {m['times']}× {m['tools']}" for m in rep["missed_chains"]]
    else:
        L += ["", "Упущенных цепочек нет."]
    if rep["sessions"]:
        L += ["", "**Сессии:** " + ", ".join(
            f"{s['session']} — {s['calls']} выз., {size(s['chars'])} симв., query {s['query']}" for s in rep["sessions"][:8])]
    return "\n".join(L)
