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


def _owner_apply(store, job, rid, **kwargs):
    plan = inv.reconcile(store, job.id, [rid], owner=True, **kwargs)
    assert plan['can_apply'], plan
    return inv.reconcile(store, job.id, [rid], owner=True, apply=True,
                         preview_token=plan['preview_token'], **kwargs)


def test_cleanup_notes_and_role_invalidate_preview(state, tmp_path):
    from jwu.core import cleanup_instructions, chat_roles
    store, job, _ = state
    rid = jobspace.register_resource(store, job.id, "path", str(tmp_path.resolve()/"gone"), relation="owned")
    def old_token_fails(change):
        plan = inv.reconcile(store, job.id, [rid], owner=True)
        assert plan["can_apply"]
        change()
        with pytest.raises(jobspace.JobSpaceError):
            inv.reconcile(store, job.id, [rid], apply=True, owner=True, preview_token=plan["preview_token"])
        assert store.job_resources(job.id)
    old_token_fails(lambda: cleanup_instructions.update(store, "keep", "", dashboard_admin=True))
    old_token_fails(lambda: chat_roles.save(store, None, dict(id="ses_demo",directory="/demo",version="",confirmed=True)))


def test_plan_binds_eligibility_generation_and_authority(state, tmp_path):
    from jwu.core.job_access import actor

    store, _, _ = state
    with store.job_write():
        job = store.create_assigned_job("plan", "fixture", "plan")
    paths = [tmp_path.resolve() / name for name in ("gone", "now-present")]
    paths[1].touch()
    ids = [jobspace.register_resource(store, job.id, "path", str(p), relation="owned", session="fixture")
           for p in paths]
    with actor("other", job.lifecycle_token):
        refused = inv.reconcile(store, job.id, ids)
        assert not refused["can_apply"] and refused["reason"] and not refused["preview_token"]
    with actor("fixture", job.lifecycle_token):
        plan = inv.reconcile(store, job.id, ids)
        assert [p["resource_id"] for p in plan["planned"]] == ids[:1]
        with pytest.raises(jobspace.JobSpaceError):
            inv.reconcile(store, job.id, ids, apply=True)
        paths[1].unlink()
        with pytest.raises(jobspace.JobSpaceError):
            inv.reconcile(store, job.id, ids, apply=True, preview_token=plan["preview_token"])
        plan = inv.reconcile(store, job.id, ids)
    store.close_job(job.id, session="fixture", lifecycle_token=job.lifecycle_token)
    closed = store.get_job(job.id)
    with actor("fixture", closed.lifecycle_token):
        with pytest.raises(jobspace.JobSpaceError):
            inv.reconcile(store, job.id, ids, apply=True, preview_token=plan["preview_token"])
    with actor("other", closed.lifecycle_token):
        assert not inv.reconcile(store, job.id, ids)["can_apply"]
    assert len(store.job_resources(job.id)) == 2
    _owner_apply(store, job, ids[0])
    current = store.get_job(job.id)
    assert current.status == "done" and current.closing_session == closed.closing_session == "fixture"
    assert len(store.job_resources(job.id)) == 1


def test_mcp_preview_and_apply_require_same_executor(state, tmp_path, monkeypatch):
    store, _, _ = state
    with store.job_write():
        job = store.create_assigned_job("mcp-plan", "fixture", "plan")
    rid = jobspace.register_resource(store, job.id, "path", str(tmp_path.resolve() / "missing"),
                                     relation="owned", session="fixture")
    monkeypatch.setenv("JWU_DB_PATH", store.path)
    monkeypatch.setattr(mcp, "_executor_session", lambda: "fixture")
    args = dict(workspace=store.get_workspace(store.workspace_id).slug, job_id=job.id, resource_ids=[rid])
    assert not asyncio.run(mcp.jwu_job_reconcile_preview(**args))["can_apply"]
    args["lifecycle_token"] = job.lifecycle_token
    preview = asyncio.run(mcp.jwu_job_reconcile_preview(**args))
    assert preview["can_apply"], preview
    args.update(preview_token=preview["preview_token"], dry_run=False)
    monkeypatch.setattr(mcp, "_executor_session", lambda: "another")
    with pytest.raises(ValueError):
        asyncio.run(mcp.jwu_job_reconcile(**args))
    assert store.job_resources(job.id)
    monkeypatch.setattr(mcp, "_executor_session", lambda: "fixture")
    assert asyncio.run(mcp.jwu_job_reconcile(**args))["removed"] == preview["planned"]


