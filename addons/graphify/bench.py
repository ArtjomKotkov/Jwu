"""Synthetic OpenCode comparison; no Git, no real repository, no access to Jwu records."""

import concurrent.futures
import difflib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from quality_cases import CASES, score_review

HERE = Path(__file__).resolve().parent
FILES = {
    "billing.py": "def total(items):\n    return sum(item['price'] for item in items)\n",
    "orders.py": "from billing import total\n\ndef checkout(items):\n    return total(items)\n",
    "invoice.py": "from orders import checkout\n\ndef invoice(items):\n    return checkout(items)\n",
    "test_invoice.py": "from invoice import invoice\n\ndef test_invoice():\n    assert invoice([{'price': 4}]) == 4\n",
    "inventory.py": "def count(items):\n    return sum(i.get('quantity', 1) for i in items)\n",
}
TASK = """Synthetic exercise, work only on these local Python files. Fix total: each price must
be multiplied by quantity, default 1, including explicit zero. Keep callers working.
Add regression coverage. Name the defect, both downstream functions and the existing affected test.
Only use read, glob, grep, patch and, where available, the local fixture via tools.jwu.jwu_resolve_workspace and tools.jwu.jwu_graph
in execute. No shell, no other integration, no subagents. Tests will run separately."""


def serve():
    from mcp.server.fastmcp import FastMCP

    from jwu_graphify import index, lookup

    index.home = lambda: Path.cwd().parent / (".index-" + Path.cwd().name)
    index.python = lambda: Path(sys.argv[2])
    ctx = SimpleNamespace(
        root=str(Path.cwd()),
        branch="bench",
        head="fixture",
        files=lambda: "\0".join(p.name for p in Path.cwd().glob("*.py")) + "\0",
    )
    server = FastMCP("jwu")

    @server.tool()
    def jwu_resolve_workspace(directory: str) -> dict:
        return {
            "workspace": "demo",
            "directory": str(Path.cwd()),
            "source": "cwd",
            "tags": [],
        }

    @server.tool()
    def jwu_project_rules(workspace: str) -> dict:
        return {"rules": [], "next_offset": None}

    @server.tool()
    def jwu_graph(
        workspace: str,
        path: str,
        query: str,
        mode: str = "context",
        target: str = "",
        limit: int = 10,
    ) -> dict:
        """Local fixture only. Query symbol with callers, callees, impact, context, tests or path."""
        assert workspace == "demo" and Path(path).resolve() == Path.cwd()
        meta, g = index.get_graph(lambda: ctx, status=mode == "status")
        if mode == "status":
            return meta
        return lookup(g, query, mode, target, min(12, limit))

    server.run()


