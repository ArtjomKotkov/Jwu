"""Правка и удаление через jwu: только своё, после подтверждения (JWU-53)."""

import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import timechain
from jwu.core.bitbucket import BitbucketClient
from jwu.core.config import Config
from jwu.core.github import GitHubClient, GitHubError
from jwu.core.jira import JiraClient, JiraError
from jwu.core.service import Service
from jwu.core.store import Store

JIRA = "https://jira.test"
BB = "https://git.test"
GH = "https://api.github.test"
API = f"{JIRA}/rest/api/2"
PR_BASE = f"{BB}/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/42"
runner = CliRunner()


def _svc(tmp_path):
    cfg = Config()
    cfg.jira.base_url = JIRA
    cfg.jira.username = "alice"
    cfg.bitbucket.base_url = BB
    cfg.bitbucket.project = "PROJ"
    cfg.bitbucket.repo = "repo"
    cfg.support.base_url = JIRA
    cfg.support.project = "SUP"
    store = Store(tmp_path / "s.db")
    store.use_workspace(store.get_workspace_by_slug("work").id)
    return Service(cfg, JiraClient(JIRA, "tok"), BitbucketClient(BB, "tok"), store)


def _body(route):
    return json.loads(route.calls.last.request.content)


# --- Jira: комменты ------------------------------------------------------------ #

@respx.mock
def test_issue_comment_edit_and_delete_own(tmp_path):
    respx.get(f"{API}/myself").respond(200, json={"name": "alice"})
    respx.get(f"{API}/issue/PROJ-1/comment/10").mock(return_value=httpx.Response(200, json={
        "id": "10", "body": "старый", "author": {"name": "alice"}}))
    put = respx.put(f"{API}/issue/PROJ-1/comment/10").mock(return_value=httpx.Response(200, json={"id": "10"}))
    delete = respx.delete(f"{API}/issue/PROJ-1/comment/10").mock(return_value=httpx.Response(204))
    svc = _svc(tmp_path)
    try:
        res = svc.issue_comment_update("PROJ-1", "10", "новый")
        assert _body(put) == {"body": "новый"} and res["before"] == "старый"
        assert svc.issue_comment_delete("PROJ-1", "10")["text"] == "старый" and delete.call_count == 1
        with pytest.raises(ValueError, match="Пустой"):
            svc.issue_comment_update("PROJ-1", "10", "  ")
    finally:
        svc.close()


@respx.mock
def test_foreign_comment_refused(tmp_path):
    respx.get(f"{API}/myself").respond(200, json={"name": "alice", "displayName": "colleague"})
    respx.get(f"{API}/issue/PROJ-1/comment/11").mock(return_value=httpx.Response(200, json={
        "id": "11", "body": "чужой", "author": {"name": "colleague"}}))
    put = respx.put(f"{API}/issue/PROJ-1/comment/11")
    svc = _svc(tmp_path)
    try:
        with pytest.raises(ValueError, match="не твой"):
            svc.issue_comment_update("PROJ-1", "11", "перезапишу")
        assert put.call_count == 0
    finally:
        svc.close()


@respx.mock
def test_jira_identity_unavailable_or_conflicting(tmp_path):
    url = f"{API}/issue/PROJ-1/comment/11"
    respx.get(url).respond(200, json={"author": {"name": "alice", "key": "A"}})
    delete = respx.delete(url)
    me = respx.get(f"{API}/myself").respond(403)
    with _svc(tmp_path) as svc:
        with pytest.raises(JiraError):
            svc.issue_comment_delete("PROJ-1", "11")
        me.respond(200, json={"name": "alice", "key": "B"})
        with pytest.raises(ValueError, match="не твой"):
            svc.issue_comment_delete("PROJ-1", "11")
        assert not delete.called


def test_support_comment_edit_requires_client_facing(tmp_path):
    svc = _svc(tmp_path)
    try:
        with pytest.raises(ValueError, match="КЛИЕНТ"):
            svc.issue_comment_update("SUP-5", "1", "текст")
        with pytest.raises(ValueError, match="КЛИЕНТ"):
            svc.issue_comment_delete("SUP-5", "1")
    finally:
        svc.close()


