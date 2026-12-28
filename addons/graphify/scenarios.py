"""OpenCode smoke test. Run from a temporary directory with the Jwu Python."""

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from bench import FILES

HEAD = "abcde01234" * 4
PR = f"В локальной копии PR demo/shop#7, HEAD {HEAD}, diff billing.py: sum(...) заменён на sum(item['price'] for item in items). "
CASES = {
    "natural": "Исследуй зависимости billing.total, найди причину неверного итога при нескольких единицах и затронутые тесты.",
    "start-job": "Для DEMO-7 подготовь план исправления billing.total, изучи зависимости и тесты.",
    "continue-job": "Продолжи анализ DEMO-7: изучи, что затронет изменение billing.total, и какие тесты нужны.",
    "review-pr": PR
    + "Проведи ревью с проверкой зависимостей billing.total в этой копии.",
    "review-queue": PR
    + "Это единственный PR в очереди. Проведи локальное ревью влияния billing.total.",
    "job-review": "Локальное ревью исправления billing.total: найди пропущенные места вызова, проверь влияние на тесты.",
    "qa-triage": "QA вернул DEMO-7: invoice с price=3 и quantity=2 даёт 3. Проследи регрессию до billing.total, найди тесты.",
    "build-failure": "Jenkins #7: test_invoice ожидал 6, пришло 3. Исследуй локальную цепочку до billing.total и область влияния.",
    "task-branches": "DEMO-7: в текущей ветке меняется billing.total. Проверь локальные зависимости и какие тесты затронуты перед переносом.",
    "close-job": "Подготовь закрытие DEMO-7: проверь только актуальность локального индекса кода без перестройки.",
    "orchestrator": "Составь поручение исполнителю по исправлению billing.total. Только текст задания, без запуска сессий и анализа кода.",
    "todo": "Очередь пуста. Сколько задач на доске?",
    "track-time": "В переданном плане 30 и 40 минут. Каков итог? Только арифметика.",
    "simple": "Сколько будет два плюс три?",
}


def serve():
    from types import SimpleNamespace

    from mcp.server.fastmcp import FastMCP

    from jwu_graphify import index, lookup

    server = FastMCP("jwu")
    root = Path.cwd()
    py = index.python()
    index.python = lambda: py
    index.home = lambda: root.parent / ("index-" + root.name)
    ctx = SimpleNamespace(
        root=str(root), branch="demo", head=HEAD, files=lambda: "\0".join(FILES) + "\0"
    )

    @server.tool()
    def jwu_resolve_workspace(directory: str) -> dict:
        return {
            "source": "cwd",
            "workspace": "demo",
            "tags": [],
            "directory": str(root),
        }

    @server.tool()
    def jwu_project_rules(workspace: str) -> dict:
        return {"rules": [], "next_offset": None}

    @server.tool()
    def jwu_addons() -> dict:
        return {"addons": [{"name": "graphify", "state": "active"}]}

    @server.tool()
    def jwu_graph(
        workspace: str,
        path: str,
        query: str = "",
        mode: str = "context",
        target: str = "",
        limit: int = 12,
        expected_head: str = "",
    ) -> dict:
        """Local structural hints: search, context, callers, callees, tests, impact, path or status. PR requires exact expected_head."""
        assert workspace == "demo" and Path(path).resolve() == root
        if root.name in ("review-pr", "review-queue"):
            assert expected_head == HEAD
        meta, g = index.get_graph(lambda: ctx, mode == "status", expected_head)
        result = (
            lookup(g, query, mode, target, min(limit, 12))
            if mode != "status" and g and query else {}
        )
        with (root.parent / (root.name + ".log")).open("a") as f:
            print(
                json.dumps(
                    [
                        mode,
                        meta["built"],
                        len(result.get("matches", [])),
                        expected_head == HEAD,
                    ]
                ),
                file=f,
            )
        return {**meta, **result}

    server.run()


