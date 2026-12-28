from jwu.core.store import Store
from jwu.web import home


def test_summary_and_system_skip_resource_scan(tmp_path, monkeypatch):
    def unexpected_scan(*args):
        raise AssertionError("resource scan outside resources page")

    from jwu.web import resources
    monkeypatch.setattr(resources, "snapshot", unexpected_scan)
    with Store(tmp_path / "local.db") as db:
        ws = db.get_workspace_by_slug("work")
        db.use_workspace(ws.id)
        db.add_rule("Shared", global_=True)
        db.add_rule("Local", tag="web")
        summary = home.summary(db, [ws])
        assert summary["spaces"][0]["providerKey"] == ws.provider
        system = home.view(db, ws, "system", "", session=None, writable=False)
        assert system["total"] == summary["total"] > 0
        assert system["jwuVersion"]
        overview = home.view(db, ws, "overview", "", session=None, writable=False)
        assert overview["sharedRules"] == overview["localRules"] == 1


def test_github_sources_show_only_the_configured_repos(tmp_path):
    with Store(tmp_path / "local.db") as db:
        ws = db.create_workspace("example", provider="github")
        db.set_workspace_settings(ws.id, {"github.owner":"Owner", "github.repos":"Main, Private",
                                         "github.web_url":"https://github.com/",
                                         "jira.project":"unused"})
        assert [r["name"] for r in home._sources(db,ws)] == ["Owner/Main","Owner/Private"]
        assert [r["href"] for r in home._sources(db,ws)] == [
            "https://github.com/Owner/Main", "https://github.com/Owner/Private"]
        db.set_workspace_settings(ws.id, {"github.web_url":"https://user:pass@example.invalid"})
        assert not any(r["href"] for r in home._sources(db,ws))


def test_jira_and_bitbucket_links_and_workspace_telegram(tmp_path):
    with Store(tmp_path / "links.db") as db:
        ws = db.get_workspace_by_slug("work")
        db.use_workspace(ws.id)
        db.set_workspace_settings(ws.id, {
            "jira.project":"ABC", "jira.base_url":"https://jira.example/base",
            "support.project":"HELP", "support.base_url":"https://desk.example",
            "bitbucket.project":"P", "bitbucket.repo":"demo", "bitbucket.base_url":"https://git.example",
        })
        ws.bitbucket_enabled = True
        db.set_workspace_settings(db.create_workspace("other").id, {"telegram.chat_id":"test"})
        data = home.view(db,ws,"overview","",session="",writable=True)
        assert data["telegramActivity"]["configured"] == 0
        assert [r["href"] for r in data["sources"]] == [
            "https://jira.example/base/browse/ABC","https://desk.example/browse/HELP",
            "https://git.example/projects/P/repos/demo/browse"]


def test_ssh_only_shows_profile_metadata_to_owner(tmp_path):
    from jwu.core import ssh

    with Store(tmp_path / "local.db") as db:
        ws = db.get_workspace(db.workspace_id)
        ssh.save_server(db, ws.id, ssh.SshServer("demo", "example.invalid", "reader",
                        private_key="~/.ssh/test", agent="/private/socket"), password="hidden")
        def profile(writable):
            return home.view(db, ws, "overview", "", session="", writable=writable)["servers"][0]
        assert profile(False) == {"name":"demo","policy":"readonly"}
        assert profile(True)["keyPath"] == "~/.ssh/test"
        assert "hidden" not in str(profile(True)) and "/private/socket" not in str(profile(True))
