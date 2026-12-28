import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

from typer.testing import CliRunner

from jwu import mcp_server
from jwu.cli import main


def test_confluence_clients_keep_agreed_version(monkeypatch):
    writes = []

    def update(page_id, **options):
        if not options["dry_run"]:
            writes.append(options["expected_version"])
        return {"version": 4, "title_before": "a", "title_after": "b", "body_changed": False}

    svc = SimpleNamespace(confluence_update=update)
    monkeypatch.setattr(main, "_service", lambda: nullcontext(svc))
    monkeypatch.setattr(mcp_server, "_full_svc", lambda ws: svc)
    monkeypatch.setattr(mcp_server, "_resolve", lambda ws: SimpleNamespace(slug=ws))
    args = ["confluence", "update", "1", "--title", "b", "--json"]
    runner = CliRunner()
    preview = runner.invoke(main.app, args)
    assert json.loads(preview.stdout)["version"] == 4
    assert runner.invoke(main.app, [*args, "--yes"]).exit_code == 2
    assert runner.invoke(main.app, [*args, "--yes", "--expected-version", "3"]).exit_code == 2
    assert not writes
    assert runner.invoke(main.app, [*args, "--yes", "--expected-version", "4"]).exit_code == 0
    asyncio.run(mcp_server.jwu_confluence_update("1", title="b", dry_run=False, expected_version=4, workspace="work"))
    assert writes == [4, 4]
