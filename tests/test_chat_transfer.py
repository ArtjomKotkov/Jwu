from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from jwu.cli import chat_transfer, main
from jwu.core import job_access
from jwu.core.job_transfer import transfer
from jwu.core.store import Store
from jwu.web.server import Dashboard


@pytest.fixture
def setup(tmp_path, monkeypatch):
    path = tmp_path / "demo.db"
    monkeypatch.setenv("JWU_DB_PATH", str(path))
    folder = tmp_path.resolve() / "project"
    folder.mkdir()
    with Store(path) as db:
        db.use_workspace(db.get_workspace_by_slug("work").id)
        db.add_workspace_path(db.workspace_id, str(folder))
        db.create_workspace("other")
        job = db.create_job("ABC-1", "Example")
        db.add_job_record(job.id, "Keep this")
        db.add_job_resource(job.id, "port", "1234", {})
        row = {"id":"ses_demo", "location":{"directory":str(folder)}, "title":"Chat"}
        yield db, db.get_job(job.id), row


def run(job, reply="1\ny\n"):
    return CliRunner().invoke(main.app, ["-W","work","job","transfer",str(job.id),"--choose"], input=reply)


def test_terminal_only_selection_no_mutation_on_cancel_or_removed_chat(setup, monkeypatch):
    db, job, row = setup
    monkeypatch.setattr(main, "_owner_terminal", lambda: False)
    with patch.object(chat_transfer, "_api") as api:
        assert run(job).exit_code != 0
        api.assert_not_called()
        monkeypatch.setattr(main, "_owner_terminal", lambda: True)
        api.return_value = {"data":[row]}
        assert run(job, "1\nn\n").exit_code != 0
        api.side_effect = [{"data":[row]}, {"data":{**row, "time":{"archived":123}}}]
        assert run(job).exit_code != 0
    assert db.get_job(job.id) == job


@pytest.mark.parametrize("status", ["paused", "cancelled"])
def test_owner_can_resume_and_assign_in_one_confirmation(setup, monkeypatch, status):
    db, _, row = setup
    with db.job_write():
        job = db.create_assigned_job("ABC-2", "old", "Resume", task_key="ABC-2")
    db.set_job_status(job.id, status, lifecycle_token=job.lifecycle_token)
    paused = db.get_job(job.id)
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    with patch.object(chat_transfer, "_api", return_value={"data":[row]}):
        assert run(job, "1\nn\n").exit_code != 0
        assert db.get_job(job.id) == paused
    with patch.object(chat_transfer, "_api", side_effect=[{"data":[row]}, {"data":row}]):
        result = run(job)
    assert result.exit_code == 0, result.output
    assert "Возобновить работу" in result.output
    active = db.get_job(job.id)
    assert active.status == "active" and active.lifecycle_token != paused.lifecycle_token
    db.require_job_executor(job.uid, job_access.session_key("opencode", row["id"]))


def test_owner_resume_cannot_duplicate_an_active_job(setup, monkeypatch):
    db, _, row = setup
    with db.job_write():
        job = db.create_assigned_job("ABC-2", "old", "Resume", task_key="ABC-2")
    db.set_job_status(job.id, "paused", lifecycle_token=job.lifecycle_token)
    paused = db.get_job(job.id)
    db.create_job("ABC-2", "New")
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    with patch.object(chat_transfer, "_api", side_effect=[{"data":[row]}, {"data":row}]):
        result = run(job)
    assert result.exit_code != 0 and "уже есть активная работа" in result.output
    assert db.get_job(job.id) == paused


def test_first_assignment_then_transfer_and_resolution(setup, monkeypatch):
    db, job, row = setup
    initial = db.job_resources(job.id)
    monkeypatch.setattr(main, "_owner_terminal", lambda: True)
    with Dashboard(db.path, ["work"], admin=True, rpc_only=True) as srv:
        def target(sid, folder=row["location"]["directory"]):
            return srv.dispatch("view",dict(page="job-chat",ws="work",item=str(job.id),
                                           candidates=[dict(id=sid,directory=folder)]))["data"]["chat"]
        assert target(row["id"]) is None
        for sid in ["ses_demo","ses_other"]:
            current = dict(row,id=sid)
            with patch.object(chat_transfer, "_api", side_effect=[
                    {"data":[],"cursor":{"next":"p"}},{"data":[current]},{"data":current}]):
                result=run(job)
            assert result.exit_code==0, result.exception
            assert target(sid)==sid
            assert target(sid,"/unbound") is None
            assert db.job_resources(job.id)==initial
            assert db.get_job(job.id).records[0].text=="Keep this"
        assert target("ses_demo") is None
        latest=db.get_job(job.id)
        assert latest.lifecycle_token!=job.lifecycle_token
        with pytest.raises(ValueError):
            db.require_job_executor(job.uid,job_access.session_key("opencode","ses_demo"))
        db.require_job_executor(job.uid,job_access.session_key("opencode","ses_other"))
    with Dashboard(db.path, ["work"], rpc_only=True) as reader, pytest.raises(PermissionError):
        reader.dispatch("view",dict(page="job-chat",ws="work",item=str(job.id),candidates=[row]))


def test_change_during_preview_and_replay_are_rejected(setup):
    db,job,_=setup
    args=dict(session="next",allow_initial=True,lifecycle_token=job.lifecycle_token)
    preview=transfer(db,job.id,**args)
    db.add_job_record(job.id,"concurrent change")
    apply=dict(apply=True,writers_stopped=True,user_approved=True,preview_token=preview["preview_token"])
    with pytest.raises(ValueError):
        transfer(db,job.id,**args,**apply)
    apply["preview_token"]=transfer(db,job.id,**args)["preview_token"]
    transfer(db,job.id,**args,**apply)
    with pytest.raises(ValueError):
        transfer(db,job.id,**args,**apply)
