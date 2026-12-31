import pytest

from jwu.core import gitops as go
from jwu.core import gitpolicy as gp
from tests.test_gitops import repo, sh, store  # noqa: F401 -- shared temporary bare origin


@pytest.fixture
def conflict(store, repo, tmp_path):
    (repo / '.dockerignore').write_text('base\n')
    sh(repo, 'add', '.dockerignore')
    sh(repo, 'commit', '-qm', 'base')
    job = store.create_job('PROJ-1', 'test')
    copy = tmp_path / 'job'
    branch = 'PROJ-1-test'
    sh(repo, 'worktree', 'add', '-qb', branch, str(copy))
    store.add_job_resource(job.id, 'worktree', str(copy), {'repo': str(repo), 'branch': branch})
    (copy / '.dockerignore').write_text('ours\n')
    sh(copy, 'commit', '-qam', 'ours')
    (repo / '.dockerignore').write_text('theirs\n')
    (repo / 'upstream').write_text('auto-merged\n')
    sh(repo, 'add', '.dockerignore', 'upstream')
    sh(repo, 'commit', '-qm', 'upstream')
    sh(repo, 'push', '-q', 'origin', 'develop')
    ctx = go.context(store, str(copy))
    def start(mode='merge', second=False):
        if second:
            (copy / '.dockerignore').write_text('ours again\n')
            sh(copy, 'commit', '-qam', 'second')
            ctx.refresh()
        assert go.sync(ctx, mode=mode)['conflicts'] == ['.dockerignore']
        (copy / '.dockerignore').write_text('resolved\n')
        return ctx, copy, job.id
    return start


@pytest.mark.parametrize("mode", ["merge", "rebase"])
def test_personal_linked_resolution_checks_policy_and_exact_files(store, repo, tmp_path, mode):
    store.add_workspace_path(store.workspace_id, str(repo.resolve()))
    copy = tmp_path.resolve() / "personal"
    sh(repo, "worktree", "add", "-qb", "topic", str(copy))
    for root, value in [(copy, "ours"), (repo, "theirs")]:
        (root / "a.txt").write_text(value)
        sh(root, "commit", "-qam", value)
    sh(repo, "push", "-q", "origin", "develop")
    ctx = go.context(store, str(copy), require_workspace=True)
    assert go.sync(ctx, mode=mode, user_approved=True)["conflicts"] == ["a.txt"]
    (copy / "a.txt").write_text("resolved\n")
    (copy / "draft").write_text("keep")
    ctx = go.context(store, str(copy), require_workspace=True)
    with pytest.raises(go.GitOpError):
        go.sync_continue(ctx, files=["a.txt", "draft"], user_approved=True)
    ctx.policy.rules.insert(0, gp.Rule(name="deny", branch=["topic"], ops={"commit":"deny"}))
    with pytest.raises(go.Blocked):
        go.sync_continue(ctx, files=["a.txt"], user_approved=True)
    assert sh(copy, "ls-files", "-u")
    ctx.policy.rules.pop(0)
    assert go.sync_continue(ctx, files=["a.txt"], user_approved=True)["ok"]
    assert sh(copy, "show", "HEAD:a.txt") == "resolved"
    assert sh(copy, "status", "--short") == "?? draft"


def test_continue_does_not_stage_foreign_untracked_file(conflict):
    ctx, copy, _ = conflict()
    sh(copy, 'add', '--', '.dockerignore')
    (copy / 'foreign').write_text('mine')
    assert go.sync_continue(ctx)['ok']
    assert sh(copy, 'status', '--short') == '?? foreign'


@pytest.mark.parametrize('mode', ['merge', 'rebase'])
def test_accept_exact_conflicts_in_active_job(conflict, mode):
    ctx, copy, job_id = conflict(mode)
    (copy / 'foreign').write_text('private')
    for files, job, yes in [([], job_id, True), (['.'], job_id, True),
                            (['.dockerignore', 'foreign'], job_id, True),
                            (['.dockerignore'], job_id + 1, True), (['.dockerignore'], job_id, False)]:
        with pytest.raises(go.GitOpError):
            go.sync_continue(ctx, files=files, job_id=job, user_approved=yes)
        assert sh(copy, 'ls-files', '-u')
    assert go.sync_continue(ctx, files=['.dockerignore'], job_id=job_id, user_approved=True)['ok']
    assert sh(copy, 'show', 'HEAD:.dockerignore') == 'resolved'
    assert sh(copy, 'show', 'HEAD:upstream') == 'auto-merged'
    assert sh(copy, 'status', '--short') == '?? foreign'


