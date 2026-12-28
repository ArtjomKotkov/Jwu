"""Память отдельно от кэша: экспорт, импорт с дедупликацией, синк через git (JWU-19)."""

import json
import subprocess

import pytest
from typer.testing import CliRunner

from jwu.cli import main as cli
from jwu.core import gitpolicy, memory, workspaces
from jwu.core.store import Store

runner = CliRunner()


def _populated(tmp_path):
    store = Store(tmp_path / "src.db")
    work = store.get_workspace_by_slug("work")
    home = workspaces.create(store, "home", name="Личное", provider="local")
    workspaces.add_path(store, home, tmp_path / "pet", tags=["фронт"])
    store.use_workspace(home.id)
    store.add_rule("Не пушить в main", kind="constraint")
    store.add_rule("Стенд", text="docker compose up", kind="howto", tag="фронт")
    feat = store.create_feature("Тёмная тема", priority="высокий")
    job = store.create_job("", "тема", feature_id=feat.id)
    store.add_job_record(job.id, "начал", kind="phase", status="done", branch="b", commit="c1")
    store.link_job_pr(job.id, 5, "o", "r")
    store.add_note("HOMEJWU-1", "заметка")
    store.use_workspace(work.id)
    store.set_workspace_settings(work.id, {"jira.base_url": "https://jira.x"})
    store.set_workspace_secret(work.id, "jira.token", "SECRET")
    job2 = store.create_job("PROJ-1", "фикс")
    store.add_job_record(job2.id, "разбор", kind="note")
    return store


def test_export_writes_json_without_secrets_or_snapshots(tmp_path):
    store = _populated(tmp_path)
    try:
        report = memory.export_memory(store, tmp_path / "mem")
    finally:
        store.close()
    assert (report.workspaces, report.rules, report.features, report.jobs, report.notes) == (2, 2, 1, 2, 1)
    index = json.loads((tmp_path / "mem" / "workspaces.json").read_text())
    slugs = {w["slug"]: w for w in index["workspaces"]}
    assert slugs["home"]["paths"][0]["tags"] == ["фронт"]
    assert slugs["work"]["settings"] == {"jira.base_url": "https://jira.x"}
    dump = "".join(p.read_text() for p in (tmp_path / "mem").rglob("*.json"))
    assert "SECRET" not in dump and "features.seq" not in dump
    jobs = json.loads((tmp_path / "mem" / "home" / "jobs.json").read_text())
    features = json.loads((tmp_path / "mem" / "home" / "features.json").read_text())
    assert jobs[0]["feature_key"] == features[0]["key"] and features[0]["key"].endswith("-1")
    assert jobs[0]["records"][0]["commit"] == "c1" and jobs[0]["prs"][0]["pr_id"] == 5


def test_ssh_access_stays_local(tmp_path):
    policy = "ssh.access.test/logs/docker/api"
    dest = tmp_path / "memory"
    with Store(tmp_path / "state.db") as store:
        wid = store.workspace_id
        store.set_workspace_settings(wid, {policy: "local deny"})
        memory.export_memory(store, dest)
        index_file = dest / "workspaces.json"
        index = json.loads(index_file.read_text())
        settings = index["workspaces"][0]["settings"]
        assert policy not in settings
        settings[policy] = "remote allow"
        index_file.write_text(json.dumps(index))
        memory.import_memory(store, dest)
        assert store.workspace_settings(wid)[policy] == "local deny"


