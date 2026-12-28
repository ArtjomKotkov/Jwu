"""Forward native Git argv after checking the checkout, target and effective policy."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from ..core import gitgrant, gitguard, gitinfo, gitops, gitpolicy as gp, job_access, local_ops, workspaces
from ..core.config import db_path
from ..core.store import Store


def workspace_id_for_path(store, cwd):
    root = gitinfo.find_repo_root(cwd)
    registered = gitops.registered_component(store, root) if root else None
    if not root or ((root / ".git").is_file() and not registered):
        raise ValueError("Не подтверждена привязка рабочей копии")
    match = workspaces.workspace_for_path(store, registered[1] if registered else cwd, strict=True)
    if not match or match[0].archived or (registered and registered[0] != match[0].id):
        raise ValueError("Нет активного workspace для каталога Git")
    ws, binding = match
    if not any(p.path == binding for p in store.workspace_paths(ws.id)):
        raise ValueError("Не подтверждён исходный компонент")
    if Path(binding).resolve() != (Path(registered[1]) if registered else root):
        raise ValueError("Нужна точная привязка корня репозитория к workspace")
    if root and not registered and workspaces.workspace_for_path(store, root, strict=True) != match:
        raise ValueError("Разные привязки у каталога и корня репозитория")
    return ws.id


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def _branch_deletions(args):
    deleting = False
    names = []
    for i, arg in enumerate(args):
        if arg == "--":
            names.extend(args[i + 1:])
            break
        if arg.startswith("--"):
            if len(arg) >= 3 and "--delete".startswith(arg):
                deleting = True
        elif arg.startswith("-"):
            deleting |= any(flag in arg for flag in "dD")
        else:
            names.append(arg)
    if deleting and any("@{" in name for name in names):
        raise ValueError("Для удаления укажите явные имена веток")
    return names if deleting else []


def _authorize(ctx, decisions, snapshot, call, *, read_only=False):
    d = max(decisions, key=lambda item: gp.LEVELS.index(item.level))
    digest = _digest([ctx.store.workspace_id, ctx.root, ctx.job_id, ctx.head, snapshot,
                      [(r.op, r.branch, r.level, r.rule) for r in decisions]])
    detail = f"{gp.PROXY_GRANT_PREFIX}{d.op} {digest}"
    if "deletions" in snapshot:
        detail += "\ndelete_branch: " + ", ".join(snapshot["deletions"])
    if "updates" in snapshot:
        detail += f"\nserver={snapshot['server'] or 'local'} url_sha256={snapshot['url']}"
        detail += "\n" + "\n".join(f"{ref}: {old[:12]} → {new[:12]}"
                                   for _, new, ref, old in snapshot["updates"])
    if d.level == "ask" and os.environ.get("JWU_GIT_APPROVAL") != digest:
        gp.audit(ctx.store, op=d.op, decision="blocked:ask", remote=ctx.remote,
                 branch=d.branch, rule=d.rule, detail=detail, job_id=ctx.job_id)
        print(json.dumps({"operation": d.op, "repo": ctx.remote, "branch": d.branch,
                          "snapshot": digest, "rule": d.rule, "detail": detail}, ensure_ascii=False), file=sys.stderr)
        raise ValueError("Нужно согласие в чате на показанное действие")
    gitops.gate(ctx, d.op, branch=d.branch, user_approved=d.level == "ask",
                detail=detail, server=snapshot.get("server", ""), call=call, read_only=read_only,
                record_block=not read_only)


def _pre_push(store, url):
    updates = [line.split() for line in sys.stdin if line.strip()]
    if not updates:
        return
    root = Path.cwd()
    if workspace_id_for_path(store, root) != store.workspace_id:
        raise ValueError("Изменился workspace отправки")
    ctx = gitops.context(store, str(root), register_policy=False, notify=gitgrant.notify)
    ctx.require_write()
    server = gp.remote_server(url)
    ctx.server = server
    ctx.remote = gp.remote_slug(url) or Path(urlsplit(url).path).name.removesuffix(".git")
    decisions = []
    for _, new, ref, old in updates:
        branch = ref.removeprefix("refs/heads/")
        ops = ["push"]
        if ref.startswith("refs/tags/"):
            ops.append("tag")
        if not new.strip("0"):
            ops.append("remote_delete")
        elif old.strip("0") and (not ref.startswith("refs/heads/") or not ctx.ok(
                "--no-replace-objects", "merge-base", "--is-ancestor", old, new)):
            ops.append("force_push")
        decisions.extend(gp.decide(ctx.policy, op, remote=ctx.remote, branch=branch,
                                   where=ctx.where, server=server) for op in ops)
    if any(d.level in ("ask", "grant") for d in decisions):
        print(json.dumps({"server": server, "repo": ctx.remote, "updates": updates}), file=sys.stderr)
    _authorize(ctx, decisions, {"server": server, "url": hashlib.sha256(url.encode()).hexdigest(), "updates": updates},
               os.environ["JWU_GIT_CALL"])
    ctx.require_write()


def _hook():
    try:
        with Store(os.environ["JWU_GIT_DB"], int(os.environ["JWU_GIT_WS"])) as store:
            with job_access.actor(os.environ.get("JWU_SESSION_NAME", ""), os.environ.get("JWU_LIFECYCLE_TOKEN", "")):
                _pre_push(store, sys.argv[2])
    except Exception as exc:
        print(f"jwu_git: {exc}", file=sys.stderr)
        return 1
    return 0


def _native_write(op, args):
    """Operations affecting another checkout or discarding files need an independent loss check."""
    options = args[:args.index("--")] if "--" in args else args
    forbidden = ("--abort", "--quit", "--skip", "--autostash", "--strategy", "--strategy-option",
                 "--exec", "--update-refs", "--upload-pack", "--receive-pack", "--ignore-other-worktrees",
                 "--recurse-submodules")
    for arg in options:
        if arg == "--recurse-submodules=no":
            continue
        if arg.startswith("--") and any(option.startswith(arg.partition("=")[0]) for option in forbidden):
            return False
    if op == "reset":
        return "--soft" in options and all(a == "--soft" or not a.startswith("-") for a in options)
    if op in {"switch", "checkout"}:
        return ("--" not in args and all(a in {"-c", "-b", "--create", "-q", "--quiet"} or not a.startswith("-")
                                        for a in args) and (op == "switch" or "-b" in args))
    if op in {"merge", "rebase", "pull"}:
        return not any(a.startswith(("-s", "-X", "-x", "--onto", "--interactive", "-i", "--force", "-f"))
                       for a in options)
    if op == "stash":
        return bool(args) and args[0] in ("push", "pop", "apply", "save", "create")
    if op == "branch":
        return all(not a.startswith("-") or a in {"-d", "-D", "-qD", "--delete", "--del", "-q", "--quiet"}
                   for a in options)
    if op == "tag":
        return all(not a.startswith("-") or a in {"-a", "-m", "--annotate", "--message"} for a in options)
    if op == "push":
        return not any(a.startswith("--no-") and "--no-verify".startswith(a.partition("=")[0]) for a in options)
    if op == "fetch":
        return all(not a.startswith(("--prune", "--force", "-p", "-f", "--update-head-ok")) and ":" not in a
                   for a in options)
    return op in {"add", "commit", "cherry-pick", "revert"}


def run(argv: list[str]) -> int:
    parsed = gitguard.parse_git(["git", *argv], os.getcwd())
    op = parsed["sub"]
    args = parsed["args"]
    read_only = gitguard.proxy_read(op, args)
    prefix = argv[:len(argv) - len(parsed["args"]) - 1]
    cwd = Path.cwd()
    while prefix:
        option = prefix.pop(0)
        if option == "-C" and prefix:
            cwd = (cwd / prefix.pop(0)).resolve(strict=True)
        elif option == "-c" and prefix and prefix[0].startswith(f"alias.{op}="):
            expansion = shlex.split(prefix.pop(0).split("=", 1)[1])
            if not expansion or not gitguard.proxy_read(expansion[0], expansion[1:] + args):
                raise ValueError("Небезопасный псевдоним Git")
            return run(["-C", str(cwd), *prefix, *expansion, *args])
        elif option not in {"--no-pager", "--no-optional-locks", "--literal-pathspecs", "--no-replace-objects"}:
            raise ValueError("Неподдерживаемая глобальная опция Git")
    external = None
    if not read_only and not _native_write(op, args):
        # External extensions are not Git builtins. A workspace may explicitly
        # trust one by name; never infer this permission from the default level.
        if re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)+", op) and op not in gitguard.READ_SUBCOMMANDS:
            external = shutil.which(f"git-{op}")
        if not external:
            raise ValueError("Для этой формы Git нужна специальная операция Jwu с проверкой цели и потерь")
    if any(key in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY",
                   "GIT_NAMESPACE", "GIT_EXEC_PATH", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT"}
           for key in os.environ):
        raise ValueError("Нельзя переопределять контекст Git через окружение")
    path = db_path().absolute()
    with local_ops.read_database(path) as store:
        wid = workspace_id_for_path(store, cwd)
    git = ["git"]
    if read_only:
        git.extend(["--no-pager", "--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "protocol.allow=never"])
        if op == "ls-remote":
            for protocol in ("https", "ssh", "file"):
                git.extend(["-c", f"protocol.{protocol}.allow=always"])
    elif op == "push":
        check = subprocess.run(["git", "help", "--config"], capture_output=True, timeout=10)
        if b"hook.<friendly-name>.event" not in check.stdout:
            raise ValueError("Для проверки отправки нужен Git с поддержкой hook.<name>.event")
        hook = shlex.join([sys.executable, "-c", "from jwu.core.git_command import _hook; raise SystemExit(_hook())"])
        git.extend(["-c", "hook.jwu.event=pre-push", "-c", "hook.jwu.enabled=true", "-c", f"hook.jwu.command={hook}"])
    call = secrets.token_hex(16)
    env = dict(os.environ, GIT_NO_LAZY_FETCH="1", JWU_GIT_DB=str(path), JWU_GIT_WS=str(wid), JWU_GIT_CALL=call)
    with Store(path, wid) as store:
        repo = gitinfo.find_repo_root(cwd)
        ctx = gitops.context(store, str(cwd), register_policy=False, notify=gitgrant.notify)
        if not repo or Path(ctx.root).resolve() != repo:
            raise ValueError("Каталог Git не совпадает с проверенной привязкой")
        if not read_only:
            ctx.require_write()
        if external and (f"git:{op}" not in ctx.policy.ops or op in ctx.git("--list-cmds=builtins").splitlines()):
            raise ValueError("Внешняя команда Git требует явного правила и отдельной проверки")
        if op != "push":
            action = op if op in gp.OPS else f"git:{op}"
            checks = [(action, ctx.branch)]
            snapshot = {"argv": _digest(argv), "server": ctx.server}
            if op == "branch" and (targets := _branch_deletions(args)):
                snapshot["deletions"] = targets
                checks.extend(("delete_branch", name) for name in targets)
            if op == "commit":
                checks.append(("add", ctx.branch))
                if any(a.startswith("--") and "--amend".startswith(a) for a in args if a != "--"):
                    checks.append(("history", ctx.branch))
            if op == "checkout":
                checks.append(("switch", ctx.branch))
            decisions = [gp.decide(ctx.policy, name, remote=ctx.remote, branch=branch,
                                   where=ctx.where, server=ctx.server) for name, branch in checks]
            if any(d.level in ("ask", "grant") for d in decisions):
                snapshot["index"] = _digest(ctx.git("ls-files", "--stage", "-z"))
                if op in {"commit", "add"}:
                    snapshot["contents"] = _digest(gitops._commit_snapshot(ctx, None))
                    snapshot["cwd"] = str(cwd)
            _authorize(ctx, decisions, snapshot, call, read_only=read_only)
            if "contents" in snapshot and _digest(gitops._commit_snapshot(ctx, None)) != snapshot["contents"]:
                raise ValueError("Индекс или файлы изменились после согласования")
        if not read_only:
            ctx.require_write()
        if op in {"diff", "log", "show"}:
            argv = [*argv[:len(argv) - len(args)], "--no-ext-diff", "--no-textconv", *args]
        result = (subprocess.run([external, *args], env=env, cwd=cwd) if external
                  else subprocess.run([*git, *argv], env=env))
        state = "result:success" if result.returncode == 0 else "result:failed"
        try:
            gp.audit(store, op=op, decision=state,
                     remote=ctx.remote, branch=ctx.branch, job_id=ctx.job_id, detail=f"git exit {result.returncode}")
            for row in store.conn.execute(
                    "SELECT * FROM git_audit WHERE workspace_id=? AND decision='allow:grant' AND detail LIKE ?",
                    (wid, call + ":%")).fetchall():
                gp.audit(store, op=row["op"], decision=state if not result.returncode else "result:unknown",
                         remote=row["remote"], branch=row["branch"], job_id=row["job_id"],
                         detail=row["detail"].partition(":")[2])
        except (sqlite3.Error, RuntimeError, ValueError, OSError):
            print(f"jwu_git: Git завершился с кодом {result.returncode}. Не удалось записать итог аудита. "
                  "Сверьте состояние, не повторяйте команду автоматически.", file=sys.stderr)
        return result.returncode if result.returncode >= 0 else 128 - result.returncode


