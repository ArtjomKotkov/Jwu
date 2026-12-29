"""One-shot removal of a closed job's registered scratch directory. Reconcile separately."""
from contextlib import contextmanager
from datetime import datetime
import json
import os
from pathlib import Path
import pwd
import re
import secrets
import sqlite3
import stat
import subprocess
import sys
import time

from . import (bounded_process, cleanup_instructions, job_access, jobcleanup, jobremoval,
               jobspace, resource_inventory, resource_paths)
from .jobremoval import Keep
from .jobspace import JobSpaceError


def _roots():
    # Neither TMPDIR nor the caller's cwd can designate a removal root.
    tmp = Path("/private/tmp" if sys.platform == "darwin" else "/tmp")
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    return (home / "work/.tmp-work", tmp / "opencode", tmp)


def registration_warning(job, kind, ref, relation):
    """Tracking a path does not automatically make it eligible for removal."""
    if kind != "path" or relation != "owned":
        return ""
    path = Path(ref)
    expected = jobspace.compose_project(job.uid)
    if path.parent not in _roots() or path.name != expected:
        return (f"Путь зарегистрирован, но не подходит для обычной уборки. "
                f"Для новых файлов используйте отдельный каталог {expected} прямо под разрешённым "
                "временным корнем. Не присваивайте существующую папку. Для старого диффа ревью "
                "после закрытия нужна отдельная проверка происхождения.")
    return ""


def _review_path(path, job, row):
    """Recognize a candidate only. The original directory and its sole diff are checked by fd."""
    return bool(re.fullmatch(rf"review-{job.id}-[a-z0-9_]{{8}}", path.name)
            and len(job.prs) == 1 and job.prs[0].pr_id > 0 and job.prs[0].project and job.prs[0].repo
            and row["meta"].get("relation") == "owned" and row["meta"].get("closed_at")
            and row["meta"].get("directory"))


def _target(store, number, rid):
    job = jobcleanup._job(store, number)
    workspace = store.get_workspace(store.workspace_id)
    if (not workspace or workspace.archived or job.status != "done"
            or not job_access.cleanup_session(store, job) or not job.lifecycle_token):
        raise JobSpaceError("Нужны действующий workspace и закрытая работа с назначенным исполнителем.")
    try:
        job_access.require_write(store, number, external=True, reconcile_closed=True)
    except ValueError as exc:
        raise JobSpaceError(str(exc)) from exc
    rows = store.job_resources(number, include_removed=True)
    row = next((r for r in rows if r["id"] == rid and not r["removed_at"] and r["kind"] == "path"), None)
    if not row or not isinstance(row["meta"], dict) or row["meta"].get("relation") != "owned":
        raise JobSpaceError("Нужна действующая регистрация path с relation=owned этой работы.")
    return job, row, rows


def _guard(store, job, row, rows, *, verified_files=False, observing=False):
    from .job_transfer import pending_operations

    path = resource_paths.canonical(row["ref"])
    if "scratch_id" in row["meta"] or verified_files:
        from . import scratch
        scratch.verify_registration(store, job, row)
    elif path.name != jobspace.compose_project(job.uid) and not _review_path(path, job, row):
        raise Keep("Не подтверждён временный каталог jwu-job<UID> под разрешённым корнем.")
    _check_location(store, path, row)
    if pending_operations(store, job, job.closing_session) or jobcleanup._reservation(store, row["id"]):
        raise Keep("Есть незавершённые операции работы.")
    if not observing and any(r["kind"] in {"compose", "container", "volume"} and not r["removed_at"]
                             and not resource_inventory.attached_container(r) for r in rows):
        raise Keep("Сначала завершите уборку и сверку Compose, контейнеров и томов работы.")
    return path