def test_owner_detach_and_path_overlap(state, tmp_path):
    store, job, _ = state
    parent = tmp_path.resolve() / "gone"
    other = store.create_job("FIX-2")
    rid = jobspace.register_resource(store, job.id, "path", str(parent), relation="owned")
    attached = jobspace.register_resource(store, other.id, "path", str(parent / "nested"), relation="attached")
    assert inv.inventory(store, job)["items"][0]["shared"]
    assert not inv.reconcile(store, job.id, [rid], owner=True)["can_apply"]
    assert not inv.reconcile(store, other.id, [attached], owner=True)["can_apply"]
    parent.mkdir()
    (parent / "nested").touch()
    detached = _owner_apply(store, other, attached, detach=True)
    assert detached["removed"][0]["action"] == "detach" and (parent / "nested").is_file()
    assert store.job_resources(job.id)


def test_background_telemetry_does_not_block_reconciliation(state, tmp_path, monkeypatch):
    store, job, _ = state
    path = tmp_path.resolve() / "gone"
    rid = jobspace.register_resource(store, job.id, "path", str(path), relation="owned")
    plan = inv.reconcile(store, job.id, [rid], owner=True)
    check = inv._absent_path
    with Store(store.path) as peer:
        def log(*args):
            check(*args)
            peer.set_meta("unrelated:measurement", "ok")
        monkeypatch.setattr(inv, "_absent_path", log)
        applied = inv.reconcile(store, job.id, [rid], owner=True, apply=True, preview_token=plan["preview_token"])
    assert [i["resource_id"] for i in applied["removed"]] == [rid]


def test_registry_race_during_apply_does_not_hold_writer(state, tmp_path, monkeypatch):
    store, job, _ = state
    path = tmp_path.resolve() / "gone"
    rid = jobspace.register_resource(store, job.id, "path", str(path), relation="owned")
    plan = inv.reconcile(store, job.id, [rid], owner=True)
    check = inv._absent_path
    with Store(store.path) as peer:
        peer.conn.execute("PRAGMA busy_timeout = 0")

        def racing(*args):
            check(*args)
            assert not store.conn.in_transaction
            peer.add_job_resource(job.id, "path", str(path / "new"))

        monkeypatch.setattr(inv, "_absent_path", racing)
        with pytest.raises(jobspace.JobSpaceError, match="изменилась"):
            inv.reconcile(store, job.id, [rid], apply=True, owner=True, preview_token=plan["preview_token"])
    assert len(store.job_resources(job.id)) == 2


def test_docker_image_retag_and_socket_change(state):
    store, job, docker = state
    image = "sha256:" + "b" * 64
    listing = f"{image} example:other"

    def fake(cmd):
        if cmd[3:5] == ["image", "inspect"]:
            return 0, image
        if cmd[3:5] == ["image", "ls"]:
            return 0, listing
        return docker(cmd)

    rid = jobspace.register_resource(store, job.id, "image", "example:v1", relation="owned", runner=fake)
    assert not inv.reconcile(store, job.id, [rid], owner=True, runner=fake)["can_apply"]
    listing = ""
    docker.socket = [3, 4, 5]
    assert not inv.reconcile(store, job.id, [rid], owner=True, runner=fake)["can_apply"]
    plan = inv.reconcile(store, job.id, [rid], owner=True, verify_host=True, runner=fake)
    assert plan["can_apply"] and plan["planned"][0]["host"][-1] == docker.socket
    docker.socket = [4, 5, 6]
    with pytest.raises(jobspace.JobSpaceError):
        inv.reconcile(store, job.id, [rid], owner=True, apply=True, preview_token=plan["preview_token"],
                      verify_host=True, runner=fake)
    docker.daemon = "other-daemon"
    assert not inv.reconcile(store, job.id, [rid], owner=True, verify_host=True, runner=fake)["can_apply"]


