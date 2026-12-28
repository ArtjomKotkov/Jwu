import asyncio
from unittest.mock import Mock

import pytest

from jwu import mcp_server as srv
from jwu.core.bitbucket import BitbucketClient
from jwu.core.config import Config
from jwu.core.github import GitHubClient
from jwu.core.models import PR
from jwu.core.service import Service
from jwu.core.store import Store


HEAD = "a" * 40
REF = dict(workspace="work", project="P", repo="r", pr_id=42)
APPROVED = dict(**REF, expected_head=HEAD, user_approved=True)


def bb_pr(head):
    return {"id": 42, "state": "OPEN", "fromRef": {"latestCommit": head},
            "toRef": {"repository": {"project": {"key": "P"}, "slug": "r"}}}


@pytest.fixture
def svc(tmp_path, monkeypatch):
    store = Store(tmp_path / "state.db")
    ws = store.get_workspace(store.workspace_id)
    cfg = Config()
    cfg.jira.username = "me"
    bb = Mock(spec=BitbucketClient)
    bb.username = "me"
    bb.base_url = "https://example.invalid"
    service = Service(cfg, None, bb, store, workspace=ws)
    monkeypatch.setattr(srv, "_resolve", lambda _: ws)
    monkeypatch.setattr(srv, "_full_svc", lambda _: service)
    monkeypatch.setattr(srv, "_pr_issue_preview_service", lambda _: service)
    monkeypatch.setattr(srv, "_executor_session", lambda: "mine")
    yield service
    service.close()


@pytest.mark.parametrize("scenario", ["missing", "stale", "other", "changed", "removed", "success"])
def test_assignment_at_both_boundaries(svc, scenario):
    store = svc.store
    with store.job_write():
        job = store.create_assigned_job("task/P-1", "other" if scenario == "other" else "mine", "task")

    def post(*args, **kwargs):
        assert not store.conn.in_transaction
        with store.job_write():
            if scenario == "changed":
                store.conn.execute("UPDATE job_assignments SET session='other'")
            if scenario == "removed":
                store.conn.execute("DELETE FROM job_assignments")
        return PR(id=42, project="P", repository="r", source_branch="f", target_branch="main", url="receipt")

    svc.bitbucket.pr_create.side_effect = post
    token = {"missing": "", "stale": "stale"}.get(scenario, job.lifecycle_token)
    call = srv.jwu_pr_create("main", source="f", project="P", repo="r", from_job=job.id,
                             title="task", description="body", workspace="work", lifecycle_token=token)
    if scenario in ("missing", "stale", "other"):
        with pytest.raises(ValueError):
            asyncio.run(call)
        svc.bitbucket.pr_create.assert_not_called()
    else:
        result = asyncio.run(call)
        svc.bitbucket.pr_create.assert_called_once()
        assert result["url"] == "receipt" and result["job_linked"] == (scenario == "success")
        assert bool(result.get("warning")) == (scenario != "success")
    assert bool(store.get_job(job.id).prs) == (scenario == "success")


def test_no_process_branch_in_shared_mcp(svc, monkeypatch):
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setattr(srv, "_registry", lambda: svc.store)
    with pytest.raises(ValueError, match="source"):
        asyncio.run(srv.jwu_pr_create("main", workspace="work"))
    svc.bitbucket.pr_create.assert_not_called()


