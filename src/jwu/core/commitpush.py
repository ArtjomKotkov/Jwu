"""One explicit decision for a job commit and a linked Bitbucket PR fast-forward.

The preview has no persistent Git side effects. The two writes are deliberately
not presented as atomic: a local commit is retained even on a failed push.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import subprocess
import tempfile
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from urllib.parse import urlsplit

from . import gitops as go, gitpolicy as gp, linked_worktree
from .localmerge import _check_hook


@dataclass(frozen=True)
class Request:
    workspace: str
    job_id: int
    path: str
    files: tuple[str, ...]
    message: str
    pr_id: int
    pr_project: str
    pr_repo: str

    @property
    def link(self):
        return self.pr_project, self.pr_repo, self.pr_id


def _require(ok, error):
    if not ok:
        raise go.GitOpError(error)


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _validate(req):
    _require(req.job_id > 0 and req.pr_id > 0 and req.workspace.strip() and
             all(go._rebind_repo_part(s) for s in req.link[:2]), "Нужны точные workspace, работа и ключ PR")
    _require(Path(req.path).is_absolute() and str(Path(req.path).resolve(strict=True)) == req.path,
             "Нужен канонический абсолютный корень копии работы")
    _require(req.message.strip() and '\0' not in req.message and '\r' not in req.message,
             "Нужно непустое сообщение с переносами LF")
    _require(0 < len(req.files) <= 500 and len(set(req.files)) == len(req.files),
             "Нужно от 1 до 500 точных путей без повторов")
    for name in req.files:
        p = Path(name)
        _require(p.parts and not p.is_absolute() and '..' not in p.parts and str(p) == name and name.isprintable()
                 and not (Path(req.path) / p).is_dir(), "Укажи точные относительные пути файлов")
    _require(not any(k in os.environ for k in ('GIT_DIR', 'GIT_COMMON_DIR', 'GIT_INDEX_FILE', 'GIT_WORK_TREE',
             'GIT_OBJECT_DIRECTORY', 'GIT_ALTERNATE_OBJECT_DIRECTORIES', 'GIT_NAMESPACE', 'GIT_CONFIG',
             'GIT_REPLACE_REF_BASE', 'GIT_GRAFT_FILE', 'GIT_SHALLOW_FILE', 'GIT_CONFIG_PARAMETERS')),
             "Внешнее перенаправление состояния Git не поддерживается")


class _Git:
    def __init__(self, root):
        self.root = root

    @staticmethod
    def _run(cmd, data=None, **extra):
        env = dict(os.environ, GIT_NO_REPLACE_OBJECTS='1', GIT_NO_LAZY_FETCH='1',
                   GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0', **extra)
        return subprocess.run(cmd, capture_output=True, input=data, timeout=45, env=env,
                              stdin=subprocess.DEVNULL if data is None else None)

    def runner(self, cmd):
        p = self._run(cmd)
        # Never pass a transport diagnostic containing an authenticated URL to the caller.
        return p.returncode, os.fsdecode(p.stdout).strip() if not p.returncode else ''

    def run(self, *args, **kwargs):
        return self._run(['git', '-C', self.root, '-c', 'core.fsmonitor=false', '-c', 'core.splitIndex=false',
                          '--literal-pathspecs', *args], **kwargs)

    def read(self, *args, **kwargs):
        p = self.run(*args, **kwargs)
        _require(p.returncode == 0, f'Git не подтвердил {args[0]} — проверь состояние копии')
        return p.stdout.decode('utf-8').rstrip('\n')

    def check_options(self):
        # This path requires an exact tree, not a hook-modified or unsigned substitute.
        opts = self._run(['git', '-C', self.root, 'config', '--includes', '--name-only', '--get-regexp',
                        r'^(url\..*\.(insteadof|pushinsteadof)|remote\..*\.(mirror|receivepack|vcs)|'
                        r'core\.(sparsecheckout|splitindex)|extensions\.worktreeconfig|filter\..*\.(process|clean))$'])
        _require((opts.returncode, opts.stdout, opts.stderr) == (1, b'', b''),
                 'Фильтры, перенаправление Git или нестандартная копия: используй раздельный путь')
        sign = self.run('config', '--bool', '--get', 'commit.gpgsign')
        _require((sign.returncode, sign.stdout, sign.stderr) in ((1, b'', b''), (0, b'false\n', b'')),
                 'Для подписанного коммита используй раздельный путь')
        _require(self.read('rev-parse', '--is-shallow-repository') == 'false' and
                 not Path(self.read('rev-parse', '--path-format=absolute', '--git-path', 'info/grafts')).exists(),
                 'Нужна полная история без grafts')
        for hook in ('pre-commit', 'prepare-commit-msg', 'commit-msg', 'post-commit', 'post-index-change',
                     'reference-transaction', 'pre-push'):
            _check_hook(self, hook)


def _policies(ctx, live):
    branch = live['branch']
    checks = [('commit', ctx.branch), ('push', ctx.branch)]
    if branch != ctx.branch:
        checks.append(('push', branch))
    policy = gp.load_existing(ctx.store)
    decisions = [gp.decide(policy, op, remote=ctx.remote, branch=b, where='job',
                           server=live['push_server'] if op == 'push' else ctx.server) for op, b in checks]
    for d in sorted(decisions, key=lambda d: d.level != 'deny'):
        if d.level not in ('allow', 'ask'):
            raise go.Blocked(d.op, d.level, d.rule, f'{d.op} {d.branch}: {d.level}',
                             'Совместная операция недоступна. Не обходи запрет или штатный допуск.')
    return [dict(op=d.op, branch=d.branch, level=d.level, rule=d.rule) for d in decisions]


def _binding(ctx, req):
    store = ctx.store
    ws = store.get_workspace(store.workspace_id)
    _require(ws and ws.slug == req.workspace and ws.provider == 'jira' and ws.prs_enabled and not ws.archived,
             'Нужен тот же активный контур с Bitbucket')
    resource = go._registered_worktree(ctx, req.job_id)
    meta = resource['meta']
    row = store._job_transition_row(req.job_id)
    store._require_job_not_removing(req.job_id, row['id'])
    _require(meta['repo'] in {p.path for p in ws.paths} and
             resource['ref'] == req.path == ctx.root and meta.get('relation') == 'owned'
             and meta['branch'] == ctx.branch and ctx.where == 'job', 'Нет собственной копии на ветке работы')
    identity = linked_worktree.identify(ctx.runner, Path(ctx.root), source=Path(meta['repo']))
    _require(identity.head == ctx.head and identity.branch == ctx.branch and
             all(meta.get(k) == v for k, v in identity.registration_meta().items()), 'Изменилась копия работы')
    _require(go._rebind_pr_link(ctx, req.job_id, req.pr_id, req.pr_project, req.pr_repo) == req.link, 'Связь работы с PR изменилась')
    return [store.workspace_id, str(Path(store.path).resolve()), row['id'], row['lifecycle_token'], resource,
            identity.nodes, ctx.remote, ctx.branch]


def _endpoint(url):
    parsed = urlsplit(url)
    _require(parsed.password is None and not parsed.query and not parsed.fragment and url.isprintable() and
             ((parsed.scheme in ('https', 'ssh') and parsed.hostname) or
              (not parsed.scheme and re.fullmatch(r'[^/@:]+@[^/:]+:[^:]+', url))),
             'Нужен однозначный SSH или HTTPS origin без встроенного пароля')
    return go._repository_endpoint(url)


def _remote(git, url, ref):
    lines = git.read('ls-remote', '--refs', '--', url, ref).splitlines()
    _require(len(lines) == 1 and lines[0].split('\t')[1:] == [ref], 'Не подтверждена существующая ветка PR')
    return lines[0].split('\t')[0]


def _pr_snapshot(raw):
    def ref(data):
        repo = data['repository']
        return (data['id'], data['latestCommit'], repo['project']['key'], repo['slug'], repo.get('id'),
                sorted(u['href'] for u in repo.get('links', {}).get('clone', []) if u.get('href')))
    return _digest([raw['id'], raw['version'], raw['state'], raw.get('open'), raw.get('closed'),
                    raw['author']['user']['name'], ref(raw['fromRef']), ref(raw['toRef'])])


def _live(ctx, git, req, bb):
    raw = bb.pr_raw(*req.link)
    snapshot = _pr_snapshot(raw)
    src, dst = raw['fromRef'], raw['toRef']
    def key(ref):
        return ref['repository']['project']['key'], ref['repository']['slug']
    project, slug = key(src)
    ref = src['id']
    _require(type(raw['version']) is int and raw['version'] >= 0 and
             re.fullmatch('[0-9a-f]{%d}' % len(ctx.head), dst['latestCommit']) and
             raw['id'] == req.pr_id and raw['state'] == 'OPEN' and not raw.get('closed') and
             raw.get('open', True) and key(dst) == req.link[:2] and ref.startswith('refs/heads/') and
             ctx.ok('check-ref-format', ref) and ctx.ok('check-ref-format', dst['id']) and
             dst['id'].startswith('refs/heads/') and (key(src), ref) != (key(dst), dst['id']) and
             all(go._rebind_repo_part(x) for x in key(src)) and f'{project}/{slug}'.lower() == ctx.remote,
             'Не подтверждены открытый PR и его исходная ветка')
    author = raw['author']['user']['name']
    _require(author and bb.is_own_open_pr(*req.link, author), 'Не подтверждено авторство открытого PR')
    urls = [u['href'] for u in src['repository'].get('links', {}).get('clone', []) if u.get('href')]
    trusted = {go._repository_endpoint(u) for u in (urls or bb.clone_urls(project, slug))}
    fetch, push = [git.read('remote', 'get-url', *flags, '--all', 'origin').splitlines()
                   for flags in ((), ('--push',))]
    _require(len(fetch) == len(push) == 1 and all(_endpoint(u) in trusted and gp.remote_slug(u) == ctx.remote
             for u in fetch + push), 'Адрес origin не соответствует исходному репозиторию PR')
    before = _remote(git, push[0], ref)
    # Dashboard pagination and ls-remote may take longer than a PR state change.
    _match(_pr_snapshot(bb.pr_raw(*req.link)), snapshot)
    _require(before == src['latestCommit'] and re.fullmatch('[0-9a-f]{%d}' % len(ctx.head), before),
             'Bitbucket и Git не подтвердили один SHA ветки PR')
    branch = ref.removeprefix('refs/heads/')
    server = urlsplit(bb.base_url)
    _require(server.username is None and not server.query and not server.fragment,
             'Нужен адрес Bitbucket без учётных данных')
    return dict(server=bb.base_url, author=author, version=raw['version'], target=dst['id'], snapshot=snapshot,
                 target_sha=dst['latestCommit'], same_repo=key(src) == key(dst) and
                 src['repository'].get('id') == dst['repository'].get('id'),
                 source_repo=ctx.remote, branch=branch, ref=ref,
                remote_sha=before, destination=f'{ctx.remote}:{ref}', origin_id=_digest([fetch, push]),
                push_server=gp.remote_server(push[0])), push[0]


def _candidate(git, parent, files, tmp, *, preview, ctx):
    env = {'GIT_INDEX_FILE': str(tmp / 'index')}
    if preview:
        objects = git.read('rev-parse', '--path-format=absolute', '--git-path', 'objects')
        (tmp / 'info').mkdir()
        (tmp / 'info/alternates').write_bytes(os.fsencode(objects) + b'\n')
        env['GIT_OBJECT_DIRECTORY'] = str(tmp)
    git.read('read-tree', parent, **env)
    if not preview:
        ctx.require_write()
    git.read('add', '-A', '--', *files, **env)
    if not preview:
        ctx.require_write()
    tree = git.read('write-tree', **env)
    diff = git.read('diff-tree', '-r', '--no-commit-id', '--raw', '--no-abbrev', '--no-renames',
                    '-z', parent, tree, **env).split('\0')
    entries = []
    for line, path in zip(diff[0::2], diff[1::2]):
        old, new, base, blob, status = line[1:].split()
        _require('160000' not in (old, new), 'Подмодули не поддерживаются')
        entries.append(dict(path=path, status=status, old_mode=old, mode=new, old_oid=base, oid=blob))
    _require(sorted(e['path'] for e in entries) == sorted(files), 'Состав дерева не совпадает с выбранными файлами')
    return tree, entries


def _history(git, live, url, head):
    # Walk only the source chain, but prove every edge back to the published
    # tip. FF alone also accepts a source tip reachable via a second parent.
    remote = live['remote_sha']
    span = f'{remote}..{head}'
    rows = git.read('rev-list', '--first-parent', '--parents', '--reverse',
                    '--max-count=101', span).splitlines()
    _require(len(rows) <= 100, 'В исходящей истории более 100 собственных коммитов')
    previous = remote
    base = None
    for row in rows:
        sha, *parents = row.split()
        _require(parents[:1] == [previous], 'Ветка PR не подтверждена по первым родителям')
        if len(parents) > 1:
            target = live['target_sha']
            _require(base is None and live['same_repo'] and parents[1:] == [target],
                     'Допустим только один merge актуальной целевой ветки этого PR')
            _match(_remote(git, url, live['target']), target)
            count = int(git.read('rev-list', '--count', f'{previous}..{target}'))
            _require(count > 0, 'Merge не добавляет историю целевой ветки')
            base = dict(ref=live['target'], sha=target, count=count, merge_sha=sha)
        previous = sha
    _match(previous, head)
    commits = git.read('log', '--first-parent', '--reverse', '--format=%H %s',
                       '--max-count=101', span).splitlines()
    _match([line.split(' ', 1)[0] for line in commits], [row.split()[0] for row in rows])
    return commits, base


def _plan(ctx, git, req, bb):
    git.check_options()
    binding = _binding(ctx, req)
    live, url = _live(ctx, git, req, bb)
    policies = _policies(ctx, live)
    remote = live['remote_sha']
    _require(ctx.ok('merge-base', '--is-ancestor', remote, ctx.head), 'Не доказан fast-forward: синхронизируй отдельно')
    commits, base = _history(git, live, url, ctx.head)
    if base:
        _match(_pr_snapshot(bb.pr_raw(*req.link)), live['snapshot'])
    _, snap = go._rebind_snapshot(ctx, req.job_id, ctx.branch, binding[4])
    _require(sorted(e[0] for e in snap['files']) == sorted(req.files),
             'Укажи все и только изменённые файлы, включая новые и удалённые')
    _require(not any(s[:1] not in (' ', '?') and s[1:2] != ' ' for s in snap['status'].split('\0') if s),
             'Частично подготовленные файлы не поддерживаются')
    with tempfile.TemporaryDirectory(prefix='jwu-preview-') as tmp:
        tree, changes = _candidate(git, ctx.head, req.files, Path(tmp), preview=True, ctx=ctx)
    plan = dict(**asdict(req), repo=ctx.remote, resource_id=binding[4]['id'], work_branch=ctx.branch,
                parent=ctx.head, tree=tree, changes=changes, commits=commits, pr=live, policies=policies,
                merged_target=base, force=False, new_branch=False, fast_forward=True)
    plan['files'] = list(req.files)
    plan['plan_id'] = _digest(['jwu-commit-push-v1', binding, snap, plan])
    return plan, binding, snap, url


def _match(actual, expected):
    _require(actual == expected, 'Снимок, назначение или политика изменились — требуется новый предпросмотр')


def _validate_local(ctx, git, req, binding, plan):
    git.check_options()
    _match(_binding(ctx, req), binding)
    _match(_policies(ctx, plan['pr']), plan['policies'])
    _, snap = go._rebind_snapshot(ctx, req.job_id, ctx.branch, binding[4])
    return snap


def _update_branch(ctx, git, ref, sha):
    # Git also locks HEAD when preparing an update of the checked-out branch.
    # An explicit second symref-verify of HEAD would conflict with that lock.
    cmd = ['git', '-C', ctx.root, 'update-ref', '--no-deref', '-m', 'commit: jwu commit+push', '--stdin']
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          bufsize=0) as p, selectors.DefaultSelector() as signals:
        signals.register(p.stdout, selectors.EVENT_READ)
        try:
            def step(text, expected):
                p.stdin.write(text.encode())
                _require(signals.select(5) and p.stdout.readline() == expected,
                         'Git не подтвердил транзакцию ветки')
            step('start\n', b'start: ok\n')
            step(f'update {ref} {sha} {ctx.head}\nprepare\n', b'prepare: ok\n')
            _match(git.read('symbolic-ref', '--quiet', '--no-recurse', 'HEAD'), ref)
            step('commit\n', b'commit: ok\n')
            p.stdin.close()
            _require(p.wait(timeout=5) == 0, 'Git не подтвердил завершение записи')
        finally:
            if p.poll() is None:
                p.stdin.close()  # EOF aborts an uncommitted transaction
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()


@gp.audited_operation
def _commit(ctx, git, req, plan, binding, snap, bb, result):
    """A private index pins the reviewed bytes. Publish the ref only by compare-and-swap."""
    detail = f"commit+push #{req.job_id} PR {req.pr_id} plan {plan['plan_id']}"
    go.gate(ctx, 'commit', user_approved=True, detail=detail)
    _match(_validate_local(ctx, git, req, binding, plan), snap)
    gd = Path(snap['checkout']['git_dir'])
    with tempfile.TemporaryDirectory(prefix='jwu-commit-') as tmp:
        tree, entries = _candidate(git, ctx.head, req.files, Path(tmp), preview=False, ctx=ctx)
        _match((tree, entries), (plan['tree'], plan['changes']))
        # No implicit cleanup, trailers or merge parents. Refuse hooks/signing, never disable them.
        message = req.message if req.message.endswith('\n') else req.message + '\n'
        ctx.require_write()
        sha = git.read('commit-tree', tree, '-p', ctx.head, '-F', '-', data=message.encode())
        _require(re.fullmatch('[0-9a-f]{%d}' % len(ctx.head), sha), 'Не подтверждён объект коммита')
        index = (Path(tmp) / 'index').read_bytes()
    live, url = _live(ctx, git, req, bb)
    _match(live, plan['pr'])
    _match(_history(git, live, url, ctx.head), (plan['commits'], plan['merged_target']))
    _match(_validate_local(ctx, git, req, binding, plan), snap)
    _match(_pr_snapshot(bb.pr_raw(*req.link)), plan['pr']['snapshot'])
    lock = gd / 'index.lock'
    ctx.require_write()
    with lock.open('xb') as stream:
        owned = os.fstat(stream.fileno())
        try:
            stream.write(index)
            stream.flush()
            os.fsync(stream.fileno())
            with ctx.store.job_write():
                _match(_binding(ctx, req), binding)
                _match(_policies(ctx, plan['pr']), plan['policies'])
                _match(go._rebind_checkout(ctx, ctx.branch, {lock: (owned.st_mode, owned.st_dev, owned.st_ino)}),
                       snap['checkout'])
                _match(go._rebind_origins(ctx), snap['origins'])
                _match(git.read('status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all',
                                '--ignore-submodules=none'), snap['status'])
                scan = go._RebindScan()
                for path, deleted, stamp in snap['files']:
                    _match(go._rebind_file(ctx.root, path, scan, deleted=deleted), stamp)
                ref = f'refs/heads/{ctx.branch}'
                ctx.require_write()
                result.update(candidate_sha=sha, state='commit_unknown')
                try:
                    _update_branch(ctx, git, ref, sha)
                finally:
                    actual = git.read('rev-parse', '--verify', ref)
                    if actual == sha:
                        result.update(committed=True, local_sha=sha, state='committed_not_pushed', index_updated=False)
                    elif actual == ctx.head:
                        result.update(state='not_committed')
                _match(actual, sha)
                _require(os.path.samestat(owned, lock.lstat()), 'Блокировка индекса изменилась')
                os.replace(lock, gd / 'index')
                result['index_updated'] = True
        finally:
            if lock.exists() and os.path.samestat(owned, lock.lstat()):
                lock.unlink()
    go._record(ctx, f"commit+push: локальный коммит {sha}, план {plan['plan_id']}")
    return sha


def _publish(ctx, git, req, plan, binding, url, bb, result):
    live = plan['pr']
    sha = result['local_sha']
    ctx = replace(ctx, head=sha, policy=gp.load_existing(ctx.store))

    def recheck():
        _match(_live(ctx, git, req, bb), (live, url))
        _match(_history(git, live, url, plan['parent']), (plan['commits'], plan['merged_target']))
        clean = _validate_local(ctx, git, req, binding, plan)
        _require(not clean['files'], 'После коммита появились изменения')
        _match(git.read('show', '-s', '--format=%P %T', sha), f"{plan['parent']} {plan['tree']}")
        _require(ctx.ok('merge-base', '--is-ancestor', live['remote_sha'], sha), 'Не подтверждён fast-forward')
        return clean

    recheck()

    def before_send():
        clean = recheck()
        _match(_pr_snapshot(bb.pr_raw(*req.link)), live['snapshot'])
        _match(_binding(ctx, req), binding)
        _match(go._rebind_checkout(ctx, ctx.branch), clean['checkout'])
        _match(go._rebind_origins(ctx), clean['origins'])
        _match(_policies(ctx, live), plan['policies'])
        _match(git.read('remote', 'get-url', '--push', '--all', 'origin'), url)
        _require(not git.read('status', '--porcelain', '--untracked-files=all', '--ignore-submodules=none'),
                 'Рабочая копия изменилась перед отправкой')

    def on_send():
        result.update(state='push_unknown', push_attempted=True)

    try:
        go.push_pr_source(ctx, job_id=req.job_id, source_repo=ctx.remote, branch=live['branch'],
                          clone_urls=[url], dry_run=False, user_approved=True, expected_head=sha,
                          expected_remote_sha=live['remote_sha'], expected_destination=live['destination'],
                          live_sha=live['remote_sha'], before_send=before_send, on_send=on_send)
    except Exception:
        if not result['push_attempted']:
            raise
        # An interrupted reply, including a failed local post-push step, is not proof of failure.
        result['transport_uncertain'] = True
    _require(result['push_attempted'], 'Не подтверждена попытка отправки')
    current = _remote(git, url, live['ref'])
    result['observed_remote_sha'] = current
    if current == sha:
        result.update(ok=True, state='pushed', pushed=True)
    else:
        # The server may still be processing a timed-out request. Even the old tip
        # is not proof of rejection, and a newer tip might already contain ours.
        result['reason'] = 'Сервер не подтвердил точный SHA; не повторяй отправку'
    go._record(ctx, f"commit+push: {result['state']} {sha} → {live['destination']}, проверен {current}")


def execute(store, req: Request, bb, *, dry_run=True, expected_plan='', approval='') -> dict:
    result = dict(ok=False, dry_run=dry_run, committed=False, pushed=False, push_attempted=False,
                  state='not_committed', workspace=req.workspace, job_id=req.job_id)
    try:
        _validate(req)
        _require((dry_run is True and not approval and not expected_plan) or
                 (dry_run is False and approval == 'commit_and_push' and re.fullmatch('[0-9a-f]{64}', expected_plan)),
                 'Нужно отдельное решение «Закоммитить и запушить» по точному совместному превью')
        git = _Git(req.path)
        ctx = go.context(store, req.path, register_policy=False, runner=git.runner)
        plan, binding, snap, url = _plan(ctx, git, req, bb)
        if dry_run:
            return {**result, **plan, 'ok': True, 'state': 'preview'}
        _match(plan['plan_id'], expected_plan)
        result.update(plan_id=expected_plan, destination=plan['pr']['destination'], parent=ctx.head)
        _commit(ctx, git, req, plan, binding, snap, bb, result)
        _publish(ctx, git, req, plan, binding, url, bb, result)
    except go.Blocked as exc:
        result.update(exc.to_dict())
    except go.GitOpError as exc:
        result['reason'] = str(exc)
    except Exception:
        result['reason'] = 'Не удалось подтвердить состояние Git, работы или Bitbucket; не повторяй запись'
    if result.get('index_updated') is False:
        result['reason'] = ('Локальный коммит создан, индекс не обновлён. Не отправляй и не сбрасывай изменения; '
                            'сверь HEAD, git diff --cached и рабочие файлы.')
    if result['state'] in ('commit_unknown', 'push_unknown'):
        result['pushed' if result['push_attempted'] else 'committed'] = None
        result['reason'] = 'Результат не подтверждён. Проверь локальный и удалённый SHA, не повторяй операцию.'
    return result


def run(req: Request, *, dry_run=True, expected_plan='', approval='') -> dict:
    from . import bitbucket, workspaces
    from .config import db_path
    from .maintenance import ensure_db_available
    from .store import Store

    db = db_path()
    ensure_db_available(db)
    with Store(db) as store:
        ws = store.get_workspace_by_slug(req.workspace)
        if not ws or ws.slug != req.workspace or ws.archived or ws.provider != 'jira' or not ws.prs_enabled:
            raise ValueError('Укажи точный slug активного воркспейса с Bitbucket')
        store.use_workspace(ws.id)
        with bitbucket.client_from_config(workspaces.config_for_workspace(store, ws)) as bb:
            return execute(store, req, bb, dry_run=dry_run, expected_plan=expected_plan, approval=approval)
