"""Start only with an isolated HOME. The pairing key stays in the test pipe."""
import json
import os
from pathlib import Path

from jwu.core import chat_targets, gitpolicy, plans, syncstate
from jwu.core.models import BuildStatus, Issue, Mention, PR, Reviewer
from jwu.core.store import Store
from jwu.web.server import Dashboard

root = Path.home().resolve()
assert root.name.startswith("jwu-ui-") and os.environ["XDG_DATA_HOME"] == str(root / "data")
db = root / "test.db"
with Store(db) as store:
    ws = store.get_workspace_by_slug("work")
    store.use_workspace(ws.id)
    store.update_workspace(ws.id, name="Atlas")
    store.add_workspace_path(ws.id, str(root))
    store.create_workspace("hidden", name="SECRET_WORKSPACE")
    store.create_workspace("orbit", name="Orbit", provider="github")
    store.create_workspace("studio", name="Studio", provider="local")
    store.add_mentions([Mention(task_key="AB-1", comment_id="1", summary="История поиска",
                                author="Анна", text="SECRET_MESSAGE", created="2026-12-26T11:00:00Z")])
    store.create_job("AB-2", "Поиск в истории")
    store.add_job_record(1, "Синтетический журнал")
    store.add_job_resource(1, "port", "8100")
    store.add_rule("Временные каталоги", text="Проверить свободные порты перед запуском тестов.")
    store.add_rule("Секреты в журналах", text="Исключить личные данные из отчётов.", global_=True)
    plans.create_plan(store, "Релиз")
    plans.add_step(store, "PLAN-1", "Проверка")
    plans.add_step(store, "PLAN-1", "Сценарии", parent="1")
    plans.add_step(store, "PLAN-1", "Сборка", after=["PLAN-1/1"])
    plans.link_job(store, "PLAN-1/1", 1)
    run = store.start_sync_run(["mine", "prs:mine"])
    issue = Issue(key="AB-1", summary="<img src=x> Поиск", status="В работе", description="token=SECRET_TOKEN",
                  priority="High", assignee="Михаил", reporter="Анна")
    store.save_issue_snapshot(run, issue, ["mine"])
    store.save_pr_snapshot(run, PR(id=3, title="AB-1 & AB-2: Поиск в истории " + "длинный заголовок " * 8,
                                   project="P", repository="repo",
                                   author="Анна", state="OPEN", conflicted=False, source_branch="feature/history",
                                   target_branch="main", reviewers=[Reviewer(name="Лена", approved=True),
                                                                    Reviewer(name="Денис", status="NEEDS_WORK")],
                                   builds=[BuildStatus(key=f"suite-{i}", state="FAILED" if i==3 else "SUCCESSFUL")
                                           for i in range(9)]), ["mine"])
    store.finish_sync_run(run, {"tasks:mine":1, "prs:mine":1})
    syncstate.record(store, ws.id)
    policy = gitpolicy.load(store)
    policy.grant_via.append("dashboard")
    gitpolicy.save(store, policy)
    resolved = gitpolicy.request_grant(store, remote="example/app", branch="test", op="tag", detail="v0.9", head="def")
    gitpolicy.answer_grant(store, resolved["id"], allow=False, via="cli")
    gitpolicy.request_grant(store, remote="example/app", branch="topic", op="tag", detail="v1.0", head="abc")
    target = chat_targets.inspect_target(store, root, client="opencode", server="test")
    chat_targets.save_target(db, target, "ses_demo")
gateway = {}
if os.environ.get("JWU_TEST_TLS") == "1":
    import runpy
    gateway = runpy.run_path(str(Path(__file__).resolve().parents[2]/"tests/test_web_gateway.py"))["certificates"](root)
    # WebKit on macOS bypasses client certificates for localhost.
    gateway["hostname"] = "local.playwright"
with Dashboard(db, ["work", "orbit", "studio"], True, component=root, server="test", **gateway) as server:
    print(json.dumps([server.host, server.key]), flush=True)
    server.serve_forever()
