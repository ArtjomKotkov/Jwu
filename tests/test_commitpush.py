"""No provider traffic or external Git remotes: even a broken guard can only push to a fixture."""
import asyncio
import json
import os
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from jwu import mcp_server
from jwu.cli import main as cli
from jwu.core import bitbucket, commitpush as cp, gitops, gitpolicy, jobspace, gitguard
from jwu.core.store import Store
from tests.test_job_push import git


@pytest.fixture
def case(tmp_path, monkeypatch):
    for k in list(os.environ):
        if k.startswith('GIT_'):
            monkeypatch.delenv(k)
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    remote = tmp_path / 'PROJ' / 'app.git'
    repo = tmp_path / 'repo'
    git('init', '--bare', '-b', 'develop', str(remote), cwd=tmp_path)
    git('clone', str(remote), str(repo), cwd=tmp_path)
    git('config', 'user.name', 'Fixture', cwd=repo)
    git('config', 'user.email', 'user@example.invalid', cwd=repo)
    (repo/'a.txt').write_text('base')
    git('add', '.', cwd=repo)
    git('commit', '-qm', 'base', cwd=repo)
    git('push', 'origin', 'HEAD:develop', 'HEAD:review/one', cwd=repo)
    old = git('rev-parse', 'HEAD', cwd=repo).strip()
    with Store(os.environ['JWU_DB_PATH']) as s:
        ws = s.get_workspace_by_slug('work')
        s.use_workspace(ws.id)
        s.update_workspace(ws.id, provider='jira', bitbucket_enabled=True)
        s.add_workspace_path(ws.id, str(repo))
        jobspace.set_jobs_dir(s, ws.id, str(tmp_path / 'jobs'))
        job = s.create_job('APP-1', 'One decision')
        monkeypatch.setattr(jobspace, 'require_space', lambda *a, **k: None)
        tree = jobspace.add_worktree(s, job, str(repo), branch='job-local', base='develop', user_approved=True)
        wt = Path(tree['ref'])
        s.link_job_pr(job.id, 7, 'PROJ', 'app')
        gitpolicy.ensure(s)
        (wt/'a.txt').write_text('previous')
        git('commit', '-qam', 'not published yet', cwd=wt)
        parent = git('rev-parse', 'HEAD', cwd=wt).strip()
        (wt/'a.txt').write_text('changed')
        (wt/'new file').write_text('new')
        req = cp.Request('work', job.id, str(wt), ('a.txt', 'new file'), 'Subject\n\nBody', 7, 'PROJ', 'app')
        repository = {'project': {'key': 'PROJ'}, 'slug': 'app', 'links': {'clone': [{'href': str(remote)}]}}
        raw = {'id': 7, 'state': 'OPEN', 'version': 2, 'author': {'user': {'name': 'owner'}},
               'fromRef': {'id': 'refs/heads/review/one', 'repository': repository, 'latestCommit': old},
               'toRef': {'id': 'refs/heads/develop', 'repository': repository, 'latestCommit': old}}
        bb = bitbucket.BitbucketClient('https://bitbucket.test', 'test')
        def read(path, params=None):
            if path == '/dashboard/pull-requests':
                assert params['role'] == 'AUTHOR' and params['state'] == 'OPEN'
                return {'values': [raw]}
            assert path == '/projects/PROJ/repos/app/pull-requests/7'
            return raw
        monkeypatch.setattr(bb, '_get', read)
        monkeypatch.setattr(bitbucket, 'client_from_config', lambda cfg: bb)
        # A real server must advertise SSH/HTTPS. Only this exact test path is trusted here.
        endpoint = cp._endpoint
        monkeypatch.setattr(cp, '_endpoint', lambda url: (url,) if url == str(remote) else endpoint(url))
        yield SimpleNamespace(s=s, req=req, wt=wt, bb=bb, raw=raw, remote=remote, old=old, parent=parent,
                              local=lambda: git('rev-parse', 'HEAD', cwd=wt).strip(),
                              tip=lambda: git('rev-parse', 'review/one', cwd=remote).strip())
        bb.close()


def preview(c):
    plan = cp.execute(c.s, c.req, c.bb)
    assert plan['ok'], plan.get('reason')
    return plan


def apply(c, plan, **change):
    return cp.execute(c.s, replace(c.req, **change), c.bb, dry_run=False,
                      expected_plan=plan['plan_id'], approval='commit_and_push')


def test_policy_on_push_server_blocks_before_commit(case, monkeypatch):
    monkeypatch.setattr(gitpolicy, "remote_server", lambda url: "git.example.test")
    gitpolicy.save(case.s, gitpolicy.from_toml("""
        [git]
        default = "allow"
        [[git.rule]]
        server = "git.example.test"
        branch = "review/one"
        push = "deny"
    """))
    result = cp.execute(case.s, case.req, case.bb)
    assert result["blocked"] == "deny" and not result["push_attempted"]
    assert case.local() == case.parent and case.tip() == case.old


