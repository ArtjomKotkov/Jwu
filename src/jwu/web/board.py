"""Dashboard projections of local snapshots and the core todo selection."""

from collections import defaultdict
import base64
from urllib.parse import quote, urlsplit, parse_qs
from hashlib import sha256
import json
import re

from ..core import gitpolicy, jobspace, todo
from ..core.models import task_url
from ..core.service import _read_identity
from .safe import comment, text, url

MANUAL = "dashboard:manual"


def _checks(pr, ai_key):
    """Use the workspace's review key, just like the board selector."""
    ai = None
    ci = []
    for check in pr.builds:
        if ai_key and check.key.casefold() == ai_key:
            if ai is None or check.date_added > ai.date_added:
                ai = check
        elif check.kind != "other":
            ci.append(check)

    def row(check):
        return dict(name=text(check.name or check.key), state=text(check.state.upper()),
                    description=text(check.description), url=url(check.url))

    return dict(ci=[row(b) for b in ci], ai=row(ai) if ai else None,
                warning=text(pr.ci_warning), queued=pr.build_queued,
                tests=text(pr.autotests.summary()) if pr.autotests else "")


def _pr(pr, ai_key):
    reviewers = [
        dict(name=text(r.display_name or r.name),
             status=text(r.status or ("APPROVED" if r.approved else "")))
        for r in pr.reviewers
        if not ai_key or ai_key not in (r.name.casefold(), r.display_name.casefold())
    ]
    return dict(id=text(todo._pr_ref(pr)), title=text(pr.title), status=text(pr.state), unresolved=pr.tasks_open,
                author=text(pr.author), source=text(pr.source_branch), target=text(pr.target_branch),
                head=text(pr.latest_commit), conflicted=pr.conflicted, reviewers=reviewers,
                url=url(pr.url), task=text(todo._issue_key(pr)), **_checks(pr, ai_key))


def _load(store, ws, session):
    wid = store.workspace_id
    current = store.get_workspace(wid)
    if not current or current.archived or current.slug != ws.slug:
        raise ValueError("Сменился воркспейс")
    login = _read_identity(store).get("user", "")
    board = todo.build(store, wid, login, remember=False, session=session)
    return login, board, todo.dirty(store)


def _launch_paths(ws, prs):
    """Only suggest registered repository roots whose origin matches the PR host and slug."""
    matches = defaultdict(list)
    for component in ws.paths:
        path = component.path
        if text(path) != path:
            continue
        code, root = gitpolicy._run(["git", "-C", path, "rev-parse", "--show-toplevel"])
        if code or root.strip() != path:
            continue
        code, remote = gitpolicy._run(["git", "-C", path, "remote", "get-url", "--all", "origin"])
        if code or len(remote.splitlines()) != 1:
            continue
        try:
            host = gitpolicy.remote_server(remote.strip())
            slug = gitpolicy.remote_slug(remote)
            for ref, pr in prs.items():
                if host and slug == ref.rsplit("#", 1)[0].lower() and urlsplit(pr.url or "").hostname == host:
                    matches[ref].append(path)
        except ValueError:
            continue
    return dict(matches)


def _launch_disk(store):
    root = jobspace.jobs_dir(store, store.workspace_id)
    if not root:
        return None
    try:
        report = jobspace.check_space(store, store.workspace_id, str(root.resolve()), with_docker=False)
    except (OSError, RuntimeError):
        return None
    return dict(path=text(report.path), free=report.free_gb, soft=report.min_free_gb,
                hard=report.hard_min_free_gb, ok=report.ok, hardOk=report.hard_ok)


def _index_jobs(store):
    index = defaultdict(dict)
    for job in store.job_briefs():
        refs = [f"{p['project']}/{p['repo']}#{p['pr_id']}" for p in job["prs"]]
        for key in [job["task_key"], *refs]:
            if key:
                index[key][job["id"]] = dict(id=str(job["id"]), status=text(job["status"]),
                                             title=text(job["title"]))
    return index


def _related(index, key, refs):
    jobs = index[key].copy()
    for ref in refs:
        jobs.update(index[ref])
    return list(jobs.values())


