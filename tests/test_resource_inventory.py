import asyncio
from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess

import pytest
from typer.testing import CliRunner

from jwu import mcp_server as mcp
from jwu.cli import main as cli
from jwu.core import jobcleanup, jobspace, resource_inventory as inv
from jwu.core.store import Store
from tests.test_jobcleanup import Docker


@pytest.fixture
def state(tmp_path, monkeypatch):
    docker = Docker()
    monkeypatch.delenv('DOCKER_HOST', raising=False)
    monkeypatch.delenv('DOCKER_CONTEXT', raising=False)
    monkeypatch.setattr(jobcleanup, '_socket_identity', lambda _: docker.socket)
    monkeypatch.setattr(jobcleanup, '_hold_free_port', lambda _: nullcontext())
    monkeypatch.setattr(jobspace, '_port_free', lambda _: True)
    with Store(tmp_path / 'fixture.sqlite3') as store:
        yield store, store.create_job('FIX-1'), docker


@pytest.mark.parametrize('legacy', [False, True])
@pytest.mark.parametrize('docker_unconfigured,busy,removed', [
    (True, False, True), (True, True, False), (False, False, False),
])
def test_done_job_releases_port_only_when_local_checks_succeed(state, monkeypatch,
                                                             docker_unconfigured, busy, removed, legacy):
    store, job, _ = state
    monkeypatch.setattr(jobcleanup, '_docker_unconfigured', lambda: True)
    if legacy:
        port = 12345
        store.add_job_resource(job.id, 'port', str(port), {'name': 'http'})
    else:
        port = jobspace.allocate_ports(store, job.id, ['http'])['http']
    row, = store.job_resources(job.id)
    store.close_job(job.id, lifecycle_token=job.lifecycle_token)
    checked = []

    def unavailable(_):
        checked.append('docker')
        raise jobcleanup._Keep('Docker не подтверждён')

    @contextmanager
    def hold(ref):
        assert ref == str(port)
        checked.append('socket')
        if busy:
            raise jobcleanup._Keep('Порт занят')
        yield

    monkeypatch.setattr(jobcleanup, '_docker_unconfigured', lambda: docker_unconfigured)
    monkeypatch.setattr(jobcleanup, '_Docker', unavailable)
    monkeypatch.setattr(jobcleanup, '_hold_free_port', hold)
    result = inv.reconcile(store, job.id, [row['id']], apply=True)
    assert checked == (['socket'] if docker_unconfigured else ['docker'])
    assert store.get_job(job.id).status == 'done'
    if removed:
        assert result['removed'][0]['resource_id'] == row['id']
        assert not store.job_resources(job.id)
        retry = inv.reconcile(store, job.id, [row['id']], apply=True)
        assert retry['already_removed'][0]['resource_id'] == row['id']
        assert checked == ['socket']
    else:
        assert not result['removed'] and result['kept'][0]['resource_id'] == row['id']
        assert store.job_resources(job.id) == [row]


def test_done_job_releases_independent_ports_and_absent_path(state, tmp_path):
    store, job, docker = state
    base = tmp_path.resolve()
    missing = jobspace.register_resource(store, job.id, 'path', str(base / 'gone'), relation='owned')
    keep = base / 'draft'
    keep.write_text('not disposable')
    stored = jobspace.register_resource(store, job.id, 'path', str(keep), relation='owned')
    attached = jobspace.register_resource(store, job.id, 'path', str(base / 'attached'), relation='attached')
    legacy = store.add_job_resource(job.id, 'path', str(base / 'legacy'))
    old_port = store.add_job_resource(job.id, 'port', '12345', {'name': 'legacy'})
    unknown_port = store.add_job_resource(job.id, 'port', '12346')
    attached_port = store.add_job_resource(job.id, 'port', '12347', {'name': 'peer', 'relation': 'attached'})
    ports = jobspace.allocate_ports(store, job.id, ['a', 'b', 'c'], runner=docker)
    docker.bind(ports['b'])
    rows = store.job_resources(job.id)
    by_ref = {r['ref']: r['id'] for r in rows}
    busy = by_ref[str(ports['b'])]
    ids = [r['id'] for r in rows]
    good = {missing, old_port, by_ref[str(ports['a'])], by_ref[str(ports['c'])]}
    store.close_job(job.id, lifecycle_token=job.lifecycle_token)
    assert {r['resource_id'] for r in inv.reconcile(store, job.id, ids, runner=docker)['planned']} == good
    assert store.job_resources(job.id) == rows
    result = inv.reconcile(store, job.id, ids, apply=True, runner=docker)
    assert {r['resource_id'] for r in result['removed']} == good
    assert {r['resource_id'] for r in result['kept']} == {busy, stored, attached, legacy, unknown_port, attached_port}
    assert store.get_job(job.id).status == 'done' and keep.read_text() == 'not disposable'
    docker.peers.clear()
    retry = inv.reconcile(store, job.id, ids, apply=True, runner=docker)
    assert [r['resource_id'] for r in retry['removed']] == [busy]
    assert {r['resource_id'] for r in retry['already_removed']} == good


