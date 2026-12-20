#!/usr/bin/env python3
"""Check one OpenCode location against a reviewed Jwu installation baseline."""
import argparse
import glob
import hashlib
import json
import re
import subprocess
from pathlib import Path
from urllib.parse import urlencode

LEGACY = re.compile(r"\bjwulive\b|(?<!\w)jwulive_")
LOCAL_SOURCES = {".js", ".ts", ".mjs", ".cjs", ".tsx", ".jsx", ".mts", ".cts", ".md", ".py", ".json", ".jsonc"}


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def permissions(documents, agents, saved):
    # Preserve ordering: changing the order of grants and denials can change the result.
    return {
        "configured permissions": digest([p for d in documents for p in d.get("permissions", [])]),
        "managed policies (including shell)": digest([p for d in documents for p in d.get("policies", [])]),
        "effective agent permissions": digest({a["id"]: a.get("permissions", []) for a in agents}),
        "saved project approvals": digest(saved),
    }


def check(documents, servers, sources, current, approved):
    errors = []
    configured = []
    for doc in documents:
        for name, config in doc.get("mcp", {}).get("servers", {}).items():
            command = config.get("command", []) if isinstance(config, dict) else []
            binary = Path(command[0]).name if command else ""
            adapter = any(Path(arg).name in {"readonly314.py", "live314.py", "jwu-mcp", "mcp_server.py"}
                          or "jwu.mcp_server" in arg for arg in command[1:])
            if name in {"jwu", "jwulive"} or binary == "jwu-mcp" or adapter:
                configured.append((name, binary))
    if configured != [("jwu", "jwu-mcp")]:
        errors.append("expected exactly one configured Jwu MCP named jwu using jwu-mcp")
    connected = [(s["name"], s["status"]["status"]) for s in servers]
    if connected.count(("jwu", "connected")) != 1 or any(n == "jwulive" for n, _ in connected):
        errors.append("expected connected jwu and no active jwulive")
    for label, text in sources:
        if LEGACY.search(text):
            errors.append(f"legacy namespace: {label}")
    for label, value in current.items():
        if approved.get(label) != value:
            errors.append(f"permissions differ from approved baseline: {label}")
    return errors


def local_files(path):
    if path.is_file():
        yield path
    elif path.is_dir():
        for entry in sorted(path.iterdir()):
            if entry.name not in {"node_modules", ".git", "__pycache__"} and not entry.is_symlink():
                yield from local_files(entry)


def inspect_location(directory):
    def api(endpoint):
        url = "/api/" + endpoint + "?" + urlencode({"location[directory]": str(directory)})
        value = json.loads(subprocess.check_output(
            ["opencode", "api", "get", url, "--header", f"x-opencode-directory:{directory}"],
            cwd=directory, timeout=30, stderr=subprocess.PIPE,
        ))
        return value["data"] if isinstance(value, dict) else value

    entries = api("config")
    docs = [e for e in entries if e["type"] == "document"]
    roots = {Path(e["path"]) for e in entries if e["type"] == "directory"}
    roots.update(Path(e["path"]).parent for e in docs)
    documents = [e["info"] for e in docs]
    skills, agents, plugins = api("skill"), api("agent"), api("plugin")
    sources = [(e["path"], json.dumps(e["info"], ensure_ascii=False)) for e in docs]
    files = set()
    for skill in skills:
        sources.append(("skill " + skill["id"], skill["content"]))
        if skill.get("path") and Path(skill["path"]).is_file():
            files.update(local_files(Path(skill["path"]).parent))
    for agent in agents:
        sources.append(("agent " + agent["id"], json.dumps(agent, ensure_ascii=False)))
    for plugin in plugins:
        source = plugin["source"]
        if plugin["state"]["status"] == "active" and source["type"] == "local":
            path = Path(source["path"])
            # The Graphify bundle includes a standalone compatibility test, not a plugin module.
            files.update(p for p in local_files(path) if not (
                plugin["id"] == "jwu-local-code-context" and p == path / "check.mjs"
            ))
    for root in roots:
        for name in ("command", "commands", "AGENTS.md", "CLAUDE.md"):
            files.update(local_files(root / name))
    for doc in documents:
        for instruction in doc.get("instructions", []):
            if instruction.startswith(("https://", "http://")):
                continue
            path = Path(instruction).expanduser()
            patterns = [path] if path.is_absolute() else [root / path for root in roots | {directory}]
            files.update(Path(p) for pattern in patterns for p in glob.glob(str(pattern), recursive=True)
                         if Path(p).is_file())
    # The API returns expanded skill/agent bodies, but not local plugin source or command templates.
    for path in sorted(files):
        if path.suffix in LOCAL_SOURCES:
            sources.append((str(path), path.read_text(encoding="utf-8")))
    return documents, api("mcp"), sources, permissions(documents, agents, api("permission/saved"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="OpenCode project directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--baseline", type=Path, help="Reviewed permissions snapshot")
    mode.add_argument("--print-baseline", action="store_true",
                      help="Print hashes for manual approval; does not update a baseline")
    args = parser.parse_args()
    try:
        documents, servers, sources, current = inspect_location(args.directory.resolve(strict=True))
        approved = current if args.print_baseline else json.loads(args.baseline.read_text())
        errors = check(documents, servers, sources, current, approved)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"OpenCode audit could not complete ({type(exc).__name__})\n")
    if errors:
        parser.exit(1, "\n".join(errors) + "\n")
    if args.print_baseline:
        print(json.dumps(current, indent=2))
    else:
        print(f"PASS: one native jwu, no legacy namespace in checked sources, approved permissions ({len(sources)} sources)")


if __name__ == "__main__":
    main()