def test_preview_and_apply(case):
    c = case
    index = Path(git('rev-parse', '--absolute-git-dir', cwd=c.wt).strip())/'index'
    original = index.read_bytes()
    plan = preview(c)
    assert plan['parent'] == c.parent and c.parent in plan['commits'][0]
    assert plan['pr']['remote_sha'] == c.old and plan['message'] == c.req.message
    assert plan['work_branch'] == 'job-local' and plan['pr']['branch'] == 'review/one'
    assert not plan['force'] and not plan['new_branch']
    assert c.local() == c.parent and c.tip() == c.old and original == index.read_bytes()
    result = apply(c, plan)
    assert result['ok'] and result['state'] == 'pushed', result.get('reason')
    assert c.local() == c.tip() == result['local_sha'] == result['observed_remote_sha']
    assert git('show', '-s', '--format=%P %T', 'HEAD', cwd=c.wt).strip() == c.parent+' '+plan['tree']
    assert git('show', '-s', '--format=%B', 'HEAD', cwd=c.wt).rstrip() == c.req.message
    assert not git('status', '--porcelain', cwd=c.wt)
    assert git('rev-parse', 'develop', cwd=c.remote).strip() == c.old
    assert not git('branch', '--list', 'job-local', cwd=c.remote)
    assert not apply(c, plan)['ok']


def _chain(c, parent, count, label):
    tree = git('rev-parse', f'{parent}^{{tree}}', cwd=c.wt).strip()
    for i in range(count):
        parent = git('commit-tree', tree, '-p', parent, '-m', f'{label} {i}', cwd=c.wt).strip()
    return parent


def _merge(c, *parents):
    tree = git('rev-parse', 'HEAD^{tree}', cwd=c.wt).strip()
    args = [arg for parent in parents for arg in ('-p', parent)]
    sha = git('commit-tree', tree, *args, '-m', 'merge', cwd=c.wt).strip()
    git('update-ref', 'HEAD', sha, cwd=c.wt)
    return sha


def _target(c, count=1):
    target = _chain(c, c.old, count, 'target')
    git('push', 'origin', f'{target}:refs/heads/develop', cwd=c.wt)
    c.raw['toRef']['latestCommit'] = target
    return target


def test_large_target_merge_preview_and_push(case):
    c = case
    target = _target(c, 105)
    merge = _merge(c, c.parent, target)
    plan = preview(c)
    assert plan['commits'] == [f'{c.parent} not published yet', f'{merge} merge']
    assert plan['merged_target'] == dict(ref='refs/heads/develop', sha=target, count=105, merge_sha=merge)
    assert apply(c, plan)['ok']
    assert c.tip() == c.local()
    assert git('rev-parse', 'develop', cwd=c.remote).strip() == target


@pytest.mark.parametrize('kind', ['foreign', 'octopus', 'reversed', 'over_limit', 'fork', 'side_only'])
def test_untrusted_merge_or_long_source_rejected(case, kind):
    c = case
    target = _target(c)
    other = _chain(c, c.old, 1, 'other')
    parents = [c.parent, target]
    if kind == 'foreign':
        parents[1] = other
    elif kind == 'octopus':
        parents.append(other)
    elif kind == 'reversed':
        parents.reverse()
    elif kind == 'over_limit':
        parents[0] = _chain(c, c.parent, 99, 'own')
    elif kind == 'side_only':
        # The published source is reachable only through the target side.
        parents[0] = git('commit-tree', 'HEAD^{tree}', '-m', 'unrelated', cwd=c.wt).strip()
    else:
        repo = c.raw['toRef']['repository']
        c.raw['toRef']['repository'] = dict(repo, id=42)
    head = _merge(c, *parents)
    result = cp.execute(c.s, c.req, c.bb)
    assert not result['ok'] and not result['push_attempted']
    assert c.local() == head and c.tip() == c.old


@pytest.mark.parametrize('after_commit', [False, True])
def test_target_moves_with_stale_bitbucket(case, monkeypatch, after_commit):
    c = case
    target = _target(c)
    head = _merge(c, c.parent, target)
    plan = preview(c)
    moved = _chain(c, target, 1, 'later')
    name = '_publish' if after_commit else '_commit'
    original = getattr(cp, name)

    def drift(*args, **kwargs):
        git('push', 'origin', f'{moved}:refs/heads/develop', cwd=c.wt)
        return original(*args, **kwargs)

    monkeypatch.setattr(cp, name, drift)
    result = apply(c, plan)
    assert not result['ok'] and not result['push_attempted'] and c.tip() == c.old
    assert result['committed'] is after_commit
    assert c.local() == (result['local_sha'] if after_commit else head)