def _preview(ws, board, row, mine, jobs, prs):
    if (row.taken or row.group not in todo.GROUPS or row.group in ("close", "ai_review_wait")
            or any(j["status"] not in ("done", "cancelled") for j in jobs)):
        return None
    refs = todo.attachments(row, mine, board.owner)
    goal = todo._goal(row)
    if any(text(s) != s for s in [ws.slug, row.key, row.issue_key, goal, *refs]):
        return None
    if any(ref not in prs for ref in refs):
        return None
    heads = [[ref, prs[ref].latest_commit, prs[ref].source_branch, prs[ref].target_branch]
             for ref in refs]
    return dict(workspace=ws.slug, key=row.key, task=row.issue_key, title=text(row.title),
                group=row.group, revision=row.revision, synced=text(board.synced_at),
                goal=goal, prs=refs, history=[j["id"] for j in jobs],
                heads=sha256(json.dumps(heads).encode()).hexdigest())


def view(store, ws, page, item, *, session, writable):
    _, board, dirty = _load(store, ws, session)
    external = ws.provider != "local"
    result = dict(stale=external and board.stale,
                  pendingRefresh=external and bool(dirty) and not (board.stale or board.syncing_since),
                  synced=text(board.synced_at))
    issues = {i.key: i for i in store.latest_issues()}
    prs = {todo._pr_ref(p): p for p in store.latest_prs()}
    mine = store.latest_prs("mine")
    if writable and session == MANUAL and page in ("task", "tasks"):
        result.update(launchDisk=_launch_disk(store), launchRepos=_launch_paths(ws, prs) if prs else {})
    jobs = _index_jobs(store)
    ai_key = store.workspace_settings(store.workspace_id).get(todo.AI_REVIEW_KEY_SETTING, "").strip().casefold()
    by_task = defaultdict(list)
    for ref, pr in prs.items():
        if key := todo._issue_key(pr):
            by_task[key].append(ref)

    if page == "pr" and item in prs:
        pr = prs[item]
        return dict(**result, pr=_pr(pr, ai_key), details=writable and ws.prs_enabled and bool(pr.latest_commit),
                    linkedTasks=[key for key in todo.KEY_RE.findall(pr.title) if key in issues],
                    description=text(pr.description, 8000),
                    jobs=_related(jobs, todo._issue_key(pr), [item]))

    def card(row):
        key = row.issue_key
        issue = issues.get(key)
        refs = todo.attachments(row, mine, board.owner)
        related = _related(jobs, key, refs)
        blocked = todo.refresh_reason(board, row, refs, prs, dirty, point=bool(board.syncing_since), preview=True)
        preview = _preview(ws, board, row, mine, related, prs) if writable and session and not blocked else None
        return dict(key=text(row.key), task=text(key), title=text(row.title),
                    status=text(row.status or (issue.status if issue else "")),
                    priority=text(row.priority or (issue.priority if issue else "")),
                    assignee=text(issue.assignee) if issue else "",
                    problems=["Есть упоминание" if row.group == "reply" or p.startswith("↩ ") else text(p)
                              for p in row.problems if not p.startswith("needs work:")
                              and not (refs and p in (todo.BUILD_RED, "тесты не запускали"))
                              and not (p == "конфликт" and any(prs[r].conflicted for r in refs if r in prs))], jobs=related,
                    prs=[_pr(prs[r], ai_key) for r in refs if r in prs], preview=preview,
                    group=text(row.group), sections=row.sections,
                    section=row.sections[0] if row.sections else text(todo.GROUP_TITLES.get(row.group, row.group)))

    if page == "tasks" and not item:
        if writable:
            from ..core import board_groups
            result["groupSettings"] = board_groups.settings(ws, board.layout,
                                                            (text(i.status) for i in issues.values() if i.status))
        return dict(**result, sections=[g["name"] for g in board.layout], cards=[card(row) for row in board.items
                                    if row.group != "close" and (row.issue_key or row.pr)],
                    canFetchPhotos=writable and ws.bitbucket_enabled)
    if page == "task" and item:
        issue = issues.get(item)
        cards = [card(r) for r in board.items if r.group != "close" and r.issue_key == item]
        refs = by_task[item]
        if issue or cards or refs:
            return dict(**result, key=text(item), cards=cards, jobs=_related(jobs, item, refs),
                        canFetchJiraPhotos=bool(writable and ws.jira_enabled and issue and (issue.assignee or issue.reporter)),
                        prs=[_pr(prs[r], ai_key) for r in refs],
                        url=url(task_url(board.task_base, item, board.owner)),
                        title=text(issue.summary) if issue else "",
                        description=text(issue.description, 10000) if issue else "",
                        status=text(issue.status) if issue else "",
                        fields=[[label, text(getattr(issue, field))] for label, field in (
                            ("Исполнитель", "assignee"), ("Автор", "reporter"),
                            ("Приоритет", "priority"), ("Обновлено", "updated"))] if issue else [],
                        comments=[dict(author=text(c.author), date=text(c.created), body=comment(c.body))
                                  for c in issue.comments] if issue else [],
                        links=[dict(key=text(i.key), title=text(i.summary), available=i.key in issues)
                               for i in issue.links] if issue else [],
                        branches=[text(b.name) for b in issue.branches] if issue else [])
    raise ValueError("Карточка отсутствует в снимке")


