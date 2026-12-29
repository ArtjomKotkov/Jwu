"""A work inventory and reconciliation after external cleanup. No delete commands."""
from contextlib import ExitStack, nullcontext
import json
from pathlib import Path
import re

from . import cleanup_instructions, jobcleanup as probe, linked_worktree, resource_paths
from .jobspace import JobSpaceError, docker_names


DOCKER_KINDS = {'container', 'network', 'volume', 'image', 'compose'}
PATH_KINDS = {'path', 'report', 'worktree'}


def registration_guard(store, kind):
    if kind not in DOCKER_KINDS:
        return nullcontext()
    from . import compose_purge
    return compose_purge._exclusive(store, registration=True)


def attached_container(row):
    return row["kind"] == "container" and _relation(row) == "attached"


def _relation(row):
    meta = row['meta']
    # Older allocate_ports stored exactly {'name': role}. This is a database
    # reservation, not permission to remove the process listening on the port.
    if (row['kind'] == 'port' and meta.keys() == {'name'}
            and isinstance(meta['name'], str) and meta['name'].strip()):
        return 'owned'
    return meta.get('relation') or 'unclassified'


def _paths(row):
    yield resource_paths.canonical(row["ref"])
    if row["kind"] == "worktree" and row["meta"].get("git_admin"):
        yield resource_paths.canonical(row["meta"]["git_admin"])


def _check_paths(store, row, *, attempt=None):
    paths = list(_paths(row))
    for path in paths:
        resource_paths.check_removing(store.conn, path, exclude_resource=row["id"])
    child = paths[0] if row["kind"] == "path" and row["meta"].get("relation") == "owned" else None
    for peer in store.conn.execute(
        "SELECT kind,ref,meta,job_id,workspace_id FROM job_resources WHERE id!=? AND removed_at='' "
        "AND kind IN ('path','report','worktree') "
        "UNION ALL SELECT 'path',ref,'{}',NULL,NULL FROM job_worktree_reservations "
        "UNION ALL SELECT 'path',ref,'{}',NULL,NULL FROM worktree_removals WHERE attempt IS NOT ? "
        "UNION ALL SELECT 'path',admin,'{}',NULL,NULL FROM worktree_removals WHERE attempt IS NOT ?",
        (row["id"], attempt, attempt),
    ):
        meta = json.loads(peer["meta"] or "{}")
        if not isinstance(meta, dict):
            raise resource_paths.PathConflict("Неоднозначная запись пути")
        other = list(_paths({**peer, "meta": meta}))
        # Only retire the absent child first. The checkout still has to pass
        # its own checks, and every other claim and reservation still counts.
        if (child is not None and peer["kind"] == "worktree" and meta.get("relation") == "owned"
                and len(other) == 2 and other[0] in child.parents
                and peer["workspace_id"] == store.workspace_id and peer["job_id"] == store.job_uid(row["job_id"])
                and not resource_paths.overlaps(other[0], other[1])
                and not resource_paths.overlaps(child, other[0] / ".git")):
            try:
                child.lstat()
            except FileNotFoundError:
                other = other[1:]  # Keep Git admin in the overlap check.
                child = None  # A second covering registration is ambiguous.
        if any(resource_paths.overlaps(a, b) for b in other for a in paths):
            raise resource_paths.PathConflict("Пересечение с другой регистрацией или бронью пути/Git admin")


def _shared(store, job, row):
    kind, ref = row['kind'], row['ref']
    where = 'kind = ? AND ref = ?'
    args = (kind, ref)
    if kind in PATH_KINDS:
        try:
            _check_paths(store, row)
        except (ValueError, OSError):
            return True
        return False
    elif kind == "port":
        where = "kind = ? AND CAST(ref AS INTEGER) = CAST(? AS INTEGER)"
    elif kind in ('container', 'image', 'network'):
        stable = row['meta'].get(kind + '_id', ref.removeprefix("sha256:"))
        if isinstance(stable, str) and probe._FULL_ID.fullmatch(stable):
            where = ("kind = ? AND (ref = ? OR (length(ref) BETWEEN 1 AND 64 "
                     "AND ref NOT GLOB '*[^0-9a-f]*' AND ref = substr(?, 1, length(ref))) "
                     "OR ref = 'sha256:' || ? OR json_extract(CASE WHEN json_valid(meta) THEN meta END,?) = ?)")
            args += (stable, stable, '$.' + kind + '_id', stable)
    return store.conn.execute(
        "SELECT 1 FROM job_resources WHERE id != ? "
        f"AND removed_at = '' AND ({where}) LIMIT 1", (row['id'], *args),
    ).fetchone() is not None


