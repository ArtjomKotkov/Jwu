"""Проверки без сети, реальных доступов и системного keyring."""

import asyncio
import base64

import httpx
import pytest
from typer.testing import CliRunner

from jwu import addon_api
from jwu.cli import main as cli
from jwu.core import bitbucket, config, doctor, secrets, service, workspaces
from jwu.core.store import Store


HOST = "https://git.test/bitbucket"
USER = "alice"
PASSWORD = "test:only"
BASIC = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(secrets.keyring, "get_password", lambda *args: None)
    monkeypatch.setattr(cli, "_WORKSPACE_ARG", None)
    monkeypatch.setattr(cli, "_auth_check_report", lambda: None)


@pytest.fixture
def requests(monkeypatch):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"values": []})

    monkeypatch.setattr(bitbucket, "new_client", lambda **kw: httpx.Client(
        transport=httpx.MockTransport(respond), **kw))
    return seen


def test_pat_then_basic_then_pat(monkeypatch, requests, tmp_path):
    cfg = config.Config()
    cfg.bitbucket.base_url = HOST
    monkeypatch.setenv("BITBUCKET_TOKEN", "old-pat")
    monkeypatch.setenv("JIRA_PASSWORD", "jira-only")
    with service._bitbucket_client(cfg) as bb:
        bb.ping()
    cfg.bitbucket.username = USER
    with pytest.raises(config.ConfigError, match="Bitbucket"):
        service._bitbucket_client(cfg)
    monkeypatch.setenv("JWU_BITBUCKET_USER", USER)
    monkeypatch.setenv("JWU_BITBUCKET_URL", HOST)
    monkeypatch.setenv("BITBUCKET_PASSWORD", PASSWORD)
    config.apply_env_overrides(cfg)
    with service._bitbucket_client(cfg) as bb:
        bb.ping()
        bb._send("POST", "/test", {"text": "test"})
        bb.build_statuses("abc")
        bb.download_attachment(HOST + "/attachment", tmp_path / "file")
    cfg.bitbucket.username = ""
    with service._bitbucket_client(cfg) as bb:
        bb.ping()
    assert [r.headers["authorization"] for r in requests] == ["Bearer old-pat", *([BASIC] * 4), "Bearer old-pat"]


@pytest.mark.parametrize("status", [401, 403, 302, 400])
def test_failure_no_fallback_redirect_or_echo(status):
    seen = []

    def deny(request):
        seen.append(request)
        return httpx.Response(status, text=PASSWORD + BASIC, headers={"Location": "https://other.test/"})

    with httpx.Client(base_url=HOST, transport=httpx.MockTransport(deny), follow_redirects=True) as client:
        bb = bitbucket.BitbucketClient(HOST, login=(USER, PASSWORD), client=client)
        with pytest.raises(bitbucket.BitbucketError) as error:
            bb.ping()
    assert error.value.status_code == status
    assert PASSWORD not in str(error.value) and BASIC not in str(error.value)
    assert len(seen) == 1 and seen[0].headers["authorization"] == BASIC


def test_refuse_foreign_origin_and_http(requests, tmp_path):
    with pytest.raises(bitbucket.BitbucketError):
        bitbucket.BitbucketClient("http://git.test", login=(USER, PASSWORD))
    with bitbucket.BitbucketClient(HOST, login=(USER, PASSWORD)) as bb:
        with pytest.raises(bitbucket.BitbucketError):
            bb.download_attachment("https://other.test/file", tmp_path / "file")
        with pytest.raises(bitbucket.BitbucketError):
            bb._get("https://other.test/api")
    assert not requests and not (tmp_path / "file").exists()


def test_cli_setup_and_switch_back(requests, tmp_path):
    with Store(str(config.db_path())) as store:
        ws = workspaces.create(store, "bb-test", provider="jira", bitbucket=False)
        store.set_workspace_secret(ws.id, "bitbucket.token", "original")
    args = ["-W", "bb-test", "configure", "--non-interactive"]
    runner = CliRunner()
    result = runner.invoke(cli.app, args + ["--bitbucket-host", HOST, "--bitbucket-user", USER,
                                            "--bitbucket-password", "-"], input=PASSWORD + "\n")
    assert result.exit_code == 0, result.output
    assert PASSWORD not in result.output
    with Store(str(config.db_path())) as store:
        ws = store.get_workspace_by_slug("bb-test")
        assert ws.bitbucket_enabled
        cfg = workspaces.config_for_workspace(store, ws)
        assert config.bitbucket_login(cfg) == (USER, PASSWORD)
        assert PASSWORD not in repr(store.workspace_settings(ws.id))
        bundle = tmp_path / "bundle.toml"
        config.export_bundle(cfg, bundle)
        loaded, values = config.read_bundle(bundle)
        assert loaded.bitbucket.username == USER and values["bitbucket.password"] == PASSWORD
        with service.Service.builds_for_workspace(ws, cfg) as svc:
            svc.bitbucket.ping()
        for url, user in [("https://other.test", USER), (HOST, "bob")]:
            cfg.bitbucket.base_url, cfg.bitbucket.username = url, user
            with pytest.raises(config.ConfigError):
                config.bitbucket_login(cfg)
    assert requests[0].headers["authorization"] == BASIC
    result = runner.invoke(cli.app, args + ["--bitbucket-host", "https://other.test"])
    assert result.exit_code != 0 and PASSWORD not in result.output
    with Store(str(config.db_path())) as store:
        unchanged = workspaces.config_for_workspace(store, ws)
        assert unchanged.bitbucket.base_url == HOST
        assert config.bitbucket_login(unchanged) == (USER, PASSWORD)
    result = runner.invoke(cli.app, args + ["--bitbucket-user", ""])
    assert result.exit_code == 0, result.output
    with Store(str(config.db_path())) as store:
        cfg = workspaces.config_for_workspace(store, ws)
        assert config.bitbucket_login(cfg) is None
        assert config.bitbucket_token(cfg) == "original"


