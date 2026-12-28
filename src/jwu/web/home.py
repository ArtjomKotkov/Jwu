"""Local summaries. Only an explicit sync may contact providers."""
import shutil
import re
from urllib.parse import quote

from .. import __version__
from ..addon_api import WorkspaceState
from ..core import addons, ssh, syncstate
from .safe import text, url


def _space(store, ws):
    health = syncstate.read(store, ws.id)
    return dict(slug=ws.slug, name=text(ws.name or ws.slug), provider=text(ws.provider_label), providerKey=ws.provider,
                syncable=ws.provider in ("github", "jira"), version=ws.updated_at,
                success=text(health.get("success")), attempt=text(health.get("attempt")),
                failed=[text(x) for x in health.get("failed", [])],
                telegram=bool(store.workspace_settings(ws.id).get("telegram.chat_id")))


def _disk(store):
    disk = shutil.disk_usage(store.path)
    return dict(database=store.db_size(), free=disk.free, total=disk.total, last_pass=text(syncstate.last_pass(store)))


def summary(store, workspaces):
    from . import health, resources
    return dict(spaces=[dict(_space(store, ws), usage=resources.summary(store, ws, paths=True))
                        for ws in workspaces], health=health.summary(store, workspaces), **_disk(store))


def _sources(store, ws):
    settings = store.workspace_settings(ws.id)
    result = []
    def add(kind, provider, name, base, parts, role):
        if not name:
            return
        root = url(settings.get(base, "").rstrip("/"))
        href = ""
        if root and all(part not in ("", ".", "..") and not re.search(r"[/\\\s]", part) for part in parts):
            href = url(root + "/" + "/".join(quote(part, safe="~") for part in parts))
        result.append(dict(kind=kind, provider=provider, name=text(name), href=href, role=role))
    if ws.github_enabled:
        owner = settings.get("github.owner", "").strip()
        repos = [r.strip() for r in settings.get("github.repos", "").split(",") if r.strip()]
        for repo in dict.fromkeys(repos):
            name = repo if "/" in repo or not owner else f"{owner}/{repo}"
            add("github", "GitHub", name, "github.web_url", name.split("/"), "Репозиторий")
        if owner and not repos:
            add("github", "GitHub", owner, "github.web_url", [owner], "Все репозитории")
    elif ws.jira_enabled:
        project = settings.get("jira.project")
        add("jira", "Jira", project, "jira.base_url", ["browse", project], "Задачи")
        if settings.get("support.base_url"):
            support = settings.get("support.project")
            add("jira", "Jira Support", support, "support.base_url", ["browse", support], "Поддержка")
        if ws.bitbucket_enabled:
            project, repo = settings.get("bitbucket.project"), settings.get("bitbucket.repo")
            if project and repo:
                add("bitbucket", "Bitbucket", f"{project}/{repo}", "bitbucket.base_url",
                    ["projects", project, "repos", repo, "browse"], "Репозиторий по умолчанию")
    return result


def _server(server, writable):
    result = dict(name=text(server.name), policy=text(server.policy))
    if writable:
        # Show only configured path metadata. Never read a key, agent or credential.
        key = server.private_key or ""
        result.update(host=text(server.host), username=text(server.username), port=server.port,
                      transport=text(server.transport), tag=text(server.tag),
                      description=text(server.description), agent=bool(server.agent),
                      keyPath=text(key) if re.fullmatch(r"(?:/|~/)[^\r\n\x00]+", key) else "")
    return result


def view(store, ws, page, item, *, session, writable):
    data = _space(store, ws)
    if page == "index":
        path = next((p for p in ws.paths if str(p.id) == item), None)
        if not path:
            raise PermissionError
        provider = addons.get("graphify")
        if not provider or not provider.has("query_graph"):
            return {"state": "Отключено" if provider else "Поставщик не установлен"}
        result = provider.module.query_graph(WorkspaceState(store), path.path, mode="status")
        if result.get("fallback"):
            return {"state": "Статус недоступен"}
        return {"state": "Актуально" if result["current"] else "Устарело" if result["bytes"] else "Нет индекса",
                "files": result.get("files")}
    if page == "resources":
        from . import resources
        data.update(resources.snapshot(store, ws))
    elif page == "rules":
        data["rules"] = [dict(title=text(r.title), body=text(r.text, 8000), tag=text(r.tag), scope=r.scope)
                         for r in store.list_rules(include_global=True)]
    elif page == "system":
        from . import resources
        data.update(jwuVersion=__version__, usage=resources.summary(store, ws, paths=True), **_disk(store))
        data["sections"] = [dict(name=text(k), success=text(v.get("success")), ok=v.get("ok") is True)
                            for k, v in syncstate.read(store, ws.id).get("sections", {}).items()]
        data["runs"] = [text(r[0]) for r in store.conn.execute(
            "SELECT started_at FROM sync_runs WHERE workspace_id=? ORDER BY id DESC LIMIT 3", (ws.id,))]
    else:
        from . import health, indexing
        data["telegramActivity"] = health.summary(store, [ws])["telegram"]
        indexes = indexing.snapshot(store, ws)
        rules = store.list_rules(include_global=True)
        data["sharedRules"] = sum(r.scope == "global" for r in rules)
        data["localRules"] = len(rules) - data["sharedRules"]
        data["sources"] = _sources(store, ws)
        data["paths"] = [dict(id=p.id, path=text(p.path), tags=[text(t) for t in p.tags],
                              index=indexes[p.path]) for p in ws.paths]
        data["servers"] = [_server(s, writable) for s in ssh.list_servers(store, ws.id)]
    return data


def sync(store, ws, payload, *, session):
    from ..core import todo
    from ..core.service import Service

    if (ws.provider not in ("github", "jira") or payload != {"confirm": ws.slug, "version": ws.updated_at}):
        raise PermissionError
    with Service.for_workspace(ws, db_path=store.path) as service:
        service.defer_notifications = True
        result = service.sync()
        failed = [text(k) for k in result.failed_sections]
        if not failed and todo.refresh_dirty(store, service)["failed"]:
            failed.append("изменённые пункты доски")
        return {"failed": failed}