def test_approval_is_distinct_and_snapshot_is_exact(case):
    c = case
    plan = preview(c)
    kwargs = dict(dry_run=False, expected_plan=plan['plan_id'])
    for token in ('', 'commit', 'push', 'yes', 'true'):
        assert not cp.execute(c.s, c.req, c.bb, approval=token, **kwargs)['ok']
    assert not apply(c, plan, message='different')['ok']
    assert not apply(c, plan, files=('a.txt',))['ok']
    assert not apply(c, plan, path=str(c.wt.parent))['ok']
    assert not apply(c, plan, pr_repo='other')['ok']
    (c.wt/'a.txt').write_text('drifted')
    assert not apply(c, plan)['ok']
    assert c.local() == c.parent and c.tip() == c.old
    assert not git('diff', '--cached', cwd=c.wt)


def test_refuse_foreign_closed_or_changed_pr(case, monkeypatch):
    c = case
    plan = preview(c)
    with monkeypatch.context() as p:
        p.setattr(c.bb, 'is_own_open_pr', lambda *a: False)
        assert not apply(c, plan)['ok']
    for ref, field, value in [(c.raw, 'state', 'MERGED'), (c.raw, 'version', 3),
                               (c.raw['fromRef'], 'id', 'refs/heads/other'),
                               (c.raw['fromRef'], 'latestCommit', c.parent),
                               (c.raw['toRef'], 'latestCommit', c.parent)]:
        with monkeypatch.context() as p:
            p.setitem(ref, field, value)
            assert not apply(c, plan)['ok']
    assert c.local() == c.parent and c.tip() == c.old


def restrict(c, op, branch, level):
    pol = gitpolicy.load(c.s)
    pol.rules.insert(0, gitpolicy.Rule(name='restricted', branch=[branch], ops={op: level}))
    gitpolicy.save(c.s, pol)


def test_policy_denies_both_branches_and_no_grant_is_spent(case):
    c = case
    plan = preview(c)
    for op, branch, level in [('push', 'review/one', 'grant'), ('push', 'job-local', 'deny'),
                              ('commit', 'job-local', 'deny')]:
        restrict(c, op, branch, level)
        result = apply(c, plan)
        assert result['blocked'] == level and not result['committed']
    assert not gitpolicy.pending_grants(c.s)
    assert c.local() == c.parent and c.tip() == c.old


def test_mutation_at_gate_prevents_commit(case, monkeypatch):
    c = case
    plan = preview(c)
    gate = gitops.gate
    def drift(*args, **kw):
        decision = gate(*args, **kw)
        (c.wt/'new file').write_text('changed while waiting')
        return decision
    monkeypatch.setattr(gitops, 'gate', drift)
    result = apply(c, plan)
    assert not result['ok'] and not result['committed'] and not result['push_attempted']
    assert c.local() == c.parent and c.tip() == c.old
    assert not git('diff', '--cached', cwd=c.wt)


@pytest.mark.parametrize('change', ['policy', 'pr', 'file', 'ref'])
def test_after_commit_drift_returns_sha_and_no_push(case, monkeypatch, change):
    c = case
    plan = preview(c)
    original = cp._publish
    def drift(*args, **kwargs):
        if change == 'pr':
            c.raw['state'] = 'DECLINED'
        elif change == 'policy':
            restrict(c, 'push', 'review/one', 'deny')
        elif change == 'file':
            (c.wt/'new file').write_text('later')
        else:
            git('push', 'origin', f'{c.parent}:refs/heads/review/one', cwd=c.wt)
        return original(*args, **kwargs)
    monkeypatch.setattr(cp, '_publish', drift)
    result = apply(c, plan)
    assert result['committed'] and not result['push_attempted'] and result['state'] == 'committed_not_pushed'
    assert result['local_sha'] == c.local() != c.parent
    assert c.tip() == (c.parent if change == 'ref' else c.old)