# --- Jira: задача и ворклоги --------------------------------------------------- #

@respx.mock
def test_issue_update_fields(tmp_path):
    put = respx.put(f"{API}/issue/PROJ-1").mock(return_value=httpx.Response(204))
    svc = _svc(tmp_path)
    try:
        res = svc.issue_update("PROJ-1", summary=" Новый заголовок ", assignee="", labels=["stat"], priority="High")
        assert _body(put) == {"fields": {"summary": "Новый заголовок", "assignee": None,
                                         "labels": ["stat"], "priority": {"name": "High"}}}
        assert res["fields"] == ["assignee", "labels", "priority", "summary"]
        with pytest.raises(ValueError, match="Нечего"):
            svc.issue_update("PROJ-1")
    finally:
        svc.close()


def test_no_issue_delete_anywhere():
    from jwu import mcp_server as srv

    assert not hasattr(JiraClient, "delete_issue")
    assert not any("issue_delete" in name for name in dir(srv))


@respx.mock
def test_worklog_edit_converts_started_to_workspace_tz(tmp_path):
    respx.get(f"{API}/myself").respond(200, json={"name": "alice"})
    respx.get(f"{API}/issue/PROJ-1/worklog/77").mock(return_value=httpx.Response(200, json={
        "id": "77", "timeSpent": "1h", "started": "2026-09-30T09:00:00.000+0300", "comment": "было",
        "author": {"name": "alice"}}))
    put = respx.put(f"{API}/issue/PROJ-1/worklog/77").mock(return_value=httpx.Response(200, json={}))
    svc = _svc(tmp_path)
    try:
        timechain.set_timezone(svc.store, svc.store.workspace_id, "МСК")
        res = svc.worklog_update("PROJ-1", "77", time="90m", started="2026-09-30 10:00", comment="стало")
        assert _body(put) == {"timeSpent": "1h 30m", "started": "2026-09-30T10:00:00.000+0300", "comment": "стало"}
        assert put.calls.last.request.url.params["adjustEstimate"] == "auto"
        assert res["before"]["time"] == "1h"
    finally:
        svc.close()


@respx.mock
def test_worklog_delete_own_only(tmp_path):
    respx.get(f"{API}/myself").respond(200, json={"name": "alice"})
    respx.get(f"{API}/issue/PROJ-1/worklog/77").mock(return_value=httpx.Response(200, json={
        "id": "77", "timeSpent": "1h", "author": {"name": "alice"}}))
    respx.get(f"{API}/issue/PROJ-1/worklog/78").mock(return_value=httpx.Response(200, json={
        "id": "78", "timeSpent": "2h", "author": {"name": "boss"}}))
    d77 = respx.delete(f"{API}/issue/PROJ-1/worklog/77").mock(return_value=httpx.Response(204))
    d78 = respx.delete(f"{API}/issue/PROJ-1/worklog/78")
    svc = _svc(tmp_path)
    try:
        assert svc.worklog_delete("PROJ-1", "77")["deleted"] and d77.call_count == 1
        with pytest.raises(ValueError, match="не твой"):
            svc.worklog_delete("PROJ-1", "78")
        assert d78.call_count == 0
    finally:
        svc.close()