@pytest.mark.parametrize("scenario", ["lost", "ignored", "unknown", "success"])
def test_github_reviewers_wait_for_confirmed_link(svc, monkeypatch, scenario):
    gh = Mock(spec=GitHubClient)
    monkeypatch.setattr(svc, "pr_client", gh)
    store = svc.store
    with store.job_write():
        job = store.create_assigned_job("task/P-1", "mine", "task")
        if scenario == "ignored":
            store.conn.execute("CREATE TEMP TRIGGER no_link BEFORE INSERT ON job_prs BEGIN SELECT RAISE(IGNORE); END")

    def post(*args, **kwargs):
        assert kwargs["reviewers"] == []
        if scenario == "lost":
            with store.job_write():
                store.conn.execute("UPDATE job_assignments SET session='other'")
        return PR(id=42, project="P", repository="r", source_branch="f", target_branch="main")

    gh.pr_create.side_effect = post
    if scenario == "unknown":
        gh._post.side_effect = TimeoutError()
    result = asyncio.run(srv.jwu_pr_create("main", source="f", project="P", repo="r", from_job=job.id,
                                          title="task", description="body",
                                          workspace="work", lifecycle_token=job.lifecycle_token, reviewers=["bob"]))
    assert result["job_linked"] == (scenario in ("success", "unknown"))
    assert result["reviewers_requested"] == (scenario == "success")
    assert bool(result.get("warning")) == (scenario != "success")
    gh.pr_create.assert_called_once()
    if result["job_linked"]:
        gh._post.assert_called_once_with("/repos/P/r/pulls/42/requested_reviewers", {"reviewers": ["bob"]})
    else:
        gh._post.assert_not_called()


def test_job_draft_must_match_preview(svc):
    job = svc.store.create_job("P-1", "task")
    args = dict(workspace="work", project="P", repo="r", source="f", target="main", from_job=job.id)
    first = asyncio.run(srv.jwu_pr_create_preview(**args))
    svc.store.add_job_record(job.id, "changed", kind="phase", status="done")
    second = asyncio.run(srv.jwu_pr_create_preview(**args))
    assert first["description"] != second["description"]
    for plan in ("", first["plan_id"]):
        with pytest.raises(ValueError, match="expected_plan"):
            asyncio.run(srv.jwu_pr_create(**args, expected_plan=plan))
    svc.bitbucket.pr_create.assert_not_called()
    svc.bitbucket.pr_create.return_value = PR(id=42, project="P", repository="r", source_branch="f", target_branch="main")
    asyncio.run(srv.jwu_pr_create(**args, expected_plan=second["plan_id"]))
    assert svc.bitbucket.pr_create.call_args.kwargs["description"] == second["description"]


@pytest.mark.parametrize("delete", [True, False])
def test_comment_content_and_version_pinned(svc, delete):
    bb = svc.bitbucket
    bb.pr_raw.return_value = bb_pr(HEAD)
    raw = {"id": 2, "author": {"name": "me"}, "text": "old", "version": 1}
    bb.pr_comment_get.return_value = raw
    args = dict(comment_id=2) if delete else dict(comment_id=2, text="next")
    preview = asyncio.run(srv.jwu_pr_comment_preview(**REF, **args))
    fn = srv.jwu_pr_comment_delete if delete else srv.jwu_pr_comment_edit
    write = bb.pr_comment_delete if delete else bb.pr_comment_update
    for patch in ({"version": 2}, {"text": "new"}):
        bb.pr_comment_get.return_value = dict(raw, **patch)
        with pytest.raises(ValueError, match="превью"):
            asyncio.run(fn(**APPROVED, **args, expected_plan=preview["plan_id"]))
    bb.pr_comment_get.return_value = raw
    with pytest.raises(ValueError, match="превью"):
        asyncio.run(fn(**APPROVED, **args))
    write.assert_not_called()
    asyncio.run(fn(**APPROVED, **args, expected_plan=preview["plan_id"]))
    write.assert_called_once()


