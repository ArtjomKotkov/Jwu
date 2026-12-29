"""Selective cleanup in disposable linked checkouts. No live services."""
import asyncio
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import generated_cleanup as generated, job_access, jobremoval, path_purge
from tests.test_job_worktree_remove import checkout, git


@pytest.fixture
def build(checkout, monkeypatch):
    store, _, _, job, row, _, peer = checkout
    root = Path(row["ref"])
    (root / ".gitignore").write_text("node_modules/\n.venv/\ndist/\nbuild/\nstorage/\n")
    for file in ("package.json", "package-lock.json", "pyproject.toml", "uv.lock"):
        (root / file).write_text("{}")
    git(root, "add", ".gitignore", "package.json", "package-lock.json", "pyproject.toml", "uv.lock")
    git(root, "-c", "user.name=Fixture", "-c", "user.email=test@example.invalid", "commit", "-m", "inputs")
    (root / "tracked").write_text("local edit")
    (root / "qa.png").write_text("evidence")
    (root / "storage/minio").mkdir(parents=True)
    (root / "storage/minio/object").write_text("test data")
    monkeypatch.setattr(jobremoval, "check_mounts", lambda *a, **kw: None)
    monkeypatch.setattr(path_purge, "_idle", lambda p: None)
    def call(path, action, token=""):
        return generated.manage(store, job.id, "owner", str(path), action, preview_token=token)
    yield store, job, root, call
    assert (root / "tracked").read_text() == "local edit"
    assert (root / "qa.png").read_text() == "evidence"
    assert (root / "storage/minio/object").read_text() == "test data"
    assert Path(peer["ref"]).is_dir()


@pytest.mark.parametrize("legacy", [False, True])
def test_build_output_belongs_to_checkout_not_chat(build, legacy):
    from jwu.core import jobcleanup
    store, job, root, call = build
    path = root / "dist"
    call(path, "prepare")
    (path / "bundle").write_bytes(b"output")
    call(path, "seal")
    if legacy:
        key = f"generated.{job.uid}.{jobcleanup._hash('dist')}"
        proof = json.loads(store.get_workspace_meta(key))
        proof.pop("version")
        proof["binding"] = jobcleanup._hash([job.lifecycle_token, "owner", store.job_worktree(job.id), "dist"])
        store.set_workspace_meta(key, json.dumps(proof))
    old = call(path, "preview")["preview_token"]
    for who in ("second", "third", "owner"):
        store.reopen_job(job.id, session=who, lifecycle_token=store.get_job(job.id).lifecycle_token, assign_current=True)
    with job_access.actor("owner", store.get_job(job.id).lifecycle_token):
        with pytest.raises(ValueError):
            call(path, "remove", old)
        assert call(path, "remove", call(path, "preview")["preview_token"])["removed"]


def test_generated_cleanup_rechecks_stop_under_lock(build):
    from jwu.core import job_decision
    store, job, root, call = build
    folder = root / "dist"
    call(folder, "prepare")
    (folder / "bundle").write_bytes(b"output")
    call(folder, "seal")
    token = call(folder, "preview")["preview_token"]
    with job_access.actor("owner", job.lifecycle_token):
        job_decision.update(store, job.id, job.lifecycle_token, "owner",
                            job_decision.completion(store, job)["revision"], False, None, dry_run=False)
    with pytest.raises(ValueError, match="остановлена"):
        call(folder, "remove", call(folder, "preview")["preview_token"])
    with pytest.raises(ValueError):
        call(folder, "remove", token)
    assert (folder / "bundle").read_bytes() == b"output"


@pytest.mark.parametrize("name", ["node_modules", ".venv", "dist", "build"])
def test_clean_only_witnessed_output(build, name):
    store, job, root, call = build
    p = root / name
    call(p, "prepare")
    assert p.is_dir() and not list(p.iterdir())
    (p / "sub").mkdir()
    (p / "sub/index.js").write_bytes(b"bundle")
    (p / "sub/link").symlink_to(root / "tracked")
    call(p, "seal")
    preview = call(p, "preview")
    assert preview["bytes"] == 6 and p.is_dir()
    assert call(p, "remove", preview["preview_token"])["removed"]
    assert not p.exists() and store.get_job(job.id).status == "active"
    assert store.job_worktree(job.id)["ref"] == str(root)
    with pytest.raises(ValueError):
        call(p, "remove", preview["preview_token"])


@pytest.mark.parametrize("case", ["exists", "wrong-owner", "stale", "outside", "minio", "tracked",
                                  "not-ignored", "symlink", "hardlink", "git", "personal", "changed",
                                  "busy", "mounted", "token", "extra", "closed", "scope"])