@respx.mock
def test_support_uses_only_target_identity(tmp_path):
    base = "https://support.test"
    api = f"{base}/rest/api/2"
    me = respx.get(f"{api}/myself").respond(200, json={"name": "support-user", "displayName": "alice"})
    with _svc(tmp_path) as svc:
        svc.cfg.support.base_url = base
        svc.support = JiraClient(base, "tok")
        for resource in ("comment", "worklog"):
            url = f"{api}/issue/SUP-5/{resource}/1"
            respx.get(url).respond(200, json={"author": {"name": "alice"}})
            put, delete = respx.put(url), respx.delete(url)
            with pytest.raises(ValueError, match="не твой"):
                if resource == "comment":
                    svc.issue_comment_update("SUP-5", "1", "text", client_facing=True)
                else:
                    svc.worklog_update("SUP-5", "1", comment="text")
            with pytest.raises(ValueError, match="не твой"):
                if resource == "comment":
                    svc.issue_comment_delete("SUP-5", "1", client_facing=True)
                else:
                    svc.worklog_delete("SUP-5", "1")
            assert not put.called and not delete.called
        assert me.call_count == 4
        respx.get(url).respond(200, json={"author": {"name": "support-user"}})
        delete.respond(204)
        assert svc.worklog_delete("SUP-5", "1")["deleted"]


def test_to_jira_started_needs_tz():
    assert timechain.to_jira_started("2026-09-30T10:00:00+05:00", "") == "2026-09-30T10:00:00.000+0500"
    with pytest.raises(timechain.ChainError, match="пояс"):
        timechain.to_jira_started("2026-09-30 10:00", "")


# --- Bitbucket: коммент, PR, задачи --------------------------------------------- #

@respx.mock
def test_bitbucket_pr_comment_edit(tmp_path):
    respx.get(f"{PR_BASE}/comments/5").mock(return_value=httpx.Response(200, json={
        "id": 5, "version": 2, "text": "было", "author": {"name": "alice"}}))
    put = respx.put(f"{PR_BASE}/comments/5").mock(return_value=httpx.Response(200, json={"id": 5}))
    svc = _svc(tmp_path)
    try:
        res = svc.pr_comment_update(None, None, 42, 5, "стало")
        assert _body(put) == {"text": "стало", "version": 2} and res["before"] == "было"
    finally:
        svc.close()


def _bb_pr(author="alice"):
    return {"id": 42, "version": 7, "title": "PROJ-1: старое", "description": "было",
            "author": {"user": {"name": author, "displayName": author}},
            "reviewers": [{"user": {"name": "bob", "displayName": "Bob"}, "status": "UNAPPROVED"}],
            "fromRef": {"displayId": "f", "repository": {"slug": "repo", "project": {"key": "PROJ"}}},
            "toRef": {"displayId": "develop", "repository": {"slug": "repo", "project": {"key": "PROJ"}}},
            "state": "OPEN", "links": {"self": [{"href": "x"}]}}


@respx.mock
def test_reviewers_add_remove_repeat_and_lost_response(tmp_path):
    raw = _bb_pr()
    raw["fromRef"]["latestCommit"] = "a" * 40
    raw["reviewers"].append({"user": {"name": "keep"}, "status": "APPROVED"})
    respx.get(PR_BASE).mock(side_effect=lambda request: httpx.Response(200, json=raw))

    def apply(request):
        payload = json.loads(request.content)
        raw["version"] += 1
        raw["reviewers"] = payload["reviewers"]
        if raw["version"] == 8:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(200, json=raw)

    put = respx.put(PR_BASE).mock(side_effect=apply)
    with _svc(tmp_path) as svc:
        def change(add, remove):
            plan = svc.pr_reviewers("PROJ", "repo", 42, add=add, remove=remove)
            return svc.pr_reviewers("PROJ", "repo", 42, add=add, remove=remove, dry_run=False,
                                    user_approved=True, expected_plan=plan["plan_id"])

        lost = change(["new"], [])
        assert lost["response_uncertain"] and lost["verified"] and lost["after"] == ["bob", "keep", "new"]
        assert change(["new"], [])["unchanged"]
        assert change([], ["new"])["after"] == ["bob", "keep"]
        assert change([], ["new"])["unchanged"]
        with pytest.raises(ValueError):
            change(["bob", "Bob"], [])
        assert put.call_count == 2