def _photo(client, address, **options):
    with client.stream("GET", address, headers={"Accept":"image/png,image/jpeg,image/webp"},
                       **{**options, "follow_redirects":False}) as response:
        if response.status_code in (401, 403):
            raise PermissionError
        mime = response.headers.get("content-type","").split(";")[0].lower().strip()
        if response.status_code != 200 or mime not in {"image/png","image/jpeg","image/webp"}:
            return None
        raw = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 262144:
                return None
        # Jira Server can serve PNG bytes with image/jpeg. Never forward arbitrary MIME types.
        if raw.startswith(b"\x89PNG\r\n\x1a\n"):
            actual = "image/png"
        elif raw.startswith(b"\xff\xd8\xff"):
            actual = "image/jpeg"
        elif raw.startswith(b"RIFF") and raw[8:12] == b"WEBP":
            actual = "image/webp"
        else:
            return None
        return f"data:{actual};base64," + base64.b64encode(raw).decode()
    return None


def jira_photos(cfg, key, expected):
    from ..core import config, jira

    base = cfg.jira.base_url.rstrip("/")
    if not url(base) or not re.fullmatch(r"[A-Z][A-Z0-9_]*-\d+", key):
        raise PermissionError
    login = config.jira_login(cfg)
    result = {}
    with jira.JiraClient(base, token="" if login else config.jira_token(cfg), session_login=login,
                         proxy_basic=config.jira_proxy_basic(cfg) if login else None, timeout=6) as client:
        fields = client._get(f"/api/2/issue/{key}", params={"fields":"reporter,assignee"})["fields"]
        for role in ("reporter", "assignee"):
            person = fields.get(role) or {}
            name = expected.get(role)
            if not name or person.get("displayName") != name:
                continue
            address = (person.get("avatarUrls") or {}).get("48x48") or ""
            parts = urlsplit(address)
            if (not address.startswith(base + "/secure/useravatar?") or parts.fragment or
                    parts.path != urlsplit(base).path + "/secure/useravatar" or
                    set(parse_qs(parts.query, keep_blank_values=True)) - {"avatarId","ownerId","size"}):
                continue
            image = _photo(client._client, address)
            if image:
                result[role] = {"name":name, "image":image}
    return result