@pytest.mark.parametrize('other,stage', [('new-file', True), ('upstream', True), ('a.txt', False)])
def test_continue_rejects_foreign_changes_before_staging(conflict, other, stage):
    ctx, copy, job = conflict()
    (copy / other).write_text('not part of sync')
    if stage:
        sh(copy, 'add', '--', other)
    before = sh(copy, 'ls-files', '--stage')
    with pytest.raises(go.GitOpError):
        go.sync_continue(ctx, files=['.dockerignore'], job_id=job, user_approved=True)
    assert sh(copy, 'ls-files', '--stage') == before


def test_manually_staged_conflict_does_not_authorize_other_index_changes(conflict):
    ctx, copy, _ = conflict()
    (copy / 'upstream').write_text('not the upstream blob')
    sh(copy, 'add', '--', '.dockerignore', 'upstream')
    with pytest.raises(go.GitOpError):
        go.sync_continue(ctx)
    assert go.status(ctx)['in_progress'] == 'merge'


def test_conflict_markers_are_not_staged(conflict):
    ctx, copy, job = conflict()
    sh(copy, 'checkout', '--conflict=merge', '--', '.dockerignore')
    assert '<<<<<<<' in (copy / '.dockerignore').read_text()
    with pytest.raises(go.GitOpError):
        go.sync_continue(ctx, files=['.dockerignore'], job_id=job, user_approved=True)
    assert sh(copy, 'ls-files', '-u')


def test_manual_resolution_cannot_smuggle_descendants(conflict):
    ctx, copy, _ = conflict()
    sh(copy, 'rm', '-f', '--', '.dockerignore')
    (copy / '.dockerignore').mkdir()
    (copy / '.dockerignore' / 'foreign').write_text('extra')
    sh(copy, 'add', '--', '.dockerignore/foreign')
    with pytest.raises(go.GitOpError):
        go.sync_continue(ctx)
    assert go.status(ctx)['in_progress'] == 'merge'


def test_no_file_list_does_not_bypass_active_job_check(conflict):
    ctx, copy, job = conflict()
    sh(copy, 'add', '--', '.dockerignore')
    ctx.store.set_job_status(job, 'closed')
    with pytest.raises(go.GitOpError, match='активной работы'):
        go.sync_continue(go.context(ctx.store, str(copy)))
    assert go.status(ctx)['in_progress'] == 'merge'


def test_mcp_continue_and_abort_validate_arguments(conflict, monkeypatch):
    import asyncio
    from jwu import mcp_server as mcp

    ctx, copy, job = conflict()
    monkeypatch.setattr(mcp, '_git_call', lambda path, workspace, run: run(ctx))
    monkeypatch.setattr(mcp, '_measure', lambda *args: None)
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_git_sync(action='abort', files=['.dockerignore']))
    with pytest.raises(go.GitOpError):
        asyncio.run(mcp.jwu_git_sync(action='abort', job_id=job + 1))
    result = asyncio.run(mcp.jwu_git_sync(action='continue', files=['.dockerignore'],
                                           user_approved=True))
    assert result['ok'] and sh(copy, 'show', 'HEAD:.dockerignore') == 'resolved'


def test_continue_checks_named_branch_policy_while_rebase_is_detached(conflict):
    ctx, copy, job = conflict('rebase')
    ctx.policy.rules.insert(0, gp.Rule(name='frozen', branch=['PROJ-1-test'], ops={'sync': 'deny'}))
    with pytest.raises(go.Blocked) as denied:
        go.sync_continue(ctx, files=['.dockerignore'], job_id=job, user_approved=True)
    assert denied.value.level == 'deny' and 'frozen' in denied.value.rule
    assert sh(copy, 'ls-files', '-u')


def test_next_rebase_conflict_gets_its_own_index_snapshot(conflict):
    ctx, copy, job = conflict('rebase', second=True)
    args = {'files': ['.dockerignore'], 'job_id': job, 'user_approved': True}
    first = go.sync_continue(ctx, **args)
    assert not first['ok'] and first['conflicts'] == ['.dockerignore']
    (copy / '.dockerignore').write_text('final\n')
    assert go.sync_continue(go.context(ctx.store, str(copy)), **args)['ok']
    assert sh(copy, 'show', 'HEAD:.dockerignore') == 'final'