def test_attachment_bytes_checked_as_batch_and_frozen(svc, tmp_path, monkeypatch):
    jira = Mock(base_url="https://jira.invalid")
    monkeypatch.setattr(svc, "tasks_client", jira)
    monkeypatch.setattr(svc, "_client_for_key", lambda key: jira)
    paths = [tmp_path / "one", tmp_path / "two"]
    for path in paths:
        path.write_bytes(b"old")
    args = dict(key="P-1", workspace="work", paths=list(map(str, paths)))
    plan = asyncio.run(srv.jwu_issue_attach_preview(**args))["plan_id"]
    paths[1].write_bytes(b"new")
    for token in ("", plan):
        with pytest.raises(ValueError):
            asyncio.run(srv.jwu_issue_attach(**args, dry_run=False, expected_plan=token))
    jira.add_attachment.assert_not_called()
    paths[1].write_bytes(b"old")

    def upload(key, snapshot):
        paths[1].write_bytes(b"new")
        for _ in range(2):
            with snapshot.open("rb") as stream:
                assert stream.read() == b"old"
        return [{"id": "1"}]

    jira.add_attachment.side_effect = upload
    result = asyncio.run(srv.jwu_issue_attach(**args, dry_run=False, expected_plan=plan))
    assert [item["filename"] for item in result["attachments"]] == ["one", "two"]


def test_github_comment_pins_kind_text_and_timestamp(svc, monkeypatch):
    gh = Mock(spec=GitHubClient)
    gh.api_url = "https://api.github.invalid"
    gh._get.return_value = {"number": 42, "state": "open", "head": {"sha": HEAD},
                            "base": {"repo": {"owner": {"login": "P"}, "name": "r"}}}
    monkeypatch.setattr(svc, "pr_client", gh)
    monkeypatch.setattr(svc, "_me_names", lambda: ["me"])
    raw = {"id": 2, "user": {"login": "me"}, "body": "old", "_kind": "issue", "updated_at": "v1"}
    gh.pr_comment_get.return_value = raw
    preview = asyncio.run(srv.jwu_pr_comment_preview(**REF, comment_id=2, text="new"))
    for patch in ({"_kind": "pull"}, {"body": "changed"}, {"updated_at": "v2"}):
        gh.pr_comment_get.return_value = dict(raw, **patch)
        with pytest.raises(ValueError, match="превью"):
            asyncio.run(srv.jwu_pr_comment_edit(**APPROVED, comment_id=2, text="new",
                                                expected_plan=preview["plan_id"]))
    gh.pr_comment_update.assert_not_called()


def test_checked_upload_uses_jira_multipart(svc, tmp_path, monkeypatch):
    import httpx
    import respx
    from jwu.core.jira import JiraClient

    jira = JiraClient("https://jira.invalid", "token")
    monkeypatch.setattr(svc, "tasks_client", jira)
    path = tmp_path / "data.txt"
    path.write_bytes(b"original content")
    args = dict(key="P-1", workspace="work", paths=[str(path)])
    try:
        with respx.mock:
            route = respx.post("https://jira.invalid/rest/api/2/issue/P-1/attachments").mock(
                return_value=httpx.Response(200, json=[{"id": "7"}]))
            preview = asyncio.run(srv.jwu_issue_attach(**args))
            asyncio.run(srv.jwu_issue_attach(**args, dry_run=False, expected_plan=preview["plan_id"]))
            body = route.calls.last.request.content
            assert b'filename="data.txt"' in body and b"original content" in body
    finally:
        jira.close()


@pytest.mark.parametrize("fn,args", [
    (srv.jwu_pr_comment, dict(text="x")),
    (srv.jwu_pr_comment_edit, dict(text="x", comment_id=2)),
    (srv.jwu_pr_comment_delete, dict(comment_id=2)),
    (srv.jwu_pr_review, dict(status="APPROVED")),
])
def test_head_and_consent_required(svc, fn, args):
    bb = svc.bitbucket
    bb.pr_raw.return_value = bb_pr("b" * 40)
    bb.pr_comment_get.return_value = {"author": {"name": "me"}}
    with pytest.raises(ValueError, match="user_approved"):
        asyncio.run(fn(**REF, **args))
    with pytest.raises(ValueError, match="HEAD"):
        asyncio.run(fn(**APPROVED, **args))
    for method in [bb.pr_comment_add, bb.pr_comment_update, bb.pr_comment_delete, bb.pr_review]:
        method.assert_not_called()