def test_explicit_scope_and_shared_inventory(state, tmp_path):
    store, job, docker = state
    path = str(tmp_path.resolve() / 'missing')
    ours = jobspace.register_resource(store, job.id, 'path', path, relation='owned')
    space = store.create_workspace('other-fixture', name='Other', provider='local')
    with Store(store.path, space.id) as other:
        peer = other.create_job('FIX-2')
        theirs = jobspace.register_resource(other, peer.id, 'path', path, relation='attached')
        assert inv.inventory(store, job)['items'][0]['shared']
        with pytest.raises(jobspace.JobSpaceError, match='Не все ресурсы'):
            inv.reconcile(store, job.id, [ours, theirs], apply=True, runner=docker)
        before = other.job_resources(peer.id)
        result = inv.reconcile(store, job.id, [ours], apply=True, runner=docker)
        assert not result['removed'] and result['kept'][0]['resource_id'] == ours
        assert other.job_resources(peer.id) == before


def test_two_workspaces_do_not_reserve_the_same_local_port(state):
    store, job, docker = state
    space = store.create_workspace('ports-fixture', name='Other ports', provider='local')
    a = jobspace.allocate_ports(store, job.id, ['web'], runner=docker)['web']
    with Store(store.path, space.id) as other:
        peer = other.create_job('FIX-2')
        b = jobspace.allocate_ports(other, peer.id, ['web'], runner=docker)['web']
        assert a != b
        assert jobspace.allocate_ports(other, peer.id, ['web'], runner=docker) == {'web': b}


@pytest.mark.parametrize('legacy', [False, True])
def test_worktree_move_and_branch_change_do_not_prove_absence(state, tmp_path, legacy):
    store, job, _ = state
    root = tmp_path.resolve()
    repo, copy = root / 'repo', root / 'copy'
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-C', str(repo), *args], text=True).strip()

    git('init', '--template=', '-b', 'main')
    git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '--allow-empty', '-m', 'test')
    git('worktree', 'add', '-b', 'fixture-topic', '--', str(copy))
    if legacy:
        rid = store.add_job_resource(job.id, 'worktree', str(copy),
                                     {'repo': str(repo), 'branch': 'fixture-topic', 'relation': 'owned'})
    else:
        rid = jobspace.register_resource(store, job.id, 'worktree', str(copy), relation='owned')
    assert inv.reconcile(store, job.id, [rid], apply=True)['kept']
    moved = root / 'moved'
    copy.rename(moved)
    assert inv.reconcile(store, job.id, [rid], apply=True)['kept']
    moved.rename(copy)
    git('worktree', 'move', '--', str(copy), str(moved))
    subprocess.check_call(['git', '-C', str(moved), 'switch', '-c', 'new-topic'])
    assert inv.reconcile(store, job.id, [rid], apply=True)['kept']
    assert moved.is_dir()
    git('worktree', 'remove', '--', str(moved))
    result = inv.reconcile(store, job.id, [rid], apply=True)
    assert [r['resource_id'] for r in result['kept' if legacy else 'removed']] == [rid]
    assert git('rev-parse', 'refs/heads/fixture-topic') == git('rev-parse', 'HEAD')


