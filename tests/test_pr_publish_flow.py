"""#649: publish a resolved merge to the linked PR, not to the local worktree branch."""

import asyncio
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from jwu.core.store import Store


SOURCE = 'feature/APP-649'
LOCAL = 'job-649-scratch'
TARGET = 'develop'
PR_ID = 42
PR_PATH = f'/rest/api/1.0/projects/PROJ/repos/app/pull-requests/{PR_ID}'


def git(path, *args):
    return subprocess.run(['git', '-C', str(path), *args], check=True, text=True,
                          capture_output=True, timeout=15).stdout.strip()


def heads(origin):
    return dict(line.split() for line in git(origin, 'for-each-ref',
                '--format=%(refname:short) %(objectname)', 'refs/heads').splitlines())


def commit_rule(repo, rule):
    (repo / '.dockerignore').write_text(rule + '\n')
    git(repo, 'add', '--', '.dockerignore')
    git(repo, 'commit', '-qm', rule)
    return git(repo, 'rev-parse', 'HEAD')


def test_pr_publish_flow(tmp_path, monkeypatch):
    # No inherited hooks, signing, credential helper, insteadOf URL or real provider settings.
    monkeypatch.setenv('GIT_CONFIG_NOSYSTEM', '1')
    monkeypatch.setenv('GIT_CONFIG_GLOBAL', os.devnull)
    monkeypatch.setenv('GIT_ALLOW_PROTOCOL', 'file')
    origin = tmp_path / 'PROJ' / 'app.git'
    git(tmp_path, 'init', '--bare', '-b', TARGET, str(origin))
    git(origin, 'config', 'core.logAllRefUpdates', 'true')
    repo = tmp_path / 'app'
    git(tmp_path, 'clone', str(origin), str(repo))
    git(repo, 'config', 'user.email', 'smoke@example.invalid')
    git(repo, 'config', 'user.name', 'Smoke')
    commit_rule(repo, 'base')
    git(repo, 'switch', '-c', SOURCE)
    source_sha = commit_rule(repo, 'source')
    git(repo, 'switch', TARGET)
    target_sha = commit_rule(repo, 'target')
    git(repo, 'push', 'origin', SOURCE, TARGET)
    before = {SOURCE: source_sha, TARGET: target_sha}
    assert heads(origin) == before

    work = tmp_path / 'job-copy'
    git(repo, 'worktree', 'add', '-b', LOCAL, str(work), SOURCE)
    db = os.environ['JWU_DB_PATH']
    store = Store(db)
    try:
        workspace = store.get_workspace_by_slug('work')
        assert workspace is not None
        store.use_workspace(workspace.id)
        job = store.create_job('APP-649', 'Publish smoke')
        store.add_job_resource(job.id, 'worktree', str(work), {'repo': str(repo), 'branch': LOCAL})
        store.link_job_pr(job.id, PR_ID, 'PROJ', 'app')
    finally:
        store.close()

    requests = []

    class Bitbucket(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.partition('?')[0]
            requests.append(path)
            if path == PR_PATH:
                repository = {'slug': 'app', 'project': {'key': 'PROJ'},
                              'links': {'clone': [{'href': str(origin)}]}}
                def ref(branch):
                    return {'id': f'refs/heads/{branch}', 'displayId': branch,
                            'latestCommit': git(origin, 'rev-parse', f'refs/heads/{branch}'),
                            'repository': repository}
                payload = {'id': PR_ID, 'version': 1, 'state': 'OPEN', 'open': True,
                           'closed': False, 'title': 'APP-649: smoke', 'fromRef': ref(SOURCE),
                           'toRef': ref(TARGET), 'reviewers': [], 'author': {'user': {'name': 'test'}}}
            elif path == PR_PATH + '/merge':
                payload = {'canMerge': False, 'conflicted': True, 'vetoes': []}
            else:
                self.send_error(404)
                return
            body = json.dumps(payload).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    async def exercise(api):
        env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'TMPDIR': str(tmp_path),
               'XDG_CONFIG_HOME': str(tmp_path / 'config'), 'XDG_DATA_HOME': str(tmp_path / 'data'),
               'PYTHONPATH': str(Path(__file__).resolve().parents[1] / 'src'),
               'PYTHONDONTWRITEBYTECODE': '1', 'JWU_DB_PATH': db, 'JWU_TOOLSTATS': '0',
               'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1', 'GIT_ALLOW_PROTOCOL': 'file',
               'JWU_BITBUCKET_URL': api, 'BITBUCKET_TOKEN': 'fixture', 'JWU_BITBUCKET_PROJECT': 'PROJ',
               'JWU_BITBUCKET_REPO': 'app', 'JWU_JIRA_URL': api, 'JIRA_TOKEN': 'fixture'}
        params = StdioServerParameters(command=sys.executable, args=['-m', 'jwu.mcp_server'],
                                       cwd=work, env=env)
        async with stdio_client(params) as (reader, writer), ClientSession(
                reader, writer, read_timeout_seconds=timedelta(seconds=20)) as client:
            await client.initialize()
            tools = {tool.name: tool.inputSchema['properties'] for tool in (await client.list_tools()).tools}
            assert {'files', 'job_id'} <= tools['jwu_git_sync'].keys()
            assert {'pr_id', 'expected_head', 'expected_remote_sha', 'expected_destination'} <= tools['jwu_git_push'].keys()

            async def call(name, **kwargs):
                reply = await client.call_tool(name, {'workspace': 'work', **kwargs})
                assert not reply.isError, reply.content
                return json.loads(reply.content[0].text)

            sync = {'path': str(work), 'user_approved': True}
            conflict = await call('jwu_git_sync', **sync, action='start', target=TARGET, mode='merge')
            assert conflict['ok'] is False and conflict['conflicts'] == ['.dockerignore'], conflict
            assert git(work, 'rev-parse', 'MERGE_HEAD') == target_sha
            (work / '.dockerignore').write_text('source\ntarget\n')
            extra = work / 'private-note.txt'
            extra.write_text('not approved\n')
            merged = await call('jwu_git_sync', **sync, action='continue', files=['.dockerignore'])
            assert merged['ok'], merged
            head = git(work, 'rev-parse', 'HEAD')
            assert git(work, 'show', '-s', '--format=%P', head).split() == [source_sha, target_sha]
            assert git(work, 'ls-tree', '--name-only', head) == '.dockerignore'
            assert git(work, 'show', 'HEAD:.dockerignore') == 'source\ntarget'
            assert git(work, 'status', '--porcelain') == '?? private-note.txt'
            extra.unlink()

            push = {'job_id': job.id, 'repo': str(work), 'pr_id': PR_ID}
            preview = await call('jwu_git_push', **push, dry_run=True)
            assert preview['pushed'] is False and heads(origin) == before, preview
            assert preview['expected_head'] == head and preview['expected_remote_sha'] == source_sha
            approved = {key: preview[key] for key in ('expected_head', 'expected_remote_sha', 'expected_destination')}
            published = await call('jwu_git_push', **push, **approved, dry_run=False, user_approved=True)
            assert published['pushed'] is True, published
            assert heads(origin) == {SOURCE: head, TARGET: target_sha}
            reflog = git(origin, 'reflog', 'show', '--all')
            again = await call('jwu_git_push', **push, **approved, dry_run=False, user_approved=True)
            assert again['pushed'] is False, again
            assert heads(origin) == {SOURCE: head, TARGET: target_sha}
            assert git(origin, 'reflog', 'show', '--all') == reflog
            assert git(work, 'branch', '--show-current') == LOCAL
            assert PR_PATH in requests, requests

    with ThreadingHTTPServer(('127.0.0.1', 0), Bitbucket) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            asyncio.run(exercise(f'http://127.0.0.1:{server.server_port}'))
        finally:
            server.shutdown()
            thread.join()
