"""Read only the state or final public answer of a chat launched by this session."""

import json
import os
import re
import subprocess
import sys
from urllib.parse import urlencode


def get(path):
    result = subprocess.run(
        ["opencode", "api", "get", "/api/session" + path],
        capture_output=True, timeout=20, check=True,
    )
    return json.loads(result.stdout)["data"]


def related(sid, owner):
    first = get(f"/{sid}/message?type=user&order=asc&limit=1")
    return bool(first and first[0].get("metadata", {}).get("sessionOrigin", {}).get("sessionID") == owner)


def state(item):
    sid = item["id"]
    last = get(f"/{sid}/message?order=desc&limit=1")
    status = "unknown"
    if last and last[0]["type"] == "idle":
        status = last[0]["outcome"]
    elif get(f"/{sid}/permission"):
        status = "permission pending"
    elif get(f"/{sid}/form"):
        status = "answer pending"
    elif last and last[0]["type"] in ("user", "assistant", "skill", "synthetic"):
        status = "turn not yet confirmed complete"
    return dict(sessionID=sid, title=item["title"], directory=item["location"]["directory"], lastTurn=status)


def main():
    owner = os.environ.get("OPENCODE_SESSION_ID")
    if not owner:
        raise SystemExit("Run within the originating OpenCode session")
    if sys.argv[1:] == ["list"]:
        directory = os.getcwd()
        items = get("?" + urlencode(dict(directory=directory, search="Jwu", limit=40)))
        return [
            state(item) for item in items
            if not item.get("parentID") and item["id"] != owner
            and item["title"].startswith("Jwu · ") and item["location"]["directory"] == directory
            and related(item["id"], owner)
        ]
    if (len(sys.argv) != 3 or sys.argv[1] not in ("status", "result")
            or not re.fullmatch(r"ses_[a-zA-Z0-9]+", sys.argv[2])):
        raise SystemExit("Expected list, status ses_ID or result ses_ID")
    sid = sys.argv[2]
    item = get("/" + sid)
    if item["id"] != sid or sid == owner or item.get("parentID") or not related(sid, owner):
        raise SystemExit("Not an independent session launched by this chat")
    result = state(item)
    if sys.argv[1] == "result" and result["lastTurn"] == "succeeded":
        messages = get(f"/{sid}/message?order=desc&limit=12")
        if not messages or messages[0]["type"] != "idle" or messages[0].get("outcome") != "succeeded":
            raise SystemExit("Cannot confirm successful completion of the latest turn")
        for msg in messages[1:]:
            if msg["type"] in ("idle", "user"):
                break
            if msg["type"] == "assistant":
                text = "\n".join(p["text"] for p in msg["content"] if p["type"] == "text")
                if text:
                    result["answer"] = text[:6000]
                    result["truncated"] = len(text) > 6000
                    break
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(main(), ensure_ascii=False))
    except (subprocess.SubprocessError, KeyError, ValueError, TypeError, AttributeError, OSError):
        raise SystemExit("Cannot confirm session state via OpenCode API") from None