@pytest.mark.parametrize("legacy", [False, True])
def test_interrupted_removal_requires_exact_attempt_and_head(state, tmp_path, legacy):
    import json
    from jwu.core import jobremoval
    store, job, _ = state
    root = tmp_path.resolve()
    repo, copy = root / "repo", root / "copy"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    git("init", "--template=", "-b", "main")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "test")
    git("worktree", "add", "-b", "topic", "--", str(copy))
    rid = jobspace.register_resource(store, job.id, "worktree", str(copy), relation="owned")
    admin = store.job_resources(job.id)[0]["meta"]["git_admin"]
    head = git("rev-parse", "HEAD")
    with store.job_write():
        if legacy:
            snapshot = {"repo": str(repo), "admin": admin, "branch": "topic", "head": head,
                        "common_node": jobremoval._node(repo / ".git", directory=True),
                        "parent_node": jobremoval._node(root, directory=True),
                        "admin_parent_node": jobremoval._node(Path(admin).parent, directory=True)}
            entry = {"resource": store.job_resources(job.id)[0], "snapshot": snapshot}
            store.conn.execute("INSERT INTO job_cleanup_reservations VALUES(?,?,?,?,?,?,?,?)",
                               (rid, store.workspace_id, job.uid, "original", 0, 0, "removing", json.dumps(entry)))
        else:
            store.conn.execute("INSERT INTO worktree_removals VALUES(?,?,?,?,?,?,?)",
                               (str(copy), "original", str(repo), admin, "topic", head, "2000-01-01"))
    git("worktree", "remove", "--", str(copy))
    assert not inv.reconcile(store, job.id, [rid], owner=True)["can_apply"]
    assert not inv.reconcile(store, job.id, [rid], owner=True, finish_attempt="wrong")["can_apply"]
    plan = inv.reconcile(store, job.id, [rid], owner=True, finish_attempt="original")
    assert plan["can_apply"] and plan["planned"][0]["head"] == head
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "--allow-empty", "-m", "next")
    git("branch", "-f", "topic", "HEAD")
    with pytest.raises(jobspace.JobSpaceError):
        inv.reconcile(store, job.id, [rid], owner=True, finish_attempt="original", apply=True,
                      preview_token=plan["preview_token"])
    reservations = "SELECT 1 FROM worktree_removals UNION ALL SELECT 1 FROM job_cleanup_reservations"
    assert store.job_resources(job.id) and store.conn.execute(reservations).fetchone()
    git("branch", "-f", "topic", head)
    _owner_apply(store, job, rid, finish_attempt="original")
    assert not store.job_resources(job.id) and not store.conn.execute(reservations).fetchone()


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
    result = inv.reconcile(store, job.id, [row['id']], owner=True)
    if removed:
        result = inv.reconcile(store, job.id, [row['id']], owner=True, apply=True, preview_token=result['preview_token'])
    assert checked == (['socket'] if docker_unconfigured else ['docker']) * (2 if removed else 1)
    assert store.get_job(job.id).status == 'done'
    if removed:
        assert result['removed'][0]['resource_id'] == row['id']
        assert not store.job_resources(job.id)
        retry = inv.reconcile(store, job.id, [row['id']])
        assert retry['already_removed'][0]['resource_id'] == row['id']
        assert checked == ['socket', 'socket']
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
    with store.job_write():
        store.conn.execute("INSERT INTO job_assignments(job_id,session,lifecycle_token,object_key) VALUES(?,?,?,?)",
                           (job.uid, 'fixture', job.lifecycle_token, 'fixture'))
    store.close_job(job.id, lifecycle_token=job.lifecycle_token, session='fixture')
    assert {r['resource_id'] for r in inv.reconcile(store, job.id, ids, runner=docker)['planned']} == good
    assert store.job_resources(job.id) == rows
    from jwu.core.job_access import actor

    def apply_preview():
        with actor('fixture', store.get_job(job.id).lifecycle_token):
            preview = inv.reconcile(store, job.id, ids, runner=docker)
            return inv.reconcile(store, job.id, ids, apply=True, runner=docker, preview_token=preview['preview_token'])

    result = apply_preview()
    assert {r['resource_id'] for r in result['removed']} == good
    assert {r['resource_id'] for r in result['kept']} == {busy, stored, attached, legacy, unknown_port, attached_port}
    assert store.get_job(job.id).status == 'done' and keep.read_text() == 'not disposable'
    docker.peers.clear()
    retry = apply_preview()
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
        result = inv.reconcile(store, job.id, [ours], runner=docker)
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
    assert inv.reconcile(store, job.id, [rid])['kept']
    moved = root / 'moved'
    copy.rename(moved)
    assert inv.reconcile(store, job.id, [rid])['kept']
    moved.rename(copy)
    git('worktree', 'move', '--', str(copy), str(moved))
    subprocess.check_call(['git', '-C', str(moved), 'switch', '-c', 'new-topic'])
    assert inv.reconcile(store, job.id, [rid])['kept']
    assert moved.is_dir()
    git('worktree', 'remove', '--', str(moved))
    result = inv.reconcile(store, job.id, [rid]) if legacy else _owner_apply(store, job, rid)
    assert [r['resource_id'] for r in result['kept' if legacy else 'removed']] == [rid]
    assert git('rev-parse', 'refs/heads/fixture-topic') == git('rev-parse', 'HEAD')


