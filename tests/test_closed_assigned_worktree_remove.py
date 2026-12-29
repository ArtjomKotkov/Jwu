import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from jwu import mcp_server as mcp
from jwu.core import gitops, gitpolicy, job_access, jobspace
from jwu.core.store import Store


@pytest.mark.parametrize("level", ["ask", "allow", "deny", "grant"])
def test_closed_assigned_worktree_remove(tmp_path, monkeypatch, level):
    repo = tmp_path.resolve() / "repo"
    repo.mkdir()
    with Store(repo.parent / "state.sqlite") as store:
        ws = store.get_workspace(store.workspace_id)
        policy = gitpolicy.load(store)
        policy.ops["worktree"] = level
        gitpolicy.save(store, policy)
        jobs = jobspace.set_jobs_dir(store, ws.id, str(repo.parent / "copies"))
        with store.job_write():
            job = store.create_assigned_job("item", "owner", "Test")
        root = jobs / jobspace.worktree_name(repo, job)
        root.mkdir(parents=True)
        (repo / "admin").mkdir()
        (repo / "admin/gitdir").write_text(str(root / ".git"))
        (root / ".git").write_text(f"gitdir: {repo / 'admin'}")
        meta = {"repo": str(repo), "branch": "topic", "relation": "owned", "git_admin": str(repo / "admin")}
        monkeypatch.setattr(gitops, "_check_idle", lambda *a: None)
        rid = store.register_job_worktree(job.id, str(root), meta, session="owner")
        store.close_job(job.id, session="owner", lifecycle_token=job.lifecycle_token, save_context=False)
        closed = store.get_job(job.id)
        token = closed.lifecycle_token
        assert closed.closing_session == "owner"

        monkeypatch.setattr(mcp, "_resolve", lambda workspace: ws)
        monkeypatch.setattr(mcp, "_store_only", lambda workspace: store)
        monkeypatch.setattr(mcp, "_measure", lambda *args: None)
        monkeypatch.setattr(mcp, "_grant_notify", None)
        monkeypatch.setattr(mcp, "_executor_session", lambda: "owner")
        identity = SimpleNamespace(root=root, main=repo, admin=repo / "admin", branch="topic", head="a" * 40,
                                   entry=SimpleNamespace(lock=None), registration_meta=dict, nodes=(1, 2))
        monkeypatch.setattr(gitops.linked_worktree, "identify", lambda *a, **kw: identity)
        monkeypatch.setattr(gitops, "_policy_server", lambda *a, **kw: "")
        monkeypatch.setattr(gitpolicy, "repo_of", lambda *a: dict(root=str(root), remote="", branch="topic",
                                                                 head=identity.head))
        monkeypatch.setattr(gitops, "_job_removal_snapshot", lambda *a, closed: ("digest", [], [], False))
        remove = Mock(return_value=0)
        monkeypatch.setattr(gitops.linked_worktree, "remove_registered", remove)

        def call(generation=token, **kwargs):
            return asyncio.run(mcp.jwu_git_worktree_remove(
                path=str(root), workspace=ws.slug, job_id=job.id, resource_id=rid, delete_branch=False,
                lifecycle_token=generation, **kwargs))

        with job_access.actor("owner", token), pytest.raises(gitops.GitOpError):
            gitops.context(store, str(root), register_policy=False).require_write()
        for generation in ("", job.lifecycle_token):
            with pytest.raises(ValueError):
                call(generation)
        preview = call()
        approval = dict(preview_token=preview["preview_token"], user_approved=True)
        if level == "deny":
            assert call(**approval)["blocked"] == "deny"
            remove.assert_not_called()
            return
        for result in (preview, call(preview_token=preview["preview_token"]), call(user_approved=True)):
            if level == "ask":
                assert result["blocked"] == "ask"
            else:
                assert result["preview_only"]
        with pytest.raises(ValueError, match="превью"):
            call(preview_token="wrong", user_approved=True)
        for session in ("other", ""):
            monkeypatch.setattr(mcp, "_executor_session", lambda session=session: session)
            with pytest.raises(ValueError):
                call(**approval)
        monkeypatch.setattr(mcp, "_executor_session", lambda: "owner")
        if level == "grant":
            blocked = call(**approval)
            assert blocked["blocked"] == "grant"
            gitpolicy.answer_grant(store, blocked["grant_id"], allow=True, via="cli")
        remove.assert_not_called()
        assert call(**approval)["resource_retired"]
        remove.assert_called_once()
        assert store.job_worktree(job.id) is None
        assert store.get_job(job.id).status == "done"
