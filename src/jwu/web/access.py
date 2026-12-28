"""Workspace-scoped approvals and Git policy levels."""

import hashlib
import hmac
import json
import time
from dataclasses import asdict
from datetime import datetime, timedelta, timezone

from ..core import gitpolicy as git
from ..core import gitgrant
from ..core import ssh, sshops
from .safe import text

CHANNEL = "dashboard"
SSH_REASON = "Для SSH нет политики каналов. Подтвердите запрос в терминале через jwu ssh grant."


def _scope(store, ws):
    current = store.get_workspace(ws.id)
    if (not current or current.archived or ws.archived or current.slug != ws.slug
            or current.created_at != ws.created_at
            or store.workspace_id != ws.id):
        raise ValueError("Воркспейс недоступен.")


def _ticket(session, snapshot):
    return hmac.new(str(session).encode(), f"dashboard:git:{snapshot}".encode(), hashlib.sha256).hexdigest()


def _git_request(store, row, config, session):
    row = git.grant_record(store, row)
    state = git.grant_status(store, row["id"])
    deadline = datetime.fromisoformat(row["created_at"]) + timedelta(seconds=config.request_ttl)
    try:
        decision = git.grant_decision(row, config)
        rule = f"{decision.rule}: {decision.level}"
        reason = git.dashboard_block(row, config)
    except git.PolicyError:
        # A legacy direct grant could contain an unknown operation.
        rule = ""
        reason = "Не удалось проверить операцию Git. Решение недоступно."
    if CHANNEL not in config.grant_via:
        reason += " Каналы Git: " + ", ".join(v for v in config.grant_via if v in git.GRANT_VIA) + "."
    title = f'{row["op"]} · {row["remote"]} · {row["branch"]}'
    detail = text(row["detail"], 4096)
    server = row.get("server", "")
    if not reason and (text(title, 1600) != title or detail != row["detail"]
                       or text(rule) != rule or text(server) != server or any(
            text(row[k]) != row[k] for k in ("op", "remote", "branch", "head_sha"))):
        reason = "Нельзя подтвердить запрос с неполным превью."
    exact = git._exact_grant(row["op"], row["detail"])
    binding = "HEAD, детали и работа" if exact else (
        "HEAD" if config.grant_bind == "head" and row["head_sha"] else "Без привязки к HEAD")
    if row.get("where") and not exact:
        binding += ", детали"
    return {
        "kind": "git", "id": row["id"], "status": state["status"],
        "decision": state["decision"], "result": state.get("result"),
        "via": text(row["via"]), "created": row["created_at"],
        "until": deadline.isoformat() if row["status"] == "requested" else row["expires_at"],
        "title": text(title, 1600), "binding": binding, "ttl": config.grant_ttl,
        "op": text(row["op"]), "remote": text(row["remote"]), "branch": text(row["branch"]),
        "detail": detail, "head": text(row["head_sha"]), "job": row["job_id"],
        "where": row.get("where", ""), "server": text(server),
        "rule": text(rule), "reason": reason,
        "snapshot": _ticket(session, git.grant_snapshot(row, config))
        if session and not reason and state["status"] == "pending" else None,
    }


def _ssh_request(row, now):
    status = sshops._grant_state(row, now)
    return {
        "kind": "ssh", "id": row["id"], "title": text(row["description"]),
        "created": datetime.fromtimestamp(row["expires_at"] - sshops.GRANT_REQUEST_TTL, timezone.utc).isoformat()
        if status == "requested" else None,
        "status": "pending" if status == "requested" else status,
        "decision": {"used": "granted", "granted": "granted", "denied": "denied"}.get(row["status"]),
        "until": datetime.fromtimestamp(row["expires_at"], timezone.utc).isoformat(),
        "reason": SSH_REASON,
    }


def _preview(ws, config, op, session):
    if not session or op not in git.DEFAULT_OPS or config.ops[op] == "deny":
        return None
    # Only change the workspace fallback. Never add a child operation:
    # that would shadow inherited repository and branch restrictions.
    data = json.dumps([ws.id, ws.slug, asdict(config), op, "deny"], sort_keys=True)
    snapshot = hmac.new(str(session).encode(), data.encode(), hashlib.sha256).hexdigest()
    return {"op": op, "before": config.ops[op], "after": "deny", "snapshot": snapshot}