def test_mcp_docker_scope_and_cli_reconcile(state, tmp_path, monkeypatch):
    store, job, docker = state
    volumes = {'own', 'neighbor'}

    def fake(cmd):
        if cmd[3:] == ['volume','inspect','--format','{{.CreatedAt}}','own']:
            return 0, '2026-12-27T09:00:00Z'
        if cmd == ['docker', '--host', docker.endpoint, 'volume', 'ls', '--format', '{{.Name}}']:
            return 0, chr(10).join(sorted(volumes))
        return docker(cmd)

    monkeypatch.setattr(jobcleanup, '_run', fake)
    volume = jobspace.register_resource(store, job.id, 'volume', 'own', relation='owned', runner=fake)
    assert store.job_resources(job.id)[0]['meta']['volume_created_at'] == '2026-12-27T09:00:00Z'
    neighbor = jobspace.register_resource(store, job.id, 'volume', 'neighbor', relation='attached', runner=fake)
    legacy = store.add_job_resource(job.id, 'volume', 'unknown-host')
    workspace = store.get_workspace(store.workspace_id)
    monkeypatch.setenv("JWU_DB_PATH", store.path)
    assert not asyncio.run(mcp.jwu_job_reconcile(job.id, workspace.slug, [volume]))['planned']
    volumes.remove('own')  # Simulated external, targeted Docker cleanup.
    preview = asyncio.run(mcp.jwu_job_reconcile(job.id, workspace.slug, [volume, neighbor, legacy]))
    assert [r['resource_id'] for r in preview['planned']] == [volume]
    assert not preview['can_apply'] and preview['reason'] and not preview['preview_token']
    monkeypatch.setattr(cli, '_store', lambda: Store(store.path, store.workspace_id))
    monkeypatch.setattr(cli, '_owner_terminal', lambda: True)
    token = inv.reconcile(store, job.id, [volume], owner=True)['preview_token']
    result = CliRunner().invoke(cli.app, ['--workspace', workspace.slug, 'job', 'reconcile', str(job.id),
                                          '--resource-id', str(volume), '--owner', '--apply', '--preview-token', token],
                                input="y\n")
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
    assert inv.reconcile(store, job.id, [rid], runner=fake)['kept']
    images.clear()
    assert _owner_apply(store, job, rid, runner=fake)['removed']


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

    for ref in ('old-name', stable[:12], stable):
        with pytest.raises(jobspace.JobSpaceError, match="полный ID"):
            jobspace.register_resource(store, job.id, 'container', ref, relation='owned', runner=fake)
    assert not store.job_resources(job.id)
    docker.bind(21000)
    rid = jobspace.register_resource(store, job.id, 'container', stable, relation='owned', runner=fake)
    assert inv.reconcile(store, job.id, [rid], runner=fake)['kept']
    docker.peers.clear()
    daemon, docker.daemon = docker.daemon, 'other-daemon'
    assert not inv.reconcile(store, job.id, [rid], runner=fake)['planned']
    docker.daemon = daemon
    assert _owner_apply(store, job, rid, runner=fake)['removed'][0]['resource_id'] == rid