def test_doctor_checks_selected_method(monkeypatch):
    with Store(str(config.db_path())) as store:
        ws = workspaces.create(store, "bb-check", provider="jira", bitbucket=True)
        store.use_workspace(ws.id)
        monkeypatch.setenv("JWU_BITBUCKET_URL", HOST)
        monkeypatch.setenv("JWU_BITBUCKET_USER", USER)
        monkeypatch.setenv("BITBUCKET_PASSWORD", PASSWORD)

        def check():
            checks, _ = doctor.check_config(store, ws)
            item = next(c for c in checks if c.name == "Конфиг Bitbucket")
            assert PASSWORD not in repr(item)
            return item.status

        assert check() == "ok"  # без PAT
        monkeypatch.delenv("BITBUCKET_PASSWORD")
        monkeypatch.setenv("BITBUCKET_TOKEN", "old-pat")
        assert check() == "fail"  # старый PAT не скрывает отсутствие пароля
        monkeypatch.delenv("JWU_BITBUCKET_USER")
        assert check() == "ok"


def test_reject_plain_password_argument():
    result = CliRunner().invoke(cli.app, ["-W", "work", "configure", "--non-interactive",
                                          "--bitbucket-user", USER, "--bitbucket-password", PASSWORD])
    assert result.exit_code != 0 and PASSWORD not in result.output
    with Store(str(config.db_path())) as store:
        ws = store.get_workspace_by_slug("work")
        assert not store.get_workspace_secret(ws.id, "bitbucket.password")


@pytest.mark.parametrize("basic", [False, True])
def test_addon_and_mcp_use_workspace_auth(monkeypatch, requests, tmp_path, basic):
    from jwu import mcp_server
    from jwu.core import gitops

    with Store(str(config.db_path())) as store:
        ws = workspaces.create(store, "bb-mcp", provider="jira", bitbucket=True)
        cfg = workspaces.config_for_workspace(store, ws)
        cfg.bitbucket.base_url = HOST
        if basic:
            cfg.bitbucket.username = USER
            config.set_slot(cfg, "bitbucket.password", PASSWORD)
        else:
            config.set_slot(cfg, "bitbucket.token", "test-pat")
        workspaces.save_workspace_config(store, ws, cfg)
        status, body = addon_api.bitbucket_request(cfg, "GET", "/rest/plugin/1.0/status")
        assert (status, body) == (200, {"values": []})
        assert str(requests[0].url) == HOST + "/rest/plugin/1.0/status"

    def preview(*args, pr_client, dry_run, **kwargs):
        assert dry_run
        pr_client().ping()
        return {"ok": True}

    monkeypatch.setattr(gitops, "context", lambda *args, **kwargs: None)
    monkeypatch.setattr(gitops, "rebind_worktree", preview)
    result = asyncio.run(mcp_server.jwu_job_worktree_rebind(1, str(tmp_path), "test", ws.slug))
    assert result["ok"]
    assert [r.headers["authorization"] for r in requests] == [BASIC if basic else "Bearer test-pat"] * 2


def test_pr_identity_is_not_jira_identity(requests, monkeypatch):
    cfg = config.Config()
    cfg.jira.username = "jira-user"
    bb = bitbucket.BitbucketClient(HOST, login=(USER, PASSWORD))
    with service.Service(cfg, None, bb, Store(str(config.db_path()))) as svc:
        assert svc.pr_username() == USER
        assert svc._resolve_username() == "jira-user"
        monkeypatch.setattr(bb, "task_get", lambda _: {"author": {"name": "jira-user"}})
        with pytest.raises(ValueError, match="не твой"):
            svc.pr_task_delete(1)
        assert not requests
        svc._ensure_mine(USER, "PR", pr=True)
        with pytest.raises(ValueError, match="не твой"):
            svc._ensure_mine(USER, "Jira")
