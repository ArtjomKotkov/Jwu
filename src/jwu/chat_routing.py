"""Client-side routing contract. Only the client can check access and confirm delivery."""

import httpx


def route_once(origin, *, client, server, current, lookup, resolve, send, forwarded=False):
    """lookup returns exact matches on this server; send returns the acknowledged chat ID.

    Only 'local' permits following local rules. Never retry 'unconfirmed' automatically.
    """
    scope = origin.get("workspace"), origin.get("component_path")
    if not all(scope) or not current or not origin.get("directory"):
        return "stop"
    target = origin.get("chat_target")
    if target is None and not forwarded:
        return "local"
    if not isinstance(target, dict) or not client or not server:
        return "stop"
    if (target.get("client"), target.get("server")) != (client, server):
        return "stop"
    destination = target.get("session_id")
    if not isinstance(destination, str) or not destination or (forwarded and destination != current):
        return "stop"
    try:
        matches = lookup(destination)
        if not matches or len(matches) != 1:
            return "stop"
        chat = matches[0]
        if (not isinstance(chat, dict) or chat.get("session_id") != destination or chat.get("archived") is not False
                or "parent_id" not in chat or chat["parent_id"] is not None
                or chat.get("permitted") is not True or not chat.get("directory")):
            return "stop"
        for path in (chat["directory"], origin["directory"]):
            actual = resolve(path)
            if not isinstance(actual, dict) or actual.get("chat_target") != target:
                return "stop"
            if (actual.get("workspace"), actual.get("component_path")) != scope:
                return "stop"
    except (OSError, KeyError, httpx.HTTPError):
        return "stop"
    if destination == current:
        return "local"
    try:
        return "delivered" if send(destination) == destination else "unconfirmed"
    except (OSError, httpx.HTTPError):
        return "unconfirmed"