@pytest.mark.parametrize('outcome', ['delivered', 'delayed', 'unknown'])
def test_transport_outcome_checked_once(case, monkeypatch, outcome):
    c = case
    plan = preview(c)
    sends = []
    runner = cp._Git.runner
    def interrupt(self, cmd):
        if cmd[3] == 'push':
            sends.append(cmd)
            if outcome == 'delivered':
                assert runner(self, cmd)[0] == 0
            raise TimeoutError('transport interrupted')
        return runner(self, cmd)
    remote = cp._remote
    def probe(*args):
        if outcome == 'unknown' and sends:
            raise TimeoutError()
        return remote(*args)
    monkeypatch.setattr(cp._Git, 'runner', interrupt)
    monkeypatch.setattr(cp, '_remote', probe)
    result = apply(c, plan)
    assert len(sends) == 1 and result['local_sha'] == c.local()
    assert result['pushed'] is (True if outcome == 'delivered' else None)
    assert result['state'] == ('pushed' if outcome == 'delivered' else 'push_unknown')
    assert c.tip() == (c.local() if outcome == 'delivered' else c.old)
    if outcome == 'delayed':
        assert result['observed_remote_sha'] == c.old
        # Simulate the server completing its in-flight update after the response was lost.
        git('fetch', '--quiet', str(c.wt), 'HEAD:refs/heads/review/one', cwd=c.remote)
        assert c.tip() == result['local_sha'] and len(sends) == 1


@pytest.mark.parametrize('after_commit', [False, True])
def test_pr_closes_during_last_remote_read(case, monkeypatch, after_commit):
    c = case
    plan = preview(c)
    remote = cp._remote
    reads = []
    def close(*args):
        old = remote(*args)
        reads.append(old)
        if len(reads) == (4 if after_commit else 2):
            c.raw['state'] = 'DECLINED'
        return old
    monkeypatch.setattr(cp, '_remote', close)
    result = apply(c, plan)
    assert c.raw['state'] == 'DECLINED'
    assert not result['ok'] and not result['push_attempted'] and c.tip() == c.old
    assert result['committed'] is after_commit
    assert c.local() == (result['local_sha'] if after_commit else c.parent)


def test_index_failure_preserves_sha_and_files(case, monkeypatch):
    c = case
    plan = preview(c)
    original = os.replace
    def fail(src, dst, *args, **kwargs):
        if Path(src).name == 'index.lock':
            raise OSError('fixture failure')
        return original(src, dst, *args, **kwargs)
    monkeypatch.setattr(cp.os, 'replace', fail)
    result = apply(c, plan)
    assert result['state'] == 'committed_not_pushed' and not result['index_updated']
    assert result['local_sha'] == c.local() != c.parent and c.tip() == c.old
    assert not result['push_attempted'] and 'индекс' in result['reason']
    assert (c.wt/'a.txt').read_text() == 'changed' and git('diff', '--cached', cwd=c.wt)


def test_cli_and_mcp_contract(case, monkeypatch):
    c = case
    monkeypatch.setattr(cli, '_WORKSPACE_ARG', None)
    args = ['-W', 'work', 'git', 'commit-push', '--job-id', str(c.req.job_id), '--path', str(c.wt),
            '--file', 'a.txt', '--file', 'new file', '--message', c.req.message,
            '--pr-id', '7', '--pr-project', 'PROJ', '--pr-repo', 'app']
    run = CliRunner().invoke(cli.app, args)
    assert run.exit_code == 0, run.output
    plan = json.loads(run.output)
    assert plan['ok'] and plan['state'] == 'preview'
    assert CliRunner().invoke(cli.app, args + ['--apply', '--expected-plan', plan['plan_id']]).exit_code != 0
    assert not gitguard.check('git push origin HEAD', str(c.wt), c.s).allow
    assert not gitguard.check('jwu -W work git commit-push --apply', str(c.wt), c.s).allow
    req = {**asdict(c.req), 'files': list(c.req.files)}
    result = asyncio.run(mcp_server.jwu_git_commit_push(**req))
    assert result['plan_id'] == plan['plan_id']
    res = asyncio.run(mcp_server.jwu_git_commit_push(**req, approval='commit_and_push',
                      dry_run=False, expected_plan=result['plan_id']))
    assert res['ok'] and c.tip() == res['local_sha'] == c.local(), res


@pytest.mark.parametrize('change', ['file', 'job', 'origin'])
def test_drift_on_final_bitbucket_request_before_commit(case, monkeypatch, change):
    c = case
    plan = preview(c)
    original = c.bb.pr_raw
    seen = []
    def read(*args):
        raw = original(*args)
        seen.append(1)
        if len(seen) == 5:
            if change == 'file':
                (c.wt/'later').write_text('a new unreviewed file')
            elif change == 'job':
                c.s.set_job_status(c.req.job_id, 'paused')
            else:
                git('remote', 'set-url', '--push', 'origin', str(c.wt.parent/'another.git'), cwd=c.wt)
        return raw
    monkeypatch.setattr(c.bb, 'pr_raw', read)
    result = apply(c, plan)
    assert len(seen) == 5 and not result['committed'] and not result['push_attempted']
    assert c.local() == c.parent and c.tip() == c.old and not git('diff', '--cached', cwd=c.wt)