def inventory(store, job, *, caller=""):
    from . import cleanup_proof, job_decision

    rows, missing = cleanup_proof.snapshot(store, job) if job.status == "done" else (store.job_resources(job.id), [])
    items = []
    for row in rows:
        relation = _relation(row)
        shared = _shared(store, job, row)
        # Docker aliases (name vs ID) cannot be compared just by looking at registry strings.
        same_ref = True if shared else None if row['kind'] in DOCKER_KINDS else False
        items.append({**row, 'relation': relation, 'shared': same_ref})
    result = {**docker_names(job), 'job_id': job.id, 'items': items, 'completion': job_decision.completion(store, job)}
    if job.status == "done":
        from . import cleanup_recovery, job_access
        executor = job_access.cleanup_session(store, job)
        result["cleanup_access"] = ("assigned" if job.assigned_key else "restored" if executor else "manual")
        result["cleanup_executor"] = ("mine" if caller and executor == caller else "other" if executor else "unassigned")
        from . import closed_cleanup
        if pending := closed_cleanup.interruptions(store, job):
            result["interrupted"] = pending
        result["orphans"] = cleanup_proof.brief(missing)
        saved = store.meta_items(store.workspace_meta_key(f"cleanup.retained.{job.uid}."))
        if saved:
            result["retained"] = [json.loads(v) for v in saved.values()]
        result["advice"] = cleanup_recovery.advice(store, job, items)
        if result["completion"]["cleanup"] == "paused":
            result["advice"]["order"] = []
            result["advice"]["usage"] = "Уборка остановлена владельцем. Доступна только диагностика."
        if missing:
            allowed = {r["id"] for r in closed_cleanup.candidates(items, missing=missing)}
            result["advice"]["order"] = [rid for rid in result["advice"]["order"] if rid in allowed]
        from .job_transfer import pending_operations
        result["complete"] = not (rows or missing or result.get("interrupted") or pending_operations(store, job, caller))
        result["archive_ready"] = result["complete"] and job_decision.archive_requested(store, job, caller)
    return result


def registration_meta(kind, relation, *, runner=None, ref=""):
    if relation not in ('owned', 'attached'):
        raise JobSpaceError('Принадлежность: owned (свой) или attached (подключённый)')
    data = {'relation': relation}
    if kind == "path" and relation == "owned":
        path = resource_paths.canonical(ref)
        if path.is_dir():
            node = path.lstat()
            data["directory"] = [node.st_dev, node.st_ino, getattr(node, "st_birthtime", 0)]
    if kind in DOCKER_KINDS and relation == 'owned':
        try:
            docker = probe._Docker(runner or probe._run)
        except probe._Keep as exc:
            raise JobSpaceError(str(exc)) from exc
        data['docker'] = [docker.endpoint, docker.daemon, docker.socket]
        if kind == "volume" and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", ref):
            # A reference can be registered before creation. Such a reservation is
            # never proof that a volume created later is safe to delete.
            code, result = docker.runner(docker.cmd("volume", "inspect", "--format", "{{.CreatedAt}}", ref))
            if code == 0 and result.strip() and result.strip() != "<no value>":
                data["volume_created_at"] = result.strip()
                docker.check_daemon()
        if kind in ("container", "network", "image"):
            try:
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@/-]*', ref):
                    raise JobSpaceError("Неоднозначное имя или ID Docker")
                if kind == "container":
                    lines = probe._read(docker.runner, docker.cmd("container", "ls", "--all", "--no-trunc",
                                        "--format", "{{.ID}} {{.Names}}"), "Не удалось сверить имя контейнера")
                    ids = set()
                    for line in lines.splitlines():
                        parts = line.split()
                        if len(parts) != 2 or not probe._FULL_ID.fullmatch(parts[0]):
                            raise JobSpaceError("Неоднозначный список контейнеров Docker")
                        if ref in parts[1].split(",") or (len(ref) >= 12 and parts[0].startswith(ref)):
                            ids.add(parts[0])
                    if len(ids) != 1:
                        raise JobSpaceError("Сначала создайте контейнер и подтвердите его полный ID")
                    identity = ids.pop()
                else:
                    identity = probe._read(docker.runner, docker.cmd(kind, "inspect", "--format", "{{.Id}}", ref),
                                           "Не удалось подтвердить ID объекта Docker").strip().removeprefix("sha256:")
                    if not probe._FULL_ID.fullmatch(identity):
                        raise JobSpaceError("Не удалось подтвердить полный ID объекта Docker")
                docker.check_daemon()
                data[kind + "_id"] = identity
            except probe._Keep as exc:
                raise JobSpaceError(str(exc)) from exc
    return data