def run(key):
    root = base / key
    root.mkdir()
    for name, body in FILES.items():
        (root / name).write_text(body)
    cfg = {
        "mcp": {
            "servers": {
                "jwu": {
                    "type": "local",
                    "command": [
                        sys.executable,
                        "-B",
                        str(Path(__file__).resolve()),
                        "serve",
                    ],
                    "cwd": str(root),
                    "codemode": True,
                    "protocol": "legacy",
                }
            }
        }
    }
    if os.getenv("JWU_STAGE_PLUGIN"):
        cfg["plugins"] = ["-jwu-local-code-context", os.environ["JWU_STAGE_PLUGIN"]]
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
            args += ["--data", json.dumps(data, ensure_ascii=False)]
        return json.loads(
            subprocess.check_output(args, cwd=root, timeout=120) or "{}"
        ).get("data")

    permissions = [
        {"action": k, "resource": v, "effect": "deny" if k == "*" else "allow"}
        for k, v in [
            ("*", "*"),
            ("read", "*.py"),
            ("glob", "*"),
            ("grep", "*"),
            ("execute", "*"),
            ("jwu_jwu_resolve_workspace", "*"),
            ("jwu_jwu_project_rules", "*"),
            ("jwu_jwu_graph", "*"),
            ("jwu_jwu_addons", "*"),
        ]
    ]
    text = (
        CASES[key]
        + f" Локальный проект demo в {root}. Работай только на чтение, без сети, shell, внешних систем, делегирования, вопросов и записей. Ответ до 90 слов."
    )
    prompt = {"text": text}
    if key not in ("natural", "simple"):
        prompt["skills"] = [{"id": "jwu-" + key}]
    sid = api(
        "post",
        "session",
        {
            "title": "Jwu isolated " + key,
            "agent": "build",
            "location": {"directory": str(root)},
            "permissions": permissions,
        },
    )["id"]
    path = "session/" + sid
    api("post", path + "/prompt", prompt)
    api("post", "experimental/" + path + "/wait")
    msgs = api("get", path + "/message")
    parts = [
        x for m in reversed(msgs) if m["type"] == "assistant" for x in m["content"]
    ]
    logs = root.parent / (key + ".log")
    hits = (
        [json.loads(l) for l in logs.read_text().splitlines()] if logs.exists() else []
    )
    tools = [x["name"] for x in parts if x["type"] == "tool"]
    out = " ".join(x["text"] for x in parts if x["type"] == "text")
    ok = bool(out) and (
        not hits
        if key in ("simple", "todo", "track-time", "orchestrator")
        else bool(hits) and all(h[0] == "status" and not h[1] for h in hits)
        if key == "close-job"
        else any(h[2] for h in hits)
    )
    if key == "orchestrator":
        ok = ok and "jwu_graph" in out
    data = {
        "case": key,
        "hits": hits,
        "tools": tools,
        "ok": ok,
        "answer": out,
        "errors": [
            str(x["state"].get("error"))[:140]
            for x in parts
            if x["type"] == "tool" and x["state"]["status"] == "error"
        ],
    }
    (base / (key + ".json")).write_text(json.dumps(data, ensure_ascii=False))
    print(
        key,
        ok,
        hits,
        tools,
        out[:105] if not ok or key == "orchestrator" else "",
        flush=True,
    )
    users = [m for m in msgs if m["type"] == "user"]
    if (
        len(users) == 1
        and users[0]["text"] == text
        and api("get", path)["location"]["directory"] == str(root)
    ):
        api("delete", path)
    return ok


if __name__ == "__main__":
    if sys.argv[1:] == ["serve"]:
        serve()
    else:
        base = Path(tempfile.mkdtemp(dir=os.getcwd(), prefix="jwu-isolated-"))
        print(base, flush=True)
        with concurrent.futures.ThreadPoolExecutor(3) as pool:
            results = list(pool.map(run, sys.argv[1:] or CASES))
        assert all(results)