def _rules(scope, rules):
    return [{
        "scope": text(scope), "name": text(rule.label()), "enabled": rule.enabled,
        "branch": text(", ".join(rule.branch) or "*"), "key": text(", ".join(rule.key) or "*"),
        "where": text(rule.where), "ops": {text(k): text(v) for k, v in rule.ops.items()},
    } for rule in rules]


def _effective(config, item):
    if not item:
        return None
    try:
        target = json.loads(item)
    except ValueError:
        return None
    if (not isinstance(target, dict) or target.keys() != {"branch", "remote", "where", "server"}
            or any(not isinstance(v, str) or text(v) != v for v in target.values())
            or not target["branch"] or target["where"] not in git.WHERE):
        return None
    return {**target, "rows": [
        {"op": op, "title": git.OP_TITLES[op], "level": text(d.level), "source": text(d.rule)}
        for op in git.OPS for d in [git.decide(config, op, **target)]
    ]}


def _editor_token(ws, config, session, purpose="levels"):
    data = json.dumps([purpose, ws.id, ws.created_at, ws.slug, asdict(config)], sort_keys=True)
    return hmac.new(session.encode(), data.encode(), hashlib.sha256).hexdigest()


def _channels(store, ws, config, session, allowed):
    choices = gitgrant.telegram_destinations(store, allowed=allowed)
    selection, raw = gitgrant.telegram_selection(store, ws, config.grant_via, choices)
    return selection, _editor_token(ws, config, session, ["channels", raw, choices]), choices


def view(store, ws, page, item, *, session, writable, editor=False, allowed=None):
    _scope(store, ws)
    config = git.load_existing(store, ws.id)
    if page == "inbox":
        rows = store.conn.execute(
            "SELECT * FROM git_grants WHERE workspace_id=? ORDER BY id DESC", (ws.id,))
        requests = [_git_request(store, row, config, session if writable else None) for row in rows]
        now = int(time.time())
        rows = store.conn.execute(
            "SELECT * FROM ssh_grants WHERE workspace_id=? ORDER BY id DESC", (ws.id,))
        requests.extend(_ssh_request(row, now) for row in rows)
        return {"requests": requests}
    if page not in ("access", "policies"):
        raise ValueError("Неизвестная страница.")
    rules = []
    repos = []
    for repo in config.repos:
        rules.extend(_rules(repo.remote, repo.rules))
        repos.append({"remote": text(repo.remote), "guard": repo.guard,
                      "ops": {text(k): text(v) for k, v in repo.ops.items()}})
    rules.extend(_rules(ws.slug, config.rules))
    settings = store.workspace_settings(ws.id)
    channel_editor = ""
    telegram = None
    if writable and editor and session:
        telegram, channel_editor, _ = _channels(store, ws, config, session, allowed)
    return {
        "effective": _effective(config, item),
        "editor": _editor_token(ws, config, session) if writable and editor and session else "",
        "channelEditor": channel_editor,
        **({"telegram": telegram} if telegram is not None else {}),
        "guard": config.guard, "channels": [text(v) for v in config.grant_via],
        "request_ttl": config.request_ttl, "grant_ttl": config.grant_ttl,
        "bind": text(config.grant_bind), "rules": rules, "repos": repos,
        "operations": [{
            "op": text(op), "title": text(git.OP_TITLES.get(op, op)), "level": text(level),
            "preview": _preview(ws, config, op, session) if writable else None,
        } for op, level in config.ops.items()],
        "ssh": [{"server": text(server.name), **{k: text(v) for k, v in rule.items()}}
                for server in ssh.list_servers(store, ws.id)
                for rule in sshops.describe_rules(store, server, settings)],
    }