def _missing(path, reason):
    try:
        path.lstat()
    except FileNotFoundError:
        return
    raise probe._Keep(reason)


def _absent_path(store, row, runner):
    path = resource_paths.canonical(row['ref'])
    _missing(path, 'Путь ещё существует')
    if row['kind'] != 'worktree':
        return

    meta = row['meta']
    if not all(meta.get(key) for key in ('git_admin', 'git_common', 'git_common_node')):
        raise probe._Keep('В записи нет точного идентификатора рабочей копии Git')
    repo = resource_paths.canonical(meta.get('repo', ''))
    common = resource_paths.canonical(meta['git_common'])
    admin = resource_paths.canonical(meta['git_admin'])
    if admin.parent != common / 'worktrees' or linked_worktree.common_dir(runner, repo) != common:
        raise probe._Keep('Не подтверждён исходный общий каталог Git')
    node = common.lstat()
    if meta['git_common_node'] != [node.st_dev, node.st_ino]:
        raise probe._Keep('Общий каталог Git изменился')
    entries = linked_worktree.entries(runner, repo)
    if entries[0].path != repo or any(entry.path == path for entry in entries):
        raise probe._Keep('Git не подтвердил отсутствие рабочей копии по исходному пути')
    if store.conn.execute(
        "SELECT 1 FROM job_resources WHERE kind = 'worktree' AND id != ? AND removed_at = '' "
        "AND CASE WHEN json_valid(meta) THEN json_extract(meta, '$.git_admin') END = ? LIMIT 1",
        (row['id'], str(admin)),
    ).fetchone():
        raise probe._Keep('Этот идентификатор Git есть в другой действующей записи')
    # Git preserves the admin entry when a worktree moves or takes another branch.
    _missing(admin, 'Рабочая копия всё ещё зарегистрирована в Git')
    _missing(path, 'Путь ещё существует')


def _absent_docker(row, runner, *, verify_host=False):
    kind, ref = row['kind'], row['ref']
    stable = None
    if kind in ('container', 'image', 'network'):
        stable = row['meta'].get(kind + '_id', ref.removeprefix('sha256:'))
        if not isinstance(stable, str) or not probe._FULL_ID.fullmatch(stable):
            raise probe._Keep('В записи нет стабильного полного ID Docker')
    expected = row['meta'].get('docker')
    if not isinstance(expected, list) or len(expected) != 3:
        raise probe._Keep('В записи нет исходного Docker-хоста')
    docker = probe._Docker(runner)
    host = [docker.endpoint, docker.daemon, docker.socket]
    if expected[:2] != host[:2] or (expected != host and not verify_host):
        raise probe._Keep('Текущий Docker-хост не совпадает с записью')
    if kind == 'compose':
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', ref):
            raise probe._Keep('Неоднозначное имя проекта Compose')
        for group in ('container', 'network', 'volume', 'image'):
            args = ['--all'] if group in ('container', 'image') else []
            result = probe._read(runner, docker.cmd(group, 'ls', *args, '--quiet', '--filter',
                                 f'label=com.docker.compose.project={ref}'), 'Не удалось сверить проект Compose')
            if result.strip():
                raise probe._Keep('У проекта Compose ещё есть объекты')
    else:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:@/-]*', ref):
            raise probe._Keep('Неоднозначное имя или ID Docker')
        args = ['--all'] if kind in ('container', 'image') else []
        if kind != 'volume':
            args.append('--no-trunc')
        template = {'container': '{{.ID}} {{.Names}}', 'network': '{{.ID}} {{.Name}}',
                    'image': '{{.ID}} {{.Repository}}:{{.Tag}}', 'volume': '{{.Name}}'}[kind]
        raw = probe._read(runner, docker.cmd(kind, 'ls', *args, '--format', template), 'Нет точного списка Docker')
        for line in raw.splitlines():
            parts = line.split()
            if len(parts) != (1 if kind == 'volume' else 2):
                raise probe._Keep('Неоднозначная строка списка Docker')
            identity = parts[0].removeprefix('sha256:')
            if kind != 'volume':
                if not probe._FULL_ID.fullmatch(identity):
                    raise probe._Keep('Список Docker не подтвердил полный ID объекта')
                if identity == stable:
                    raise probe._Keep('Объект Docker с исходным ID ещё существует')
            aliases = parts[1].split(',') if kind != 'volume' else []
            if kind == 'image':
                def image_name(name):
                    return name.removeprefix('docker.io/').removeprefix('library/')
                aliases = [image_name(name) for name in aliases]
                if any(image_name(ref) in (name, name.rpartition(':')[0]) for name in aliases):
                    raise probe._Keep('Образ Docker ещё существует')
            if ref in parts or ref in aliases or kind != 'volume' and identity.startswith(ref.removeprefix('sha256:')):
                raise probe._Keep('Объект Docker ещё существует')
    docker.check_daemon()
    return host