def test_bitbucket_review_partial_success(svc):
    bb = svc.bitbucket
    bb.pr_raw.side_effect = [bb_pr(HEAD), bb_pr("b" * 40)]
    bb.pr_review.return_value = {"status": "APPROVED"}
    result = asyncio.run(srv.jwu_pr_review(**APPROVED, status="APPROVED", text="ok"))
    assert result["result"] == bb.pr_review.return_value and not result["comment_confirmed"]
    bb.pr_review.assert_called_once()
    bb.pr_comment_add.assert_not_called()


def test_github_pins_revision_in_post(svc, monkeypatch):
    gh = Mock(spec=GitHubClient)
    gh._get.return_value = {"number": 42, "state": "open", "head": {"sha": HEAD},
                            "base": {"repo": {"owner": {"login": "P"}, "name": "r"}}}
    gh.pr_diff.return_value = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n"
    gh._post.return_value = {"id": 5}
    monkeypatch.setattr(svc, "_require_prs", lambda: gh)
    svc.pr_review("P", "r", 42, "APPROVED", expected_head=HEAD)
    svc.pr_comment_add("P", "r", 42, "x", path="a", line=1, expected_head=HEAD)
    assert [call.args[1]["commit_id"] for call in gh._post.call_args_list] == [HEAD, HEAD]
    gh.latest_commit.assert_not_called()


def test_preview_tools_only_open_readers(tmp_path, monkeypatch):
    path = tmp_path / "state.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    monkeypatch.setenv("JWU_MCP_SHARED", "1")
    monkeypatch.setattr(srv, "_registry", lambda: pytest.fail("writable registry"))
    monkeypatch.setattr(srv, "_cached_readers", {})
    service = Mock(spec=Service)
    service.tasks_client = Mock()
    service.key_is_client_facing.return_value = True
    service.pr_head.return_value = HEAD

    def reader(ws, *, read_only):
        assert read_only and ws.slug == "work"
        return service

    monkeypatch.setattr(Service, "for_workspace", staticmethod(reader))
    catalog = {t.name: t for t in asyncio.run(srv.mcp.list_tools())}
    with Store(path) as observer:
        version = observer.conn.execute("PRAGMA data_version").fetchone()[0]
        for fn, args, method in [
            (srv.jwu_pr_create_preview, dict(source="f", target="main"), "create_pr_for_job"),
            (srv.jwu_pr_reviewers_preview, dict(project="P", repo="r", pr_id=42), "pr_reviewers"),
            (srv.jwu_confluence_create_preview, dict(title="a", body="b"), "confluence_create"),
            (srv.jwu_confluence_update_preview, dict(page_id="1", title="a"), "confluence_update"),
            (srv.jwu_issue_create_preview, dict(project="P", summary="a"), "create_issue"),
            (srv.jwu_comment_preview, dict(key="P-1", text="a"), ""),
            (srv.jwu_issue_attach_preview, dict(key="P-1", paths=[]), ""),
        ]:
            tool = catalog[fn.__name__]
            assert tool.annotations.readOnlyHint and "dry_run" not in tool.inputSchema["properties"]
            if method:
                getattr(service, method).return_value = {"dry_run": True}
            assert asyncio.run(fn(workspace="work", **args))["dry_run"]
            if method:
                assert getattr(service, method).call_args.kwargs["dry_run"] is True
        assert asyncio.run(srv.jwu_pr_head(**REF))["head"] == HEAD
        service.pr_comment_preview.return_value = {"plan_id": "p"}
        assert catalog["jwu_pr_comment_preview"].annotations.readOnlyHint
        assert asyncio.run(srv.jwu_pr_comment_preview(**REF, comment_id=2))["plan_id"] == "p"
        service.add_comment.assert_not_called()
        service.add_attachment.assert_not_called()
        assert observer.conn.execute("PRAGMA data_version").fetchone()[0] == version