def _check_location(store, path, row):
    if path.parent not in _roots():
        raise Keep("Не подтверждён временный каталог jwu-job<UID> под разрешённым корнем.")
    jobremoval._canonical(path)
    resource_inventory._check_paths(store, row)
    for root in path.parents:
        try:
            (root / ".git").lstat()
        except FileNotFoundError:
            continue
        raise Keep("Временный каталог пересекается с Git.")
    for record in store.conn.execute(
        "SELECT path,workspace_id FROM workspace_paths UNION ALL SELECT value,NULL FROM workspace_settings WHERE key=? AND value!=''",
        (jobspace.JOBS_DIR_SETTING,),
    ):
        root = resource_paths.canonical(record[0])
        if root == path.parent.parent and path.parent.name == ".tmp-work" and record[1] == store.workspace_id:
            continue
        if resource_paths.overlaps(path, root):
            raise Keep("Каталог пересекается с путём workspace или корнем рабочих копий.")
    if resource_paths.overlaps(path, Path(store.path).resolve()):
        raise Keep("В каталоге находится база Jwu.")


def _check_origin(job, row, node):
    # Legacy path registrations recorded ownership, but no inode. Require the
    # exact UID slot AND creation during this job, no later than registration.
    # Without birth time even a later directory change invalidates this proof.
    born = getattr(node, "st_birthtime", node.st_ctime)
    start, registered = (datetime.fromisoformat(d) for d in (job.created_at, row["created_at"]))
    if (not start.tzinfo or not registered.tzinfo or not start.timestamp() <= born <= registered.timestamp()
            or ("directory" in row["meta"] and row["meta"]["directory"] !=
                [node.st_dev, node.st_ino, getattr(node, "st_birthtime", 0)])):
        raise Keep("Не подтверждено происхождение каталога на момент регистрации.")


