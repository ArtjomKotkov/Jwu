"""Тесты CI-сборок: build-status (Bitbucket) + детализация из Jenkins."""

import httpx
import pytest
import respx

from jwu.core.bitbucket import BitbucketClient
from jwu.core.config import Config
from jwu.core.jenkins import JenkinsClient, parse_build_url
from jwu.core.jira import JiraClient
from jwu.core.service import Service
from jwu.core.store import Store

JIRA = "https://jira.test"
BB = "https://git.test"
JEN = "https://jenkins.test"
BUILD_URL = f"{JEN}/job/app/job/tests/7/display/redirect"


def _build_status_raw(url=BUILD_URL):
    """Bitbucket задваивает запись по одной сборке: чистый ключ + ключ с экранированием."""
    return {
        "size": 2,
        "values": [
            {"state": "FAILED", "key": "ci/tests", "name": "tests",
             "url": url, "description": "#7 failed in 3 min", "dateAdded": 1700000000000},
            {"state": "FAILED", "key": "tests-https:\\/\\/jenkins\\/", "name": "tests",
             "url": url, "description": "built by Jenkins", "dateAdded": 1700000000000},
        ],
    }


def _jenkins_build_info_raw():
    return {
        "number": 7, "result": "FAILURE", "building": False,
        "duration": 180000, "estimatedDuration": 240000, "displayName": "#7",
        "actions": [
            {},
            {"lastBuiltRevision": {"branch": [{"SHA1": "deadbeef00", "name": "origin/x"}]}},
        ],
    }


def _jenkins_testreport_raw():
    # один ответ покрывает и test_summary, и failed_cases (берут разные поля).
    return {
        "failCount": 1, "passCount": 12, "skipCount": 8,
        "suites": [{"cases": [
            {"className": "demo.tests.test_reader",
             "name": "test_reader[SampleReader]", "status": "REGRESSION",
             "errorDetails": "TypeError: Can't instantiate abstract class",
             "errorStackTrace": "Traceback ... abstract method read_sample"},
            {"className": "demo.tests.test_ok", "name": "test_passes",
             "status": "PASSED", "errorDetails": None, "errorStackTrace": None},
        ]}],
    }


def test_parse_build_url():
    assert parse_build_url(BUILD_URL) == ("job/app/job/tests", 7)
    assert parse_build_url(f"{JEN}/job/a/job/b/12/console") == ("job/a/job/b", 12)
    assert parse_build_url("https://x/not-a-build") is None
    assert parse_build_url("") is None


@respx.mock
def test_bitbucket_build_statuses_dedup():
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").mock(
        return_value=httpx.Response(200, json=_build_status_raw()))
    with BitbucketClient(BB, "tok") as bb:
        builds = bb.build_statuses("abc")
    assert len(builds) == 1                 # задвоение схлопнуто по url
    assert builds[0].key == "ci/tests"  # выбран ключ без обратных слэшей
    assert builds[0].state == "FAILED"


@respx.mock
def test_jenkins_failed_cases_and_summary():
    respx.get(f"{JEN}/job/app/job/tests/7/testReport/api/json").mock(
        return_value=httpx.Response(200, json=_jenkins_testreport_raw()))
    with JenkinsClient(JEN, ("u", "tok")) as jk:
        summary = jk.test_summary("job/app/job/tests", 7)
        cases = jk.failed_cases("job/app/job/tests", 7)
    assert summary == {"fail": 1, "passed": 12, "skip": 8}
    assert len(cases) == 1                   # PASSED отфильтрован
    assert cases[0]["status"] == "REGRESSION"
    assert "abstract method" in cases[0]["stack"]


@respx.mock
def test_jenkins_test_summary_none_when_no_report():
    respx.get(f"{JEN}/job/a/job/b/1/testReport/api/json").mock(
        return_value=httpx.Response(404, text="no tests"))
    with JenkinsClient(JEN, ("u", "tok")) as jk:
        assert jk.test_summary("job/a/job/b", 1) is None
        assert jk.failed_cases("job/a/job/b", 1) == []