def _authority(store, job, owner):
    from .job_access import cleanup_session, require_write
    from .job_decision import require_cleanup
    try:
        require_cleanup(store, job)
    except ValueError as exc:
        return str(exc)
    workspace = store.get_workspace(store.workspace_id)
    if not workspace or workspace.archived:
        return "Нужен действующий workspace"
    if owner:
        return ""
    if not job.assigned_key and not cleanup_session(store, job):
        return "По поручению продолжить примите работу через jwu_job_reopen с assign_current=true."
    try:
        require_write(store, job.id, external=True, reconcile_closed=True)
    except ValueError as exc:
        return str(exc)
    return ""


def _registry(store):
    # Sync and telemetry share the WAL. Compare live registrations and their
    # reservations, including overlaps from other workspaces, not unrelated writes.
    return probe._hash([[tuple(row) for row in store.conn.execute(sql)] for sql in (
        "SELECT id,workspace_id,job_id,kind,ref,meta,created_at FROM job_resources WHERE removed_at='' ORDER BY id",
        "SELECT job_id,ref,repo,branch FROM job_worktree_reservations ORDER BY job_id",
        "SELECT ref,admin,attempt FROM worktree_removals ORDER BY ref",
        "SELECT resource_id,attempt,phase FROM job_cleanup_reservations ORDER BY resource_id")])


def _reservation(store, job, row, attempt):
    legacy = store.conn.execute("SELECT * FROM job_cleanup_reservations WHERE resource_id=?",
                                (row["id"],)).fetchone()
    removal = store.conn.execute("SELECT * FROM worktree_removals WHERE ref=?", (row["ref"],)).fetchone()
    if not attempt:
        if probe._reservation(store, row["id"]) or (removal and row["kind"] in PATH_KINDS):
            pending = (legacy or removal)["attempt"]
            raise probe._Keep(f"Незавершённая уборка: нужна отдельная сверка попытки {pending} владельцем")
        return None
    if bool(legacy) == bool(removal):
        raise probe._Keep("Нет единственной брони удаления для этого ресурса")
    if removal:
        if row["kind"] != "worktree" or removal["attempt"] != attempt:
            raise probe._Keep("Не совпадает бронь рабочей копии")
        return dict(removal)
    if (legacy["phase"] != "removing" or legacy["attempt"] != attempt or legacy["job_uid"] != job.uid
            or legacy["workspace_id"] != store.workspace_id or row["kind"] not in ("worktree", "report")):
        raise probe._Keep("Не совпадает бронь уборки")
    entry = json.loads(legacy["entry"])
    if entry["resource"] != row or not isinstance(entry["snapshot"], dict):
        raise probe._Keep("Не совпадает снимок исходной регистрации")
    return {"legacy": True, "snapshot": entry["snapshot"], "attempt": attempt}


def _verify_attempt(store, job, row, reservation, runner):
    from . import jobremoval, jobreports
    if row["kind"] == "report":
        if not row["meta"].get("ready") or row["meta"]["ready"] != reservation["snapshot"]:
            raise probe._Keep("Снимок отчёта изменился")
        jobreports.check_registry(store, row)
        jobreports.check_evidence(job, row, reservation["snapshot"]["records"])
        return {}
    meta = row["meta"]
    saved = reservation.get("snapshot", reservation)
    if (saved["repo"], saved["branch"], saved["admin"]) != (meta["repo"], meta["branch"], meta["git_admin"]):
        raise probe._Keep("Бронь не совпадает с исходной копией Git")
    if resource_paths.overlaps(*_paths(row)):
        raise probe._Keep("Путь Git admin пересекается с рабочей копией")
    jobremoval.check_dependencies(store, job, row)
    if reservation.get("legacy"):
        jobremoval.confirm_paths_absent(row, saved)
    repo = resource_paths.canonical(saved["repo"])
    branch, head = saved["branch"], saved["head"]
    if not branch or not re.fullmatch(r"[0-9a-f]{40}(?:[0-9a-f]{24})?", head):
        raise probe._Keep("Нет точного HEAD исходной ветки")
    ref = f"refs/heads/{branch}"
    if linked_worktree._read(runner, repo, "check-ref-format", "--normalize", ref) != ref:
        raise probe._Keep("Неоднозначное имя исходной ветки")
    if (linked_worktree._read(runner, repo, "rev-parse", "--verify", ref + "^{commit}") != head
            or any("branch " + ref in e.fields for e in linked_worktree.entries(runner, repo))):
        raise probe._Keep("Исходная ветка изменилась или вновь используется")
    return {key: saved[key] for key in ("repo", "admin", "branch", "head")}


