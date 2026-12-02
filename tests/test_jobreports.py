"""Temporary DB and files only; no Git, Docker or external provider calls."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import jobcleanup, jobreports, jobspace, todo
from jwu.core.jobremoval import Keep
from jwu.core.store import JobWorktreeConflict, Store

_OWNER = "reports-owner"
_KIND = {"test": "test-fail", "migration": "summary", "review": "review", "stand": "decision"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    # TMPDIR may point inside a checkout, which the report allocator must reject.
    with TemporaryDirectory(dir=jobreports._temp_root()) as root, Store(tmp_path / "reports.db") as store:
        monkeypatch.setattr(jobreports, "_temp_root", lambda: Path(root))
        monkeypatch.setattr(jobreports.bounded_process, "run", lambda *a, **kw: (1, b"", b""))
        job = store.create_job("REPORTS-1")
        store.add_job_record(job.id, f"{todo.SESSION_MARK} «{_OWNER}»")
        yield store, job


def _new(store, job, purpose="test"):
    report = jobreports.start(store, job.id, _OWNER, purpose)
    Path(report["file"]).write_text("SECRET_REPORT_CONTENT; never copy this")
    return report


def _ready(store, job, report):
    record = store.add_job_record(job.id, "Снимок abc123: проверка остановлена на третьем шаге, отказ валидации ожидаемый.",
                                  kind=_KIND[report["purpose"]])
    decision = store.add_job_record(job.id, "Не публиковать до контрольной проверки на чистом стенде.", kind="decision")
    ids = [record.id, decision.id]
    assert jobreports.ready(store, job.id, _OWNER, report["resource_id"], ids)["records"] == ids
    return ids


def _preview(store, job, report, **kwargs):
    return jobcleanup.preview(store, job.id, session=_OWNER, resource_ids=[report["resource_id"]], **kwargs)


def _apply(store, job, plan, owner=_OWNER, approved=True):
    return jobcleanup.apply(store, job.id, session=owner, preview_token=plan["preview_token"], user_approved=approved)


@pytest.mark.parametrize("purpose", _KIND)
def test_exact_file_and_empty_directory_removed_but_evidence_and_other_report_remain(env, purpose):
    store, job = env
    report = _new(store, job, purpose)
    other = _new(store, job, "review")
    ids = _ready(store, job, report)
    inventory = jobcleanup.preview(store, job.id, session=_OWNER)
    assert not inventory["preview_token"] and len(inventory["kept"]) == 2
    plan = _preview(store, job, report)
    assert plan["planned"] == [{"resource_id": report["resource_id"], "kind": "report", "ref": report["directory"],
                                "file": report["file"], "records": ids, "action": "remove-report"}]
    with pytest.raises(jobspace.JobSpaceError, match="явное согласие"):
        _apply(store, job, plan, approved=False)
    applied = _apply(store, job, plan)
    assert applied["removed"][0]["records"] == ids and not applied["blocked"]
    assert not Path(report["directory"]).exists()
    assert Path(other["file"]).is_file()
    assert [r["id"] for r in store.job_resources(job.id)] == [other["resource_id"]]
    records = store.get_job(job.id).records
    assert set(ids) <= {r.id for r in records} and "Результат в журнале" in records[-1].text
    assert report["file"] not in records[-1].text and "SECRET_REPORT_CONTENT" not in " ".join(r.text for r in records)
    assert "SECRET_REPORT_CONTENT" not in " ".join(store.conn.iterdump())
    assert store.get_job(job.id).status == "active"
    with pytest.raises(jobspace.JobSpaceError, match="уже применялось"):
        _apply(store, job, plan)


def test_local_owner_cannot_adopt_a_path_or_use_another_jobs_evidence(env, tmp_path):
    store, job = env
    legacy = tmp_path / "unmanaged"
    legacy.mkdir()
    store.add_job_resource(job.id, "path", str(legacy))
    with pytest.raises(JobWorktreeConflict, match="штатной командой"):
        store.add_job_resource(job.id, "report", str(legacy))
    with pytest.raises(Keep, match="подтверждённый владелец"):
        jobreports.start(store, job.id, "wrong-owner", "test")
    report = _new(store, job)
    different = store.create_job("REPORTS-2")
    wrong = store.add_job_record(different.id, "Тесты прошли: 50 из 50.", kind="test-pass")
    pointer = store.add_job_record(job.id, "Результат только в файле: " + report["file"], kind="test-pass")
    for refs in ([], [wrong.id], [pointer.id]):
        with pytest.raises(Keep, match="результатом и доказательствами"):
            jobreports.ready(store, job.id, _OWNER, report["resource_id"], refs)
    assert not _preview(store, job, report)["preview_token"]
    assert legacy.is_dir() and Path(report["file"]).is_file()


@pytest.mark.parametrize("change", ["bytes", "unknown", "replacement", "hardlink", "symlink", "occupied", "evidence", "foreign"])
def test_change_after_preview_preserves_report(env, tmp_path, monkeypatch, change):
    store, job = env
    report = _new(store, job)
    ids = _ready(store, job, report)
    plan = _preview(store, job, report)
    path = Path(report["file"])
    stranger = tmp_path / "stranger"
    stranger.write_bytes(b"not a report")
    if change == "bytes":
        before = path.stat()
        path.write_bytes(b"X" * before.st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    elif change == "unknown":
        (path.parent / "extra.txt").write_bytes(b"unknown content")
    elif change == "replacement":
        path.unlink()
        path.write_bytes(b"replacement")
        path.chmod(0o600)
    elif change == "hardlink":
        os.link(path, path.parent.parent / "other-link")
    elif change == "symlink":
        path.unlink()
        path.symlink_to(stranger)
    elif change == "occupied":
        monkeypatch.setattr(jobreports.bounded_process, "run", lambda *a, **kw: (0, b"p123", b""))
    elif change == "evidence":
        with store.conn:
            store.conn.execute("DELETE FROM job_records WHERE id = ?", (ids[0],))
    elif change == "foreign":
        ws = store.create_workspace("foreign")
        with Store(store.path, ws.id) as peer:
            other = peer.create_job("OTHER-1")
            peer.add_job_resource(other.id, "path", str(path))
    assert not _apply(store, job, plan)["removed"]
    assert path.is_file() and stranger.read_bytes() == b"not a report"
    assert store.job_resources(job.id)[0]["id"] == report["resource_id"]
    if change == "unknown":
        assert (path.parent / "extra.txt").read_bytes() == b"unknown content"


def test_changed_report_cannot_be_resealed_and_new_owner_cannot_adopt_it(env):
    store, job = env
    report = _new(store, job)
    ids = _ready(store, job, report)
    plan = _preview(store, job, report)
    Path(report["file"]).write_text("changed")
    with pytest.raises(Keep, match="уже зафиксирован"):
        jobreports.ready(store, job.id, _OWNER, report["resource_id"], ids)
    store.add_job_record(job.id, f"{todo.SESSION_MARK} «new-owner»")
    with pytest.raises(jobspace.JobSpaceError, match="тот же подтверждённый владелец"):
        _apply(store, job, plan)
    with pytest.raises(Keep, match="этому владельцу"):
        jobreports.ready(store, job.id, "new-owner", report["resource_id"], ids)
    assert Path(report["file"]).read_text() == "changed"


def test_stand_config_is_kept_when_a_compose_resource_appears(env):
    store, job = env
    report = _new(store, job, "stand")
    _ready(store, job, report)
    plan = _preview(store, job, report)
    store.add_job_resource(job.id, "compose", "registered-stand")
    result = _apply(store, job, plan)
    assert not result["removed"] and "зарегистрирован стенд" in result["kept"][0]["reason"]
    assert Path(report["file"]).is_file()


def test_workspace_claim_during_last_idle_check_preserves_report(env, monkeypatch):
    store, job = env
    report = _new(store, job)
    _ready(store, job, report)
    plan = _preview(store, job, report)
    calls = 0

    def claim_when_armed(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            with Store(store.path, store.workspace_id) as peer:
                peer.add_workspace_path(peer.workspace_id, report["directory"])

    monkeypatch.setattr(jobreports, "_idle", claim_when_armed)
    result = _apply(store, job, plan)
    assert calls == 2 and not result["removed"] and result["kept"]
    assert Path(report["file"]).is_file()


def test_no_owner_inventory_and_foreign_workspace_cannot_use_token(env):
    store, job = env
    report = _new(store, job)
    _ready(store, job, report)
    rid = report["resource_id"]
    inventory = jobcleanup.preview(store, job.id, session="", resource_ids=[rid])
    assert not inventory["preview_token"] and inventory["kept"][0]["resource_id"] == rid
    plan = _preview(store, job, report)
    ws = store.create_workspace("foreign")
    with Store(store.path, ws.id) as peer:
        other = peer.create_job("REPORTS-1")
        assert other.id == job.id  # workspace-local numbering
        peer.add_job_record(other.id, f"{todo.SESSION_MARK} «{_OWNER}»")
        with pytest.raises(jobspace.JobSpaceError, match="Превью не найдено"):
            _apply(peer, other, plan)
    assert Path(report["file"]).is_file() and _apply(store, job, plan)["removed"]


def test_unknown_arrival_between_unlink_and_rmdir_is_preserved_and_removal_not_completed(env, monkeypatch):
    store, job = env
    report = _new(store, job)
    _ready(store, job, report)
    plan = _preview(store, job, report)
    directory = Path(report["directory"])
    rmdir = os.rmdir

    def new_file_before_rmdir(name, *, dir_fd=None):
        if name == directory.name:
            (directory / "new-unknown").write_text("keep")
        return rmdir(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(jobreports.os, "rmdir", new_file_before_rmdir)
        outcome = _apply(store, job, plan)
    assert outcome["kept"][0]["state"] == "uncertain" and not outcome["removed"]
    assert not Path(report["file"]).exists() and (directory / "new-unknown").read_text() == "keep"
    assert store.job_resources(job.id)[0]["id"] == report["resource_id"]
    assert not _preview(store, job, report)["preview_token"]


def test_cli_report_handoff_and_cleanup(env, monkeypatch):
    store, job = env
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(cli, "_store", lambda: Store(store.path, store.workspace_id))
    monkeypatch.setenv("JWU_SESSION_NAME", _OWNER)
    runner = CliRunner()
    jid = str(job.id)
    prefix = ["--workspace", workspace.slug, "job"]

    def run(*args, success=True):
        result = runner.invoke(cli.app, [*prefix, *args])
        assert (result.exit_code == 0) == success, (result.output, result.exception)
        return json.loads(result.stdout) if success else None

    assert runner.invoke(cli.app, ["job", "report-start", jid, "--kind", "test"]).exit_code != 0
    report = run("report-start", jid, "--kind", "review")
    Path(report["file"]).write_text("diff --git a/file b/file")
    rid = str(report["resource_id"])
    record = run("add", jid, "Ревью снимка abc: блокеров нет, проверить миграцию отдельно.",
                 "--kind", "review", "--no-git", "--json")
    run("report-ready", jid, rid, "--record-id", str(record["id"]), success=False)
    run("report-ready", jid, rid, "--record-id", str(record["id"]), "--finished")
    plan = run("cleanup", jid, "--resource-id", rid, "--after-close", "--json")
    run("cleanup", jid, "--apply", plan["preview_token"], "--yes", success=False)
    result = runner.invoke(cli.app, [*prefix, "done", jid, "--summary", "Ревью завершено",
                                     "--cleanup-preview", plan["preview_token"]])
    assert result.exit_code == 0, result.exception
    outcome = run("cleanup", jid, "--apply", plan["preview_token"], "--yes", "--json")
    assert outcome["removed"][0]["file"] == report["file"] and not Path(report["directory"]).exists()
    assert store.get_job(job.id).status == "done"