def _service(tmp_path, *, with_jenkins=True):
    cfg = Config()
    cfg.jira.base_url = JIRA
    cfg.bitbucket.base_url = BB
    cfg.jenkins.base_url = JEN
    cfg.jenkins.username = "u" if with_jenkins else ""
    jenkins = JenkinsClient(JEN, ("u", "tok") if with_jenkins else None)
    return Service(cfg, JiraClient(JIRA, "t"), BitbucketClient(BB, "t"),
                   Store(tmp_path / "s.db"), jenkins)


def _mock_pr_build_chain():
    respx.get(f"{BB}/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/42/commits").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "abc"}], "isLastPage": True}))
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").mock(
        return_value=httpx.Response(200, json=_build_status_raw()))


@respx.mock
def test_build_report_collects_failures(tmp_path):
    _mock_pr_build_chain()
    base = f"{JEN}/job/app/job/tests/7"
    respx.get(f"{base}/api/json").mock(
        return_value=httpx.Response(200, json=_jenkins_build_info_raw()))
    respx.get(f"{base}/testReport/api/json").mock(
        return_value=httpx.Response(200, json=_jenkins_testreport_raw()))
    respx.get(f"{base}/consoleText").mock(
        return_value=httpx.Response(200, text="...console tail..."))

    svc = _service(tmp_path)
    report = svc.build_report("PROJ", "repo", 42)
    svc.close()

    assert report is not None
    assert report.state == "FAILED"
    assert report.jenkins_available is True
    assert report.result == "FAILURE"
    assert report.branch == "origin/x" and report.sha == "deadbeef00"
    assert report.summary == {"fail": 1, "passed": 12, "skip": 8}
    assert len(report.failures) == 1
    assert report.failures[0].class_name == "demo.tests.test_reader"
    assert "abstract method" in report.failures[0].stack
    assert report.console_tail == "...console tail..."


@respx.mock
def test_build_report_degrades_without_jenkins_token(tmp_path):
    _mock_pr_build_chain()
    svc = _service(tmp_path, with_jenkins=False)
    report = svc.build_report("PROJ", "repo", 42)
    svc.close()
    assert report is not None
    assert report.state == "FAILED"          # статус из Bitbucket есть
    assert report.jenkins_available is False
    assert not report.failures
    assert "токен не настроен" in report.note


@respx.mock
def test_build_report_none_when_no_builds(tmp_path):
    respx.get(f"{BB}/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/42/commits").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "abc"}], "isLastPage": True}))
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").mock(
        return_value=httpx.Response(200, json={"size": 0, "values": []}))
    svc = _service(tmp_path)
    assert svc.build_report("PROJ", "repo", 42) is None
    svc.close()


@respx.mock
def test_fill_builds_marks_pr_queued_in_jenkins(tmp_path):
    """Сборки на head-коммите нет, а в очереди Jenkins стоит сборка ветки PR — «в очереди».
    Очередь читается один раз на проход, не на каждый PR."""
    from jwu.core.models import PR

    for pr_id in (42, 43):
        respx.get(f"{BB}/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/{pr_id}/commits").mock(
            return_value=httpx.Response(200, json={"values": [{"id": f"c{pr_id}"}], "isLastPage": True}))
        respx.get(f"{BB}/rest/build-status/1.0/commits/c{pr_id}").mock(
            return_value=httpx.Response(200, json={"values": []}))
    queue = respx.get(f"{JEN}/queue/api/json").mock(return_value=httpx.Response(200, json={"items": [
        {"task": {"name": "app-pr-tests"},
         "actions": [{}, {"parameters": [{"name": "SOURCE_BRANCH", "value": "AB-42-fix"},
                                         {"name": "BITBUCKET_PROJECT_KEY", "value": "PROJ"},
                                         {"name": "BITBUCKET_REPO_SLUG", "value": "repo"},
                                         {"name": "MAXFAIL", "value": 3}]}]},
    ]}))
    svc = _service(tmp_path)
    queued = PR(id=42, project="PROJ", repository="repo", source_branch="AB-42-fix")
    idle = PR(id=43, project="PROJ", repository="repo", source_branch="AB-43-other")
    svc._fill_builds(queued)
    svc._fill_builds(idle)
    assert queued.latest_commit == "c42" and queued.builds == [] and queued.build_queued
    assert queued.queue_checked and idle.queue_checked and not idle.build_queued and queue.call_count == 1
    svc.close()