def test_owned_name_remembers_container_even_if_renamed(state):
    store, job, docker = state
    listing = f"{docker.peer_id} example"

    def fake(cmd):
        if cmd[-2:] == ["--format", "{{.ID}} {{.Names}}"]:
            return 0, listing
        return docker(cmd)

    rid = jobspace.register_resource(store, job.id, "container", "example", relation="owned", runner=fake)
    listing = f"{docker.peer_id} renamed"
    assert inv.reconcile(store, job.id, [rid], runner=fake)["kept"]
    listing = f"{'b'*64} example"
    assert inv.reconcile(store, job.id, [rid], runner=fake)["kept"]
    listing = ""
    assert _owner_apply(store, job, rid, runner=fake)["removed"]


def test_resolved_container_name_conflicts_with_peer_id(state):
    store, job, docker = state
    peer = store.create_job("FIX-2")
    store.add_job_resource(job.id, "container", "example", {"relation":"owned", "container_id":docker.peer_id})
    store.add_job_resource(peer.id, "container", docker.peer_id, {"relation":"attached"})
    for owner in (job, peer):
        assert inv.inventory(store, owner)["items"][0]["shared"] is True


def test_container_with_matching_cross_job_prefix_stays_registered(state):
    store, job, docker = state
    def fake(cmd):
        if cmd[-2:] == ["--format", "{{.ID}} {{.Names}}"]:
            return 0, f"{docker.peer_id} example"
        return docker(cmd)

    rid = jobspace.register_resource(store, job.id, 'container', docker.peer_id, relation='owned', runner=fake)
    peer = store.create_job('FIX-2')
    jobspace.register_resource(store, peer.id, 'container', docker.peer_id[:12], relation='attached', runner=docker)
    before = store.job_resources(peer.id)
    assert inv.inventory(store, job)['items'][0]['shared'] is True
    result = inv.reconcile(store, job.id, [rid], runner=lambda cmd: pytest.fail(str(cmd)))
    assert [r['resource_id'] for r in result['kept']] == [rid] and not result['removed']
    assert store.job_resources(peer.id) == before


def test_registration_returns_warning_in_cli_and_mcp(state, tmp_path, monkeypatch):
    store, job, _ = state
    ws = store.get_workspace(store.workspace_id)
    path = tmp_path.resolve() / 'review-export'
    path.mkdir(mode=0o700)
    monkeypatch.setattr(mcp, '_resolve', lambda workspace: ws)
    monkeypatch.setattr(mcp, '_store_only', lambda workspace: store)
    result = asyncio.run(mcp.jwu_job_resource(job.id, 'path', str(path), workspace=ws.slug, relation='owned'))
    assert result['ok'] and result['compose_project'] in result['warning']
    monkeypatch.setattr(cli, '_store', lambda: nullcontext(store))
    cmd = ['-W', ws.slug, 'job', 'resource', str(job.id), '--kind', 'path', '--ref', str(path),
           '--relation', 'owned']
    reply = CliRunner().invoke(cli.app, cmd)
    assert reply.exit_code == 0 and result['warning'] in ' '.join(reply.output.split()), reply.output
    assert len(store.job_resources(job.id)) == 1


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