def avatars(store, ws, payload, *, session):
    """Fetch only profiles of participants in the selected snapshots."""
    from ..core import bitbucket, workspaces

    if set(payload) == {"task"} and ws.jira_enabled:
        key = payload["task"]
        issue = next((i for i in store.latest_issues() if i.key == key), None)
        cfg = workspaces.config_for_workspace(store, ws)
        if not issue or cfg.jira.base_url != store.workspace_settings(ws.id).get("jira.base_url"):
            raise PermissionError
        return {"people":jira_photos(cfg, key, {"assignee":text(issue.assignee), "reporter":text(issue.reporter)})}
    refs = payload.get("prs")
    if (not ws.bitbucket_enabled or not isinstance(refs, list) or not 1 <= len(refs) <= 12
            or not all(isinstance(ref, str) for ref in refs)):
        raise PermissionError
    snapshots = store.latest_prs()
    selected = [p for p in snapshots if todo._pr_ref(p) in refs]
    if len(selected) != len(set(refs)):
        raise PermissionError
    users = defaultdict(set)
    ai = store.workspace_settings(ws.id).get(todo.AI_REVIEW_KEY_SETTING, "").casefold()
    for pr in selected:
        for r in pr.reviewers:
            name = r.display_name or r.name
            if ai and ai in (r.name.casefold(), name.casefold()):
                continue
            users[name].add(r.name)
    cfg = workspaces.config_for_workspace(store, ws)
    endpoint = cfg.bitbucket.base_url
    if not url(endpoint) or endpoint != store.workspace_settings(ws.id).get("bitbucket.base_url"):
        raise PermissionError
    photos = {}
    authors = {p.author for p in selected if p.author}
    for pr in snapshots:
        for r in pr.reviewers:
            if r.display_name in authors or r.display_name in users:
                users[r.display_name].add(r.name)
    with bitbucket.client_from_config(cfg, timeout=4) as client:
        for pr in selected:
            if not pr.author or pr.author in users or not all(
                re.fullmatch(r"[\w~-][\w.~-]{0,127}", part) for part in (pr.project, pr.repository)
            ):
                continue
            try:
                raw = client._get(f"/projects/{pr.project}/repos/{pr.repository}/pull-requests/{pr.id}")
            except bitbucket.BitbucketError:
                continue
            person = (raw.get("author") or {}).get("user") or {}
            if person.get("displayName") == pr.author and person.get("name"):
                users[pr.author].add(person["name"])
        for name, logins in list(users.items())[:12]:
            if len(logins) != 1 or not name or text(name) != name:
                continue
            login, = logins
            if not re.fullmatch(r"[\w@.-]{1,128}", login) or login in (".", ".."):
                continue
            address = client.base_url + "/users/" + quote(login, safe="") + "/avatar.png"
            photo = _photo(client._client, address, params={"s":64}, **client._request_options)
            if photo:
                photos[name] = photo
    return {"photos":photos}


def details(store, ws, payload, *, session):
    """Explicit provider read, pinned to the cached PR and its exact head."""
    from ..core.service import Service

    if not ws.prs_enabled or payload.keys() != {"id", "head", "section"}:
        raise PermissionError
    matches = [p for p in store.latest_prs() if todo._pr_ref(p) == payload["id"]]
    if len(matches) != 1:
        raise ValueError
    pr = matches[0]
    if (not pr.latest_commit or pr.latest_commit != payload["head"] or pr.id <= 0 or
            any(not re.fullmatch(r"[\w~.-]+", s) or s in (".", "..") for s in (pr.project, pr.repository))):
        raise ValueError
    ref = pr.project, pr.repository, pr.id
    with Service.builds_for_workspace(ws, db_path=store.path, read_only=True) as svc:
        if svc.pr_client.latest_commit(*ref) != pr.latest_commit:
            raise ValueError
        if payload["section"] == "commits":
            rows = svc.pr_client.pr_commits(*ref, limit=25)
            result = {"commits": [{k: text(c.get(k)) for k in ("id", "author", "message")} for c in rows]}
        elif payload["section"] == "ci":
            ai = store.workspace_settings(ws.id).get(todo.AI_REVIEW_KEY_SETTING, "").strip().casefold()
            checks = _checks(pr, ai)["ci"]
            chosen = next((b for b in checks if b["state"] == "FAILED" and b["url"]), None)
            if not chosen:
                raise ValueError
            report = svc.build_report(*ref, build_url=chosen["url"])
            if not report or report.sha != pr.latest_commit or not report.details_available:
                raise ValueError
            result = {"name": text(report.name), "ci": text(report.ci),
                      "failures": [[text(f.class_name), text(f.name), text(f.status)] for f in report.failures]}
        else:
            raise ValueError
        if svc.pr_client.latest_commit(*ref) != pr.latest_commit:
            raise ValueError
        return result


