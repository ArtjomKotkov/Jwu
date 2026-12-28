"""jwu backup / restore (JWU-21): архив с БД, конфигом и проектными скиллами; восстановление."""

import json
import sqlite3
import tarfile
from pathlib import Path

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import backup as bk
from jwu.core import config as cfgmod
from jwu.core.store import Store

runner = CliRunner()


def _env(monkeypatch, tmp_path):
    """Своя БД, свой config.toml, свои ~/.claude/agents и skills."""
    db = tmp_path / "data" / "state.db"
    db.parent.mkdir(parents=True)
    monkeypatch.setenv("JWU_DB_PATH", str(db))
    cfg = tmp_path / "cfg" / "config.toml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text('[storage]\ndb_path = "/Users/someone-else/.local/share/jwu/state.db"\n')
    monkeypatch.setattr(cfgmod, "config_path", lambda: cfg)
    monkeypatch.setattr(bk, "config_path", lambda: cfg)
    agents = tmp_path / "claude" / "agents"
    skills = tmp_path / "claude" / "skills"
    agents.mkdir(parents=True)
    skills.mkdir(parents=True)
    (agents / "reviewer-myproj.md").write_text("Ревьювер, используется скиллом /jwu-job-review")
    (agents / "unrelated.md").write_text("Про кошек")
    (agents / "reviewer-jwu-sample.md").write_text("из поставки jwu")
    (skills / "myproj-helper").mkdir()
    (skills / "myproj-helper" / "SKILL.md").write_text("---\nname: myproj-helper\n---\nзовёт jwu_task")
    (skills / "jwu-start-job").mkdir()
    (skills / "jwu-start-job" / "SKILL.md").write_text("из поставки jwu")
    monkeypatch.setattr(bk, "default_agents_dest", lambda: agents)
    monkeypatch.setattr(bk, "default_dest", lambda: skills)
    store = Store(db)
    ws = store.get_workspace_by_slug("work")
    store.set_workspace_secret(ws.id, "jira.token", "SECRET-TOKEN")
    store.use_workspace(ws.id)
    store.create_job("PROJ-1", "работа")
    store.close()
    return db, cfg, agents, skills


def test_collect_extras_picks_only_project_files_about_jwu(monkeypatch, tmp_path):
    _, _, agents, skills = _env(monkeypatch, tmp_path)
    names = sorted(arc for _, arc in bk.collect_extras(agents, skills))
    assert names == ["claude-extras/agents/reviewer-myproj.md", "claude-extras/skills/myproj-helper/SKILL.md"]


