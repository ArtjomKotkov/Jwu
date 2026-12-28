import asyncio
import io
import json
import os
import tarfile
import zipfile
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest

from jwu.core.bitbucket import BitbucketClient, BitbucketError
from jwu.core.github import GitHubClient, GitHubError
from jwu.core.jira import JiraClient, JiraError
from jwu.core.models import Attachment, Issue
from jwu.core.service import Service
from jwu.core.store import Store

BASE = "https://example.invalid"


class Broken(httpx.SyncByteStream):
    def __iter__(self):
        yield b"partial"
        raise httpx.ReadError("offline")


@pytest.mark.parametrize("cls,error", [(JiraClient, JiraError), (BitbucketClient, BitbucketError),
                                       (GitHubClient, GitHubError)])
def test_failed_download_preserves_previous_file(tmp_path, cls, error):
    path = tmp_path / "report.log"
    path.write_bytes(b"existing")
    for response in [httpx.Response(200, stream=Broken()), httpx.Response(302, content=b"redirect"),
                     httpx.Response(206, content=b"partial")]:
        with httpx.Client(transport=httpx.MockTransport(lambda req: response)) as client:
            with pytest.raises(error):
                cls(BASE, "test", client=client).download_attachment(BASE + "/file", path)
        assert path.read_bytes() == b"existing"
        assert list(tmp_path.iterdir()) == [path]


def test_parallel_publication_and_unsupported_filesystem(tmp_path, monkeypatch):
    from jwu.core import attachments
    path = tmp_path / "image.png"
    path.write_bytes(b"old")

    def save(i):
        return attachments.save(httpx.Response(200, content=bytes([i])), path)

    with ThreadPoolExecutor(8) as pool:
        files = list(pool.map(save, range(8)))
    assert len(set(files)) == 8 and path.read_bytes() == b"old"
    for i, file in enumerate(files):
        assert file.read_bytes() == bytes([i])
        assert file.stat().st_mode & 0o777 == 0o600
    monkeypatch.setattr(os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("unsupported")))
    with pytest.raises(ValueError, match="ссыл"):
        save(10)
    assert len(list(tmp_path.iterdir())) == 9


def test_workspace_isolation_and_size_check(tmp_path, monkeypatch):
    import tempfile
    from jwu.core.config import Config
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    with Store(tmp_path / "db") as s, httpx.Client(transport=httpx.MockTransport(
            lambda req: httpx.Response(200, content=b"ok"))) as client:
        issue = Issue(key="X-1", attachments=[Attachment(filename="a.log", url=BASE + "/a", size=2)])
        paths = []
        for ws in (s.get_workspace_by_slug("work"), s.create_workspace("other")):
            s.use_workspace(ws.id)
            svc = Service(Config(), JiraClient(BASE, "test", client=client), None, s, workspace=ws)
            paths.append((svc.download_attachments(issue.key, issue=issue)[0][1],
                          svc.pr_attachments_dir("P", "repo", 42)))
        assert all(a != b for a, b in zip(*paths))
        issue.attachments[0].size = 50
        with pytest.raises(ValueError, match="размер"):
            svc.download_attachments(issue.key, issue=issue)
        assert list(paths[-1][0].parent.iterdir()) == [paths[-1][0]]


def test_low_space_during_download(tmp_path, monkeypatch):
    from jwu.core import attachments
    free = iter([1024, 12])
    monkeypatch.setattr(attachments.shutil, "disk_usage", lambda p: SimpleNamespace(free=next(free)))
    with pytest.raises(ValueError, match="места"):
        attachments.save(httpx.Response(200, content=b"1234"), tmp_path / "file", reserve=10)
    assert not list(tmp_path.iterdir())


def test_archive_isolated_and_bounded(tmp_path, monkeypatch):
    from jwu.core import attachments
    path = tmp_path / "a.zip"
    for name in ("old", "new"):
        with zipfile.ZipFile(path, "w") as z:
            z.writestr(name, "abc")
        assert [p.name for p in attachments.extract(path)] == [name]
    before = set(tmp_path.iterdir())
    monkeypatch.setattr(attachments, "MAX_UNPACK", 2)
    with pytest.raises(ValueError):
        attachments.extract(path)
    assert set(tmp_path.iterdir()) == before
    monkeypatch.setattr(attachments, "MAX_ITEMS", 1)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("a", "1")
        z.writestr("b", "2")
    with pytest.raises(ValueError):
        attachments.extract(path)
    assert set(tmp_path.iterdir()) == before


def test_tar_regular_only(tmp_path):
    from jwu.core import attachments
    path = tmp_path / "a.tar"
    with tarfile.open(path, "w") as t:
        entry = tarfile.TarInfo("logs/test.log")
        entry.size = 3
        t.addfile(entry, io.BytesIO(b"log"))
    assert attachments.extract(path)[0].read_bytes() == b"log"
    with tarfile.open(path, "w") as t:
        entry.type = tarfile.SYMTYPE
        entry.linkname = "other"
        t.addfile(entry)
    with pytest.raises(ValueError):
        attachments.extract(path)


