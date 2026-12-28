"""Read the allowed workspaces' approvals in a single Dashboard snapshot."""
import hashlib
import hmac
import json
from datetime import datetime, timezone

from ..core import gitpolicy
from . import access
from .safe import text


def _status(store, ws, now, version):
    """Detect inserts, decisions, consumption and expiry without rendering history."""
    policy = gitpolicy.load_existing(store, ws.id)
    version.update(gitpolicy.to_toml(policy).encode())
    pending = 0
    for kind, created_at in (("git", "created_at"), ("ssh", "NULL")):
        changes = store.conn.execute(
            f"SELECT id,status,{created_at},expires_at FROM {kind}_grants "
            "WHERE workspace_id=? AND status IN ('requested','granted') ORDER BY id",
            (ws.id,))
        for number, status, created, expires in changes:
            if kind == "ssh":
                expired = expires <= now.timestamp()
            elif status == "requested":
                expired = (now - datetime.fromisoformat(created)).total_seconds() >= policy.request_ttl
            else:
                expired = expires <= now.isoformat(timespec="seconds")
            pending += int(status == "requested" and not expired)
            version.update(f"{kind}:{number}:{status}:{int(expired)};".encode())
        counts = store.conn.execute(
            f"SELECT status,count(*),max(id) FROM {kind}_grants "
            "WHERE workspace_id=? GROUP BY status ORDER BY status", (ws.id,))
        version.update(json.dumps([tuple(row) for row in counts]).encode())
    # A result can arrive after consumption, independently of the decision.
    result = store.conn.execute(
        "SELECT max(id) FROM git_audit WHERE workspace_id=? AND decision LIKE 'result:%'",
        (ws.id,)).fetchone()[0]
    version.update(f"result:{result};".encode())
    return pending


def view(store, spaces, owner, writable, *, summary):
    # A restart invalidates all outstanding tickets; include service identity
    # in the change indicator without exposing ticket data in the status API.
    version = hmac.new(owner.encode(), b"dashboard:inbox:v1", hashlib.sha256)
    now = datetime.now(timezone.utc)
    rows, names = [], []
    total = 0
    for ws in spaces:
        store.use_workspace(ws.id)
        name = text(ws.name or ws.slug)
        version.update(json.dumps([ws.id, ws.slug, name, ws.created_at, writable]).encode())
        count = _status(store, ws, now, version)
        total += count
        if summary:
            continue
        unread = store.conn.execute(
            "SELECT count(*) FROM mentions WHERE workspace_id=? AND archived=0 AND seen=0",
            (ws.id,)).fetchone()[0]
        names.append(dict(slug=ws.slug, name=name, pending=count, unread=unread))
        data = access.view(store, ws, "inbox", "", session=owner, writable=writable)
        rows.extend(dict(row, ws=ws.slug, workspaceName=name) for row in data["requests"])
    result = {"pending": total, "version": version.hexdigest()}
    if not summary:
        rows.sort(key=lambda r: (r.get("created") or r.get("until") or "", r["id"]), reverse=True)
        result.update(spaces=names, requests=rows)
    return result