@respx.mock
@pytest.mark.parametrize("mode", ["ok", "foreign", "closed", "version", "head", "409", "timeout", "mismatch"])
def test_reviewers_exact_plan(tmp_path, mode):
    raw = _bb_pr("other" if mode == "foreign" else "alice")
    raw["fromRef"]["latestCommit"] = "a" * 40
    raw["reviewers"].append({"user": {"name": "keep"}, "status": "APPROVED"})
    if mode == "closed":
        raw["state"] = "MERGED"
    get = respx.get(PR_BASE).respond(200, json=raw)
    put = respx.put(PR_BASE)
    svc = _svc(tmp_path)
    try:
        def run(**kw):
            return svc.pr_reviewers("PROJ", "repo", 42, add=["new"], remove=["bob"], **kw)

        if mode in ("closed", "foreign"):
            with pytest.raises(ValueError):
                run()
            assert not put.called
            return
        preview = run()
        assert preview["after"] == ["keep", "new"] and not put.called
        with pytest.raises(ValueError):
            run(dry_run=False, expected_plan=preview["plan_id"])
        if mode == "version":
            raw["version"] += 1
        if mode == "head":
            raw["fromRef"]["latestCommit"] = "b" * 40
        final = {**raw, "version": 8, "reviewers": [raw["reviewers"][1], {"user": {"name": "new"}}]}
        get.mock(side_effect=[httpx.Response(200, json=raw),
                              httpx.Response(200, json=raw if mode in ("mismatch", "409", "timeout") else final)])
        if mode == "timeout":
            put.mock(side_effect=httpx.ReadTimeout("timeout"))
        else:
            put.respond(409 if mode == "409" else 200, json={})
        args = dict(dry_run=False, expected_plan=preview["plan_id"], user_approved=True)
        if mode == "ok":
            assert run(**args)["updated"]
            assert _body(put)["reviewers"] == [{"user": {"name": n}} for n in ("keep", "new")]
            for key in ("title", "description", "version", "toRef"):
                assert _body(put)[key] == raw[key]
        else:
            with pytest.raises(ValueError):
                run(**args)
        assert put.call_count == (0 if mode in ("version", "head") else 1)
        if put.called:
            assert get.call_count == 3
    finally:
        svc.close()


@respx.mock
def test_bitbucket_pr_update_keeps_reviewers(tmp_path):
    respx.get(PR_BASE).mock(return_value=httpx.Response(200, json=_bb_pr()))
    put = respx.put(PR_BASE).mock(return_value=httpx.Response(200, json=_bb_pr()))
    svc = _svc(tmp_path)
    try:
        res = svc.pr_update(None, None, 42, description="стало")
        assert _body(put) == {"version": 7, "title": "PROJ-1: старое", "description": "стало",
                              "reviewers": [{"user": {"name": "bob"}}]}
        assert res["before"]["description"] == "было" and res["after"] == {"description": "стало"}
    finally:
        svc.close()


@respx.mock
def test_bitbucket_foreign_pr_refused(tmp_path):
    respx.get(PR_BASE).mock(return_value=httpx.Response(200, json=_bb_pr(author="colleague")))
    put = respx.put(PR_BASE)
    svc = _svc(tmp_path)
    try:
        with pytest.raises(ValueError, match="не твой"):
            svc.pr_update(None, None, 42, title="моё")
        assert put.call_count == 0
    finally:
        svc.close()


@respx.mock
def test_bitbucket_pr_task_edit_and_delete(tmp_path):
    respx.get(f"{BB}/rest/api/1.0/tasks/9").mock(return_value=httpx.Response(200, json={
        "id": 9, "text": "старое", "state": "OPEN", "author": {"name": "alice"}}))
    put = respx.put(f"{BB}/rest/api/1.0/tasks/9").mock(return_value=httpx.Response(200, json={
        "id": 9, "text": "Вынести таймаут в настройки", "state": "OPEN"}))
    delete = respx.delete(f"{BB}/rest/api/1.0/tasks/9").mock(return_value=httpx.Response(204))
    svc = _svc(tmp_path)
    try:
        assert svc.pr_task_update(9, "Вынести таймаут в настройки").text == "Вынести таймаут в настройки"
        assert _body(put) == {"id": 9, "text": "Вынести таймаут в настройки"}
        assert svc.pr_task_delete(9)["text"] == "старое" and delete.call_count == 1
        with pytest.raises(ValueError):
            svc.pr_task_update(9, " ".join(["слово"] * 11))   # лимит 10 слов
    finally:
        svc.close()


