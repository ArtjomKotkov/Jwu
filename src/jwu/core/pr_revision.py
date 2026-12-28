"""Check the reviewed revision just before publication. Never follow a moving GitHub HEAD."""

import re

from .github import GitHubClient, GitHubError


def checked_head(client, project, repo, pr_id, expected=None):
    if expected is not None and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", expected):
        raise ValueError("Нужен полный expected_head согласованной ревизии PR")
    if not project or not repo or pr_id <= 0:
        raise ValueError("Укажите точный PR и репозиторий")
    if isinstance(client, GitHubClient):
        raw = client._get(f"/repos/{project}/{repo}/pulls/{pr_id}")
        target = (raw.get("base") or {}).get("repo") or {}
        owner = (target.get("owner") or {}).get("login")
        name = target.get("name")
        number = raw.get("number")
        head = (raw.get("head") or {}).get("sha")
    else:
        raw = client.pr_raw(project, repo, pr_id)
        target = (raw.get("toRef") or {}).get("repository") or {}
        owner = (target.get("project") or {}).get("key")
        name = target.get("slug")
        number = raw.get("id")
        head = (raw.get("fromRef") or {}).get("latestCommit")
    if (number != pr_id or raw.get("state") not in ("OPEN", "open")
            or (owner or "").casefold() != project.casefold() or (name or "").casefold() != repo.casefold()
            or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head or "")
            or (expected is not None and head != expected)):
        raise ValueError("PR закрыт, изменился HEAD или не подтверждён репозиторий. Повторите проверку и согласование.")
    return head


def github_review(client, project, repo, pr_id, status, body, head):
    event = {"APPROVED": "APPROVE", "NEEDS_WORK": "REQUEST_CHANGES"}.get(status)
    if not event or (event == "REQUEST_CHANGES" and not body.strip()):
        raise GitHubError("GitHub принимает APPROVED или NEEDS_WORK с текстом")
    payload = {"event": event, "commit_id": head}
    if body.strip():
        payload["body"] = body
    return client._post(f"/repos/{project}/{repo}/pulls/{pr_id}/reviews", payload)


def github_inline(client, project, repo, pr_id, text, path, line, file_type, head):
    return client._post(f"/repos/{project}/{repo}/pulls/{pr_id}/comments", {
        "body": text, "commit_id": head, "path": path, "line": int(line),
        "side": "LEFT" if file_type == "FROM" else "RIGHT",
    })
