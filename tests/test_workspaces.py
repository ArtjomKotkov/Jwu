"""Воркспейсы: миграция старой БД, изоляция данных, резолв активного воркспейса."""

import json
import sqlite3

import pytest

from jwu.core import workspaces
from jwu.core.models import Comment, Issue, PR
from jwu.core.store import DEFAULT_WORKSPACE_SLUG, SCHEMA_VERSION, Store


def _issue(key="PROJ-1", status="Open"):
    return Issue(key=key, summary="S", status=status, comments=[Comment(id="1")])


def _pr(pr_id=1, title="T"):
    return PR(id=pr_id, title=title, author="me", project="P", repository="r")


# --------------------------------------------------------------------------- #
# Миграция
# --------------------------------------------------------------------------- #


def _make_legacy_db(path) -> None:
    """БД в том виде, в каком её оставляла версия jwu до воркспейсов."""
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE sync_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT NOT NULL,
            views TEXT NOT NULL, counts TEXT NOT NULL DEFAULT '{}');
        CREATE TABLE issue_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sync_run_id INTEGER NOT NULL,
            key TEXT NOT NULL, signature TEXT NOT NULL, fields TEXT NOT NULL,
            views TEXT NOT NULL DEFAULT '[]', fetched_at TEXT NOT NULL);
        CREATE TABLE jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_key TEXT NOT NULL,
            title TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        CREATE TABLE notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL,
            author TEXT NOT NULL DEFAULT 'claude', text TEXT NOT NULL, ts TEXT NOT NULL);
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        """
    )
    conn.execute("INSERT INTO sync_runs (started_at, views, counts) VALUES ('t', '[\"mine\"]', '{}')")
    conn.execute(
        "INSERT INTO issue_snapshots (sync_run_id, key, signature, fields, views, fetched_at)"
        " VALUES (1, 'PROJ-1', '{}', ?, '[\"mine\"]', 't')",
        (_issue().model_dump_json(),),
    )
    conn.execute(
        "INSERT INTO jobs (task_key, title, status, created_at, updated_at)"
        " VALUES ('PROJ-1', 'старая работа', 'active', 't', 't')"
    )
    conn.execute("INSERT INTO notes (key, author, text, ts) VALUES ('PROJ-1', 'me', 'n', 't')")
    conn.execute("INSERT INTO meta (key, value) VALUES ('identity', ?)",
                 (json.dumps({"user": "alice"}),))
    conn.execute("INSERT INTO meta (key, value) VALUES ('ui.theme', 'nord')")
    conn.commit()
    conn.close()


def test_legacy_db_migrates_into_work_workspace(tmp_path):
    db = tmp_path / "state.db"
    _make_legacy_db(db)

    store = Store(db)
    try:
        ws = store.get_workspace_by_slug(DEFAULT_WORKSPACE_SLUG)
        assert ws is not None and ws.name == "Работа"
        # существующие данные заведомо рабочие — это jira-контур с Bitbucket
        assert ws.provider == "jira"
        assert (ws.jira_enabled, ws.bitbucket_enabled) == (True, True)
        assert store.workspace_id == ws.id
        # данные видны и никуда не делись
        assert [i.key for i in store.latest_issues("mine")] == ["PROJ-1"]
        assert [j.title for j in store.list_jobs()] == ["старая работа"]
        assert len(store.get_notes("PROJ-1")) == 1
        # пер-воркспейсный ключ meta переехал под префикс, глобальный — нет
        assert json.loads(store.get_workspace_meta("identity"))["user"] == "alice"
        assert store.get_meta("identity") is None
        assert store.get_meta("ui.theme") == "nord"
        assert store.get_meta("schema_version") == str(SCHEMA_VERSION)
    finally:
        store.close()


def test_job_resources_schema_matches_after_legacy_upgrade(tmp_path):
    def resource_schema(path):
        store = Store(path)
        try:
            return dict(store.conn.execute(
                "SELECT name, sql FROM sqlite_master WHERE tbl_name = 'job_resources'"
            ))
        finally:
            store.close()

    legacy = tmp_path / "legacy.db"
    _make_legacy_db(legacy)
    fresh = resource_schema(tmp_path / "fresh.db")
    assert {"job_resources", "idx_job_resources_job"} <= fresh.keys()
    assert resource_schema(legacy) == fresh


def test_migration_is_idempotent_and_does_not_duplicate_workspace(tmp_path):
    db = tmp_path / "state.db"
    _make_legacy_db(db)
    Store(db).close()
    store = Store(db)
    try:
        assert len(store.list_workspaces()) == 1
        assert [j.title for j in store.list_jobs()] == ["старая работа"]
    finally:
        store.close()


def test_migration_makes_backup_of_non_empty_db(tmp_path):
    db = tmp_path / "state.db"
    backups = tmp_path / "backups"
    _make_legacy_db(db)

    from jwu.core import maintenance

    dest = maintenance.backup_before_migration(db, to_version=2, backups_dir=backups)
    assert dest is not None and dest.exists()
    # копия читается и содержит те же данные
    conn = sqlite3.connect(str(dest))
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    conn.close()


def test_backup_skips_empty_db(tmp_path):
    from jwu.core import maintenance

    db = tmp_path / "state.db"
    db.touch()
    assert maintenance.backup_before_migration(db, to_version=2,
                                               backups_dir=tmp_path / "b") is None


# --------------------------------------------------------------------------- #
# Изоляция данных между воркспейсами
# --------------------------------------------------------------------------- #


@pytest.fixture()
def two_workspaces(tmp_path):
    store = Store(tmp_path / "state.db")
    home = store.create_workspace("home", name="Личное")
    work_id = store.workspace_id
    yield store, work_id, home.id
    store.close()


def test_snapshots_and_deltas_are_isolated_by_workspace(two_workspaces):
    store, work_id, home_id = two_workspaces

    # один и тот же ключ задачи в обоих воркспейсах, но с разными статусами
    store.use_workspace(work_id)
    run = store.start_sync_run(["mine"])
    store.save_issue_snapshot(run, _issue(status="Open"), ["mine"])
    store.finish_sync_run(run, {"tasks:mine": 1})

    store.use_workspace(home_id)
    run_h = store.start_sync_run(["mine"])
    store.save_issue_snapshot(run_h, _issue(status="Done"), ["mine"])
    store.finish_sync_run(run_h, {"tasks:mine": 1})

    assert [i.status for i in store.latest_issues("mine")] == ["Done"]
    store.use_workspace(work_id)
    assert [i.status for i in store.latest_issues("mine")] == ["Open"]

    # первое появление задачи в СВОЁМ воркспейсе — new_issue, а не «сменился статус»
    store.use_workspace(home_id)
    kinds = {d.kind for d in store.compute_changes(run_h)}
    assert kinds == {"new_issue"}


def test_gone_deltas_ignore_other_workspace_runs(two_workspaces):
    store, work_id, home_id = two_workspaces

    store.use_workspace(work_id)
    r1 = store.start_sync_run(["mine"])
    store.save_issue_snapshot(r1, _issue(), ["mine"])
    store.finish_sync_run(r1, {"tasks:mine": 1})

    # прогон чужого воркспейса без этой задачи не должен выглядеть как «задача ушла»
    store.use_workspace(home_id)
    r2 = store.start_sync_run(["mine"])
    store.finish_sync_run(r2, {"tasks:mine": 0})
    assert store.compute_changes(r2) == []

    store.use_workspace(work_id)
    r3 = store.start_sync_run(["mine"])
    store.save_issue_snapshot(r3, _issue(), ["mine"])
    store.finish_sync_run(r3, {"tasks:mine": 1})
    assert [d.kind for d in store.compute_changes(r3)] == []


def test_prs_notes_jobs_and_pending_are_isolated(two_workspaces):
    store, work_id, home_id = two_workspaces

    store.use_workspace(work_id)
    run = store.start_sync_run(["prs:mine"])
    store.save_pr_snapshot(run, _pr(), ["mine"])
    store.finish_sync_run(run, {"prs:mine": 1})
    store.add_note("PROJ-1", "рабочая заметка")
    store.create_job("PROJ-1", "рабочая работа")
    store.add_pending_changes(run, [])

    store.use_workspace(home_id)
    assert store.latest_prs("mine") == []
    assert store.get_notes("PROJ-1") == []
    assert store.list_jobs() == []
    assert store.pending_changes() == []
    assert store.latest_run_id() is None

    store.use_workspace(work_id)
    assert len(store.latest_prs("mine")) == 1
    assert len(store.list_jobs()) == 1


def test_job_of_other_workspace_is_not_writable(two_workspaces):
    store, work_id, home_id = two_workspaces
    store.use_workspace(work_id)
    job = store.create_job("PROJ-1", "рабочая")

    store.use_workspace(home_id)
    assert store.get_job(job.id) is None
    with pytest.raises(ValueError, match="не найдена в текущем"):
        store.add_job_record(job.id, "не должно записаться")
    store.delete_job(job.id)  # чужую работу не удаляем молча

    store.use_workspace(work_id)
    assert store.get_job(job.id) is not None


def test_delete_workspace_removes_its_data_only(two_workspaces):
    store, work_id, home_id = two_workspaces
    store.use_workspace(work_id)
    store.create_job("PROJ-1", "рабочая")
    store.use_workspace(home_id)
    job = store.create_job("", "домашняя")
    store.add_job_record(job.id, "запись")

    from jwu.core.workspace_removal import preview
    assert preview(store, home_id)["blocked"]
    store.set_job_status(job.id, "cancelled", lifecycle_token=job.lifecycle_token)
    store.delete_workspace(home_id, user_approved=True, preview_token=preview(store, home_id)["preview_token"])
    store.use_workspace(work_id)
    assert [j.title for j in store.list_jobs()] == ["рабочая"]
    assert store.conn.execute("SELECT COUNT(*) FROM job_records").fetchone()[0] == 0


# --------------------------------------------------------------------------- #
# Резолв активного воркспейса
# --------------------------------------------------------------------------- #


@pytest.fixture()
def resolve_env(tmp_path, monkeypatch):
    monkeypatch.delenv(workspaces.ENV_VAR, raising=False)
    store = Store(tmp_path / "state.db")
    home = store.create_workspace("home", name="Личное")
    yield store, home
    store.close()


def test_resolve_prefers_explicit_then_env_then_cwd(resolve_env, tmp_path, monkeypatch):
    store, home = resolve_env
    folder = tmp_path / "projects" / "home"
    folder.mkdir(parents=True)
    workspaces.add_path(store, home, folder)

    assert workspaces.resolve(store, explicit="work").workspace.slug == "work"

    monkeypatch.setenv(workspaces.ENV_VAR, "work")
    assert workspaces.resolve(store, cwd=folder).source == "env"
    monkeypatch.delenv(workspaces.ENV_VAR)

    res = workspaces.resolve(store, cwd=folder)
    assert (res.workspace.slug, res.source) == ("home", "cwd")


def test_resolve_falls_back_to_active_then_raises(resolve_env, tmp_path):
    store, home = resolve_env
    outside = tmp_path / "elsewhere"
    outside.mkdir()

    with pytest.raises(workspaces.WorkspaceNotSelected):
        workspaces.resolve(store, cwd=outside)

    workspaces.set_active(store, home)
    res = workspaces.resolve(store, cwd=outside)
    assert (res.workspace.slug, res.source) == ("home", "active")


def test_resolve_single_workspace_needs_no_choice(tmp_path, monkeypatch):
    monkeypatch.delenv(workspaces.ENV_VAR, raising=False)
    store = Store(tmp_path / "state.db")
    try:
        res = workspaces.resolve(store, cwd=tmp_path)
        assert (res.workspace.slug, res.source) == ("work", "only")
    finally:
        store.close()


def test_nested_paths_pick_the_deepest_workspace(resolve_env, tmp_path):
    store, home = resolve_env
    work = store.get_workspace_by_slug("work")
    outer = tmp_path / "dev"
    inner = outer / "toy"
    inner.mkdir(parents=True)
    workspaces.add_path(store, work, outer)
    workspaces.add_path(store, home, inner)

    deep = inner / "src" / "core"
    deep.mkdir(parents=True)

    assert workspaces.resolve(store, cwd=outer).workspace.slug == "work"
    assert workspaces.resolve(store, cwd=inner).workspace.slug == "home"
    # вложенная папка наследует самый глубокий совпавший корень, а не самый внешний
    assert workspaces.resolve(store, cwd=deep).workspace.slug == "home"


def test_job_copy_folder_resolves_to_its_workspace(resolve_env, tmp_path):
    """Копия работы лежит в jobs.dir, а не в привязанной папке — и всё равно своя."""
    from jwu.core import jobspace

    store, home = resolve_env
    work = store.get_workspace_by_slug("work")
    workspaces.add_path(store, home, tmp_path / "home-repos")
    jobspace.set_jobs_dir(store, work.id, str(tmp_path / "jobs" / "work"))
    copy = tmp_path / "jobs" / "work" / "backend-job562-X-1"
    copy.mkdir(parents=True)

    workspaces.set_active(store, home)  # «последний выбранный» — чужой
    res = workspaces.resolve(store, cwd=copy)
    assert (res.workspace.slug, res.source) == ("work", "cwd")
    assert workspaces.workspace_for_path(store, copy)[0].slug == "work"


def test_bound_folder_inside_jobs_dir_wins(resolve_env, tmp_path):
    from jwu.core import jobspace

    store, home = resolve_env
    work = store.get_workspace_by_slug("work")
    jobspace.set_jobs_dir(store, work.id, str(tmp_path / "jobs"))
    inner = tmp_path / "jobs" / "pet"
    inner.mkdir(parents=True)
    workspaces.add_path(store, home, inner)
    assert workspaces.resolve(store, cwd=inner).workspace.slug == "home"


def test_shared_jobs_dir_is_an_error_not_a_silent_guess(resolve_env, tmp_path):
    from jwu.core import jobspace

    store, home = resolve_env
    work = store.get_workspace_by_slug("work")
    shared = tmp_path / "jobs"
    jobspace.set_jobs_dir(store, work.id, str(shared))
    jobspace.set_jobs_dir(store, home.id, str(shared))
    copy = shared / "repo-job1"
    copy.mkdir()
    workspaces.set_active(store, home)

    with pytest.raises(workspaces.WorkspaceError, match="общей"):
        workspaces.resolve(store, cwd=copy)
    assert workspaces.workspace_for_path(store, copy) is None  # статуслайн/guard не падают


def test_path_cannot_belong_to_two_workspaces(resolve_env, tmp_path):
    store, home = resolve_env
    work = store.get_workspace_by_slug("work")
    folder = tmp_path / "shared"
    folder.mkdir()
    workspaces.add_path(store, home, folder)

    _, warn = workspaces.add_path(store, home, folder)
    assert warn and "уже привязана" in warn

    with pytest.raises(workspaces.WorkspaceError, match="home"):
        workspaces.add_path(store, work, folder)


def test_unknown_explicit_workspace_is_an_error(resolve_env):
    store, _ = resolve_env
    with pytest.raises(workspaces.WorkspaceError, match="не найден"):
        workspaces.resolve(store, explicit="nope")


def test_create_validates_slug(resolve_env):
    store, _ = resolve_env
    with pytest.raises(workspaces.WorkspaceError, match="Некорректный slug"):
        workspaces.create(store, "Не Слаг")
    with pytest.raises(workspaces.WorkspaceError, match="уже есть"):
        workspaces.create(store, "home")


# --------------------------------------------------------------------------- #
# Теги папок: «где что лежит»
# --------------------------------------------------------------------------- #


def test_tags_are_saved_and_searchable(tmp_path):
    store = Store(tmp_path / "state.db")
    ws = store.get_workspace_by_slug("work")
    legacy = tmp_path / "old"
    fresh = tmp_path / "new"
    legacy.mkdir()
    fresh.mkdir()

    workspaces.add_path(store, ws, legacy, tags=["legacy-бэкенд", "django"])
    workspaces.add_path(store, ws, fresh, tags=["новая-версия"])

    by_legacy = store.workspace_paths(ws.id, tag="legacy-бэкенд")
    assert [p.path for p in by_legacy] == [str(legacy.resolve())]
    assert by_legacy[0].tags == ["django", "legacy-бэкенд"]   # отсортированы

    assert [p.path for p in store.workspace_paths(ws.id, tag="новая-версия")] == \
        [str(fresh.resolve())]
    assert store.workspace_paths(ws.id, tag="нет-такого") == []
    assert store.all_tags(ws.id) == {"django": 1, "legacy-бэкенд": 1, "новая-версия": 1}
    store.close()


def test_tags_add_remove_replace(tmp_path):
    store = Store(tmp_path / "state.db")
    ws = store.get_workspace_by_slug("work")
    folder = tmp_path / "repo"
    folder.mkdir()
    workspaces.add_path(store, ws, folder, tags=["бэкенд"])
    row = store.workspace_paths(ws.id)[0]

    assert store.add_path_tags(row.id, ["legacy", " бэкенд "]) == ["legacy", "бэкенд"]
    assert store.remove_path_tags(row.id, ["legacy"]) == ["бэкенд"]
    assert store.set_path_tags(row.id, ["новая-версия", "фронт"]) == ["новая-версия", "фронт"]
    assert store.workspace_paths(ws.id)[0].tags == ["новая-версия", "фронт"]
    store.close()


def test_rebinding_same_folder_merges_tags(tmp_path):
    store = Store(tmp_path / "state.db")
    ws = store.get_workspace_by_slug("work")
    folder = tmp_path / "repo"
    folder.mkdir()
    workspaces.add_path(store, ws, folder, tags=["бэкенд"])

    _, warn = workspaces.add_path(store, ws, folder, tags=["legacy"])
    assert warn and "теги" in warn
    assert store.workspace_paths(ws.id)[0].tags == ["legacy", "бэкенд"]
    store.close()


def test_tags_die_with_their_path(tmp_path):
    store = Store(tmp_path / "state.db")
    ws = store.get_workspace_by_slug("work")
    folder = tmp_path / "repo"
    folder.mkdir()
    workspaces.add_path(store, ws, folder, tags=["бэкенд"])

    store.remove_workspace_path(str(folder.resolve()), ws.id)
    assert store.conn.execute("SELECT COUNT(*) FROM workspace_path_tags").fetchone()[0] == 0
    store.close()


def test_tags_are_isolated_between_workspaces(tmp_path):
    store = Store(tmp_path / "state.db")
    work = store.get_workspace_by_slug("work")
    home = workspaces.create(store, "home")
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    workspaces.add_path(store, work, a, tags=["общий"])
    workspaces.add_path(store, home, b, tags=["общий"])

    assert store.all_tags(work.id) == {"общий": 1}
    assert [p.path for p in store.workspace_paths(work.id, tag="общий")] == [str(a.resolve())]
    store.close()


def test_dashboard_prefers_last_choice_over_cwd(tmp_path):
    """Дашборд открывается там, где его закрыли, — папка запуска его не перебивает."""
    from jwu.core import workspaces

    store = Store(tmp_path / "state.db")
    home = workspaces.create(store, "home")
    work = workspaces.create(store, "work2")
    folder = tmp_path / "repo"
    folder.mkdir()
    workspaces.add_path(store, home, folder)
    workspaces.set_active(store, work)   # руками выбрали work2 и закрыли дашборд

    # обычная команда из этой папки по-прежнему работает в контуре папки
    assert workspaces.resolve(store, cwd=folder).source == "cwd"
    assert workspaces.resolve_workspace(store, cwd=folder).slug == "home"

    # дашборд — наоборот: помнит выбор
    res = workspaces.resolve(store, cwd=folder, prefer_active=True)
    assert res.source == "active" and res.workspace.slug == "work2"

    # явное -W сильнее и того и другого
    assert workspaces.resolve_workspace(
        store, explicit="home", cwd=folder, prefer_active=True).slug == "home"
    store.close()


def test_dashboard_falls_back_to_cwd_without_saved_choice(tmp_path):
    """Выбора ещё не делали — дашборд открывается по папке (иначе открывать нечего)."""
    from jwu.core import workspaces

    store = Store(tmp_path / "state.db")
    home = workspaces.create(store, "home")
    workspaces.create(store, "work2")
    folder = tmp_path / "repo"
    folder.mkdir()
    workspaces.add_path(store, home, folder)

    res = workspaces.resolve(store, cwd=folder, prefer_active=True)
    assert res.source == "cwd" and res.workspace.slug == "home"
    store.close()


# --------------------------------------------------------------------------- #
# Провайдер контура
# --------------------------------------------------------------------------- #


def test_provider_is_derived_for_db_from_older_jwu(tmp_path):
    """БД, созданная версией без провайдеров: включённые интеграции = jira-контур."""
    db = tmp_path / "state.db"
    _make_legacy_db(db)
    store = Store(db)
    try:
        ws = store.get_workspace_by_slug(DEFAULT_WORKSPACE_SLUG)
        assert ws.provider == "jira" and ws.prs_enabled is True
        # колонка провайдера действительно заполнена, а не выведена на лету
        row = store.conn.execute(
            "SELECT provider FROM workspaces WHERE id = ?", (ws.id,)
        ).fetchone()
        assert row["provider"] == "jira"
    finally:
        store.close()


def test_created_workspace_is_local_until_provider_is_chosen(tmp_path):
    store = Store(tmp_path / "state.db")
    try:
        ws = workspaces.create(store, "demo")
        assert ws.provider == "local"
        assert (ws.jira_enabled, ws.github_enabled, ws.prs_enabled) == (False, False, False)
    finally:
        store.close()


def test_switching_provider_keeps_local_data_and_clears_bitbucket(tmp_path):
    """Смена провайдера — это про источник задач, а не про накопленную историю."""
    store = Store(tmp_path / "state.db")
    try:
        ws = workspaces.create(store, "demo", provider="jira", bitbucket=True)
        store.use_workspace(ws.id)
        store.create_job("PROJ-1", "работа")
        feature = store.create_feature("тёмная тема")

        ws = workspaces.set_provider(store, ws, "github")
        assert ws.provider == "github" and ws.github_enabled is True
        # Bitbucket — часть Jira-контура: в github-контуре флажок обязан погаснуть
        assert ws.bitbucket_enabled is False
        assert ws.prs_enabled is True     # PR у GitHub приходят от того же провайдера
        assert [j.title for j in store.list_jobs()] == ["работа"]
        assert [f.key for f in store.list_features()] == [feature.key]
    finally:
        store.close()


def test_unknown_provider_is_rejected(tmp_path):
    store = Store(tmp_path / "state.db")
    try:
        with pytest.raises(workspaces.WorkspaceError, match="Неизвестный провайдер"):
            workspaces.create(store, "x", provider="gitlab")
    finally:
        store.close()


def test_job_counters_do_not_read_other_workspaces_journals(tmp_path):
    """Счётчик работ соседнего контура — это COUNT, а не вычитывание его журнала.

    Снимок дашборда собирается на каждом обновлении; тянуть ради одной цифры все работы
    всех проектов (да ещё с записями лога) — цена, которую платили бы несколько раз в минуту.
    Заодно проверяем, что скоуп store после подсчёта остался на текущем контуре.
    """
    from jwu.core.service import dashboard_from_memory

    store = Store(tmp_path / "state.db")
    try:
        other = workspaces.create(store, "other")
        store.use_workspace(other.id)
        job = store.create_job("PROJ-1", "чужая работа")
        store.add_job_record(job.id, "note", "запись")
        current = store.get_workspace_by_slug(DEFAULT_WORKSPACE_SLUG)
        store.use_workspace(current.id)

        calls: list[int] = []
        original = Store.list_jobs
        store_cls_list_jobs = lambda self, **kw: (calls.append(self.workspace_id),
                                                  original(self, **kw))[1]
        Store.list_jobs = store_cls_list_jobs
        try:
            data = dashboard_from_memory(store)
        finally:
            Store.list_jobs = original

        assert {w.slug: w.jobs_count for w in data.workspaces} == {"work": 0, "other": 1}
        # журнал читали только у текущего контура (для вкладки «Работы»)
        assert set(calls) == {current.id}
        assert store.workspace_id == current.id
    finally:
        store.close()


def test_job_numbers_are_per_workspace(two_workspaces):
    """У каждого воркспейса своя нумерация работ; номер ведёт в работу своего контура."""
    store, work_id, home_id = two_workspaces
    store.use_workspace(work_id)
    w1, w2 = store.create_job("PROJ-1", "раз"), store.create_job("PROJ-2", "два")
    store.use_workspace(home_id)
    h1 = store.create_job("", "домашняя")
    assert (w1.id, w2.id, h1.id) == (1, 2, 1) and h1.uid not in (w1.uid, w2.uid)
    store.add_job_record(1, "дома")
    store.link_job_pr(1, 7)
    assert [r.text for r in store.get_job(1).records] == ["дома"] and store.get_job(1).title == "домашняя"
    store.use_workspace(work_id)
    job = store.get_job(1)
    assert job.title == "раз" and not job.records and not job.prs
    assert {j.id for j in store.list_jobs()} == {1, 2}
    store.set_job_status(2, "done")
    assert store.get_job(2).status == "done"
    store.use_workspace(home_id)
    assert store.get_job(1).status == "active"
    # вставка мимо create_job (старый код, взятие с доски) тоже получает номер
    store.conn.execute("INSERT INTO jobs (task_key, title, status, created_at, updated_at, workspace_id)"
                       " VALUES ('', 'сырая', 'active', 'x', 'x', ?)", (home_id,))
    assert store.get_job(2).title == "сырая"
    assert "uid" not in store.get_job(2).model_dump()


def test_migration_numbers_existing_jobs_and_references(tmp_path):
    """Старая БД: работы получают номера по порядку в своём воркспейсе, ссылки очереди — номер."""
    from jwu.core import store as store_mod

    db = tmp_path / "old.db"
    s = Store(db)
    work = s.get_workspace_by_slug("work").id
    home = s.get_workspace_by_slug("home").id if s.get_workspace_by_slug("home") else None
    if home is None:
        s.conn.execute("INSERT INTO workspaces (slug, name, created_at, updated_at) VALUES ('home', 'home', 'x', 'x')")
        home = s.get_workspace_by_slug("home").id
    s.conn.execute("DROP TRIGGER jobs_num")
    s.conn.execute("DROP INDEX idx_jobs_num")
    for ws in (work, home, work):
        s.conn.execute("INSERT INTO jobs (task_key, title, status, created_at, updated_at, workspace_id)"
                       " VALUES ('', ?, 'active', 'x', 'x', ?)", (f"w{ws}", ws))
    s.conn.execute("UPDATE jobs SET num = NULL")
    uid3 = s.conn.execute("SELECT MAX(id) FROM jobs").fetchone()[0]
    s.conn.executescript(store_mod.QUEUE_SCHEMA)          # в базе v13 очередь ещё была
    s.conn.execute("INSERT INTO queue_items (workspace_id, text, mode, status, position, job_id, created_at)"
                   " VALUES (?, 't', 'main', 'pending', 1, ?, 'x')", (work, uid3))
    import json as _json

    s.set_meta(f"w{work}:duty:questions_v2", _json.dumps({"seq": 1, "items": [{"id": "q1", "job_id": uid3}]}))
    s.set_meta("worker:A", _json.dumps({"name": "A", "jobs": [uid3]}))
    s.set_meta(f"w{work}:todo:board:sess", "[]")
    s.set_meta("schema_version", "13")
    s.conn.commit()
    s.close()
    s = Store(db)
    rows = s.conn.execute("SELECT workspace_id, num FROM jobs ORDER BY id").fetchall()
    assert [tuple(r) for r in rows] == [(work, 1), (home, 1), (work, 2)]
    assert not s.conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'queue_items'").fetchone()  # v16: убрана
    assert _json.loads(s.get_meta(f"w{work}:duty:questions_v2"))["items"][0]["job_id"] == 2
    assert _json.loads(s.get_meta("worker:A"))["jobs"] == [2]
    assert s.get_meta(f"w{work}:todo:board:sess") is None
    assert int(s.get_meta("schema_version")) == store_mod.SCHEMA_VERSION
    s.close()
