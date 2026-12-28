"""Workspace presentation rules. A row still has one action, number and revision."""
import hashlib
import json
import re


SETTING = "todo.groups"
SOURCES = {
    "prs": "Мои открытые PR",
    "tasks": "Мои задачи",
    "review": "Ждут моего ревью",
    "simple": "Конфликты и упавшие сборки",
    "build": "Нужно запустить сборку",
    "fixes": "Замечания по PR",
    "qa": "Возвраты с QA без открытого PR",
    "ai_review_wait": "Ожидание нейроревью",
    "todo": "Несделанные задачи",
    "demo": "Демо и подготовка",
    "move": "Двигать дальше",
}


def validate(groups):
    if not isinstance(groups, list) or not 1 <= len(groups) <= 20:
        raise ValueError("Нужно от 1 до 20 групп.")
    seen = set()
    result = []
    for group in groups:
        if not isinstance(group, dict) or group.keys() != {"name", "rules"}:
            raise ValueError("Укажите название и правила группы.")
        name, rules = group["name"], group["rules"]
        if (not isinstance(name, str) or not re.fullmatch(r"\w[\w .,:()/+&—–-]{0,59}", name.strip())
                or name.strip().casefold() in seen):
            raise ValueError("Нужны разные названия от 1 до 60 символов. Начните с буквы или цифры.")
        seen.add(name.strip().casefold())
        if not isinstance(rules, list) or not 1 <= len(rules) <= 12:
            raise ValueError("В каждой группе нужно от 1 до 12 правил.")
        normalized = []
        for rule in rules:
            if (not isinstance(rule, dict) or rule.keys() - {"source", "statuses", "prefixes"}
                    or not isinstance(rule.get("source"), str) or rule["source"] not in SOURCES):
                raise ValueError("Выберите источник карточек.")
            entry = {"source": rule["source"]}
            for field in ("statuses", "prefixes"):
                values = rule.get(field, [])
                if (not isinstance(values, list) or len(values) > 40
                        or any(not isinstance(v, str) or not v.strip() or len(v) > 80 or not v.isprintable()
                               or "," in v for v in values)):
                    raise ValueError("Проверьте список статусов и префиксов.")
                if field == "prefixes" and any(not re.fullmatch(r"\w+-?", v.strip()) for v in values):
                    raise ValueError("Укажите префикс без номера задачи.")
                entry[field] = list(dict.fromkeys(v.strip() for v in values))
            normalized.append(entry)
        result.append({"name": name.strip(), "rules": normalized})
    if len(json.dumps(result, ensure_ascii=False).encode()) > 32000:
        raise ValueError("Слишком много условий для одной доски.")
    return result


def read(store, workspace_id):
    value = store.workspace_settings(workspace_id).get(SETTING)
    return validate(json.loads(value)) if value is not None else []


def settings(ws, groups, statuses):
    defaults = [{"name": title, "rules": [{"source": key} for key in keys]} for title, keys in (
        ("Конфликты и сборки", ["simple"]), ("Запустить сборку", ["build"]),
        ("Правки по ревью и QA", ["fixes", "qa"]), ("Ожидает нейроревью", ["ai_review_wait"]),
        ("Демо и подготовка", ["demo"]), ("Двигать дальше", ["move"]),
        ("Несделанные задачи", ["todo"]), ("Ждут моего ревью", ["review"]))]
    return {"groups": groups or validate(defaults), "version": version(ws, groups),
            "sources": SOURCES, "custom": bool(groups), "statuses": sorted(set(statuses))}


def version(ws, groups):
    data = json.dumps([ws.id, ws.slug, ws.created_at, groups], sort_keys=True)
    return hashlib.sha256(data.encode()).hexdigest()


def save(store, ws, payload):
    if not isinstance(payload, dict) or payload.keys() != {"version", "groups"}:
        raise ValueError("Нужны версия и группы этой доски.")
    groups = validate(payload["groups"]) if payload["groups"] is not None else None
    with store.job_write():
        current = store.get_workspace(store.workspace_id)
        if (not current or current.archived or (current.id, current.slug, current.created_at) !=
                (ws.id, ws.slug, ws.created_at) or payload["version"] != version(current, read(store, current.id))):
            raise ValueError("Настройки доски изменились. Откройте редактор заново.")
        if groups is None:
            store.conn.execute("DELETE FROM workspace_settings WHERE workspace_id=? AND key=?", (ws.id, SETTING))
        else:
            store.conn.execute("INSERT INTO workspace_settings(workspace_id,key,value) VALUES(?,?,?) "
                               "ON CONFLICT(workspace_id,key) DO UPDATE SET value=excluded.value",
                               (ws.id, SETTING, json.dumps(groups, ensure_ascii=False)))
    return {"ok": True}


def sections(groups, item):
    sources = {item.group}
    if item.group in ("simple", "build", "fixes", "ai_review_wait", "move", "prs") and item.pr:
        sources.add("prs")
    elif item.group == "fixes":
        sources = {"qa", "tasks"}
    elif item.group in ("todo", "demo", "tasks"):
        sources.add("tasks")
    prefix = item.issue_key.partition("#" if "#" in item.issue_key else "-")[0].casefold()
    status = item.status.casefold()
    return [group["name"] for group in groups if any(
        rule["source"] in sources
        and (not rule["statuses"] or any(status == s.casefold() for s in rule["statuses"]))
        and (not rule["prefixes"] or any(prefix == p.rstrip("-").casefold() for p in rule["prefixes"]))
        for rule in group["rules"])]