@contextmanager
def _parent(path):
    """Anchor every component without following links, including the temporary root."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open("/", flags)
    try:
        for part in path.parent.parts[1:]:
            old, fd = fd, os.open(part, flags, dir_fd=fd)
            os.close(old)
        if not os.path.samestat(os.fstat(fd), path.parent.lstat()):
            raise Keep("Изменился родительский каталог.")
        yield fd
    finally:
        os.close(fd)


class _ScratchNative(jobremoval._Native):
    """Additional macOS build and test metadata, only below a private scratch root."""
    private = False

    def writable_child(self, name):
        # Xcode creates these directories with 0777 even under a private 0700 root.
        return self.private and sys.platform == "darwin" and name in {"xcshareddata", "swiftpm", "configuration"}

    def allowed_xattrs(self, name):
        allowed = super().allowed_xattrs(name)
        if self.private:
            allowed.update({b"com.apple.xcode.CreatedByBuildSystem", b"com.apple.TextEncoding",
                            b"com.apple.metadata:com_apple_backup_excludeItem"})
            if name.endswith((".png", ".jpg", ".jpeg")):
                allowed.update({b"com.apple.metadata:kMDItemIsScreenCapture",
                                b"com.apple.metadata:kMDItemScreenCaptureType"})
            elif name.endswith(".ips"):
                allowed.update({b"Signature", b"SubmissionPolicy", b"bug_type", b"SampleWeight",
                                b"SubmissionSkipped", b"LogType", b"name", b"Multiple", b"urgent"})
            elif name.endswith(".tracev3"):
                allowed.add(b"com.apple.logd.metadata")
            elif name.endswith(".logarchive"):
                allowed.add(b"com.apple.FinderInfo")
        return allowed


def _numbered_export(diff, files):
    """Recognize the numbered text emitted by diffmap._numbered_block."""
    if not diff.endswith("\n") or "\0" in diff:
        return False
    headers = []
    numbered = False
    for line in diff[:-1].split("\n"):
        if line.startswith("=== "):
            headers.append(line[4:].partition(" (было ")[0])
        elif not headers:
            return False
        elif line == "        ⋮":
            continue
        elif re.match(r"^ *(?:[0-9]+ +[0-9]+ │ |[0-9]+ {7}│-|[0-9]+ │\+)", line):
            numbered = True
        else:
            return False
    return numbered and headers == files


def _review_diff(scan, fd, node, mount, job, row):
    """Recover the old single-PR export only, never a general review-* tree."""
    registered = datetime.fromisoformat(row["created_at"])
    closed = datetime.fromisoformat(row["meta"]["closed_at"])
    born = getattr(node, "st_birthtime", None)
    if (not born or not closed.tzinfo or registered > closed or stat.S_IMODE(node.st_mode) != 0o700
            or node.st_ctime > registered.timestamp()):
        raise Keep("Не подтверждены приватность и время регистрации каталога ревью.")
    names = os.listdir(fd)
    pr = job.prs[0]
    if len(names) != 1 or not re.fullmatch(rf"pr-{pr.pr_id}-[a-z0-9_]{{8}}\.diff", names[0]):
        raise Keep("Ожидается только один дифф связанного PR.")
    name = names[0]
    with jobremoval._open_node(fd, name, scan.native, mount) as (_, file, _):
        if (stat.S_IMODE(file.st_mode) != 0o600 or file.st_nlink != 1
                or not born <= getattr(file, "st_birthtime", 0) <= file.st_ctime <= registered.timestamp()
                or not born <= file.st_mtime <= registered.timestamp()):
            raise Keep("Не подтверждено происхождение файла ревью.")
        item, raw = scan.file(fd, name, mount, payload_limit=8 * 1024 * 1024, key="worktree:" + name)
        if scan.receipt["worktree:" + name][0] != jobremoval._stamp(file):
            raise Keep("Файл ревью изменился во время проверки.")
    header, _, body = raw.partition(b"\n")
    try:
        if len(header) > 65536:
            raise ValueError
        info = json.loads(header.decode("utf-8"))
        diff = body.decode("utf-8")
        if (not isinstance(info, dict) or type(info.get("pr")) is not int or info["pr"] != pr.pr_id
                or not isinstance(info.get("files"), list) or not info["files"]
                or not all(isinstance(f, str) and f for f in info["files"])
                or not isinstance(info.get("head"), str) or not re.fullmatch("[a-f0-9]{40}", info["head"])
                or type(info.get("chars")) is not int or info["chars"] != len(diff)
                or type(info.get("lines")) is not int or info["lines"] != diff.count("\n") + 1
                or not _numbered_export(diff, info["files"])):
            raise ValueError
        reference = re.compile(rf"(?<![\w./-])(?:{re.escape(pr.project)}/)?{re.escape(pr.repo)}"
                               rf"#{pr.pr_id} на ([a-f0-9]{{8,40}})\b")
        if not any(r.kind == "summary" and datetime.fromisoformat(r.ts) <= registered
                   and any(info["head"].startswith(oid) for oid in reference.findall(r.text))
                   for r in job.records):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise Keep("Не удалось сопоставить дифф с PR и ревизией в журнале до регистрации.") from None
    return {name: item}


def _snapshot(path, job, row, *, sealing=False):
    native = _ScratchNative()
    scan = jobremoval._Scan(native)
    with _parent(path) as parent:
        mount = native.mount(parent)
        with jobremoval._open_node(parent, path.name, native, mount, directory=True) as (fd, node, meta):
            managed = "scratch_id" in row["meta"]
            native.private = not node.st_mode & 0o077
            if managed:
                from . import scratch
                files = scratch.scan_files(scan, fd, node, mount, row)
            elif path.name == jobspace.compose_project(job.uid):
                _check_origin(job, row, node)
                files, _ = scan.tree(fd, mount)
            elif _review_path(path, job, row):
                _check_origin(job, row, node)
                files = _review_diff(scan, fd, node, mount, job, row)
            else:
                raise Keep("Не подтверждён тип временного каталога.")
            if ".git" in files or any(Path(name).name == "HEAD" and name[:-4] + "objects" in files for name in files):
                raise Keep("Обнаружены данные Git.")
            tree = {name: (*scan.receipt["worktree:" + name], value[2]) for name, value in files.items()}
            tree[""] = jobremoval._stamp(node), meta, ""
        root = os.fstat(parent)
        anchor = (root.st_dev, root.st_ino, mount)
        if managed and not sealing:
            if row["meta"].get("sealed") != jobcleanup._hash([repr(anchor), tree]):
                raise Keep("Временные файлы не зафиксированы или изменились после фиксации.")
        if not sealing:
            closed_at = row["meta"].get("closed_at") or next(
                (r.ts for r in reversed(job.records) if r.kind == "summary"), row["created_at"])
            updated = datetime.fromisoformat(closed_at)
            if not updated.tzinfo or any(stamp[-1] > updated.timestamp() * 1e9 for stamp, _, _ in tree.values()):
                raise Keep("После закрытия появились изменения во временном каталоге.")
        return anchor, tree


def _idle(path):
    try:
        result = bounded_process.run(["lsof", "-nP", "-Fpcfan", "+D", str(path)], cwd="/")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Keep("Не удалось проверить занятость каталога через lsof.") from exc
    if result != (1, b"", b""):
        raise Keep("Каталог занят либо lsof не подтвердил отсутствие открытых файлов и процессов.")


def _consumer(item, path, job):
    # Check the same set of all containers, including stopped ones, for both
    # mounts and Compose overrides. Overrides need not be mounted themselves.
    reason = "Не подтверждено отсутствие зависимых контейнеров Docker или Compose."

    def check(source):
        if not isinstance(source, str) or not source.startswith("/"):
            raise Keep(reason)
        for prefix in ("/host_mnt/", "/run/desktop/mnt/host/"):
            if source.startswith(prefix):
                source = "/" + source[len(prefix):]
        if resource_paths.overlaps(path, Path(source).resolve()):
            raise Keep(reason)

    if not isinstance(item["Mounts"], list):
        raise Keep(reason)
    for mount in item["Mounts"]:
        if mount["Type"] in ("volume", "bind"):
            check(mount["Source"])
        elif mount["Type"] != "tmpfs":
            raise Keep(reason)
    host = item["HostConfig"]
    if not isinstance(host, dict):
        raise Keep(reason)
    for bind in host.get("Binds") or []:
        if not isinstance(bind, str) or ":" not in bind:
            raise Keep(reason)
        if bind.startswith("/"):
            check(bind.partition(":")[0])
    for mount in host.get("Mounts") or []:
        if mount["Type"] == "bind":
            check(mount["Source"])
        elif mount["Type"] not in ("volume", "tmpfs"):
            raise Keep(reason)
    labels = item["Config"]["Labels"]
    if labels is None:
        return
    project = "com.docker.compose.project"
    if (not isinstance(labels, dict) or labels.get(jobspace.LABEL) == str(job.uid)
            or labels.get(project) == jobspace.compose_project(job.uid)):
        raise Keep(reason)
    for key in (project + ".working_dir", project + ".config_files", project + ".environment_file"):
        if key in labels:
            if not isinstance(labels[key], str):
                raise Keep(reason)
            for ref in labels[key].split(","):
                check(ref)


def _docker(path, job, rows, runner, tree):
    previous = [r for r in rows if r["kind"] in {"container", "compose", "volume"}]
    if not previous and runner is None and jobcleanup._docker_unconfigured():
        if any("compose" in name.casefold() and name.lower().endswith((".yml", ".yaml")) for name in tree):
            raise Keep("Не подтверждено отсутствие зависимого проекта Compose.")
        return None
    runner = runner or jobcleanup._run
    docker = jobcleanup._Docker(runner)
    host = [docker.endpoint, docker.daemon, docker.socket]
    attached = set()
    for resource in previous:
        if resource_inventory.attached_container(resource) and "docker" not in resource["meta"]:
            attached.add(resource["ref"])
            continue
        if not isinstance(resource["meta"], dict) or resource["meta"].get("docker", [])[:2] != host[:2]:
            raise Keep("Не подтверждён исходный Docker-хост стенда.")
        if resource["kind"] == "compose":
            if resource_inventory._absent_docker(resource, runner, verify_host=True) != host:
                raise Keep("Изменился Docker-хост Compose.")
    reason = "Не подтверждено отсутствие зависимых контейнеров Compose."

    def ids():
        values = jobcleanup._read(runner, docker.cmd("container", "ls", "-aq", "--no-trunc"), reason).split()
        if len(set(values)) != len(values) or len(values) > 128 or not all(map(jobcleanup._FULL_ID.fullmatch, values)):
            raise Keep(reason)
        return sorted(values)

    before = ids()
    if not attached.issubset(before):
        raise Keep(reason)
    for item in docker.inspect("container", *before) if before else ():
        _consumer(item, path, job)
    if ids() != before:
        raise Keep(reason)
    docker.check_daemon()
    return host


def _checked_tree(path, anchor, tree, *, deleted=None, check=None):
    """Recheck after external probes. Unlink only if an apply log was supplied."""
    native = _ScratchNative()
    children = {}
    for key in tree:
        if key:
            base, _, name = key.rpartition("/")
            children.setdefault(base, []).append(name)

    def preflight(parent, name, key):
        stamp, meta, content = tree[key]
        if stat.S_ISLNK(stamp[2]):
            # Only generated trees can contain links. Unlink the directory entry, never its target.
            if (jobremoval._stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)) != stamp
                    or os.readlink(name, dir_fd=parent) != content):
                raise Keep("Ссылка изменилась после превью.")
            return
        directory = stat.S_ISDIR(stamp[2])
        with jobremoval._open_node(parent, name, native, anchor[2], directory=directory) as (fd, node, data):
            if jobremoval._stamp(node) != stamp or data != meta:
                raise Keep("Содержимое изменилось после превью.")
            if not key:
                native.private = not node.st_mode & 0o077
            if directory:
                names = sorted(children.get(key, ()))
                if sorted(os.listdir(fd)) != names:
                    raise Keep("Изменился состав каталога.")
                for child in names:
                    preflight(fd, child, f"{key}/{child}" if key else child)

    def check_chain(chain):
        if not os.path.samestat(root, path.parent.lstat()):
            raise Keep("Изменился временный корень.")
        for parent, name, node in chain:
            if not os.path.samestat(node, os.stat(name, dir_fd=parent, follow_symlinks=False)):
                raise Keep("Родительский каталог заменён.")

    def remove_dir(parent, name, key, chain):
        # Child removal changes the directory stamp. Pin its descriptor and
        # recheck the bindings of all ancestors before each destructive call.
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
        try:
            node = os.fstat(fd)
            if jobremoval._stamp(node) != tree[key][0] or native.mount(fd) != anchor[2]:
                raise Keep("Каталог изменился.")
            chain = (*chain, (parent, name, node))
            for child in sorted(children.get(key, ())):
                child_key = f"{key}/{child}" if key else child
                if stat.S_ISDIR(tree[child_key][0][2]):
                    remove_dir(fd, child, child_key, chain)
                else:
                    check_chain(chain)
                    preflight(fd, child, child_key)
                    if check:
                        check()
                    os.unlink(child, dir_fd=fd)
                    deleted.append(child_key)
            check_chain(chain)
            if check:
                check()
            os.rmdir(name, dir_fd=parent)  # fails closed on any new, unlisted entry
        finally:
            os.close(fd)
        deleted.append(key)

    with _parent(path) as parent:
        root = os.fstat(parent)
        if (root.st_dev, root.st_ino, native.mount(parent)) != anchor:
            raise Keep("Изменился временный корень.")
        preflight(parent, path.name, "")
        if deleted is None:
            return
        remove_dir(parent, path.name, "", ())
        try:
            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            if os.path.samestat(root, path.parent.lstat()):
                return
        raise Keep("Не подтверждено отсутствие исходного каталога.")


def _consume(store, job, rid, token):
    if not isinstance(token, str) or not jobcleanup._FULL_ID.fullmatch(token):
        raise JobSpaceError("Нужен исходный preview_token.")
    key = jobcleanup._hash(["path-purge-v1", token])
    with store.job_write():
        row = store.conn.execute(
            "SELECT plan,expires_at FROM job_cleanup_previews WHERE token=? AND workspace_id=? AND job_uid=?",
            (key, store.workspace_id, job.uid),
        ).fetchone()
        if not row or row["expires_at"] <= time.time() or json.loads(row["plan"])["resource_id"] != rid:
            raise JobSpaceError("Превью не найдено для этой регистрации, истекло или уже применялось.")
        store.conn.execute("DELETE FROM job_cleanup_previews WHERE token=?", (key,))
    return json.loads(row["plan"])["digest"], row["expires_at"]


def purge(store, job_id, resource_id, *, dry_run=True, preview_token="", runner=None):
    """Preview or consume one preview. Leave the registry entry and Docker objects intact."""
    if type(dry_run) is not bool or any(type(i) is not int or i < 1 for i in (job_id, resource_id)):
        raise JobSpaceError("Нужны точные номера работы и регистрации и логический dry_run.")
    job, row, rows = _target(store, job_id, resource_id)
    if not dry_run:
        expected, expires = _consume(store, job, resource_id, preview_token)
    result = jobcleanup._report(job, dry_run=dry_run, after_close=True, token="")
    result.update(can_apply=False, reason="", remaining=[], needs_reconcile=False)
    deleted = []
    try:
        before = resource_inventory._registry(store)
        path = _guard(store, job, row, rows)
        anchor, tree = _snapshot(path, job, row)
        host = _docker(path, job, rows, runner, tree)
        _idle(path)
        item = {**jobcleanup._identity(row), "entries": sorted(set(tree) - {""}),
                "bytes": sum(stamp[6] for stamp, _, _ in tree.values() if stat.S_ISREG(stamp[2]))}
        with store.job_write():
            current, registration, resources = _target(store, job_id, resource_id)
            if (before != resource_inventory._registry(store) or current.uid != job.uid
                    or current.lifecycle_token != job.lifecycle_token or registration != row or rows != resources):
                raise Keep("Работа или реестр изменились во время проверки.")
            _guard(store, current, registration, resources)
            review = "scratch_id" not in row["meta"] and path.name != jobspace.compose_project(job.uid)
            if review and (
                    current.prs != job.prs or current.records != job.records):
                raise Keep("Привязка PR или журнал изменились во время проверки.")
            proof = [str(store.path), store.workspace_id, current.uid, current.lifecycle_token,
                     job_access.cleanup_session(store, current), current.assigned_key, rows, cleanup_instructions.scope(store, current),
                     repr(anchor), tree, host]
            if review:
                proof.append([pr.model_dump() for pr in current.prs])
            digest = jobcleanup._hash(proof)
            if dry_run:
                _checked_tree(path, anchor, tree)
                token = secrets.token_hex(32)
                now = time.time()
                store.conn.execute("DELETE FROM job_cleanup_previews WHERE expires_at <= ?", (now,))
                store.conn.execute(
                    "INSERT INTO job_cleanup_previews(token,workspace_id,job_uid,expires_at,plan) VALUES(?,?,?,?,?)",
                    (jobcleanup._hash(["path-purge-v1", token]), store.workspace_id, job.uid, now + jobcleanup._TTL,
                     jobcleanup._json({"resource_id": resource_id, "digest": digest})))
                result.update(planned=[item], can_apply=True, preview_token=token)
            else:
                if expected != digest or expires <= time.time():
                    raise Keep("Снимок изменился или превью истекло.")
                _checked_tree(path, anchor, tree, deleted=deleted)
                result.update(removed=[item], needs_reconcile=True)
    except (Keep, OSError, ValueError, RuntimeError, KeyError, TypeError, sqlite3.Error) as exc:
        reason = str(exc)
        kept = jobcleanup._kept(row, reason)
        if deleted:
            kept.update(state="uncertain", deleted=[key or "." for key in deleted],
                        unchecked=sorted(key or "." for key in tree.keys() - set(deleted)))
        result.update(blocked=True, reason=reason, kept=[kept], remaining=[row["ref"]], planned=[],
                      can_apply=False, removed=[], preview_token="", needs_reconcile=False)
    return result