def _queue_item(task, **params):
    return {"task": {"name": task}, "actions": [{"parameters": [
        {"name": key, "value": value} for key, value in params.items()]}]}


@pytest.mark.parametrize("items", [
    [_queue_item("PR-42")],
    [_queue_item("tests", SOURCE_BRANCH="fix")],
    [_queue_item("PR-42", PROJECT_KEY="PROJ"), _queue_item("tests", REPO_SLUG="repo", SOURCE_BRANCH="fix")],
    [_queue_item("PR-42", PROJECT_KEY="PROJ", REPO_SLUG="repo", SOURCE_BRANCH="other")],
    [_queue_item("PR-42", REPOSITORY="PROJ/repo", REPO_SLUG="other")],
    [_queue_item("PR-42", REPOSITORY="https://git.test/PROJ/repo.git")],
])
@respx.mock
def test_ambiguous_queue_keeps_commit_result(tmp_path, items):
    from jwu.core.models import PR

    respx.get(f"{JEN}/queue/api/json").respond(200, json={"items": items})
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").respond(200, json=_build_status_raw())
    with _service(tmp_path) as svc:
        pr = PR(id=42, project="PROJ", repository="repo", source_branch="fix", latest_commit="abc")
        svc._fill_builds(pr)
        assert pr.queue_unavailable and not pr.queue_checked and not pr.build_queued
        assert pr.build_state == "FAILED" and not pr.ci_unavailable


@respx.mock
def test_partial_queue_keeps_confirmed_match(tmp_path):
    from jwu.core.models import PR

    respx.get(f"{JEN}/queue/api/json").respond(200, json={"items": [
        None, _queue_item("tests", CHANGE_ID="42", REPOSITORY="PROJ/repo"),
    ]})
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").respond(200, json={"values": []})
    with _service(tmp_path) as svc:
        confirmed = PR(id=42, project="PROJ", repository="repo", latest_commit="abc")
        unknown = PR(id=43, project="PROJ", repository="repo", latest_commit="abc")
        svc._fill_builds(confirmed)
        svc._fill_builds(unknown)
        assert confirmed.build_queued and confirmed.queue_checked and not confirmed.queue_unavailable
        assert not unknown.build_queued and not unknown.queue_checked and unknown.queue_unavailable


@respx.mock
def test_queue_scope_per_pr_in_shared_cache(tmp_path):
    from jwu.core.models import PR

    route = respx.get(f"{JEN}/queue/api/json").respond(200, json={"items": [
        _queue_item("PR-42", REPOSITORY="PROJ/repo"),
        _queue_item("tests", SOURCE_BRANCH="fix"),
        _queue_item("tests", COMMENT="other", DESCRIPTION="PR-43"),
    ]})
    respx.get(f"{BB}/rest/build-status/1.0/commits/abc").respond(200, json={"values": []})
    with _service(tmp_path) as svc:
        def check(project, repo, number, branch):
            pr = PR(id=number, project=project, repository=repo, source_branch=branch, latest_commit="abc")
            svc._fill_builds(pr)
            return pr.build_queued, pr.queue_checked, pr.queue_unavailable

        assert check("PROJ", "other", 42, "fix") == (False, False, True)
        assert check("PROJ", "repo", 42, "fix") == (True, True, False)
        assert check("PROJ", "other", 42, "other") == (False, True, False)
        assert check("OTHER", "repo", 42, "other") == (False, True, False)
        assert check("PROJ", "repo", 43, "other") == (False, True, False)
        assert route.call_count == 1


@respx.mock
def test_fill_builds_queue_unavailable_is_not_queued(tmp_path):
    from jwu.core.models import PR

    respx.get(f"{BB}/rest/api/1.0/projects/PROJ/repos/repo/pull-requests/42/commits").mock(
        return_value=httpx.Response(200, json={"values": [{"id": "c42"}], "isLastPage": True}))
    respx.get(f"{BB}/rest/build-status/1.0/commits/c42").mock(return_value=httpx.Response(200, json={"values": []}))
    respx.get(f"{JEN}/queue/api/json").mock(return_value=httpx.Response(403, text="nope"))
    svc = _service(tmp_path)
    pr = PR(id=42, project="PROJ", repository="repo", source_branch="AB-42-fix")
    svc._fill_builds(pr)
    assert pr.build_queued is False
    svc.close()