def take(store, ws, payload, *, session, launch_directory=None):
    if (not session or not isinstance(payload, dict) or set(payload) != {"confirmed", "preview"}
            or payload["confirmed"] is not True or not isinstance(payload["preview"], dict)):
        raise ValueError("Подтвердите точное превью работы")
    observed = todo.selection_version(store)
    shown_by = MANUAL if launch_directory is not None else session
    if launch_directory is not None:
        from pathlib import Path
        from ..core import workspaces
        if (not isinstance(launch_directory, str) or not launch_directory
                or not any(p.path == launch_directory for p in ws.paths)
                or not Path(launch_directory).is_dir()
                or workspaces.normalize_path(launch_directory) != launch_directory):
            raise PermissionError
        binding = workspaces.workspace_for_path(store, launch_directory, strict=True)
        if not binding or binding[0].id != ws.id:
            raise PermissionError
    preview = payload["preview"]
    batch = "reviews" in preview
    selected = preview["reviews"] if batch else [preview]
    if batch and (launch_directory is None or set(preview) != {"workspace", "reviews"}
                  or preview["workspace"] != ws.slug or not isinstance(selected, list) or not selected):
        raise ValueError("Проверьте очередь ревью")
    login, board, dirty = _load(store, ws, shown_by)
    mine = store.latest_prs("mine")
    index = _index_jobs(store)
    prs = {todo._pr_ref(p): p for p in store.latest_prs()}

    def checked(snapshot, *, worker=False):
        if snapshot.session != (session if worker else shown_by):
            raise ValueError("Сменился источник показа доски")
        rows = defaultdict(list)
        for item in snapshot.items:
            rows[item.key].append(item)
        seen = set()
        common = {section["name"] for section in snapshot.layout}
        for source in selected:
            key = source.get("key") if isinstance(source, dict) else None
            if not isinstance(key, str) or key.casefold() in seen or len(rows[key]) != 1:
                raise ValueError("Обновите доску и проверьте пункт заново")
            seen.add(key.casefold())
            row = rows[key][0]
            refs = todo.attachments(row, mine, snapshot.owner)
            if batch and (row.group != "review" or refs != [key] or snapshot.stale
                          or (worker and row.revision == source["revision"])):
                raise ValueError("Проверьте состав и актуальность очереди ревью")
            if batch and snapshot.layout:
                common.intersection_update(row.sections)
                if not common:
                    raise ValueError("Выберите ревью из одного раздела доски")
            jobs = _related(index, row.issue_key, refs)
            # Only the revision changes when the same selection is shown to the new Build.
            expected = dict(source, revision=row.revision) if worker else source
            if (todo.refresh_reason(snapshot, row, refs, prs, dirty, point=bool(snapshot.syncing_since), preview=True)
                    or expected != _preview(ws, snapshot, row, mine, jobs, prs)):
                raise ValueError("Пункт изменился или уже занят. Обновите доску")
            yield row, refs

    selection = list(checked(board))
    if launch_directory is not None:
        first = selection[0][0]
        result = {"title": f"Очередь ревью · {len(selection)} PR" if batch else
                  text(f"{first.issue_key or first.key} · {todo._goal(first)}", 120)}
        if session != MANUAL:
            own = todo.build(store, ws.id, login, session=session, remember=False)
            bindings = [dict(task=row.issue_key, group=row.group, primary=row.key if row.key in refs else "",
                             related=[key for key in refs if key != row.key], revision=row.revision)
                        for row, refs in checked(own, worker=True)]
            if own.synced_at != board.synced_at:
                raise ValueError("Снимок изменился перед передачей чату")
            result.update({"reviews": bindings} if batch else bindings[0])
        if observed != todo.selection_version(store):
            raise ValueError("Пункт изменился перед передачей чату.")
        return result
    (row, _), = selection
    result = todo.take(store, store.workspace_id, login, keys=[row.key],
                       manual=session == MANUAL, expected_version=observed,
                       revisions=[row.revision], group=row.group, session=session, shown_by=shown_by)
    if not result["taken"]:
        raise ValueError("Снимок изменился. Обновите доску и проверьте владельца")
    return {"job_id": str(result["taken"][0]["job_id"])}