def test_cli_mcp_same_dest_and_explicit_extraction(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from jwu import mcp_server as mcp
    from jwu.cli import main
    from jwu.core.config import Config

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.writestr("sample.txt", "ok")
    url = BASE + "/a"
    issue = Issue(key="X-1", attachments=[Attachment(id="45", url=url, filename="logs.zip")])
    db = tmp_path / "db"
    dest = tmp_path / "dest"
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    monkeypatch.setattr(mcp, "_measure", lambda *a: None)
    monkeypatch.setattr(mcp, "_base_store", None)
    monkeypatch.setattr(mcp, "_resolve", lambda _: ws)
    with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=data.getvalue()))) as c:
        with Store(db) as store:
            ws = store.get_workspace_by_slug("work")

        def service():
            svc = Service(Config(), JiraClient(BASE, "test", client=c), None, Store(db), workspace=ws)
            svc.issue = lambda key: issue
            return svc

        monkeypatch.setattr(main, "_service_with_jira", service)
        runner = CliRunner()
        args = ["attachments", "X-1", "--download", "--dest", str(dest), "--json"]
        for opt, expected in [([], False), (["--extract"], True), (["--no-extract"], False)]:
            result = runner.invoke(main.app, args + opt)
            assert result.exit_code == 0, result.exception
            row = json.loads(result.stdout)["downloaded"][0]
            assert bool(row["extracted"]) is expected
            assert row["workspace"] == "work" and row["source"] == "jira"
            assert row["bytes"] == len(data.getvalue())
        with service() as svc:
            monkeypatch.setattr(mcp, "_full_svc", lambda _: svc)
            result = asyncio.run(mcp.jwu_attachments("X-1", download=True, workspace="work", dest=str(dest)))
        assert result["downloaded"][0]["path"] == str(dest / "logs-3.zip")
        assert result["downloaded"][0]["id"] == "45"
        assert len(list(dest.glob("*.zip"))) == 4
        assert len(list(dest.glob("*.extracted-*"))) == 1
        if mcp._base_store:
            mcp._base_store.close()


def test_soft_threshold_only_after_approval_and_hard_always(tmp_path, monkeypatch):
    from jwu.core import attachments, jobspace
    unit = 1024 ** 3
    with Store(tmp_path / "db") as s:
        jobspace.set_min_free_gb(s, s.workspace_id, 3)
        jobspace.set_hard_min_free_gb(s, s.workspace_id, 1)
        response = httpx.Response(200, content=b"data")
        available = SimpleNamespace(free=2 * unit)
        monkeypatch.setattr(attachments.shutil, "disk_usage", lambda p: available)
        with pytest.raises(ValueError, match="места"):
            attachments.save(response, tmp_path / "soft", reserve=attachments.reserve_bytes(s))
        approved = attachments.reserve_bytes(s, True)
        assert attachments.save(response, tmp_path / "ok", reserve=approved).read_bytes() == b"data"
        available.free = unit
        with pytest.raises(ValueError, match="места"):
            attachments.save(response, tmp_path / "hard", reserve=approved)


def test_jira_rejects_other_host_before_request(tmp_path):
    with httpx.Client(transport=httpx.MockTransport(lambda req: pytest.fail("unexpected request"))) as client:
        with pytest.raises(JiraError):
            JiraClient(BASE, "test", client=client).download_attachment("https://other.invalid/a", tmp_path / "a")
    assert not list(tmp_path.iterdir())


def test_bad_archive_keeps_only_original(tmp_path):
    from jwu.core import attachments
    a = tmp_path / "broken.zip"
    a.write_bytes(b"not an archive")
    with pytest.raises(ValueError, match="Архив"):
        attachments.extract(a)
    assert list(tmp_path.iterdir()) == [a]


def test_size_mismatch_without_http_length(tmp_path):
    from jwu.core import attachments
    response = httpx.Response(200, stream=httpx.ByteStream(b"short"))
    with pytest.raises(ValueError, match="размер"):
        attachments.save(response, tmp_path / "incomplete", expected=20)
    assert not list(tmp_path.iterdir())


def test_jira_session_refresh_publishes_only_final_response(tmp_path, monkeypatch):
    responses = iter([httpx.Response(401, content=b"expired"), httpx.Response(200, content=b"ok")])
    logins = []
    with httpx.Client(transport=httpx.MockTransport(lambda req: next(responses))) as client:
        jira = JiraClient(BASE, client=client, session_login=("fixture", "test"))
        monkeypatch.setattr(jira, "_login", lambda *args: logins.append(True))
        path = jira.download_attachment(BASE + "/file", tmp_path / "file")
    assert logins == [True] and path.read_bytes() == b"ok"
    assert list(tmp_path.iterdir()) == [path]