def test_generated_rejects_unsafe_target(build, case, monkeypatch):
    store, job, root, call = build
    p = root / "dist"
    if case in ("outside", "minio", "exists"):
        if case == "outside":
            p = root.parent / "dist"
        if case == "minio":
            p = root / "storage/minio"
        p.mkdir(exist_ok=True)
        with pytest.raises(ValueError):
            call(p, "prepare")
        assert p.exists()
        return
    call(p, "prepare")
    f = p / "bundle"
    f.write_bytes(b"output")
    if case == "git":
        (p / ".git").mkdir()
    if case == "hardlink":
        os.link(root / "tracked", p / "other")
    if case == "personal":
        (p / ".env").write_text("private")
    if case in ("git", "hardlink", "personal"):
        with pytest.raises(ValueError):
            call(p, "seal")
        return
    call(p, "seal")
    token = call(p, "preview")["preview_token"]
    def busy(*args, **kw):
        raise jobremoval.Keep("busy")
    if case == "wrong-owner":
        with job_access.actor("other", job.lifecycle_token), pytest.raises(ValueError):
            call(p, "remove", token)
        return
    if case == "stale":
        with job_access.actor("owner", "old"), pytest.raises(ValueError):
            call(p, "remove", token)
        return
    if case == "closed":
        store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token)
    if case == "mounted":
        monkeypatch.setattr(jobremoval, "check_mounts", busy)
    if case == "busy":
        monkeypatch.setattr(path_purge, "_idle", busy)
    if case == "token":
        token = "wrong"
    if case == "extra":
        (p / "unexpected").write_text("keep")
    if case == "changed":
        f.write_text("edited")
        with pytest.raises(ValueError):
            call(p, "seal")
    if case == "scope":
        store.add_job_resource(job.id, "path", str(p), {"relation":"attached"}, session="owner")
    if case == "symlink":
        p.rename(root / "prior")
        p.symlink_to(root / "storage/minio")
    if case == "tracked":
        git(root, "add", "-f", "dist/bundle")
    if case == "not-ignored":
        (root / ".gitignore").write_text("")
    with pytest.raises(ValueError):
        call(p, "remove", token)
    assert p.exists()


def test_prepared_directory_cannot_be_replaced_before_seal(build):
    _, _, root, call = build
    target = root / "build"
    call(target, "prepare")
    target.rename(root / "original")
    target.mkdir(mode=0o700)
    (target / "draft").write_text("not generated")
    with pytest.raises(ValueError, match="заменён"):
        call(target, "seal")
    assert (target / "draft").is_file()


def test_concurrent_rebuild_preserved(build, monkeypatch):
    _, _, root, call = build
    target = root / "node_modules"
    call(target, "prepare")
    (target / "bundle").write_bytes(b"v1")
    call(target, "seal")
    token = call(target, "preview")["preview_token"]
    remove = path_purge._checked_tree
    def rebuild(*args, **kw):
        target.mkdir()
        (target / "bundle").write_bytes(b"v2")
        return remove(*args, **kw)
    monkeypatch.setattr(path_purge, "_checked_tree", rebuild)
    with pytest.raises(ValueError, match="новый каталог"):
        call(target, "remove", token)
    assert (target / "bundle").read_bytes() == b"v2"


def test_mcp_and_cli_share_preview_and_permissions(build, monkeypatch):
    store, job, root, _ = build
    p = root / "dist"
    monkeypatch.setattr(mcp, "db_path", lambda: Path(store.path))
    monkeypatch.setattr(mcp, "_executor_session", lambda: "owner")
    monkeypatch.delenv("JWU_OPENCODE_CLI", raising=False)
    monkeypatch.setenv("JWU_SESSION_NAME", "owner")
    monkeypatch.setenv("JWU_LIFECYCLE_TOKEN", job.lifecycle_token)
    monkeypatch.setenv("JWU_DB_PATH", str(store.path))
    params = dict(job_id=job.id, workspace="work", kind="path", relation="owned",
                  ref=str(p), lifecycle_token=job.lifecycle_token)
    assert asyncio.run(mcp.jwu_job_resource(**params, generated="prepare"))["generated"] == "prepare"
    (p / "bundle").write_bytes(b"demo")
    assert asyncio.run(mcp.jwu_job_resource(**params, generated="seal"))["entries"] == 1
    cmd = ["-W", "work", "job", "resource", str(job.id), "--kind", "path", "--relation", "owned",
           "--ref", str(p), "--generated", "preview"]
    reply = CliRunner().invoke(cli.app, cmd)
    assert reply.exit_code == 0, reply.exception
    token = json.loads(reply.stdout)["preview_token"]
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_job_resource(**params, generated="remove"))
    assert p.exists()
    assert asyncio.run(mcp.jwu_job_resource(**params, generated="remove", preview_token=token))["removed"]
    assert not p.exists()


def test_open_descriptor_after_rename_preserves_output(build, monkeypatch):
    _, _, root, call = build
    p = root / "build"
    call(p, "prepare")
    (p / "file").write_text("keep")
    call(p, "seal")
    token = call(p, "preview")["preview_token"]
    def check(folder):
        if folder != p:
            raise jobremoval.Keep("busy")
    monkeypatch.setattr(path_purge, "_idle", check)
    with pytest.raises(ValueError, match="сохранённый остаток"):
        call(p, "remove", token)
    saved, = root.glob(".jwu-clean-*/output/file")
    assert saved.read_text() == "keep"
