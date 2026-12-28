"""Цепочка ворклогов: время дня одним сплошным отрезком.

Пользователь говорит «с 10:00 по МСК» и список «задача — сколько». Каждый ворклог
начинается ровно там, где закончился предыдущий: затреканное за день получается
последовательным, без дыр и наложений — так его и видит таймшит.

Часовой пояс — настройка контура (``worklog.timezone``, IANA-имя вроде Europe/Moscow):
спрашивается один раз, дальше скилл спрашивает только начало. Время ``started`` уходит
в Jira в её формате ``2026-09-30T10:00:00.000+0300`` — со смещением пояса, поэтому
Jira покажет его правильно независимо от настроек профиля.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta, timezone
from fractions import Fraction
from typing import TYPE_CHECKING, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .jira import JiraError, WorklogNotSent

if TYPE_CHECKING:
    from .store import Store

TZ_SETTING = "worklog.timezone"
# Короткие имена, которыми пользователь называет пояс, → IANA
TZ_ALIASES = {
    "мск": "Europe/Moscow", "msk": "Europe/Moscow", "москва": "Europe/Moscow",
    "екб": "Asia/Yekaterinburg", "екатеринбург": "Asia/Yekaterinburg",
    "нск": "Asia/Novosibirsk", "новосибирск": "Asia/Novosibirsk",
    "калининград": "Europe/Kaliningrad", "utc": "UTC",
}
HOURS_PER_DAY = 8  # «1d» в Jira по умолчанию — рабочий день из 8 часов

_DUR_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*([dhm])", re.I)


class ChainError(ValueError):
    pass


def resolve_tz(name: str) -> ZoneInfo:
    key = (name or "").strip()
    key = TZ_ALIASES.get(key.casefold(), key)
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ChainError(f"Не знаю часовой пояс «{name}» — нужен вида Europe/Moscow или МСК") from exc


def get_timezone(store: "Store", workspace_id: int) -> str:
    return (store.workspace_settings(workspace_id).get(TZ_SETTING) or "").strip()


def set_timezone(store: "Store", workspace_id: int, name: str) -> str:
    tz = resolve_tz(name)
    store.set_workspace_settings(workspace_id, {TZ_SETTING: tz.key})
    return tz.key


def parse_duration(text: str) -> int:
    """«1h 30m», «45m», «1.5h», «1d 2h» → секунды. Пусто или мусор — ошибка."""
    s = (text or "").strip()
    parts = _DUR_RE.findall(s)
    if not parts or _DUR_RE.sub("", s).strip():
        raise ChainError(f"Не понял длительность «{text}» — нужно вида «1h 30m», «45m»")
    unit = {"d": HOURS_PER_DAY * 60, "h": 60, "m": 1}
    minutes = sum(Fraction(n.replace(",", ".")) * unit[u.lower()] for n, u in parts)
    if minutes <= 0 or minutes.denominator != 1:
        raise ChainError(f"Длительность «{text}» должна составлять целое положительное число минут")
    return int(minutes) * 60


def fmt_duration(seconds: int) -> str:
    """Секунды → формат Jira: «1h 30m», «45m»."""
    if seconds <= 0 or seconds % 60:
        raise ChainError("В Jira можно отправить только целое положительное число минут")
    h, m = divmod(seconds // 60, 60)
    return " ".join(p for p in (f"{h}h" if h else "", f"{m}m" if m else "") if p)


def jira_started(dt: datetime) -> str:
    """Aware datetime → формат ``started`` Jira: 2026-09-30T10:00:00.000+0300."""
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000%z")


def to_jira_started(value: str, tz_name: str) -> str:
    """Начало ворклога → формат Jira. ISO со смещением берётся как есть; «YYYY-MM-DD HH:MM»
    (или с «T») — в поясе ``tz_name`` (пусто — ошибка: без пояса время уедет не туда)."""
    raw = (value or "").strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S.%f%z")
        except ValueError as exc:
            raise ChainError(f"Не понял начало «{value}» — нужно «2026-09-30 10:00»") from exc
    if dt.tzinfo is None:
        if not tz_name:
            raise ChainError("Часовой пояс для трекинга не задан (jwu worklog-tz МСК)")
        dt = dt.replace(tzinfo=resolve_tz(tz_name))
    return jira_started(dt)


def parse_start(start: str, day: date, tz: ZoneInfo) -> datetime:
    m = re.fullmatch(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*", start or "")
    if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
        raise ChainError(f"Не понял время начала «{start}» — нужно вида 10:00")
    local = datetime.combine(day, time(int(m.group(1)), int(m.group(2) or 0)), tzinfo=tz)
    if local.utcoffset() != local.replace(fold=1).utcoffset():
        raise ChainError("Начало попало в пропущенный или повторяющийся час. Укажите время в UTC.")
    return local


def _local_label(dt: datetime, day: date) -> str:
    delta = (dt.date() - day).days
    clock = dt.strftime("%H:%M")
    if dt.utcoffset() != dt.replace(fold=1 - dt.fold).utcoffset():
        clock += dt.strftime(" %z")
    return clock + (f" ({delta:+d}д)" if delta else "")


@dataclass
class ChainItem:
    key: str
    time: str            # как ушло в Jira: «1h 30m»
    seconds: int
    comment: str
    started: str         # формат Jira со смещением
    start_local: str     # «10:00»
    end_local: str       # «11:30»

    def as_dict(self) -> dict:
        return asdict(self)

    @property
    def finish(self) -> datetime:
        return _parse_jira_dt(self.started) + timedelta(seconds=self.seconds)


def plan(items: Iterable[dict], *, start: str, day: date, tz_name: str) -> list[ChainItem]:
    """Разложить задачи подряд от ``start``. ``items``: [{key, time, comment}]."""
    tz = resolve_tz(tz_name)
    cur = parse_start(start, day, tz)
    out: list[ChainItem] = []
    for raw in items:
        key = (raw.get("key") or "").strip()
        if not key:
            raise ChainError("У строки плана нет ключа задачи")
        sec = parse_duration(raw.get("time", ""))
        try:
            end = (cur.astimezone(timezone.utc) + timedelta(seconds=sec)).astimezone(tz)
        except OverflowError as exc:
            raise ChainError("Интервал выходит за пределы календаря") from exc
        out.append(ChainItem(key=key, time=fmt_duration(sec), seconds=sec,
                             comment=(raw.get("comment") or "").strip(),
                             started=jira_started(cur), start_local=_local_label(cur, day),
                             end_local=_local_label(end, day)))
        cur = end
    if not out:
        raise ChainError("План пустой")
    return out


def _parse_jira_dt(value: str) -> datetime | None:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%f%z")
    except (TypeError, ValueError):
        return None


def operation_key(item: ChainItem, scope: tuple[str, str]) -> str:
    """One POST, independent of the rest of the chain and its presentation timezone."""
    instant = _parse_jira_dt(item.started).astimezone(timezone.utc).isoformat()
    payload = [*scope, item.key.upper(), instant, item.time, item.comment]
    return "worklog.chain.v1:" + hashlib.sha256(json.dumps(payload).encode()).hexdigest()


def checked_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]*", value):
        raise ChainError("Нужен положительный ID ворклога Jira")
    return value


def read_day(clients, targets, day, end_day):
    """Strict chain preflight. The ordinary day summary silently skips unavailable issues."""
    scopes, existing = {}, {}
    jql = (f'worklogAuthor = currentUser() AND worklogDate >= "{day}" '
           f'AND worklogDate <= "{end_day}" ORDER BY updated DESC')
    for client in clients:
        me = client.myself()
        field = next(f for f in ("accountId", "key", "name") if me.get(f))
        if not client.base_url:
            raise ChainError("Не определён сервер Jira")
        scope = (client.base_url.rstrip("/"), f"{field}:{me[field]}")
        keys = [key for key, target in targets.items() if target is client]
        scopes.update(dict.fromkeys(keys, scope))
        keys.extend(issue.key for issue in client.search(jql, fields="summary"))
        for key in dict.fromkeys(keys):
            for row in client.worklogs(key):
                worklog_id = checked_id(str(row["id"]))
                if row["author"][field] != me[field]:
                    continue
                if not _parse_jira_dt(row["started"]):
                    raise ChainError("Неполные данные ворклога")
                seconds = row["timeSpentSeconds"]
                if type(seconds) is not int or seconds <= 0:
                    raise ChainError("Некорректная длительность ворклога")
                existing.setdefault(key, []).append({
                    "scope": scope, "id": worklog_id, "started": row["started"],
                    "seconds": seconds, "time": row.get("timeSpent", ""),
                    "comment": row.get("comment") or "",
                })
    return scopes, existing


def _finish(store: Store, key: str, outcome: str) -> None:
    with store.job_write():
        if store.get_workspace_meta(key) != "unknown":
            raise ChainError("Состояние ворклога изменилось. Обновите сверку.")
        store.write_workspace_meta_locked(key, outcome)


def record_chain(store: Store, chain, scopes, existing, result, send, *, dry_run, reconcile_id=None):
    """Reserve before POST. An interrupted owner leaves a permanent stop for manual review."""
    checked = result["checks"]
    operations = []
    for item in chain:
        scope = scopes[item.key]
        key = operation_key(item, scope)
        saved = store.get_workspace_meta(key)
        operations.append((key, saved))
        matches = [e["id"] for e in existing.get(item.key, [])
                   if e.get("scope") == scope and _parse_jira_dt(e["started"]) == _parse_jira_dt(item.started)
                   and e["seconds"] == item.seconds and e["comment"] == item.comment]
        state = "new"
        if saved not in (None, "rejected", "not_sent"):
            state = "confirmed" if saved.startswith("done:") and matches == [saved[5:]] else "unknown"
        elif matches:
            state = "existing"
        check = {"key": item.key, "from": item.start_local, "status": state, "matches": matches}
        if saved and saved.startswith("done:"):
            check["worklog_id"] = saved[5:]
        checked.append(check)
        if reconcile_id is not None:
            if len(chain) != 1 or saved != "unknown" or matches != [reconcile_id]:
                raise ChainError("Нужен один неизвестный ворклог с единственным точным совпадением ID в Jira")
            result["reconcile_id"] = reconcile_id
            if not dry_run:
                _finish(store, key, "done:" + reconcile_id)
                check.update(status="confirmed", worklog_id=reconcile_id)
            return
        if state in ("unknown", "existing") and not result["failed"]:
            result["failed"] = {"key": item.key, "from": item.start_local,
                                "error": "Сверьте запись в Jira вручную. Не повторяйте отправку."}
    if dry_run or result["failed"]:
        return
    for item, (key, saved), check in zip(chain, operations, checked):
        if check["status"] == "confirmed":
            continue
        try:
            with store.job_write():
                if store.get_workspace_meta(key) != saved:
                    raise ChainError("Другой вызов уже начал запись")
                store.write_workspace_meta_locked(key, "unknown")
            try:
                response = send(item.key, item.time, comment=item.comment or None, started=item.started)
            except JiraError as exc:
                if isinstance(exc, WorklogNotSent):
                    status, reason = "not_sent", str(exc)
                elif exc.status_code in (400, 401, 403, 404, 422):
                    status, reason = "rejected", f"Jira отклонила запись ({exc})"
                else:
                    raise
                _finish(store, key, status)
                check["status"] = status
                result["failed"] = {"key": item.key, "from": item.start_local,
                                    "error": f"{reason}. Согласуйте новое превью перед отправкой."}
                break
            worklog_id = checked_id(str(response.get("id") or ""))
            _finish(store, key, "done:" + worklog_id)
        except Exception as exc:
            check["status"] = "unknown"
            result["failed"] = {"key": item.key, "from": item.start_local,
                                "error": f"{exc}. Сверьте запись в Jira вручную. Не повторяйте отправку."}
            break
        check.update(status="confirmed", worklog_id=worklog_id)
        result["written"].append({"key": item.key, "from": item.start_local, "to": item.end_local})


def overlaps(chain: list[ChainItem], existing: dict[str, list[dict]], *, tz=None) -> list[dict]:
    """Уже затреканные записи дня, которые пересекаются с цепочкой по времени."""
    if not chain:
        return []
    c_start = _parse_jira_dt(chain[0].started)
    c_end = chain[-1].finish
    hits: list[dict] = []
    for key, entries in existing.items():
        for e in entries:
            s = _parse_jira_dt(e.get("started", ""))
            if s is None or c_start is None:
                continue
            f = s + timedelta(seconds=int(e.get("seconds") or 0))
            if s < c_end and f > c_start:
                zone = tz or c_start.tzinfo
                hits.append({"key": key, "time": e.get("time", ""),
                             "from": _local_label(s.astimezone(zone), c_start.date()),
                             "to": _local_label(f.astimezone(zone), c_start.date()),
                             "comment": e.get("comment", "")})
    return hits


def latest_end(existing: dict[str, list[dict]], tz_name: str, *, day: date | None = None) -> str:
    """Когда закончилась последняя уже затреканная запись дня («HH:MM») — подсказка для начала."""
    tz = resolve_tz(tz_name)
    ends = []
    for entries in existing.values():
        for e in entries:
            s = _parse_jira_dt(e.get("started", ""))
            if s is not None and (day is None or s.astimezone(tz).date() == day):
                ends.append(s + timedelta(seconds=int(e.get("seconds") or 0)))
    if not ends:
        return ""
    end = max(ends).astimezone(tz)
    return _local_label(end, day or end.date())



def worklog_links(cfg, day: str, keys: Iterable[str] = ()) -> list[dict]:
    """Ссылки «посмотреть, что затрекано за день»: поиск моих ворклогов в Jira (и в Support, если
    за день трекали его задачи). JQL worklogAuthor/worklogDate есть в Jira Server и Cloud."""
    from urllib.parse import quote

    jql = f'worklogAuthor = currentUser() AND worklogDate = "{day}" ORDER BY updated DESC'
    out = []
    bases = [("Jira", (getattr(cfg.jira, "base_url", "") or "").rstrip("/"))]
    support_prefix = (getattr(cfg.support, "project", "") or "").upper()
    if (getattr(cfg.support, "base_url", "") or "") and (not keys or any(
            k.upper().startswith(support_prefix + "-") for k in keys if support_prefix)):
        bases.append(("SUP", cfg.support.base_url.rstrip("/")))
    for label, base in bases:
        if base:
            out.append({"label": label, "url": f"{base}/issues/?jql={quote(jql)}"})
    return out