def test_import_into_fresh_db_and_repeat_is_idempotent(tmp_path):
    src = _populated(tmp_path)
    memory.export_memory(src, tmp_path / "mem")
    src.close()

    dst = Store(tmp_path / "dst.db")
    try:
        dst.set_workspace_settings(dst.get_workspace_by_slug("work").id, {"jira.base_url": "https://jira.x"})
        dry = memory.import_memory(dst, tmp_path / "mem", dry_run=True)
        assert dry.dry_run and dry.added["workspaces"] == 1  # home новый, work уже есть
        assert dst.get_workspace_by_slug("home") is None       # сухой прогон ничего не создал

        first = memory.import_memory(dst, tmp_path / "mem")
        assert first.added["workspaces"] == 1 and first.added["rules"] == 2
        assert first.added["features"] == 1 and first.added["jobs"] == 2 and first.added["notes"] == 1
        home = dst.get_workspace_by_slug("home")
        assert home.name == "Личное" and home.paths[0].tags == ["фронт"]
        dst.use_workspace(home.id)
        feat = dst.list_features()[0]
        assert feat.key.endswith("-1") and feat.priority == "высокий"
        job = dst.list_jobs()[0]
        assert job.feature_key == feat.key and job.records[0].commit == "c1" and job.prs[0].pr_id == 5
        assert dst.get_notes("HOMEJWU-1")[0].text == "заметка"
        # новая фича после импорта получает следующий номер, а не «-1» повторно
        assert dst.create_feature("ещё").key == feat.key.rsplit("-", 1)[0] + "-2"

        second = memory.import_memory(dst, tmp_path / "mem")
        assert not second.added and second.skipped["jobs"] == 2 and second.skipped["rules"] == 2
    finally:
        dst.close()


def test_import_merges_new_records_and_newer_status(tmp_path):
    src = _populated(tmp_path)
    memory.export_memory(src, tmp_path / "mem")
    dst = Store(tmp_path / "dst.db")
    try:
        dst.set_workspace_settings(dst.get_workspace_by_slug("work").id, {"jira.base_url": "https://jira.x"})
        memory.import_memory(dst, tmp_path / "mem")
        # на исходной машине работа продолжилась: новая запись + закрыли
        src.use_workspace(src.get_workspace_by_slug("work").id)
        job = src.jobs_for_task("PROJ-1")[0]
        src.add_job_record(job.id, "готово", kind="phase", status="done")
        src.set_job_status(job.id, "done")
        memory.export_memory(src, tmp_path / "mem")

        rep = memory.import_memory(dst, tmp_path / "mem")
        assert rep.updated["jobs"] == 1
        dst.use_workspace(dst.get_workspace_by_slug("work").id)
        merged = dst.jobs_for_task("PROJ-1")[0]
        assert merged.status == "done" and [r.text for r in merged.records] == ["разбор", "готово"]
    finally:
        src.close()
        dst.close()


def test_import_does_not_replace_done_with_newer_status(tmp_path, monkeypatch):
    from jwu.core import store as store_module

    snapshot = tmp_path / "mem"
    with Store(tmp_path / "src.db") as src, Store(tmp_path / "dst.db") as dst:
        origin = src.create_job("TEST-1", "tracked")
        memory.export_memory(src, snapshot)
        memory.import_memory(dst, snapshot)
        local, = dst.jobs_for_task("TEST-1")
        dst.close_job(local.id, summary="finished", lifecycle_token=local.lifecycle_token)
        before = dst.get_job(local.id)
        monkeypatch.setattr(store_module, "_now", lambda: "2099-01-01T00:00:00+00:00")
        src.set_job_status(origin.id, "paused")
        memory.export_memory(src, snapshot)
        assert memory.import_memory(dst, snapshot, dry_run=True).skipped["jobs"] == 1
        assert memory.import_memory(dst, snapshot).skipped["jobs"] == 1
        assert dst.get_job(local.id) == before


def test_import_rejects_non_memory_dir(tmp_path):
    store = Store(tmp_path / "s.db")
    try:
        with pytest.raises(memory.MemoryError):
            memory.import_memory(store, tmp_path)
    finally:
        store.close()


