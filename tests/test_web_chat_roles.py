import pytest

from jwu.core.store import Store
from jwu.web.server import Dashboard


def test_cleanup_instructions_admin_home_only(tmp_path):
    path = tmp_path / "notes.db"
    with Store(path):
        pass
    payload = dict(role="cleanup", instructions="Не трогать архив\n  ", previous="")
    with Dashboard(path, ["work"], admin=True, rpc_only=True) as srv:
        def home():
            return srv.dispatch("view", {"page": "home"})["data"]

        assert home()["cleanupInstructions"] == ""
        role = home()["role"]
        assert "cleanupInstructions" not in srv.dispatch("view", dict(page="overview", ws="work"))["data"]
        with pytest.raises(ValueError):
            srv.dispatch("chat-role", dict(ws="work", payload=payload))
        for invalid in (dict(role="other"), dict(id="ses_x"), dict(instructions=None), dict(previous=False)):
            with pytest.raises(ValueError):
                srv.dispatch("chat-role", dict(payload=payload | invalid))
        srv.dispatch("chat-role", dict(payload=payload))
        with pytest.raises(ValueError):
            srv.dispatch("chat-role", dict(payload=payload))
        assert home()["cleanupInstructions"] == payload["instructions"]
        assert home()["role"] == role
    with Dashboard(path, ["work"], rpc_only=True) as reader:
        assert "cleanupInstructions" not in reader.dispatch("view", dict(page="home"))["data"]
        with pytest.raises(PermissionError):
            reader.dispatch("chat-role", dict(payload=payload))


def test_role_scope_confirmation_replacement_and_clear(tmp_path):
    path = tmp_path / "roles.db"
    folder = tmp_path.resolve() / "repo"
    folder.mkdir()
    with Store(path) as db:
        ws = db.get_workspace_by_slug("work")
        db.use_workspace(ws.id)
        db.add_workspace_path(ws.id, str(folder))
        job = db.create_job("DEMO", "Keep")
    chat = dict(id="ses_a", directory=str(folder))
    other = dict(id="ses_b", directory=str(tmp_path.resolve()))
    payload = dict(**chat, version="", confirmed=True)
    with Dashboard(path, ["work"], admin=True, rpc_only=True) as srv:
        def apply(slug, data):
            return srv.dispatch("chat-role", dict(ws=slug, payload=data))

        def read(slug):
            return srv.dispatch("view",dict(ws=slug,page="overview" if slug else "home"))["data"]["role"]

        opts = srv.dispatch("view",dict(page="chat-options",ws="work",candidates=[chat,other]))
        assert opts["data"]["ids"] == ["ses_a","ses_b"]
        with pytest.raises(PermissionError):
            srv.dispatch("view",dict(page="chat-options",ws="other",candidates=[chat]))
        with pytest.raises(PermissionError):
            apply("work",dict(payload,directory="../bad"))
        with pytest.raises(PermissionError):
            apply("other",payload)
        with pytest.raises(ValueError):
            apply("work",payload | {"confirmed": False})
        initial = apply("work",payload)
        assert initial == read("work")
        assert read("")["id"] is None
        apply("",payload | other)
        assert read("")["id"] == "ses_b"
        with pytest.raises(ValueError):
            apply("work",payload)
        next_role=apply("work",dict(payload | other,version=initial["version"]))
        assert read("work")["id"]=="ses_b"
        options=dict(page="chat-options",ws="work",candidates=[chat,other])
        with pytest.raises(PermissionError):
            srv.dispatch("view",dict(options,role=initial))
        assert srv.dispatch("view",dict(options,role=next_role))["data"]["ids"] == ["ses_b"]
        apply("work",dict(payload,id=None,directory="",version=next_role["version"]))
        assert read("work")["id"] is None
        with pytest.raises(ValueError):
            apply("work",payload)
    with Dashboard(path, ["work"], rpc_only=True) as reader:
        assert "role" not in reader.dispatch("view",dict(page="home"))["data"]
        with pytest.raises(PermissionError):
            reader.dispatch("chat-role",dict(ws="work",payload=payload))
    with Store(path, ws.id) as db:
        assert db.get_job(job.id).assignment=="manual"
        assert db.get_job(job.id).lifecycle_token==job.lifecycle_token
