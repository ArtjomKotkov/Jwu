import asyncio
import ast
import sqlite3
from pathlib import Path

import pytest

from jwu.core import codemode, jobspace, local_ops, resource_inventory
from jwu.core.models import job_brief
from jwu.core.store import Store


def test_query_client_policy_only_narrows_core_api(monkeypatch):
    from jwu import mcp_server as srv
    monkeypatch.setenv("JWU_QUERY_TOOLS", "jwu_jobs,jwu_job_close")
    allowed = srv._query_allowlist()
    assert len(codemode.API) == 40 and allowed == {"jwu_jobs"}
    help_text = asyncio.run(srv.jwu_query_help())["markdown"]
    assert "jwu.jobs(" in help_text and "jwu.tasks(" not in help_text
    denied = asyncio.run(codemode.run("result=jwu.tasks()", lambda _: pytest.fail("resolved forbidden tool"),
                                     allowed=allowed))
    assert not denied["ok"] and "jwu.tasks" in denied["error"]
    monkeypatch.setenv("JWU_QUERY_TOOLS", "")
    assert srv._query_allowlist() == set()


def test_interfaces_do_not_execute_store_operations():
    root = Path(__file__).parents[1] / "src/jwu"
    paths = [*root.joinpath("cli").glob("*.py"), root / "mcp_server.py",
             root / "core/daemon.py", root / "core/bot.py", root / "builtin/telegram/__init__.py"]
    violations = []
    for path in paths:
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and ast.unparse(node.func) == "Store":
                violations.append((path.name, node.lineno, "Store"))
            if isinstance(node, ast.Attribute) and (
                    node.attr in {"conn", "store"} or ast.unparse(node.value) in {"store", "self.store"}):
                violations.append((path.name, node.lineno, node.attr))
    assert not violations


def test_addon_state_cannot_change_workspace_or_write_on_read(tmp_path):
    from jwu import addon_api
    with Store(tmp_path / "db") as store:
        other = store.create_workspace("second")
        view = addon_api.WorkspaceState(store)
        assert not hasattr(view, "conn") and not hasattr(view, "use_workspace")
        with pytest.raises(ValueError):
            view.set_workspace_meta("sample", "x")
        with pytest.raises(ValueError):
            view.get_workspace_secret(other.id, "matrix.token")
        cfg = addon_api.workspace_config(view)
        assert not hasattr(cfg.secrets, "store")
        with pytest.raises(ValueError):
            cfg.secrets.get("jira.token")
        store.use_workspace(other.id)
        with pytest.raises(ValueError):
            view.get_workspace_meta("sample")


def test_previews_never_upgrade_or_initialize(tmp_path, monkeypatch):
    from jwu import mcp_server as srv
    from jwu.core.config import ConfigError
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setattr(srv, "_measure", lambda *a: None)
    path = tmp_path / "db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    calls = [lambda: srv.jwu_sweep_preview("work"),
             lambda: srv.jwu_job_reconcile_preview("work", 1, [1]),
             lambda: srv.jwu_query("result=jwu.jobs()", "work")]
    for call in calls:
        try:
            asyncio.run(call())
        except ValueError as exc:
            assert "не найден" in str(exc)
        assert not path.exists()
    with Store(path) as store:
        store.set_meta("schema_version", "21")
    before = path.read_bytes()
    for call in calls:
        with pytest.raises(ConfigError):
            asyncio.run(call())
        assert path.read_bytes() == before


def test_hint_does_not_bypass_shared_workspace_check(tmp_path, monkeypatch):
    from mcp.types import ToolAnnotations
    from jwu import mcp_server as srv
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setenv("JWU_DB_PATH", str(tmp_path / "db"))
    monkeypatch.setattr(srv, "_base_store", None)

    @srv.mcp.tool(annotations=ToolAnnotations(readOnlyHint=True))
    async def test_scoped_read(workspace: str) -> dict:
        return {}

    try:
        with pytest.raises(ValueError, match="slug"):
            asyncio.run(test_scoped_read("absent"))
    finally:
        srv.mcp.remove_tool("test_scoped_read")
        if srv._base_store:
            srv._base_store.close()


@pytest.mark.parametrize("error", [None, ValueError, asyncio.CancelledError])
def test_overlapping_operations(tmp_path, error):
    async def run():
        with Store(tmp_path / "db") as a, Store(tmp_path / "db") as b:
            started, finish = asyncio.Event(), asyncio.Event()

            async def owner():
                with local_ops.operation():
                    a.conn.execute("INSERT INTO meta VALUES ('pending', 'yes')")
                    started.set()
                    await finish.wait()
                    assert a.conn.in_transaction

            task = asyncio.create_task(owner())
            await asyncio.wait_for(started.wait(), 2)
            try:
                with local_ops.operation():
                    assert b.get_meta("pending") is None
                    with pytest.raises(sqlite3.ProgrammingError, match="другой"):
                        a.get_meta("pending")
                    if error:
                        raise error()
            except (ValueError, asyncio.CancelledError):
                assert error
            assert b.get_meta("pending") is None
            finish.set()
            await task
            assert b.get_meta("pending") == "yes"

    asyncio.run(run())