def trial(base, variant, plugin, python, case="billing"):
    files, task = CASES.get(case, (FILES, TASK))
    root = base / variant
    root.mkdir()
    for f, s in files.items():
        (root / f).write_text(s)
    graph = variant in ("graph", "both")
    cfg = {"plugins": ["-jwu-local-code-context"]}
    if variant != "base":
        probe = root / ".probe"
        probe.mkdir()
        (probe / "index.js").write_text(
            "import plugin from "
            + json.dumps((Path(plugin) / "index.js").resolve().as_uri())
            + ";\n"
            """import fs from 'node:fs'
export default {id:'fixture-hooks', async setup(ctx) {
  await plugin.setup({options:ctx.options,session:{hook:(k,f)=>ctx.session.hook(k,async e=>{
    const from=e.system.length
    await f(e)
    for(const part of e.system.slice(from)){
      const name=part.text.includes("PONYTAIL MODE ACTIVE — level: full")?"full":
        part.text.includes("tools.jwu.jwu_graph")?"graph":"other"
      fs.appendFileSync(new URL('./flags',import.meta.url),name+'\\\\n')
    }
  })}})
}}"""
        )
        cfg["plugins"].append(
            {
                "package": str(probe),
                "options": {"graph": graph, "ponytail": variant != "graph"},
            }
        )
    if graph:
        cfg["mcp"] = {
            "servers": {
                "jwu": {
                    "type": "local",
                    "command": [
                        sys.executable,
                        "-B",
                        str(Path(__file__).resolve()),
                        "serve",
                        python,
                    ],
                    "cwd": str(root),
                    "codemode": True,
                    "protocol": "legacy",
                }
            }
        }
    (root / "opencode.json").write_text(json.dumps(cfg))

    def api(method, path, data=None):
        args = [
            "opencode",
            "api",
            method,
            "/api/" + path,
            "--header",
            "x-opencode-directory:" + str(root),
        ]
        if data:
            args += ["--data", json.dumps(data)]
        return json.loads(
            subprocess.check_output(args, cwd=root, timeout=180) or "{}"
        ).get("data")

    def perm(k, e="allow", resource="*"):
        return {"action": k, "resource": resource, "effect": e}

    permissions = [
        perm("*", "deny"),
        perm("read", "allow", "*.py"),
        perm("glob"),
        perm("grep"),
    ]
    if case != "review":
        permissions.extend(
            perm("edit", "allow", k)
            for k in files
            if k in ("billing.py", "basket.py") or k.startswith("test_")
        )
    if graph:
        permissions.extend(
            [
                perm("execute"),
                perm("jwu_jwu_resolve_workspace"),
                perm("jwu_jwu_project_rules"),
                perm("jwu_jwu_graph"),
            ]
        )
    sid = api(
        "post",
        "session",
        {
            "title": "Synthetic Jwu " + variant,
            "agent": "build",
            "location": {"directory": str(root)},
            "permissions": permissions,
        },
    )["id"]
    path = "session/" + sid
    start = time.monotonic()
    api("post", path + "/prompt", {"text": task})
    api("post", "experimental/" + path + "/wait")
    elapsed = round(time.monotonic() - start, 2)
    msgs_all = api("get", path + "/message")
    msgs = [m for m in msgs_all if m["type"] == "assistant"]
    parts = [p for m in msgs for p in m["content"]]
    calls = [p for p in parts if p["type"] == "tool"]
    text = " ".join(p["text"] for p in parts if p["type"] == "text")
    usage = api("get", "experimental/" + path + "/context/usage")["steps"]
    tokens = {
        k: sum(step.get(k, 0) or 0 for step in usage)
        for k in ("input", "output", "cacheRead", "cacheWrite", "reasoning")
    }
    diff = 0
    for f in set(files) | {p.name for p in root.glob("*.py")}:
        new = (root / f).read_text() if (root / f).exists() else ""
        diff += sum(
            line[0] in "+-"
            for line in difflib.ndiff(files.get(f, "").splitlines(), new.splitlines())
        )
    check = """import sys,runpy,pathlib
sys.path.insert(0,'.')
from invoice import invoice
for q in [0,1,3]:
    assert invoice([dict(price=4,quantity=q),dict(price=2)])==4*q+2
assert invoice([])==0
for f in pathlib.Path().glob('test*.py'):
    for k,v in runpy.run_path(str(f)).items():
        if k.startswith('test_') and callable(v): v()
"""
    if case == "reuse":
        from quality_cases import CHECK

        check = CHECK
    elif case == "review":
        check = "pass"
    profile = f"(version 1)(allow default)(deny network*)(deny file-write*)(deny file-read* (subpath {json.dumps(str(Path.home()))}))(deny process-fork)"
    runner = Path(sys.executable).resolve()
    if runner.is_relative_to(Path.home()):
        raise RuntimeError("Use a system Python outside HOME")
    test = subprocess.run(
        ["/usr/bin/sandbox-exec", "-p", profile, str(runner), "-IB", "-c", check],
        cwd=root,
        timeout=10,
        env={"HOME": str(root)},
        capture_output=True,
        check=False,
    )
    if test.returncode < 0:
        raise RuntimeError("sandbox failed")
    ok = test.returncode == 0
    result = {
        "variant": variant,
        "seconds": elapsed,
        "model": msgs[0].get("model") if msgs else None,
        "tokens": tokens,
        "calls": len(calls),
        "tools": [p["name"] for p in calls],
        "files_read": len(
            {p["state"]["input"].get("path") for p in calls if p["name"] == "read"}
        ),
        "graph_used": any((base / (".index-" + variant)).glob("indexes/*.json")),
        "hook_flags": (root / ".probe/flags").read_text()
        if (root / ".probe/flags").is_file()
        else "",
        "diff": diff,
        "correct": ok,
        "case": case,
        "tests_changed": any(
            (root / f).read_text() != s
            for f, s in files.items()
            if f.startswith("test_")
        ),
    }
    if case == "review":
        result["checks"] = score_review(text)
        result["correct"] = all(result["checks"].values()) and diff == 0
        (root / "response.txt").write_text(text)
    if case == "reuse":
        result["checks"] = json.loads(test.stdout or b"{}")
        result["correct"] = (
            ok and bool(result["checks"]) and all(result["checks"].values())
        )
        if not ok:
            (root / "failure.txt").write_bytes(test.stderr)
    (root / "metrics.json").write_text(json.dumps(result, indent=2))
    print(json.dumps(result), flush=True)
    if os.getenv("JWU_BENCH_REMOVE_SESSIONS") == "1":
        users = [m["text"] for m in msgs_all if m["type"] == "user"]
        if users == [task] and api("get", path)["location"]["directory"] == str(root):
            api("delete", path)


if __name__ == "__main__":
    if sys.argv[1] == "serve":
        serve()
    else:
        base = Path(tempfile.mkdtemp(prefix="jwu-bench-", dir=os.getcwd()))
        print(base, flush=True)

        def run(case):
            (base / case).mkdir()
            for variant in ("base", "graph", "pony", "both"):
                trial(base / case, variant, *sys.argv[1:3], case)

        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(run, sys.argv[3:] or ["billing"]))