def decide(store, ws, payload, *, session):
    _scope(store, ws)
    if not session or not isinstance(payload, dict):
        raise ValueError("Требуется сеанс владельца.")
    if payload.get("kind") == "ssh":
        raise ValueError(SSH_REASON)
    if (payload.keys() != {"kind", "id", "allow", "snapshot"} or payload["kind"] != "git"
            or type(payload["allow"]) is not bool or type(payload["id"]) is not int
            or not 0 < payload["id"] < 2**63 or not isinstance(payload["snapshot"], str)):
        raise ValueError("Некорректное решение.")
    config = git.load_existing(store, ws.id)
    state = git.grant_status(store, payload["id"])
    if state["status"] != "pending":
        raise ValueError("Запрос истёк или уже обработан.")
    row = git._grant_row(store, payload["id"])
    request = _git_request(store, row, config, session)
    snapshot = git.grant_snapshot(row, config)
    if (not request["snapshot"] or request["snapshot"] != _ticket(session, snapshot)
            or not hmac.compare_digest(payload["snapshot"].encode(), request["snapshot"].encode())):
        raise ValueError(request["reason"] or "Запрос изменился.")
    answer = git.answer_grant(store, row["id"], allow=payload["allow"], via=CHANNEL,
                              expected_snapshot=snapshot, check_route=lambda: _scope(store, ws))
    return {"ok": True, "status": answer["status"]}


def policy(store, ws, payload, *, session, editor=False, allowed=None):
    if editor and session and isinstance(payload, dict) and "target" in payload:
        if payload["target"] == "channels":
            fields = {"target", "before", "after", "snapshot"}
            if (payload.keys() not in (fields, fields | {"telegramTarget"})
                    or not isinstance(payload["snapshot"], str)):
                raise ValueError("Нужен точный выбор каналов.")
            with store.job_write():
                _scope(store, ws)
                config = git.load_existing(store, ws.id)
                _, token, choices = _channels(store, ws, config, session, allowed)
                if (payload["before"] != config.grant_via
                        or not hmac.compare_digest(payload["snapshot"].encode(), token.encode())):
                    raise ValueError("Политика изменилась. Обновите страницу.")
                after = payload["after"]
                git.validate_channels(after)
                target = payload.get("telegramTarget", None if "telegram" in after else "")
                if target is None and ("telegramTarget" in payload or "telegram" not in config.grant_via):
                    raise ValueError("Обновите панель и выберите получателя Telegram.")
                gitgrant.set_channels_locked(store, ws, config, after, target, choices, source="dashboard")
            return {"ok": True, "channels": config.grant_via}
        if (payload.keys() != {"target", "op", "before", "after", "snapshot"}
                or not all(isinstance(v, str) for v in payload.values())):
            raise ValueError("Некорректный запрос редактора")
        with store.job_write():
            _scope(store, ws)
            config = git.load_existing(store, ws.id)
            if not hmac.compare_digest(payload["snapshot"].encode(), _editor_token(ws, config, session).encode()):
                raise ValueError("Правила изменились. Обновите страницу.")
            # Match the order in view(), including repeated names and unsaved defaults.
            rules = [rule for repo in config.repos for rule in repo.rules] + config.rules
            targets = {"workspace": config, **{f"rule:{i}": rule for i, rule in enumerate(rules)},
                       **{f"repo:{i}": repo for i, repo in enumerate(config.repos)}}
            target = targets.get(payload["target"])
            op = payload["op"]
            if target is None or target.ops.get(op) != payload["before"] or payload["after"] not in git.LEVELS:
                raise ValueError("Проверьте операцию и её уровень")
            git.edit_level_locked(store, config, target, op, payload["after"])
        return {"ok": True, "op": op, "level": payload["after"]}
    if (not session or not isinstance(payload, dict)
            or payload.keys() != {"op", "before", "after", "snapshot"}
            or not all(isinstance(v, str) for v in payload.values())):
        raise ValueError("Требуется точное превью запрета.")
    with store.job_write():
        _scope(store, ws)
        config = git.load_existing(store, ws.id)
        op = payload["op"]
        if payload != _preview(ws, config, op, session):
            raise ValueError("Превью недействительно. Обновите политику.")
        git.deny_fallback_locked(store, config, op)
    return {"ok": True, "op": op, "level": "deny"}
