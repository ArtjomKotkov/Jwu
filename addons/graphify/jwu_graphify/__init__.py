"""Jwu entry point. No graph process at startup."""

import json
import os
import re
import subprocess
from collections import defaultdict, deque
from pathlib import Path

from . import index


def lookup(graph, query, mode, target="", limit=12):
    nodes = graph["nodes"]

    def find(text):
        key = text.strip().casefold().removesuffix("()")
        if not key:
            raise ValueError("missing query")
        exact, partial = [], []
        for i, (label, file, line) in enumerate(nodes):
            name = label.casefold().removesuffix("()")
            if key in (name, file.casefold(), file.casefold() + ":" + name):
                exact.append(i)
            elif key in name or key in file.casefold():
                partial.append(i)
        return exact or partial

    def ref(i):
        label, file, line = nodes[i]
        return f"{file}:{line} {label}"

    starts = find(query)
    matches = [ref(i) for i in starts[:limit]]
    if mode == "search" or not starts:
        return {"matches": matches, "total": len(starts)}
    dest = find(target) if mode == "path" else []
    if len(starts) != 1 or mode == "path" and len(dest) != 1:
        return {
            "matches": matches,
            "targets": [ref(i) for i in dest[:limit]],
            "ambiguous": True,
        }
    adjacent = defaultdict(list)
    for a, b, kind, confidence in graph["edges"]:
        if mode in ("callers", "callees") and kind != "calls":
            continue
        if mode not in ("callers", "impact", "tests"):
            adjacent[a].append((b, kind, confidence, True))
        if mode not in ("callees",):
            adjacent[b].append((a, kind, confidence, False))
        if mode in ("impact", "tests") and kind == "contains":
            adjacent[a].append((b, kind, confidence, True))
    start = starts[0]
    if mode == "tests":
        direct = graph.get("test_refs", {}).get(str(start), [])
        if direct:
            return {
                "matches": matches,
                "paths": [
                    [["test_reference", "INFERRED", f"{file}:{line}"]]
                    for file, line in direct[:limit]
                ],
                "limited": len(direct) > limit,
            }
    queue = deque([(start, [])])
    seen = {start}
    rows = []
    depth = 1 if mode in ("context", "callers", "callees") else 6
    while queue and len(rows) < limit and len(seen) < 5000:
        i, trail = queue.popleft()
        if len(trail) >= depth:
            continue
        for k, kind, confidence, forward in adjacent[i]:
            if depth > 1 and k in seen:
                continue
            seen.add(k)
            step = [kind if forward else "reverse:" + kind, confidence, ref(k)]
            chain = trail + [step]
            if mode == "path" and k == dest[0]:
                return {"matches": matches, "path": chain}
            if mode != "path" and (
                mode != "tests" or index.TEST_FILE.search(nodes[k][1])
            ):
                rows.append(chain)
            if len(rows) >= limit:
                break
            if depth > 1:
                queue.append((k, chain))
    return {
        "matches": matches,
        "paths": rows,
        "limited": bool(queue) or len(rows) >= limit or depth > 1,
    }


def query_graph(
    store, path, query="", mode="context", target="", limit=12, expected_head=""
):
    """Return bounded structural hints, never treat static resolution as proof."""
    from jwu.core import gitops

    if (index.home() / "graphify.disabled").exists():
        return {"fallback": "Graphify disabled"}
    if (
        mode
        not in {
            "status",
            "search",
            "context",
            "callers",
            "callees",
            "tests",
            "impact",
            "path",
        }
        or not 1 <= limit <= 30
    ):
        return {"fallback": "invalid mode or limit"}
    if mode != "status" and (
        not query.strip() or mode == "path" and not target.strip()
    ):
        return {"fallback": "specify symbol or file"}
    try:
        directory = Path(path).resolve(strict=True)
        roots = {
            Path(p.path).resolve() for p in store.workspace_paths(store.workspace_id)
        }

        def context():
            ctx = gitops.context(store, str(directory), register_policy=False)
            if Path(ctx.root).resolve() not in roots and ctx.job_id is None:
                raise ValueError("unregistered checkout")
            return ctx

        if expected_head and gitops.status(context())["files"]:
            return {
                "fallback": "PR checkout has local changes; use the exact revision diff"
            }
        meta, graph = index.get_graph(context, mode == "status", expected_head)
        if mode != "status":
            result = lookup(graph, query, mode, target, limit)
            for key in ("paths", "matches", "targets"):
                while (
                    result.get(key)
                    and len(json.dumps(result, ensure_ascii=False)) > 6000
                ):
                    result[key].pop()
                    result["limited"] = True
            meta.update(result)
        return meta
    except BlockingIOError:
        return {"fallback": "index busy; use normal search"}
    except Exception as exc:  # noqa: BLE001 - optional provider; never leak source or path errors
        return {
            "fallback": f"graph unavailable ({type(exc).__name__}); use normal search"
        }


def doctor(store, workspace):
    from importlib.metadata import version

    from .lifecycle import status

    host = version("jwu")
    checks = []
    for name in ("graphify", "ponytail"):
        info = status(name)
        good = info["compatible"] and host == "3.14.0"
        checks.append(
            (
                name.capitalize(),
                "ok" if good or not info["enabled"] else "warn",
                f"{info}; tested host 3.14.0, installed {host}",
            )
        )
    return checks


def register_cli(app):
    import typer
    from jwu.addon_api import cli_store

    @app.command("graph-component")
    def component(name: str, action: str = "status"):
        """graphify|ponytail: status, enable, disable, install, update, rollback or remove (archive)."""
        from .lifecycle import manage

        try:
            typer.echo(json.dumps(manage(name, action)))
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            raise typer.BadParameter(str(exc)) from exc

    @app.command("graph")
    def graph(
        query: str = "",
        mode: str = "context",
        path: Path = Path("."),
        target: str = "",
        limit: int = 12,
        expected_head: str = "",
    ):
        """Local structural graph: status/search/context/callers/callees/impact/tests/path."""
        with cli_store() as store:
            typer.echo(
                json.dumps(
                    query_graph(store, path, query, mode, target, limit, expected_head),
                    ensure_ascii=False,
                )
            )

    @app.command("graph-cache")
    def cache(days: int = 30):
        """Local index sizes and stale candidates. Inventory only, never deletes."""
        import time

        if days < 1:
            raise typer.BadParameter("days >= 1")
        rows = []
        for p in (index.home() / "indexes").glob("*.json"):
            if p.is_symlink() or not re.fullmatch("[0-9a-f]{64}", p.stem):
                continue
            stat = p.stat()
            rows.append(
                {
                    "key": p.stem,
                    "bytes": stat.st_size,
                    "stale": time.time() - stat.st_mtime > days * 86400,
                }
            )
        typer.echo(json.dumps(rows))


def register_mcp(mcp):
    from jwu.addon_api import mcp_store

    @mcp.tool()
    async def jwu_graph(
        workspace: str,
        path: str,
        query: str = "",
        mode: str = "context",
        target: str = "",
        limit: int = 12,
        expected_head: str = "",
    ) -> dict:
        """Local structural hints. Absolute checkout path; query symbol, file or file:symbol.
        Modes status (no build), search, context, callers, callees, impact, tests, path (target).
        For PR use exact expected_head. Check source; incomplete data and inferred edges possible."""
        if not os.path.isabs(path) or not workspace:
            raise ValueError("Explicit workspace and absolute checkout path required")
        return query_graph(
            mcp_store(workspace), path, query, mode, target, limit, expected_head
        )
