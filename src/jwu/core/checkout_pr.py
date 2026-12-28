"""Read-only evidence required before moving a completed job's checkout."""
import json
import re
from datetime import datetime, timezone
from urllib.parse import urlsplit

from . import syncstate, todo
from .models import PR
from .store import JobWorktreeConflict


def origin_slug(address, server, provider):
    """Require the configured host, transport and repository before trusting a checkout."""
    if not address.isprintable() or re.search(r"[\s\\?#]", address):
        return ""
    if "://" not in address and re.fullmatch(r"(?:[^/@:]+@)?[^/@:]+:[^:]+", address):
        address = "ssh://" + address.replace(":", "/", 1)
    url = urlsplit(address)
    if url.hostname != server.hostname or url.password is not None:
        return ""
    path = url.path.removesuffix("/").removesuffix(".git")
    if url.scheme == "https":
        prefix = server.path.rstrip("/") + "/"
        if url.port == 0 or (url.port or 443) != (server.port or 443) or not path.startswith(prefix):
            return ""
        path = path[len(prefix):]
        if provider == "jira":
            path = path.removeprefix("scm/")
    elif url.scheme == "ssh":
        ports = (None, 22, 7999) if provider == "jira" else (None, 22)
        if url.port not in ports:
            return ""
        path = path.removeprefix("/")
    else:
        return ""
    parts = path.split("/")
    if len(parts) != 2 or any(not p or p in (".", "..") or ":" in p for p in parts):
        return ""
    return path.lower()


def _matches(store, link, remote, pr):
    ws = store.get_workspace(store.workspace_id)
    settings = store.workspace_settings(ws.id)
    github = ws.provider == "github"
    base = ((settings.get("github.web_url") or "https://github.com") if github else
            settings.get("bitbucket.base_url", "")).rstrip("/")
    host = urlsplit(base)
    if not host.hostname or host.scheme not in {"https", "http"} or host.username or host.query or host.fragment:
        return False
    project, repo = link.project, link.repo
    if github:
        # GitHub's base repository alone is insufficient for a fork.
        if (pr.get("source_project"), pr.get("source_repository")) != (project, repo):
            return False
        urls = {f"{base}/{project}/{repo}/pull/{link.pr_id}"}
    else:
        url = f"{base}/projects/{project}/repos/{repo}/pull-requests/{link.pr_id}"
        urls = {url, url + "/overview"}
    return (origin_slug(remote, host, ws.provider) == f"{project}/{repo}".lower()
            and pr.get("url") in urls)


def require_current(store, job, old, remote, branch, head):
    if set(syncstate.read(store, store.workspace_id).get("failed", [])) & {"configuration", "sync", "prs:mine"}:
        raise JobWorktreeConflict("Есть несверенные изменения. Обновите список PR.")
    pending = json.loads(store.get_workspace_meta(todo.DIRTY_META) or "[]")
    section = "prs:mine"
    run = store.conn.execute(
        "SELECT id, started_at, counts FROM sync_runs WHERE workspace_id=? "
        "AND EXISTS (SELECT 1 FROM json_each(views) WHERE value=?) ORDER BY id DESC LIMIT 1",
        (store.workspace_id, section)).fetchone()
    if not run or section not in json.loads(run["counts"] or "{}"):
        raise JobWorktreeConflict("Нужна успешная синхронизация собственных PR.")
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(run["started_at"])).total_seconds()
    if not 0 <= age <= todo.STALE_MINUTES * 60:
        raise JobWorktreeConflict("Список собственных PR устарел.")
    members = store._pr_members_in_run(run["id"], "mine")
    matches = []
    for link in job.prs:
        ref = link.project, link.repo, link.pr_id
        if not all(ref) or ref not in members:
            continue
        row = store.conn.execute(
            "SELECT fields FROM pr_snapshots WHERE workspace_id=? AND project=? AND repo=? AND pr_id=? "
            "ORDER BY sync_run_id DESC, id DESC LIMIT 1", (store.workspace_id, *ref)).fetchone()
        if not row:
            continue
        pr = json.loads(row[0])
        if (pr.get("state") == "OPEN" and pr.get("source_branch") == branch and pr.get("latest_commit") == head
                and (pr.get("project"), pr.get("repository"), pr.get("id")) == ref
                and _matches(store, link, remote, pr)):
            model = PR.model_validate(pr)
            key = todo._pr_ref(model)
            try:
                reason = todo.pending_reason(job.task_key, [key], {key:model}, pending)
            except (TypeError, KeyError, AttributeError) as exc:
                raise JobWorktreeConflict("Не удалось проверить очередь синхронизации.") from exc
            if reason:
                raise JobWorktreeConflict(reason)
            matches.append(link)
    if len(matches) != 1 or matches[0] not in old.prs:
        raise JobWorktreeConflict("Нужен один общий открытый PR с подтверждённым источником, веткой и HEAD.")