def _legacy_identity(row, reservation):
    # The original job cleanup snapshot can predate git_admin in job_resources.
    # Only fill missing fields from that same durable, byte-for-byte matched entry.
    if not reservation or not reservation.get("legacy") or row["kind"] != "worktree":
        return row
    saved = reservation["snapshot"]
    return {**row, "meta": {"git_admin": saved["admin"], "git_common": str(Path(saved["repo"]) / ".git"),
                            "git_common_node": saved["common_node"][:2], **row["meta"]}}


def _check(store, job, row, runner, locks, *, attempt, detach, confirm_owned, verify_host):
    kind, ref = row["kind"], row["ref"]
    relation = _relation(row)
    reservation = _reservation(store, job, row, attempt)
    item = {**probe._identity(row), "relation": relation, "action": "unregister"}
    if detach:
        if relation != "attached":
            raise probe._Keep("Отсоединить можно только подключённый ресурс")
        if kind == "compose":
            from . import compose_purge
            if compose_purge.has_manifest(store, job.id, row["id"]):
                raise probe._Keep("Для проекта с начатым удалением нужна сверка исходных объектов.")
        if kind in PATH_KINDS:
            for path in _paths(row):
                resource_paths.check_removing(store.conn, path)
                for pending in store.conn.execute("SELECT ref,admin FROM worktree_removals"):
                    if any(resource_paths.overlaps(path, resource_paths.canonical(p)) for p in pending):
                        raise probe._Keep("Путь участвует в незавершённом удалении")
        return {**item, "action": "detach"}, None
    if relation != "owned" and not (relation == "unclassified" and confirm_owned):
        raise probe._Keep("Не подтверждено, что ресурс принадлежит работе")
    if confirm_owned:
        item["confirmed_owned"] = True
    if kind in PATH_KINDS:
        row = _legacy_identity(row, reservation)
        _check_paths(store, row, attempt=attempt or None)
        _absent_path(store, row, runner or probe._run)
        if reservation:
            item.update(_verify_attempt(store, job, row, reservation, runner or probe._run))
            item.update(action="finish", attempt=attempt)
    elif _shared(store, job, row):
        raise probe._Keep("Есть другая регистрация того же ресурса")
    elif kind == "port":
        if not re.fullmatch(r'[1-9][0-9]{0,4}', ref) or int(ref) > 65535:
            raise probe._Keep("Неоднозначный номер порта")
        if runner is not None or not probe._docker_unconfigured():
            item["host"] = probe._Docker(runner or probe._run).port(ref)
        locks.enter_context(probe._hold_free_port(ref))
    elif kind in DOCKER_KINDS:
        item["host"] = _absent_docker(row, runner or probe._run, verify_host=verify_host)
        if kind == "compose":
            from . import compose_purge
            manifest = compose_purge.verify_absent(store, job, row, runner or probe._run)
            if manifest is not None:
                item["manifest_digest"] = manifest
        item["original_host"] = row["meta"]["docker"]
        item["docker_id"] = row["meta"].get(kind + "_id", ref)
    else:
        raise probe._Keep("Для этого типа пока нет проверки")
    return item, reservation