def test_preview_does_not_reserve_writer(tmp_path, monkeypatch):
    path = tmp_path / "db"
    with Store(path) as peer:
        job = peer.create_job("X-1")
        rid = jobspace.register_resource(peer, job.id, "path", str(tmp_path / "gone"), relation="owned")
        peer.conn.execute("PRAGMA busy_timeout=0")
        check = resource_inventory._absent_path

        def concurrent(*args):
            peer.set_meta("peer", "ok")
            check(*args)

        monkeypatch.setattr(resource_inventory, "_absent_path", concurrent)
        with local_ops.read_workspace(path, "work", exact=True) as (store, _):
            assert resource_inventory.reconcile(store, job.id, [rid])["planned"]
        assert peer.get_meta("peer") == "ok"
        assert peer.job_resources(job.id)


def test_brief_list_matches_full_without_loading_history(tmp_path, monkeypatch):
    with Store(tmp_path / "db") as store:
        j = store.create_job("X-1")
        store.create_job("X-2")
        store.link_job_pr(j.id, 1, "X", "repo")
        store.add_job_record(j.id, "сводка" * 100, kind="summary")
        store.add_job_record(j.id, "текст" * 100)
        expected = [job_brief(row) for row in store.list_jobs()]
        monkeypatch.setattr(store, "_job_records", lambda *a: pytest.fail("full history"))
        assert local_ops.job_briefs(store) == expected


@pytest.mark.parametrize("method,key", [("review_queue", "prepare_directory"),
                                         ("pr_review_history", "fetch_comments")])
def test_query_rejects_effect_before_call(method, key):
    from jwu import mcp_server as srv

    assert len(codemode.API) == 40
    entry = codemode.BY_NAME[method]
    fn = codemode._fn(srv._tool, entry)
    args = [42] if method == "pr_review_history" else []
    assert codemode._bind(fn, entry, args, {key: False}, "work")[key] is False
    with pytest.raises(ValueError, match=key):
        codemode._bind(fn, entry, args, {key: True}, "work")


def test_sync_rotates_without_plugin_and_view_never_imports(tmp_path, monkeypatch):
    from jwu.core import addons
    from jwu.core.models import PR, PRComment
    from jwu.core.service import Service

    prs = [PR(id=i, project="P", repository="repo") for i in range(1, 13)]
    seen = []

    class Client:
        def pr(self, *args):
            return prs[0]

        def pr_comments(self, project, repo, number):
            seen.append(number)
            return [PRComment(id=str(number), author="alice", file="a", line=2, text="issue")]

    monkeypatch.setattr(addons, "active", lambda: [])
    with Store(tmp_path / "db") as s:
        svc = Service.__new__(Service)
        svc.store, svc.cfg, svc.pr_client = s, None, Client()
        svc.default_pr_ref = lambda: ("P", "repo")
        svc.pr_username = lambda: "me"
        svc._fill_builds = lambda pr: None
        svc._task_key_from_pr = lambda pr: ""
        before = s.conn.total_changes
        assert svc.pr_detail("P", "repo", 1).comments
        assert s.conn.total_changes == before
        seen.clear()
        svc._sync_review_rounds(prs)
        assert len(seen) == 10
        svc._sync_review_rounds(prs)
        assert set(seen) == set(range(1, 13))
        assert s.get_workspace_meta("review:checked:P/repo#12")


def test_ci_error_is_visible_but_only_sync_saves_it(tmp_path):
    from jwu.core.jenkins import JenkinsError
    from jwu.core.service import Service

    class Queue:
        auth = True

        def queued_refs(self):
            raise JenkinsError("synthetic", 403)

    with Store(tmp_path / "db") as store:
        svc = Service.__new__(Service)
        svc.store, svc.jenkins = store, Queue()
        svc._jenkins_queue()
        assert "403" in svc._queue_error and not store.get_meta(svc.queue_error_key())
        svc._persist_queue_status()
        assert "403" in store.get_meta(svc.queue_error_key())
        svc._queue_cache = None
        svc.jenkins.queued_refs = set
        svc._jenkins_queue()
        assert store.get_meta(svc.queue_error_key())
        svc._persist_queue_status()
        assert not store.get_meta(svc.queue_error_key())


@pytest.mark.parametrize("error", [ValueError, asyncio.CancelledError])
def test_interrupted_operation_rolls_back_and_releases_writer(tmp_path, error):
    with Store(tmp_path / "db") as a, Store(tmp_path / "db") as b:
        with pytest.raises(error):
            with local_ops.operation():
                a.conn.execute("INSERT INTO meta VALUES ('pending', 'no')")
                raise error()
        b.conn.execute("PRAGMA busy_timeout=0")
        assert not a.conn.in_transaction and b.get_meta("pending") is None
        b.set_meta("peer", "ok")


def test_worker_keeps_only_one_brief_per_job(tmp_path, monkeypatch):
    from jwu.builtin import claude_workers as workers

    monkeypatch.setattr(workers, "logs_dir", lambda: tmp_path)
    monkeypatch.setattr(workers, "wait_url", lambda *args: "")
    with Store(tmp_path / "db") as store:
        store.add_workspace_path(store.workspace_id, str(tmp_path.resolve()))
        j = store.create_job("X-1")
        info = workers.launch(store, "w", "test", cwd=str(tmp_path), jobs=[j.id, j.id],
                              spawn=lambda *a: 12345, claude="synthetic")
        assert info["jobs"] == [j.id]
        assert [r.kind for r in store.get_job(j.id).records] == ["brief"]
