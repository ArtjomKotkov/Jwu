"""Память отдельно от кэша: экспорт/импорт того, что ценно, и синк через git.

В ``state.db`` живут две разные вещи. Снапшоты задач и PR — кэш: тяжёлый (сотни мегабайт),
восстановимый одним синком. Работы, их записи, заметки, правила, фичи, воркспейсы с папками
и тегами — память: мало, и заново не соберёшь. Здесь память выгружается в каталог обычных
JSON-файлов (по воркспейсу на подкаталог) и загружается обратно с дедупликацией по
естественным ключам, так что повторный импорт ничего не задваивает.

Таблица секретов и снапшоты исключены, но тексты и настройки приватны: каталог рассчитан на приватный git-репозиторий,
и ``sync`` умеет коммитить его туда и забирать чужие изменения перед экспортом. Это НЕ
рабочие репозитории проектов — свой, отдельный; следов jwu в проектных репозиториях не будет.

Естественные ключи (по ним же и мержим): воркспейс — slug; папка — путь; правило — (kind,
title, tag); фича — key; заметка — (key, ts, text); работа — (created_at, task_key, title);
запись работы — event_id (до формата 2 — содержимое); связь работы с PR — (project, repo, pr_id).
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
from collections import Counter
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from . import workspaces as ws_mod
from .config import data_dir

if TYPE_CHECKING:
    from .store import Store

FORMAT_VERSION = 2
MEMORY_REPO_META = "memory:repo"   # где лежит git-каталог памяти (meta БД)
LAST_SYNC_META = "memory:last_sync"


class MemoryError(RuntimeError):
    pass


def default_dir() -> Path:
    return data_dir() / "memory"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _check_path(path: Path) -> None:
    if ".." in path.parts or path.is_symlink() or any(p.is_symlink() for p in path.parents):
        raise MemoryError("В пути памяти не допускаются символические ссылки")
    if path.exists() and (not path.is_file() or path.stat().st_nlink != 1):
        raise MemoryError("Для памяти требуется обычный файл без дополнительных ссылок")


def _write_private(path: Path, text: str) -> None:
    _check_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
            out.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def _write_json(path: Path, payload: object) -> None:
    _write_private(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n")


def _read_json(path: Path, default: object) -> object:
    _check_path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# Экспорт
# --------------------------------------------------------------------------- #


def _export_records(records) -> list[dict]:
    events = {r.id: r.event_id for r in records}
    return [
        dict(r.model_dump(exclude={"id", "job_id", "resolves_id", "supersedes_id"}),
             resolves_event_id=events[r.resolves_id] if r.resolves_id is not None else None,
             supersedes_event_id=events[r.supersedes_id] if r.supersedes_id is not None else None)
        for r in records
    ]


@dataclass
class ExportReport:
    dest: str
    workspaces: int = 0
    rules: int = 0
    features: int = 0
    jobs: int = 0
    notes: int = 0

    def summary(self) -> str:
        return (f"воркспейсов {self.workspaces}, правил {self.rules}, фич {self.features}, "
                f"работ {self.jobs}, заметок {self.notes} → {self.dest}")


# Настройки воркспейса, которые НЕ выгружаем: секретов там нет, но «где чей токен лежал»
# и служебные счётчики — не память, а локальное устройство этой машины.
_LOCAL_SSH_ACCESS_PREFIX = "ssh.access."
_SKIP_SETTING_PREFIXES = ("features.seq", _LOCAL_SSH_ACCESS_PREFIX, "push.protected")


def _all_notes(store: "Store") -> list[dict]:
    rows = store.conn.execute(
        "SELECT key, author, text, ts FROM notes WHERE workspace_id = ? ORDER BY ts, id",
        (store.workspace_id,),
    ).fetchall()
    return [{"key": r["key"], "author": r["author"], "text": r["text"], "ts": r["ts"]} for r in rows]


def summary_counts(store: "Store") -> dict[str, int]:
    """Только счётчики для передачи, без имён, текстов, путей и идентификаторов."""
    return {table: store.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
            for table in ("workspaces", "workspace_rules", "local_features", "jobs", "notes")}


def export_memory(store: "Store", dest: Path | None = None) -> ExportReport:
    """Выгрузить память всех воркспейсов в каталог JSON-файлов."""
    dest = Path(dest or default_dir())
    current = store.workspace_id
    try:
        return _export_memory(store, dest)
    finally:
        store.use_workspace(current)


def _export_memory(store: "Store", dest: Path) -> ExportReport:
    _check_path(dest / "workspaces.json")
    workspaces = store.list_workspaces(include_archived=True)
    for ws in workspaces:
        if not ws_mod._SLUG_RE.fullmatch(ws.slug):
            raise MemoryError("Недопустимый каталог памяти")
        for name in _WORKSPACE_FILES:
            _check_path(dest / ws.slug / name)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    report = ExportReport(dest=str(dest))
    index: list[dict] = []
    active = store.get_meta(ws_mod.ACTIVE_META_KEY) or ""
    for ws in workspaces:
        store.use_workspace(ws.id)
        settings = {k: v for k, v in store.workspace_settings(ws.id).items()
                    if not k.startswith(_SKIP_SETTING_PREFIXES)}
        index.append({
            "slug": ws.slug, "name": ws.name, "provider": ws.provider,
            "bitbucket_enabled": ws.bitbucket_enabled, "archived": ws.archived,
            "created_at": ws.created_at,
            "paths": [{"path": p.path, "label": p.label, "tags": sorted(p.tags)} for p in ws.paths],
            "settings": settings,
        })
        wdir = dest / ws.slug
        rules = [r.model_dump(exclude={"id", "workspace_id", "scope"}) for r in store.list_rules()]
        features = [f.model_dump(exclude={"id", "workspace_id"}) for f in store.list_features()]
        jobs = []
        for job in store.list_jobs():
            jobs.append({
                "task_key": job.task_key, "title": job.title, "status": job.status,
                "created_at": job.created_at, "updated_at": job.updated_at,
                "feature_key": job.feature_key,
                "prs": [p.model_dump() for p in job.prs],
                "records": _export_records(job.records),
            })
        notes = _all_notes(store)
        _write_json(wdir / "rules.json", rules)
        from . import gitpolicy

        policy_toml = gitpolicy.export_dict(store, ws.id)
        if policy_toml is not None:
            _write_private(wdir / "git-policy.toml", policy_toml)
        _write_json(wdir / "features.json", features)
        _write_json(wdir / "jobs.json", jobs)
        _write_json(wdir / "notes.json", notes)
        report.workspaces += 1
        report.rules += len(rules)
        report.features += len(features)
        report.jobs += len(jobs)
        report.notes += len(notes)
    # Без отметки времени экспорта: иначе каждый синк давал бы новый коммит в git-каталог
    # памяти, даже когда ничего не менялось (когда сделан экспорт, видно по коммиту).
    from . import guides as guides_mod

    _write_json(dest / "workspaces.json", {
        "format": FORMAT_VERSION, "active": active, "workspaces": index,
        # общие для всех воркспейсов инструкции (Playwright и т.п.) — вне настроек контуров
        "global_guides": dict(sorted(store.meta_items(guides_mod.PREFIX).items())),
    })
    return report


# --------------------------------------------------------------------------- #
# Импорт (слияние по естественным ключам)
# --------------------------------------------------------------------------- #


@dataclass
class ImportReport:
    source: str
    dry_run: bool = False
    added: dict[str, int] = field(default_factory=dict)
    updated: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)

    def bump(self, bucket: dict[str, int], kind: str) -> None:
        bucket[kind] = bucket.get(kind, 0) + 1

    def summary(self) -> str:
        def fmt(b: dict[str, int]) -> str:
            return ", ".join(f"{k} {v}" for k, v in sorted(b.items())) or "—"
        head = "сухой прогон: " if self.dry_run else ""
        return f"{head}добавлено: {fmt(self.added)}; обновлено: {fmt(self.updated)}; без изменений: {fmt(self.skipped)}"


def _import_workspace_meta(store: "Store", meta: dict, report: ImportReport) -> "int":
    """Воркспейс по slug: создать либо обновить название/провайдер/папки/теги/настройки."""
    ws = store.get_workspace_by_slug(meta["slug"])
    if ws is None:
        if not report.dry_run:
            ws = ws_mod.create(
                store, meta["slug"], name=meta.get("name", ""),
                provider=meta.get("provider", "local"),
                bitbucket=bool(meta.get("bitbucket_enabled")),
            )
            if meta.get("archived"):
                store.conn.execute("UPDATE workspaces SET archived=1 WHERE id=?", (ws.id,))
        report.bump(report.added, "workspaces")
        if report.dry_run:
            return -1
    else:
        changed = (ws.name != meta.get("name", ws.name) or ws.provider != meta.get("provider", ws.provider)
                   or ws.bitbucket_enabled != bool(meta.get("bitbucket_enabled", ws.bitbucket_enabled)))
        if changed and not report.dry_run:
            store.conn.execute(
                "UPDATE workspaces SET name = ?, provider = ?, bitbucket_enabled = ? WHERE id = ?",
                (meta.get("name", ws.name), meta.get("provider", ws.provider),
                 int(bool(meta.get("bitbucket_enabled", ws.bitbucket_enabled))), ws.id),
            )
        report.bump(report.updated if changed else report.skipped, "workspaces")
    known = {p.path: p for p in store.workspace_paths(ws.id)}
    for p in meta.get("paths", []) or []:
        path = ws_mod.normalize_path(p["path"])
        if path in known:
            existing = known[path]
            new_tags = sorted(set(p.get("tags") or []) | set(existing.tags))
            if new_tags != sorted(existing.tags):
                if not report.dry_run:
                    store.set_path_tags(existing.id, new_tags)
                report.bump(report.updated, "paths")
            else:
                report.bump(report.skipped, "paths")
        else:
            if not report.dry_run:
                store.add_workspace_path(ws.id, path, p.get("label", ""), p.get("tags") or [])
            report.bump(report.added, "paths")
    settings = meta.get("settings") or {}
    current = store.workspace_settings(ws.id)
    fresh = {k: v for k, v in settings.items()
             if not k.startswith(_SKIP_SETTING_PREFIXES) and current.get(k) != v}
    if fresh:
        if not report.dry_run:
            store.set_workspace_settings(ws.id, fresh)
        report.bump(report.updated, "settings")
    return ws.id


def _import_rules(store: "Store", rules: list[dict], report: ImportReport) -> None:
    existing = {(r.kind, r.title, r.tag): r for r in store.list_rules()}
    for raw in rules:
        key = (raw.get("kind", "info"), raw.get("title", ""), raw.get("tag", "") or "")
        cur = existing.get(key)
        if cur is None:
            if not report.dry_run:
                rule = store.add_rule(raw.get("title", ""), text=raw.get("text", ""),
                                      kind=raw.get("kind", "info"), tag=raw.get("tag", "") or "")
                _stamp(store, "workspace_rules", rule.id, raw)
            report.bump(report.added, "rules")
        elif (raw.get("text", "") != cur.text) and (raw.get("updated_at", "") > (cur.updated_at or "")):
            if not report.dry_run:
                store.update_rule(cur.id, text=raw.get("text", ""))
            report.bump(report.updated, "rules")
        else:
            report.bump(report.skipped, "rules")


def _stamp(store: "Store", table: str, row_id: int, raw: dict) -> None:
    """Вернуть импортированной строке исходные метки времени (иначе всё «сегодняшнее»)."""
    created = raw.get("created_at") or raw.get("ts")
    updated = raw.get("updated_at") or created
    cols = {r["name"] for r in store.conn.execute(f"PRAGMA table_info({table})")}
    sets, params = [], []
    if created and "created_at" in cols:
        sets.append("created_at = ?"); params.append(created)
    if updated and "updated_at" in cols:
        sets.append("updated_at = ?"); params.append(updated)
    if sets:
        params.append(row_id)
        store.conn.execute(f"UPDATE {table} SET {', '.join(sets)} WHERE id = ?", params)


def _import_features(store: "Store", features: list[dict], report: ImportReport) -> None:
    existing = {f.key: f for f in store.list_features()}
    for raw in features:
        key = raw.get("key", "")
        cur = existing.get(key)
        if cur is None:
            if not report.dry_run:
                ts = raw.get("created_at") or _now()
                store.conn.execute(
                    "INSERT INTO local_features (workspace_id, key, title, status, priority,"
                    " description, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (store.workspace_id, key, raw.get("title", ""), raw.get("status", "open"),
                     raw.get("priority", ""), raw.get("description", ""), ts,
                     raw.get("updated_at") or ts),
                )
                _bump_feature_seq(store, key)
            report.bump(report.added, "features")
        elif raw.get("updated_at", "") > (cur.updated_at or "") and (
            raw.get("status") != cur.status or raw.get("title") != cur.title
            or raw.get("description") != cur.description or raw.get("priority") != cur.priority
        ):
            if not report.dry_run:
                store.update_feature(cur.id, title=raw.get("title"), status=raw.get("status"),
                                     priority=raw.get("priority"), description=raw.get("description"))
            report.bump(report.updated, "features")
        else:
            report.bump(report.skipped, "features")


def _bump_feature_seq(store: "Store", key: str) -> None:
    """Счётчик ключей фич не должен отстать от импортированных ключей."""
    try:
        number = int(key.rsplit("-", 1)[-1])
    except ValueError:
        return
    settings = store.workspace_settings(store.workspace_id)
    seq = int(settings.get("features.seq") or 0)
    if number > seq:
        store.set_workspace_settings(store.workspace_id, {"features.seq": str(number)})


def _import_notes(store: "Store", notes: list[dict], report: ImportReport) -> None:
    existing = {(n["key"], n["ts"], n["text"]) for n in _all_notes(store)}
    for raw in notes:
        key = (raw.get("key", ""), raw.get("ts", ""), raw.get("text", ""))
        if key in existing:
            report.bump(report.skipped, "notes")
            continue
        if not report.dry_run:
            store.conn.execute(
                "INSERT INTO notes (key, author, text, ts, workspace_id) VALUES (?, ?, ?, ?, ?)",
                (raw.get("key", ""), raw.get("author", "claude"), raw.get("text", ""),
                 raw.get("ts") or _now(), store.workspace_id),
            )
        report.bump(report.added, "notes")


def _import_records(store, job, records, *, legacy: bool, dry_run: bool) -> bool:
    """Journal order is causal: a link must point to an earlier event in this job."""
    known = {r.event_id: r for r in job.records}
    exported = {} if legacy else {r["event_id"]: r for r in _export_records(job.records)}
    # A v1 journal may contain several identical entries in the same second.
    counts = Counter((r.ts, r.kind, r.text, r.status, r.branch, r.commit, r.suite_id)
                     for r in job.records if legacy and r.resolves_id is None and r.supersedes_id is None)
    changed = False
    for rec in records:
        fields = dict(ts=rec.get("ts", ""), kind=rec.get("kind", "note"), text=rec.get("text", ""),
                      status=rec.get("status"), branch=rec.get("branch", ""), commit=rec.get("commit", ""),
                      suite_id=rec.get("suite_id", ""))
        if "resolves_id" in rec or "supersedes_id" in rec:
            raise MemoryError("В памяти недопустимы локальные номера связей")
        if legacy:
            if any(k in rec for k in ("event_id", "resolves_event_id", "supersedes_event_id")):
                raise MemoryError("Связи событий требуют формата памяти 2")
            key = tuple(fields.values())
            if counts[key]:
                counts[key] -= 1
                continue
        else:
            event = rec.get("event_id")
            if not isinstance(event, str) or not event.strip() or not fields["ts"]:
                raise MemoryError("Отсутствует идентификатор или время события")
            resolves, supersedes = rec.get("resolves_event_id"), rec.get("supersedes_event_id")
            if resolves is not None and fields["status"] != "done":
                raise MemoryError("Закрывающее событие должно иметь статус done")
            payload = dict(fields, event_id=event, resolves_event_id=resolves, supersedes_event_id=supersedes)
            if event in exported:
                if exported[event] != payload:
                    raise MemoryError("Конфликт содержимого события журнала")
                continue
            exported[event] = payload
            fields.update(event_id=event, resolves_id=known[resolves].id if resolves is not None else None,
                          supersedes_id=known[supersedes].id if supersedes is not None else None)
        if dry_run:
            return True
        record = store._insert_job_record(job.id, **fields)
        known[record.event_id] = record
        changed = True
    return changed


def _import_jobs(store: "Store", jobs: list[dict], report: ImportReport, *, legacy: bool) -> None:
    existing = {(j.created_at, j.task_key, j.title): j for j in store.list_jobs()}
    features = {f.key: f for f in store.list_features()}
    for raw in jobs:
        key = (raw.get("created_at", ""), raw.get("task_key", ""), raw.get("title", ""))
        cur = existing.get(key)
        if cur is None:
            if report.dry_run:
                report.bump(report.added, "jobs")
                continue
            feature = features.get(raw.get("feature_key") or "")
            job = store._insert_job(raw.get("task_key", ""), raw.get("title", ""),
                                   feature_id=feature.id if feature else None)
            if raw.get("status") and raw["status"] != "active":
                store._set_job_status_locked(job.id, raw["status"])
            for link in raw.get("prs", []) or []:
                store._link_job_pr(job.uid, int(link.get("pr_id", 0)), link.get("project", ""), link.get("repo", ""))
            _import_records(store, job, raw.get("records") or [], legacy=legacy, dry_run=False)
            store.conn.execute(
                "UPDATE jobs SET created_at = ?, updated_at = ? WHERE id = ?",
                (raw.get("created_at") or job.created_at, raw.get("updated_at") or job.updated_at, job.uid),
            )
            report.bump(report.added, "jobs")
            continue
        # работа есть: досыпать недостающие записи и связи, подтянуть статус, если он свежее
        changed = _import_records(store, cur, raw.get("records") or [], legacy=legacy, dry_run=report.dry_run)
        known_prs = {(p.project, p.repo, p.pr_id) for p in cur.prs}
        for link in raw.get("prs", []) or []:
            if (link.get("project", ""), link.get("repo", ""), int(link.get("pr_id", 0))) in known_prs:
                continue
            changed = True
            if not report.dry_run:
                store._link_job_pr(cur.uid, int(link.get("pr_id", 0)), link.get("project", ""), link.get("repo", ""))
        if (cur.status != "done" and raw.get("status") and raw["status"] != cur.status
                and raw.get("updated_at", "") > (cur.updated_at or "")):
            changed = True
            if not report.dry_run:
                store._set_job_status_locked(cur.id, raw["status"], session="")
        report.bump(report.updated if changed else report.skipped, "jobs")


def import_memory(store: "Store", src: Path | None = None, *, dry_run: bool = False) -> ImportReport:
    """Слить память из каталога в БД. Ничего не удаляет; ``dry_run`` — только посчитать."""
    src = Path(src or default_dir())
    current = store.workspace_id
    try:
        index, entries = _load_memory(src)
        with nullcontext() if dry_run else store.memory_import():
            return _merge_memory(store, src, index, entries, dry_run)
    except (KeyError, TypeError, ValueError, OSError, sqlite3.Error) as exc:
        raise MemoryError(f"Не удалось импортировать память ({type(exc).__name__}). Проверьте содержимое каталога.") from exc
    finally:
        store.use_workspace(current)


def _load_memory(src):
    index_file = src / "workspaces.json"
    if not index_file.exists():
        raise MemoryError(f"В {src} нет workspaces.json — это не каталог памяти jwu")
    index = _read_json(index_file, {})
    if (not isinstance(index, dict) or not isinstance(index.get("workspaces"), list)
            or not isinstance(index.get("global_guides", {}), dict)):
        raise MemoryError("Некорректный индекс памяти")
    if int(index.get("format", 0) or 0) > FORMAT_VERSION:
        raise MemoryError("Каталог памяти записан более новой версией jwu — обнови jwu")
    entries = {}
    for meta in index["workspaces"]:
        if not isinstance(meta, dict) or not isinstance(meta.get("settings", {}), dict):
            raise MemoryError("Некорректные настройки в каталоге памяти")
        slug = meta["slug"]
        if not ws_mod._SLUG_RE.fullmatch(slug) or slug in entries:
            raise MemoryError("Некорректный или повторный slug в каталоге памяти")
        folder = src / slug
        entry = {}
        for name in ("rules", "features", "notes", "jobs"):
            rows = _read_json(folder / f"{name}.json", [])
            if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
                raise MemoryError(f"Некорректный раздел памяти: {name}")
            entry[name] = rows
        for job in entry["jobs"]:
            if any(not isinstance(job.get(k, []), list) or any(not isinstance(x, dict) for x in job[k])
                   for k in ("records", "prs") if k in job):
                raise MemoryError("Некорректный журнал или список PR в каталоге памяти")
        policy = folder / "git-policy.toml"
        _check_path(policy)
        entry["policy"] = policy.exists()
        entries[slug] = entry
    return index, entries


def _merge_memory(store, src, index, entries, dry_run):
    from .config import Config, addon_sections

    # Не направлять локальные учётные данные на адрес из чужой копии памяти.
    sections = {"jira", "support", "bitbucket", "github", "jenkins", "telegram", "ssh", *addon_sections()}
    defaults = Config()
    initial = {key: str(getattr(getattr(defaults, section), attr) or "")
               for key, section, attr in ws_mod._SETTING_FIELDS}
    for meta in index["workspaces"]:
        ws = store.get_workspace_by_slug(meta["slug"])
        if ws is None:
            continue
        current = store.workspace_settings(ws.id)
        if (meta.get("provider", ws.provider) != ws.provider
                or meta.get("bitbucket_enabled", ws.bitbucket_enabled) != ws.bitbucket_enabled):
            raise MemoryError("Провайдер контура изменился. Сверьте подключение до импорта.")
        for key, value in meta.get("settings", {}).items():
            section, _, field = key.partition(".")
            if key.startswith(_SKIP_SETTING_PREFIXES) or field.startswith("views."):
                continue
            if (section in sections or field in {"origin", "jira_server_id", "project_id", "base_url",
                                                 "chat_id", "user_id", "homeserver", "source"}):
                if current.get(key, initial.get(key, "")) != value:
                    raise MemoryError("Настройки подключения не совпадают. Сверьте локальные настройки до импорта.")
    report = ImportReport(source=str(src), dry_run=dry_run)
    for meta in index["workspaces"]:
        entry = entries[meta["slug"]]
        if entry["policy"]:
            report.bump(report.skipped, "git_policy")
        wid = _import_workspace_meta(store, meta, report)
        if wid < 0:
            continue  # сухой прогон нового воркспейса: считать его содержимое некуда
        store.use_workspace(wid)
        _import_rules(store, entry["rules"], report)
        _import_features(store, entry["features"], report)
        _import_notes(store, entry["notes"], report)
        _import_jobs(store, entry["jobs"], report, legacy=int(index.get("format") or 0) < 2)
    for key, raw in (index.get("global_guides") or {}).items():
        if not str(key).startswith("guide."):
            continue
        if store.get_meta(key) == raw:
            report.bump(report.skipped, "guides")
            continue
        report.bump(report.updated if store.get_meta(key) else report.added, "guides")
        if not dry_run:
            store.set_meta(key, raw)
    return report


# --------------------------------------------------------------------------- #
# Синк через git
# --------------------------------------------------------------------------- #


def _git(repo: Path, *args: str) -> tuple[int, str]:
    import sys

    try:
        proc = subprocess.run([sys.executable, "-m", "jwu.cli.git_proxy", "-C", str(repo), *args],
                              capture_output=True, text=True, check=False, umask=0o077)
    except FileNotFoundError:
        return 127, "git не найден"
    return proc.returncode, ((proc.stdout + proc.stderr).strip() if proc.returncode
                             else proc.stdout.rstrip("\n"))


def _checked(repo: Path, *args: str) -> str:
    code, out = _git(repo, *args)
    if code:
        raise MemoryError(f"git {args[0]} не удался: {out}")
    return out


_WORKSPACE_FILES = ("rules.json", "features.json", "jobs.json", "notes.json", "git-policy.toml")


def _memory_paths(store: "Store", repo: Path) -> set[str]:
    if _checked(repo, "diff", "--cached", "--name-only", "-z"):
        raise MemoryError("В индексе есть изменения. Освободи индекс перед синхронизацией памяти.")
    # Без --exclude-standard: игнорируемые файлы тоже нельзя перезаписывать.
    dirty = set(_checked(repo, "ls-files", "--modified", "--others", "-z").split("\0"))
    paths = {"workspaces.json"}
    index = repo / "workspaces.json"
    if "workspaces.json" in dirty:
        raise MemoryError("Локальные изменения памяти: workspaces.json")
    if index.is_symlink() or (index.exists() and not index.is_file()):
        raise MemoryError("Небезопасный файл памяти: workspaces.json")
    slugs = {ws.slug for ws in store.list_workspaces(include_archived=True)}
    slugs.update(w["slug"] for w in _read_json(index, {}).get("workspaces", []) or [])
    for slug in slugs:
        if not ws_mod._SLUG_RE.fullmatch(slug) or (repo / slug).is_symlink():
            raise MemoryError(f"Недопустимый каталог памяти: {slug}")
        paths.update(f"{slug}/{name}" for name in _WORKSPACE_FILES)
    for name in paths:
        if name in dirty:
            raise MemoryError(f"Локальные изменения памяти: {name}")
        path = repo / name
        if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink > 1)):
            raise MemoryError(f"Небезопасный файл памяти: {name}")
    return paths


def _push_memory(repo: Path, paths: set[str]) -> bool:
    branch = _checked(repo, "symbolic-ref", "HEAD")
    target = _checked(repo, "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)",
                      branch)
    remote, _, ref = target.partition("\0")
    if not remote or remote == "." or not ref.startswith("refs/heads/"):
        raise MemoryError("Для отправки памяти нужна удалённая upstream-ветка")
    fetch_url = _checked(repo, "remote", "get-url", remote)
    if _checked(repo, "remote", "get-url", "--push", "--all", remote) != fetch_url:
        raise MemoryError("Адрес отправки памяти отличается от адреса pull")
    head = _checked(repo, "rev-parse", "--verify", "HEAD")
    # Проверяем каждый коммит, включая отменённые изменения и обе стороны переименований.
    outgoing = _checked(repo, "log", "--format=", "--name-only", "--no-renames", "-m",
                        "--root", "-z", f"@{{upstream}}..{head}", "--")
    if not outgoing:
        return False
    if set(outgoing.split("\0")) - paths - {""}:
        raise MemoryError("В исходящих коммитах есть посторонние файлы. Отправка отменена.")
    _checked(repo, "push", "--quiet", "--no-follow-tags", "--recurse-submodules=no",
             "--", remote, f"{head}:{ref}")
    return True


def sync_memory(store: "Store", repo: Path | None = None, *, push: bool = False,
                message: str | None = None) -> dict:
    """pull → import → export → commit. Отправка накопленных коммитов только при push=True.

    Порядок важен: сначала забираем чужие изменения и вливаем их в БД, потом выгружаем
    уже объединённую память и коммитим. Так две машины сходятся к одному состоянию без
    ручного разбора конфликтов JSON.
    """
    repo = Path(repo or store.get_meta(MEMORY_REPO_META) or default_dir())
    if not (repo / ".git").exists():
        raise MemoryError(
            f"{repo} — не git-репозиторий. Создай его (git init / git clone приватного репо) "
            f"и укажи: jwu memory sync --repo {repo}"
        )
    result: dict = {"repo": str(repo), "pulled": False, "committed": False, "pushed": False}
    code, out = _git(repo, "remote")
    if code:
        raise MemoryError(f"Не удалось проверить репозиторий памяти: {out}")
    has_remote = bool(out.strip())
    if push and not has_remote:
        raise MemoryError("Для --push нужен удалённый репозиторий памяти.")
    paths = _memory_paths(store, repo)
    if has_remote:
        code, out = _git(repo, "pull", "--rebase", "--no-autostash", "--quiet")
        if code != 0:
            raise MemoryError(f"git pull не удался: {out}")
        result["pulled"] = True
        paths = _memory_paths(store, repo)
    if (repo / "workspaces.json").exists():
        result["import"] = import_memory(store, repo).summary()
    result["export"] = export_memory(store, repo).summary()
    files = sorted(name for name in paths if (repo / name).is_file())
    _checked(repo, "add", "--", *files)
    if _checked(repo, "diff", "--cached", "--name-only", "-z", "--", *files):
        msg = message or f"jwu memory {_now()}"
        code, out = _git(repo, "commit", "-q", "-m", msg, "--only", "--", *files)
        if code != 0:
            raise MemoryError(f"git commit не удался: {out}")
        result["committed"] = True
    if push:
        result["pushed"] = _push_memory(repo, paths)
    store.set_meta(MEMORY_REPO_META, str(repo))
    store.set_meta(LAST_SYNC_META, _now())
    return result