def test_mcp_docker_scope_and_cli_reconcile(state, tmp_path, monkeypatch):
    store, job, docker = state
    volumes = {'own', 'neighbor'}

    def fake(cmd):
        if cmd == ['docker', '--host', docker.endpoint, 'volume', 'ls', '--format', '{{.Name}}']:
            return 0, chr(10).join(sorted(volumes))
        return docker(cmd)

    monkeypatch.setattr(jobcleanup, '_run', fake)
    volume = jobspace.register_resource(store, job.id, 'volume', 'own', relation='owned', runner=fake)
    neighbor = jobspace.register_resource(store, job.id, 'volume', 'neighbor', relation='attached', runner=fake)
    legacy = store.add_job_resource(job.id, 'volume', 'unknown-host')
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setattr(mcp, '_job_write_store', lambda workspace: store)
    monkeypatch.setattr(mcp, '_resolve', lambda value: workspace)
    assert not asyncio.run(mcp.jwu_job_reconcile(job.id, workspace.slug, [volume]))['planned']
    volumes.remove('own')  # Simulated external, targeted Docker cleanup.
    preview = asyncio.run(mcp.jwu_job_reconcile(job.id, workspace.slug, [volume, neighbor, legacy]))
    assert [r['resource_id'] for r in preview['planned']] == [volume]
    monkeypatch.setattr(cli, '_store', lambda: Store(store.path, store.workspace_id))
    result = CliRunner().invoke(cli.app, ['--workspace', workspace.slug, 'job', 'reconcile', str(job.id),
                                          '--resource-id', str(volume), '--apply'])
    assert result.exit_code == 0, result.output
    assert [r['id'] for r in store.job_resources(job.id)] == [neighbor, legacy]
    assert volumes == {'neighbor'}


def test_legacy_cleanup_keeps_attached_even_before_apply(state, tmp_path):
    store, job, docker = state
    path = tmp_path.resolve() / 'external-copy'
    rid = store.add_job_resource(job.id, 'worktree', str(path),
                                 {'relation': 'attached', 'repo': str(tmp_path.resolve()), 'branch': 'other'})
    report = jobcleanup.preview(store, job.id, session=jobcleanup.LocalCliSession(''),
                                resource_ids=[rid], after_close=True, runner=docker)
    assert not report['planned'] and 'Подключённый' in report['kept'][0]['reason']
    row, = store.job_resources(job.id)
    with pytest.raises(jobcleanup._Keep, match='Подключённый'):
        jobcleanup._resource_stamp(store, job, row)


def test_compose_registry_keeps_project_if_labelled_image_remains(state):
    store, job, docker = state
    images = ['sha256:' + 'b' * 64]

    def fake(cmd):
        if cmd[:3] == ['docker', '--host', docker.endpoint] and cmd[-2:] == ['--filter', 'label=com.docker.compose.project=example']:
            return 0, chr(10).join(images) if cmd[3] == 'image' else ''
        return docker(cmd)

    rid = jobspace.register_resource(store, job.id, 'compose', 'example', relation='owned', runner=fake)
    assert inv.reconcile(store, job.id, [rid], apply=True, runner=fake)['kept']
    images.clear()
    assert inv.reconcile(store, job.id, [rid], apply=True, runner=fake)['removed']


def test_unknown_docker_aliases_are_not_reported_as_exclusive(state):
    store, job, _ = state
    own = store.add_job_resource(job.id, 'container', 'by-name', {'relation': 'owned'})
    other = store.create_job('FIX-2')
    store.add_job_resource(other.id, 'container', 'a' * 64, {'relation': 'attached'})
    item, = inv.inventory(store, job)['items']
    assert item['id'] == own and item['shared'] is None


def test_allocator_ignores_malformed_history_and_skips_stopped_containers(state):
    store, job, docker = state
    store.add_job_resource(job.id, 'port', 'legacy-invalid', {'name': 'bad'})
    with pytest.raises(jobspace.JobSpaceError, match='номер порта'):
        jobspace.register_resource(store, job.id, 'port', 'not-a-port')
    docker.bind(jobspace.DEFAULT_PORTS_BASE)
    assert jobspace.allocate_ports(store, job.id, ['web'], runner=docker) == {'web': jobspace.DEFAULT_PORTS_BASE + 1}


def test_container_rename_and_removal_require_stable_id_and_original_daemon(state):
    store, job, docker = state
    stable = docker.peer_id

    def fake(cmd):
        if cmd == ['docker', '--host', docker.endpoint, 'container', 'ls', '--all', '--no-trunc',
                   '--format', '{{.ID}} {{.Names}}']:
            return 0, f'{stable} renamed' if docker.peers else ''
        return docker(cmd)

    ids = [jobspace.register_resource(store, job.id, 'container', ref, relation='owned', runner=fake)
           for ref in ('old-name', stable[:12], stable)]
    docker.bind(21000)
    assert {r['resource_id'] for r in inv.reconcile(store, job.id, ids, apply=True, runner=fake)['kept']} == set(ids)
    docker.peers.clear()
    daemon, docker.daemon = docker.daemon, 'other-daemon'
    assert not inv.reconcile(store, job.id, [ids[2]], apply=True, runner=fake)['removed']
    docker.daemon = daemon
    result = inv.reconcile(store, job.id, ids[:2], apply=True, runner=fake)
    assert {r['resource_id'] for r in result['kept']} == set(ids[:2])
    assert inv.reconcile(store, job.id, [ids[2]], apply=True, runner=fake)['removed'][0]['resource_id'] == ids[2]