def _git_ok():
    try:
        return subprocess.run(["git", "--version"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


@pytest.mark.skipif(not _git_ok(), reason="нужен git")
def test_sync_commits_into_local_repo_and_remembers_path(tmp_path, monkeypatch):
    repo = tmp_path / "memrepo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "t"], check=True)
    store = _populated(tmp_path)
    try:
        monkeypatch.setenv("JWU_DB_PATH", str(store.path))
        with pytest.raises(memory.MemoryError, match="репозиторий памяти"):
            memory.sync_memory(store, repo)
        ws = store.get_workspace(store.workspace_id)
        workspaces.add_path(store, ws, repo)
        gitpolicy.save(store, gitpolicy.from_toml('[git]\ndefault = "allow"'))
        with pytest.raises(memory.MemoryError, match="удалённый репозиторий"):
            memory.sync_memory(store, repo, push=True)
        assert not (repo / "workspaces.json").exists()
        result = memory.sync_memory(store, repo)
        assert result["committed"] and not result["pulled"] and not result["pushed"]
        log = subprocess.run(["git", "-C", str(repo), "log", "--oneline"], capture_output=True, text=True).stdout
        assert "jwu memory" in log
        assert store.get_meta(memory.MEMORY_REPO_META) == str(repo)
        # без изменений — коммита нет
        again = memory.sync_memory(store)
        assert not again["committed"]
        with pytest.raises(memory.MemoryError):
            memory.sync_memory(store, tmp_path / "not-a-repo")
    finally:
        store.close()


@pytest.fixture
def memory_remote(tmp_path, monkeypatch):
    repo = tmp_path / "memory"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.rstrip("\n")

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    git("commit", "--allow-empty", "-qm", "base")
    git("remote", "add", "origin", str(tmp_path / "unused"))
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    git("branch", "--set-upstream-to=origin/main")
    calls = []

    def proxy(root, *args):
        assert root == repo
        calls.append(args)
        if args[0] == "pull":
            return 0, ""
        if args[0] == "push":
            if sum(call[0] == "push" for call in calls) == 1:
                return 1, "offline"
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            return 0, ""
        return 0, git(*args)

    monkeypatch.setattr(memory, "_git", proxy)
    with Store(tmp_path / "state.db") as store:
        yield store, repo, git, calls


def test_sync_retries_accumulated_commits_without_new_commit(memory_remote):
    store, repo, git, calls = memory_remote
    (repo / "private").write_text("local")
    assert memory.sync_memory(store, repo)["committed"]
    store.add_note("T-1", "another")
    assert memory.sync_memory(store, repo)["committed"]
    assert git("status", "--porcelain") == "?? private"
    assert git("rev-list", "--count", "@{u}..HEAD") == "2"
    assert not any(call[0] == "push" for call in calls)
    with pytest.raises(memory.MemoryError, match="git push.*offline"):
        memory.sync_memory(store, repo, push=True)
    result = memory.sync_memory(store, repo, push=True)
    assert result["pulled"] and result["pushed"] and not result["committed"]
    assert not memory.sync_memory(store, repo, push=True)["pushed"]
    pushes = [call for call in calls if call[0] == "push"]
    assert len(pushes) == 2
    assert pushes[0][-2:] == ("origin", git("rev-parse", "HEAD") + ":refs/heads/main")


def test_sync_includes_active_and_archived_workspaces(memory_remote):
    store, repo, git, calls = memory_remote
    work_id = store.workspace_id
    store.add_note("T-1", "active note")
    home = workspaces.create(store, "home", provider="local")
    store.use_workspace(home.id)
    store.add_note("T-1", "archived note")
    store.use_workspace(work_id)
    store.update_workspace(home.id, archived=True)

    result = memory.sync_memory(store, repo)
    assert result["committed"] and not result["pushed"]
    assert not any(call[0] == "push" for call in calls)
    index = json.loads(git("show", "HEAD:workspaces.json"))
    assert {w["slug"]: w["archived"] for w in index["workspaces"]} == {"work": False, "home": True}
    for slug, text in (("work", "active note"), ("home", "archived note")):
        notes = json.loads(git("show", f"HEAD:{slug}/notes.json"))
        assert [(n["key"], n["text"]) for n in notes] == [("T-1", text)]


def test_sync_does_not_push_again_after_lost_reply(memory_remote, monkeypatch):
    store, repo, git, calls = memory_remote
    proxy = memory._git
    accepted = []

    def lose_reply(root, *args):
        if args[0] == "push":
            calls.append(args)
            accepted.append(args[-1].split(":")[0])
            return 1, "reply lost"
        if args[0] == "pull" and accepted:
            git("update-ref", "refs/remotes/origin/main", accepted[-1])
        return proxy(root, *args)

    monkeypatch.setattr(memory, "_git", lose_reply)
    with pytest.raises(memory.MemoryError, match="git push.*reply lost"):
        memory.sync_memory(store, repo, push=True)
    head = git("rev-parse", "HEAD")
    assert accepted == [head]
    assert git("rev-parse", "@{u}") != head

    result = memory.sync_memory(store, repo, push=True)
    assert result["pulled"] and not result["committed"] and not result["pushed"]
    assert git("rev-parse", "@{u}") == git("rev-parse", "HEAD") == head
    assert accepted == [head]


def test_sync_refuses_different_push_destination(memory_remote):
    store, repo, git, calls = memory_remote
    git("remote", "set-url", "--push", "origin", str(repo.parent / "different"))
    with pytest.raises(memory.MemoryError, match="Адрес отправки"):
        memory.sync_memory(store, repo, push=True)
    assert not any(call[0] == "push" for call in calls)


def test_sync_refuses_even_reverted_foreign_commit(memory_remote):
    store, repo, git, calls = memory_remote
    (repo / "foreign").write_text("private")
    git("add", "foreign")
    git("commit", "-qm", "foreign")
    git("rm", "foreign")
    git("commit", "-qm", "remove")
    with pytest.raises(memory.MemoryError, match="посторонние"):
        memory.sync_memory(store, repo, push=True)
    assert not any(call[0] == "push" for call in calls)


@pytest.mark.parametrize("name, staged", [("private", True), ("workspaces.json", False),
                                         ("work/jobs.json", False)])
def test_sync_stops_before_pull_and_export(memory_remote, name, staged):
    store, repo, git, calls = memory_remote
    path = repo / name
    path.parent.mkdir(exist_ok=True)
    path.write_text("private")
    if staged:
        git("add", name)
    before = git("status", "--porcelain")
    with pytest.raises(memory.MemoryError, match="изменения"):
        memory.sync_memory(store, repo, push=True)
    assert path.read_text() == "private" and git("status", "--porcelain") == before
    assert not any(call[0] in {"pull", "add", "commit", "push"} for call in calls)


def test_sync_protects_tracked_edits(memory_remote):
    store, repo, git, calls = memory_remote
    memory.sync_memory(store, repo)
    path = repo / "work" / "notes.json"
    path.write_text("draft")
    with pytest.raises(memory.MemoryError, match="Локальные изменения"):
        memory.sync_memory(store, repo)
    assert path.read_text() == "draft"


def test_cli_sync_push_flags(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "_open_store", lambda: Store(tmp_path / "state.db"))
    pushes = []

    def sync(store, repo, *, push, message):
        pushes.append(push)
        return {"pushed": push}

    monkeypatch.setattr(memory, "sync_memory", sync)
    for flags in ([], ["--no-push"], ["--push"]):
        result = runner.invoke(cli.app, ["memory", "sync", "--json", *flags])
        assert result.exit_code == 0, result.output
    assert runner.invoke(cli.app, ["memory", "sync", "--push", "--no-push"]).exit_code == 2
    assert pushes == [False, False, True]


def test_cli_export_import_roundtrip(monkeypatch, tmp_path):
    src = _populated(tmp_path)
    src.close()
    monkeypatch.setattr(cli, "_open_store", lambda: Store(tmp_path / "src.db"))
    res = runner.invoke(cli.app, ["memory", "export", "--dir", str(tmp_path / "m"), "--json"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout)["jobs"] == 2
    monkeypatch.setattr(cli, "_open_store", lambda: Store(tmp_path / "other.db"))
    with Store(tmp_path / "other.db") as dst:
        dst.set_workspace_settings(dst.get_workspace_by_slug("work").id, {"jira.base_url": "https://jira.x"})
    res = runner.invoke(cli.app, ["memory", "import", str(tmp_path / "m")])
    assert res.exit_code == 0, res.output and "добавлено" in res.output
    res = runner.invoke(cli.app, ["memory", "import", str(tmp_path / "nope")])
    assert res.exit_code == 1



def test_export_is_stable_over_time(tmp_path, monkeypatch):
    """Повторный экспорт без изменений даёт байт-в-байт те же файлы — даже в другую секунду."""
    store = _populated(tmp_path)
    try:
        monkeypatch.setattr(memory, "_now", lambda: "2026-01-01T00:00:00+00:00")
        memory.export_memory(store, tmp_path / "a")
        monkeypatch.setattr(memory, "_now", lambda: "2026-01-01T00:00:07+00:00")
        memory.export_memory(store, tmp_path / "b")
    finally:
        store.close()
    files = sorted(p.relative_to(tmp_path / "a") for p in (tmp_path / "a").rglob("*.json"))
    assert files
    for rel in files:
        assert (tmp_path / "a" / rel).read_text() == (tmp_path / "b" / rel).read_text(), rel