# --- GitHub ------------------------------------------------------------------- #

@pytest.mark.parametrize("section,field", [("issues", "issue_url"), ("pulls", "pull_request_url")])
@respx.mock
def test_github_comment_requires_parent(section, field):
    api = GH + "/api/v3"
    url = f"{api}/repos/o/r/{section}/comments/3"
    get = respx.get(url)
    patch, delete = respx.patch(url), respx.delete(url)
    kind = "pull" if section == "pulls" else "issue"
    if kind == "issue":
        respx.get(f"{api}/repos/o/r/pulls/comments/3").respond(404)
    with GitHubClient(api, "tok") as gh:
        for parent in (None, f"{api}/repos/o/r/{section}/8", f"{api}/repos/o/other/{section}/7"):
            get.respond(200, json={field: parent})
            with pytest.raises(GitHubError, match="принадлежность"):
                gh.pr_comment_get("o", "r", 7, 3)
            with pytest.raises(GitHubError, match="принадлежность"):
                gh.pr_comment_update("o", "r", 7, 3, "text", kind)
            with pytest.raises(GitHubError, match="принадлежность"):
                gh.pr_comment_delete("o", "r", 7, 3, kind)
            if kind == "issue":
                with pytest.raises(GitHubError, match="принадлежность"):
                    gh.get_comment("o/r#7", 3)
                with pytest.raises(GitHubError, match="принадлежность"):
                    gh.update_comment("o/r#7", 3, "text")
                with pytest.raises(GitHubError, match="принадлежность"):
                    gh.delete_comment("o/r#7", 3)
        assert not patch.called and not delete.called
        get.respond(200, json={field: f"{api}/repos/O/R/{section}/7"})
        assert gh.pr_comment_get("o", "r", 7, 3)["_kind"] == kind


@respx.mock
def test_github_pr_update_and_comment_edit():
    gh = GitHubClient(GH, "tok")
    respx.get(f"{GH}/repos/o/r/issues/comments/3").respond(200, json={"issue_url": f"{GH}/repos/o/r/issues/7"})
    patch_pr = respx.patch(f"{GH}/repos/o/r/pulls/7").mock(return_value=httpx.Response(200, json={}))
    patch_c = respx.patch(f"{GH}/repos/o/r/issues/comments/3").mock(return_value=httpx.Response(200, json={}))
    try:
        gh.pr_update("o", "r", 7, title="t")
        assert _body(patch_pr) == {"title": "t"}
        gh.pr_comment_update("o", "r", 7, 3, "x", kind="issue")
        assert _body(patch_c) == {"body": "x"}
    finally:
        gh.close()


# --- CLI ---------------------------------------------------------------------- #

@pytest.mark.parametrize("args", [
    ["comment-edit", "PROJ-1", "10", "-m", "x", "--json"],
    ["comment-delete", "PROJ-1", "10", "--json"],
    ["worklog-edit", "PROJ-1", "77", "--time", "1h", "--json"],
    ["worklog-delete", "PROJ-1", "77", "--json"],
    ["issue", "edit", "PROJ-1", "--summary", "x", "--json"],
    ["pr-comment-edit", "42", "5", "-m", "x", "--json"],
    ["pr-edit", "42", "--title", "x", "--json"],
    ["pr-task", "edit", "9", "новый текст", "--json"],
    ["pr-task", "delete", "9", "--json"],
])
def test_cli_edits_require_confirmation(monkeypatch, args):
    called = []
    monkeypatch.setattr(cli, "_service_with_jira", lambda: called.append(1))
    monkeypatch.setattr(cli, "_service_with_prs", lambda: called.append(1))
    res = runner.invoke(cli.app, args)
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["reason"] == "confirm_required" and not called