def test_container_with_matching_cross_job_prefix_stays_registered(state):
    store, job, docker = state
    rid = jobspace.register_resource(store, job.id, 'container', docker.peer_id, relation='owned', runner=docker)
    peer = store.create_job('FIX-2')
    jobspace.register_resource(store, peer.id, 'container', docker.peer_id[:12], relation='attached', runner=docker)
    before = store.job_resources(peer.id)
    assert inv.inventory(store, job)['items'][0]['shared'] is True
    result = inv.reconcile(store, job.id, [rid], apply=True, runner=lambda cmd: pytest.fail(str(cmd)))
    assert [r['resource_id'] for r in result['kept']] == [rid] and not result['removed']
    assert store.job_resources(peer.id) == before


@pytest.mark.parametrize('tool', ['resource', 'ports'])
def test_mcp_resource_writes_require_the_exact_workspace_before_write(state, tmp_path, monkeypatch, tool):
    store, job, docker = state
    ws = store.get_workspace(store.workspace_id)
    opened = []
    monkeypatch.setattr(mcp, '_resolve', lambda workspace: ws)
    monkeypatch.setattr(mcp, '_store_only', lambda workspace: opened.append(workspace) or store)
    monkeypatch.setattr(jobcleanup, '_run', docker)

    def call(workspace, job_id=job.id):
        if tool == 'resource':  # Omitting relation must not bypass scope checks.
            return asyncio.run(mcp.jwu_job_resource(job_id, 'path', str(tmp_path.resolve() / 'new'), workspace=workspace))
        return asyncio.run(mcp.jwu_job_ports(job_id, ['web'], workspace=workspace))

    for wrong in (None, '', ' ', ws.slug + '-other'):
        with pytest.raises(ValueError, match='workspace'):
            call(wrong)
    assert not opened and not store.job_resources(job.id)
    with pytest.raises(ValueError, match='не найдена'):
        call(ws.slug, job.id + 100)
    assert not store.job_resources(job.id)
    assert call(ws.slug)['workspace'] == ws.slug
    assert len(store.job_resources(job.id)) == 1


def test_allocator_rejects_unidentified_docker_without_writing(state):
    store, job, docker = state
    with pytest.raises(jobspace.JobSpaceError, match='контекст Docker'):
        jobspace.allocate_ports(store, job.id, ['web'], runner=lambda cmd: (2, ''))
    docker.daemon = ''
    with pytest.raises(jobspace.JobSpaceError, match='daemon Docker'):
        jobspace.allocate_ports(store, job.id, ['web'], runner=docker)
    assert not store.job_resources(job.id)


def test_allocator_distinguishes_missing_cli_from_configured_docker(state, tmp_path, monkeypatch):
    store, job, _ = state
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PATH', str(tmp_path))
    for key in ('DOCKER_CONFIG', 'DOCKER_TLS', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH'):
        monkeypatch.delenv(key, raising=False)
    sock = tmp_path / 'docker.sock'
    monkeypatch.setattr(jobcleanup, '_docker_socket_paths', lambda: (sock,))
    unavailable = []
    monkeypatch.setattr(jobcleanup, '_run', lambda cmd: (unavailable.append(cmd) or 2, ''))

    assert jobspace.allocate_ports(store, job.id, ['web']) == {'web': jobspace.DEFAULT_PORTS_BASE}
    assert not unavailable
    row, = store.job_resources(job.id)
    assert row['meta']['relation'] == 'owned'

    sock.touch()  # A hint of Docker is not proof that it can be identified.
    with pytest.raises(jobspace.JobSpaceError, match='контекст Docker'):
        jobspace.allocate_ports(store, job.id, ['db'])
    sock.unlink()
    monkeypatch.setenv('DOCKER_CONTEXT', 'configured')
    with pytest.raises(jobspace.JobSpaceError, match='переопределён'):
        jobspace.allocate_ports(store, job.id, ['db'])
    assert store.job_resources(job.id) == [row]


def test_retired_cleanup_has_no_public_entry_point():
    runner = CliRunner()
    assert runner.invoke(cli.app, ['job', 'cleanup', '--help']).exit_code != 0
    assert '--cleanup-preview' not in runner.invoke(cli.app, ['job', 'done', '--help']).output
    assert not hasattr(mcp, 'jwu_job_cleanup')
    assert hasattr(mcp, 'jwu_job_reconcile')