def test_backup_archive_contents_and_no_secrets(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    report = bk.create_backup(tmp_path / "out" / "b.tar.gz", user="alice")
    with tarfile.open(report.archive) as tar:
        names = sorted(m.name for m in tar.getmembers() if m.isfile())
    assert names == sorted([
        "b/state.db", "b/config.toml", "b/claude-extras/agents/reviewer-myproj.md",
        "b/claude-extras/skills/myproj-helper/SKILL.md", "b/manifest.json", "b/RESTORE.md", "b/SHA256SUMS",
    ])
    with tarfile.open(report.archive) as tar:
        manifest = json.loads(tar.extractfile("b/manifest.json").read())
        restore_md = tar.extractfile("b/RESTORE.md").read().decode()
        db_bytes = tar.extractfile("b/state.db").read()
    assert manifest["with_secrets"] and manifest["user"] == "alice" and "reviewer-myproj.md" in str(manifest["extras"])
    assert "jwu restore b.tar.gz" in restore_md and "СЕКРЕТЫ" in restore_md
    assert "jwu install --for <клиент>" in restore_md and "opencode" in restore_md
    assert "install-claude-skills" not in restore_md and "claude mcp add" not in restore_md
    assert b"SECRET-TOKEN" in db_bytes

    clean = bk.create_backup(tmp_path / "out" / "clean.tar.gz", with_secrets=False)
    assert clean.notes == [bk.NO_SECRETS_NOTE]
    with tarfile.open(clean.archive) as tar:
        assert all(not any((m.uid, m.gid, m.uname, m.gname)) for m in tar.getmembers())
        assert "clean/config.toml" not in tar.getnames()
        assert bk.NO_SECRETS_NOTE in tar.extractfile("clean/RESTORE.md").read().decode()
        assert not any("claude-extras" in m.name for m in tar.getmembers())
        assert b"SECRET-TOKEN" not in tar.extractfile("clean/state.db").read()
    bk.restore_backup(clean.archive, target_db=tmp_path / "clean.db")


def test_legacy_archive_and_gzip_footer(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    root = tmp_path / "legacy"
    with tarfile.open(archive) as tar:
        tar.extractall(root)
    manifest = root / "b/manifest.json"
    manifest.write_text(json.dumps(dict(json.loads(manifest.read_text()), format=1)))
    sums = root / "b/SHA256SUMS"
    sums.write_text("\n".join(sums.read_text().splitlines()[:-2]) + "\n")
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(root / "b", arcname="b")
    target = tmp_path / "target.db"
    assert bk.restore_backup(archive, db_only=True, target_db=target, dry_run=True).notes
    archive.write_bytes(archive.read_bytes()[:-4])
    with pytest.raises(bk.BackupError):
        bk.restore_backup(archive, db_only=True, target_db=target)
    assert not target.exists()


def test_publication_refuses_links_and_collisions(monkeypatch, tmp_path):
    db, cfg, _, _ = _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    before = archive.read_bytes()
    with pytest.raises(bk.BackupError):
        bk.create_backup(archive)
    assert before == archive.read_bytes()
    link = tmp_path / "link"
    link.symlink_to(db)
    with pytest.raises(bk.BackupError):
        bk.restore_backup(archive, target_db=link, force=True)
    directory = tmp_path / "dir"
    directory.symlink_to(cfg.parent, target_is_directory=True)
    with pytest.raises(bk.BackupError):
        bk.restore_backup(archive, target_config=directory / cfg.name, force=True)
    assert not list(db.parent.glob("*.pre-restore-*"))


def test_restore_refuses_busy_wal(monkeypatch, tmp_path):
    db, cfg, _, _ = _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    before = cfg.read_bytes()
    writer = sqlite3.connect(db)
    try:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO meta VALUES ('pending', 'write')")
        with pytest.raises(bk.BackupError):
            bk.restore_backup(archive, force=True)
        writer.commit()
        assert cfg.read_bytes() == before
        assert writer.execute("SELECT value FROM meta WHERE key='pending'").fetchone() == ("write",)
    finally:
        writer.close()


def test_restore_unique_preimages_and_rollback(monkeypatch, tmp_path):
    db, cfg, agents, skills = _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    agent = agents / "reviewer-myproj.md"
    skill = skills / "myproj-helper/SKILL.md"
    for target in (agent, skill, cfg):
        target.write_text("local")
    mode = db.parent.stat().st_mode
    replace = bk.os.replace

    def fail_last(src, dest):
        if dest == db:
            raise OSError("publish")
        replace(src, dest)

    with monkeypatch.context() as m:
        m.setattr(bk.os, "replace", fail_last)
        with pytest.raises(bk.BackupError, match="publish"):
            bk.restore_backup(archive, force=True)
    assert all(p.read_text() == "local" for p in (cfg, agent, skill))
    one = bk.restore_backup(archive, force=True)
    two = bk.restore_backup(archive, force=True)
    assert set(one.backups) == {str(p) for p in (db, cfg, agent, skill)}
    assert not set(one.backups.values()).intersection(two.backups.values())
    assert Path(one.backups[str(agent)]).read_text() == "local"
    assert db.parent.stat().st_mode == mode
    assert all(Path(p).stat().st_mode & 0o777 == 0o600 for p in one.backups.values())
    assert not Path(f"{db}-wal").exists()


@pytest.mark.parametrize("bad", ["missing", "link", "duplicate", "escape", "extra", "partial"])
def test_strict_archive(monkeypatch, tmp_path, bad):
    _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    broken = tmp_path / "bad.tar.gz"
    with tarfile.open(archive) as src, tarfile.open(broken, "w:gz") as dst:
        for member in src:
            if member.name == "b/SHA256SUMS" and bad == "missing":
                continue
            if member.name == "b/SHA256SUMS" and bad == "partial":
                member.size = 0
            dst.addfile(member, src.extractfile(member) if member.isfile() else None)
        if bad in {"link", "duplicate", "escape", "extra"}:
            obj = tarfile.TarInfo({"link": "b/claude-extras/agents/link.md", "duplicate": "b/state.db",
                                   "escape": "b/../state.db", "extra": "b/other"}[bad])
            if bad == "link":
                obj.type, obj.linkname = tarfile.SYMTYPE, "state.db"
            dst.addfile(obj)
    with pytest.raises(bk.BackupError):
        bk.restore_backup(broken, force=True, dry_run=True)


def test_restore_into_fresh_home_rewrites_db_path_and_extras(monkeypatch, tmp_path):
    db, _, _, _ = _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "b.tar.gz").archive
    new_db = tmp_path / "new" / "state.db"
    new_cfg = tmp_path / "new" / "config.toml"
    agents = tmp_path / "new" / "agents"
    skills = tmp_path / "new" / "skills"
    dry = bk.restore_backup(archive, dry_run=True, target_db=new_db, target_config=new_cfg,
                            agents_dir=agents, skills_dir=skills)
    assert dry.dry_run and not new_db.exists() and dry.extras == ["agents/reviewer-myproj.md", "skills/myproj-helper"]

    rep = bk.restore_backup(archive, target_db=new_db, target_config=new_cfg, agents_dir=agents, skills_dir=skills)
    assert new_db.exists() and (new_db.stat().st_mode & 0o777) == 0o600
    assert f'db_path = "{new_db}"' in new_cfg.read_text()          # путь переписан под эту машину
    assert (agents / "reviewer-myproj.md").exists() and (skills / "myproj-helper" / "SKILL.md").exists()
    restored = Store(new_db)
    try:
        ws = restored.get_workspace_by_slug("work")
        assert restored.get_workspace_secret(ws.id, "jira.token") == "SECRET-TOKEN"
        restored.use_workspace(ws.id)
        assert restored.jobs_for_task("PROJ-1")
    finally:
        restored.close()
    assert not rep.db_backup
    assert any("jwu install --for <клиент>" in note for note in rep.notes)

    # повторно поверх существующей — только с force, старая копия остаётся рядом
    with pytest.raises(bk.BackupError, match="force"):
        bk.restore_backup(archive, target_db=new_db, target_config=new_cfg, agents_dir=agents, skills_dir=skills)
    rep2 = bk.restore_backup(archive, force=True, db_only=True, target_db=new_db, target_config=new_cfg,
                             agents_dir=agents, skills_dir=skills)
    assert rep2.db_backup and (tmp_path / "new" / rep2.db_backup.split("/")[-1]).exists()


def test_restore_rejects_tampered_archive(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    archive = bk.create_backup(tmp_path / "t.tar.gz").archive
    # подменим state.db внутри архива
    work = tmp_path / "unpack"
    with tarfile.open(archive) as tar:
        tar.extractall(work)
    con = sqlite3.connect(str(work / "t" / "state.db"))
    con.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")
    con.commit()
    con.close()
    bad = tmp_path / "bad.tar.gz"
    with tarfile.open(bad, "w:gz") as tar:
        tar.add(work / "t", arcname="t")
    with pytest.raises(bk.BackupError, match="Контрольные суммы"):
        bk.restore_backup(bad, target_db=tmp_path / "x.db", target_config=tmp_path / "x.toml",
                          agents_dir=tmp_path / "a", skills_dir=tmp_path / "s")
    with pytest.raises(bk.BackupError, match="не найден"):
        bk.restore_backup(tmp_path / "nope.tar.gz")


def test_cli_backup_and_restore(monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "_prepare_db", lambda: None)
    res = runner.invoke(cli.app, ["backup", "--out", str(tmp_path / "arc"), "--json"])
    assert res.exit_code == 0, res.output
    archive = json.loads(res.stdout)["archive"]
    assert archive.endswith(".tar.gz") and "state.db" in json.loads(res.stdout)["files"]
    res = runner.invoke(cli.app, ["restore", archive, "--dry-run"])
    assert res.exit_code == 1 and "force" in res.output   # БД уже есть (JWU_DB_PATH указывает на неё)
    res = runner.invoke(cli.app, ["restore", archive, "--dry-run", "--force"])
    assert res.exit_code == 0 and "Сухой прогон" in res.output


def test_backup_default_goes_to_data_dir_not_cwd(monkeypatch, tmp_path):
    """Без --out архив (с секретами) — в каталог данных jwu, а не в текущую папку (репозиторий)."""
    _env(monkeypatch, tmp_path)
    data = tmp_path / "data"
    monkeypatch.setattr(bk, "data_dir", lambda: data)
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)
    report = bk.create_backup(extras=False)
    assert report.archive.parent == data / "backups" and not list(repo.iterdir())
    assert oct(report.archive.stat().st_mode)[-3:] == "600"
    assert oct((data / "backups").stat().st_mode)[-3:] == "700"