def _retire(store, job, row, item, reservation):
    rid = row["id"]
    if row["kind"] in PATH_KINDS and item["action"] != "detach":
        for path in _paths(_legacy_identity(row, reservation)):
            _missing(path, "Путь появился снова")
    if reservation:
        if reservation.get("legacy"):
            deleted = store.conn.execute(
                "DELETE FROM job_cleanup_reservations WHERE resource_id=? AND attempt=? AND phase='removing'",
                (rid, reservation["attempt"]))
        else:
            deleted = store.conn.execute("DELETE FROM worktree_removals WHERE ref=? AND attempt=?",
                                         (row["ref"], reservation["attempt"]))
        if deleted.rowcount != 1:
            raise JobSpaceError("Бронь изменилась")
    retired = store.conn.execute(
        "UPDATE job_resources SET removed_at=datetime('now') WHERE id=? AND job_id=? AND workspace_id=? AND removed_at=''",
        (rid, job.uid, store.workspace_id))
    if retired.rowcount != 1:
        raise JobSpaceError("Регистрация изменилась")
    from . import closed_cleanup
    closed_cleanup._finish(store, f"cleanup.attempt.{job.uid}.{rid}")
    detail = f"; попытка {reservation['attempt']}" if reservation else ""
    if item.get("confirmed_owned"):
        detail += "; владелец разово подтвердил принадлежность"
    store._insert_job_record(job.id, f"Сверка: снята регистрация #{rid} {row['kind']} {row['ref']} "
                             f"({item['relation']}, {item['action']}){detail}",
                             branch=item.get("branch", ""), commit=item.get("head", ""))


def reconcile(store, job_id, ids, *, apply=False, runner=None, preview_token="", owner=False,
              finish_attempt="", detach=False, confirm_owned=False, verify_host=False, consume=None):
    """Read-only proposal, then an atomic conditional registry update. Never remove external objects."""
    if not ids or any(type(rid) is not int or rid < 1 for rid in ids) or len(ids) != len(set(ids)):
        raise JobSpaceError("Укажите точные разные ID ресурсов этой работы")
    special = finish_attempt or detach or confirm_owned or verify_host
    if (special and not owner) or (owner and len(ids) != 1):
        raise JobSpaceError("Специальную сверку одной записи выполняет владелец в отдельном терминале")
    if detach and (finish_attempt or confirm_owned or verify_host):
        raise JobSpaceError("Отсоединение требует отдельного подтверждения")
    before = _registry(store)
    job = probe._job(store, job_id)
    rows = {row["id"]: row for row in store.job_resources(job_id, include_removed=True)}
    if not set(ids) <= rows.keys():
        raise JobSpaceError("Не все ресурсы зарегистрированы за этой работой в указанном контуре")
    denied = _authority(store, job, owner)
    result = {"workspace": store.get_workspace(store.workspace_id).slug, "job_id": job_id,
              "planned": [], "removed": [], "kept": [], "already_removed": []}
    reservations = {}
    with ExitStack() as locks:
        for rid in ids:
            row = rows[rid]
            if row["removed_at"]:
                result["already_removed"].append(probe._identity(row))
                continue
            try:
                item, reservation = _check(store, job, row, runner, locks, attempt=finish_attempt,
                                           detach=detach, confirm_owned=confirm_owned, verify_host=verify_host)
                reservations[rid] = reservation
                result["planned"].append(item)
            except (probe._Keep, OSError, ValueError, KeyError, TypeError, linked_worktree.WorktreeIdentityError) as exc:
                result["kept"].append(probe._kept(row, str(exc)))
        reason = denied or ("" if result["planned"] else "Нет подтверждённых записей для сверки")
        if before != _registry(store):
            reason = "База изменилась во время сверки, повторите превью"
        token = probe._hash(["reconcile-v2", str(store.path), store.workspace_id, result["workspace"],
                             job.uid, job.lifecycle_token, job.status,
                             job.assigned_key, job.assigned_session, job.closing_session, owner, confirm_owned,
                             verify_host, detach, finish_attempt, [rows[rid] for rid in ids], result["planned"],
                             reservations, cleanup_instructions.scope(store, job)]) if not reason else ""
        result.update(can_apply=not reason, reason=reason, preview_token=token)
        if not apply:
            return result
        if reason or not preview_token or preview_token != token:
            raise JobSpaceError(reason or "Нужно исходное точное превью сверки; состав или состояние изменились")
        with store.job_write():
            current = probe._job(store, job_id)
            if (current.uid != job.uid or current.lifecycle_token != job.lifecycle_token
                    or current.status != job.status or _authority(store, current, owner) or before != _registry(store)):
                raise JobSpaceError("Работа, полномочия или реестр изменились во время сверки")
            if consume:
                consume(store)
            try:
                for item in result["planned"]:
                    rid = item["resource_id"]
                    _retire(store, current, rows[rid], item, reservations[rid])
            except (probe._Keep, OSError, ValueError) as exc:
                raise JobSpaceError(str(exc)) from exc
        result.update(removed=result["planned"], planned=[], can_apply=False, preview_token="")
    return result
