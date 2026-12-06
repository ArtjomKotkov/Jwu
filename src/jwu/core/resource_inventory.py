"""A work inventory and reconciliation after external cleanup. No delete commands."""
from contextlib import ExitStack
import re

from . import jobcleanup as probe, linked_worktree, resource_paths
from .jobspace import JobSpaceError, docker_names


DOCKER_KINDS = {'container', 'network', 'volume', 'image', 'compose'}
PATH_KINDS = {'path', 'report', 'worktree'}


def _relation(row):
    meta = row['meta']
    # Older allocate_ports stored exactly {'name': role}. This is a database
    # reservation, not permission to remove the process listening on the port.
    if (row['kind'] == 'port' and meta.keys() == {'name'}
            and isinstance(meta['name'], str) and meta['name'].strip()):
        return 'owned'
    return meta.get('relation') or 'unclassified'


def _shared(store, job, row):
    kind, ref = row['kind'], row['ref']
    where = 'kind = ? AND ref = ?'
    args = (kind, ref)
    if kind in PATH_KINDS:
        where = "kind IN ('path', 'report', 'worktree') AND ref = ?"
        args = (ref,)
    elif kind == 'container' and probe._FULL_ID.fullmatch(ref):
        # An explicitly recorded ID prefix in another job may be this container.
        where = ("kind = ? AND (ref = ? OR (length(ref) BETWEEN 1 AND 63 "
                 "AND ref NOT GLOB '*[^0-9a-f]*' AND ref = substr(?, 1, length(ref))))")
        args += (ref,)
    return store.conn.execute(
        "SELECT 1 FROM job_resources WHERE id != ? AND (job_id != ? OR workspace_id != ?) "
        f"AND removed_at = '' AND ({where}) LIMIT 1", (row['id'], job.uid, store.workspace_id, *args),
    ).fetchone() is not None


def inventory(store, job):
    items = []
    for row in store.job_resources(job.id):
        relation = _relation(row)
        shared = _shared(store, job, row)
        # Docker aliases (name vs ID) cannot be compared just by looking at registry strings.
        same_ref = True if shared else None if row['kind'] in DOCKER_KINDS else False
        items.append({**row, 'relation': relation, 'shared': same_ref})
    return {**docker_names(job), 'job_id': job.id, 'items': items}


def registration_meta(kind, relation, *, runner=None):
    if relation not in ('owned', 'attached'):
        raise JobSpaceError('Принадлежность: owned (свой) или attached (подключённый)')
    data = {'relation': relation}
    if kind in DOCKER_KINDS and relation == 'owned':
        try:
            docker = probe._Docker(runner or probe._run)
        except probe._Keep as exc:
            raise JobSpaceError(str(exc)) from exc
        data['docker'] = [docker.endpoint, docker.daemon, docker.socket]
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


def _absent_docker(row, runner):
    kind, ref = row['kind'], row['ref']
    if kind == 'container' and not probe._FULL_ID.fullmatch(ref):
        raise probe._Keep('В записи нет стабильного полного ID контейнера')
    expected = row['meta'].get('docker')
    if not expected:
        raise probe._Keep('В записи нет исходного Docker-хоста')
    docker = probe._Docker(runner)
    if expected != [docker.endpoint, docker.daemon, docker.socket]:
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
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:/-]*', ref):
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
            if kind == 'container':
                if not probe._FULL_ID.fullmatch(identity):
                    raise probe._Keep('Список Docker не подтвердил полный ID контейнера')
                if identity == ref:
                    raise probe._Keep('Контейнер Docker ещё существует')
                continue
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


def reconcile(store, job_id, ids, *, apply=False, runner=None):
    """Verify exact records; retire only those already absent or a free port reservation."""
    local_probe = runner is None
    runner = runner or probe._run
    if (not ids or any(type(rid) is not int or rid < 1 for rid in ids) or len(ids) != len(set(ids))):
        raise JobSpaceError('Укажите точные разные ID ресурсов этой работы')
    job = probe._job(store, job_id)
    rows = {row['id']: row for row in store.job_resources(job_id, include_removed=True)}
    if not set(ids) <= rows.keys():
        raise JobSpaceError('Не все ресурсы зарегистрированы за этой работой в указанном контуре')
    result = {'workspace': store.get_workspace(store.workspace_id).slug, 'job_id': job_id,
              'planned': [], 'removed': [], 'kept': [], 'already_removed': []}
    for rid in ids:
        row = rows[rid]
        if row['removed_at']:
            result['already_removed'].append(probe._identity(row))
            continue
        try:
            with ExitStack() as locks, store.job_write():
                current = probe._job(store, job_id)
                if current.uid != job.uid or row not in store.job_resources(job_id):
                    raise probe._Keep('Запись ресурса изменилась')
                if _relation(row) != 'owned':
                    raise probe._Keep('Не подтверждено, что ресурс принадлежит работе')
                if _shared(store, job, row):
                    raise probe._Keep('Этот ресурс зарегистрирован за другой работой или в другом контуре')
                if probe._reservation(store, rid):
                    raise probe._Keep('Ресурс уже участвует в уборке')
                kind, ref = row['kind'], row['ref']
                if kind in PATH_KINDS:
                    _absent_path(store, row, runner)
                elif kind == 'port':
                    if not re.fullmatch(r'[1-9][0-9]{0,4}', ref) or not 1 <= int(ref) <= 65535:
                        raise probe._Keep('Неоднозначный номер порта')
                    if store.conn.execute("SELECT 1 FROM job_resources WHERE kind = 'port' AND id != ? "
                                          "AND removed_at = '' AND CAST(ref AS INTEGER) = ?", (rid, int(ref))).fetchone():
                        raise probe._Keep('Этот же порт записан за другим ресурсом')
                    if not (local_probe and probe._docker_unconfigured()):
                        probe._Docker(runner).port(ref)
                    locks.enter_context(probe._hold_free_port(ref))
                elif kind in DOCKER_KINDS:
                    _absent_docker(row, runner)
                else:
                    raise probe._Keep('Для этого типа пока нет проверки')
                if apply:
                    store.conn.execute("UPDATE job_resources SET removed_at = datetime('now') WHERE id = ? AND job_id = ? "
                                       "AND workspace_id = ? AND removed_at = ''", (rid, job.uid, store.workspace_id))
                    store._insert_job_record(job_id, f'Сверка уборки: снята запись #{rid} {kind} {ref}')
            result['removed' if apply else 'planned'].append(probe._identity(row))
        except (probe._Keep, resource_paths.PathConflict, OSError, ValueError) as exc:
            result['kept'].append(probe._kept(row, str(exc)))
    return result
