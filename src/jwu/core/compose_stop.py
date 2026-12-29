"""Stop one registered Compose stand without loading Compose files or retiring resources."""
import json
import os
import pwd
import posixpath
import re
import sqlite3
import stat
import subprocess
from datetime import datetime
from pathlib import Path

from . import cleanup_instructions, job_access, jobcleanup, jobspace, resource_inventory, resource_paths
from .job_transfer import pending_operations

_PROJECT = "com.docker.compose.project"
_SERVICE = "com.docker.compose.service"
_DIR = _PROJECT + ".working_dir"
_FILES = _PROJECT + ".config_files"
_DEPENDS = "com.docker.compose.depends_on"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ID = jobcleanup._FULL_ID
# Empty means Docker's default SIGTERM. PostgreSQL images commonly request SIGINT (fast shutdown).
_STOP_SIGNALS = ("", "TERM", "SIGTERM", "15", "INT", "SIGINT", "2")
_UNKNOWN = "Не удалось полностью сверить стенд, его привязки и потребителей."
_CHANGED = "Снимок стенда изменился. Сверьте состояние и получите новое превью."
_ERRORS = (OSError, subprocess.TimeoutExpired, sqlite3.Error, ValueError, TypeError, KeyError,
           IndexError, AttributeError, RecursionError, jobspace.JobSpaceError)


def _require(ok, reason=_UNKNOWN):
    if not ok:
        raise jobcleanup._Keep(reason)


def _registration(store, number, rid, *, read_only):
    if not read_only:
        try:
            job_access.require_write(store, number, external=True, reconcile_closed=True)
        except ValueError as exc:
            raise jobcleanup._Keep("Проверьте исполнителя, статус и исходную версию работы.") from exc
    job = store.get_job(number)
    workspace = store.get_workspace(store.workspace_id)
    _require(job and workspace and not workspace.archived and job.status in ("active", "done"))
    owner = job_access.cleanup_session(store, job) if job.status == "done" else job.assigned_session
    # require_write also allows unassigned jobs. They have no authority here.
    _require(read_only or (owner and owner != "без имени" and job.lifecycle_token),
             "Нужен текущий исполнитель работы или уборки.")
    _require(not pending_operations(store, job), "Есть незавершённая операция работы.")
    rows = store.job_resources(number)
    project = jobspace.compose_project(job.uid)
    matches = [r for r in rows if r["kind"] == "compose" and r["ref"] == project]
    _require(len(matches) == 1 and matches[0]["id"] == rid
             and matches[0]["meta"].get("relation") == "owned"
             and not resource_inventory._shared(store, job, matches[0]),
             "Нет единственной собственной регистрации проекта Compose.")
    return job, rows, matches[0], [store.workspace_id, workspace.slug, job.uid, job.status,
                                  job.lifecycle_token, job.assigned_key, owner, cleanup_instructions.scope(store, job)]


# Select metadata in the Docker client. Never capture Config.Env, command lines or logs.
def _labels(field):
    keys = (jobspace.LABEL, _PROJECT, _DIR, _FILES, _SERVICE, _DEPENDS,
            "com.docker.compose.network", "com.docker.compose.volume")
    return ('{ {{range $k,$v := ' + field + '}}{{if eq $k ' + " ".join(map(json.dumps, keys))
            + '}}{{json $k}}:{{json $v}},{{end}}{{end}}"_":""}')


_CONTAINER = (
    '{"id":{{json .Id}},"name":{{json .Name}},"labels":' + _labels(".Config.Labels") +
    ',"created":{{json .Created}},"status":{{json .State.Status}},"running":{{json .State.Running}},'
    '"started":{{json .State.StartedAt}},"finished":{{json .State.FinishedAt}},'
    '"unstable":{{or .State.Paused .State.Restarting .State.Dead}},'
    '"auto":{{json .HostConfig.AutoRemove}},'
    '"stop_signal":{{if eq (index .Config "StopSignal") nil}}""{{else}}{{json .Config.StopSignal}}{{end}},'
    '"mounts":{{json .Mounts}},"binds":{{json .HostConfig.Binds}},'
    '"configured":{{json (index .HostConfig "Mounts")}},"from":{{json .HostConfig.VolumesFrom}},'
    '"links":{{json .HostConfig.Links}},"mode":{{json .HostConfig.NetworkMode}},'
    '"ipc":{{json .HostConfig.IpcMode}},"pid":{{json .HostConfig.PidMode}},'
    '"nets":{ {{range $k,$v := .NetworkSettings.Networks}}{{json $k}}:{{json $v.NetworkID}},{{end}}"":""}}'
)
_NETWORK = (
    '{"id":{{json .Id}},"name":{{json .Name}},"labels":' + _labels(".Labels") +
    ',"driver":{{json .Driver}},"scope":{{json .Scope}},'
    '"peers":[{{range $k,$v := .Containers}}{{json $k}},{{end}}""]}'
)
_VOLUME = (
    '{"id":{{json .Name}},"labels":' + _labels(".Labels") +
    ',"path":{{json .Mountpoint}},"driver":{{json .Driver}},"scope":{{json .Scope}},'
    '"created":{{json .CreatedAt}},"custom":{{if .Options}}true{{else}}false{{end}}}'
)


def _inspect(docker, kind, template, refs, *, key="id"):
    if not refs:
        return {}
    _require(len(refs) <= 128)
    cmd = docker.cmd(kind, "inspect", "--format", template, *sorted(refs))
    rows = [json.loads(line) for line in jobcleanup._read(docker.runner, cmd, _UNKNOWN).splitlines()]
    result = {r[key]: r for r in rows}
    _require(len(rows) == len(refs) and result.keys() == set(refs))
    return result


def _containers(docker):
    cmd = docker.cmd("container", "ls", "-aq", "--no-trunc")
    ids = jobcleanup._read(docker.runner, cmd, _UNKNOWN).split()
    _require(len(ids) == len(set(ids)) and all(_ID.fullmatch(cid) for cid in ids))
    rows = _inspect(docker, "container", _CONTAINER, ids)
    for row in rows.values():
        row["name"] = row["name"].removeprefix("/")
        _require(_NAME.fullmatch(row["name"]) and row["name"] not in rows)
        _require(isinstance(row["labels"], dict) and isinstance(row["nets"], dict)
                 and isinstance(row["mounts"], list))
        row["nets"].pop("", None)
        row["mounts"].sort(key=jobcleanup._json)
        for key in ("from", "binds", "configured", "links"):
            _require(row[key] is None or isinstance(row[key], list))
        _require(not row["from"], "Не исключена зависимость через volumes-from.")
    _require(len({r["name"] for r in rows.values()}) == len(rows))
    return rows


def _source(value):
    for prefix in ("/host_mnt/", "/run/desktop/mnt/host/"):
        if value.startswith(prefix):
            value = "/" + value[len(prefix):]
    _require(value.startswith("/") and not value.startswith("//") and posixpath.normpath(value) == value)
    return value


def _legacy_override(store, rows, job, path, cwd):
    """A legacy extra Compose file may be outside the tree. Never grant ownership of its parent."""
    if (not job or not re.fullmatch(r"[A-Z][A-Z0-9]+-\d+", job.task_key or "")
            or path.parent != Path(pwd.getpwuid(os.geteuid()).pw_dir) / "work/.tmp-work"
            or path.name != job.task_key.lower() + "-compose.override.yml"
            or not any(r["kind"] == "worktree" and r["ref"] == str(cwd)
                       and r["meta"].get("relation") == "owned" for r in rows)):
        return False
    registrations = [r for r in rows if r["kind"] == "compose"]
    if len(registrations) != 1 or len(store.list_jobs(task_key=job.task_key)) != 1:
        return False
    node = path.lstat()
    start = datetime.fromisoformat(job.created_at).timestamp()
    end = datetime.fromisoformat(registrations[0]["created_at"]).timestamp()
    # An override can legitimately change when the same stand is restarted by its owner.
    closed = next((datetime.fromisoformat(r.ts).timestamp() for r in reversed(job.records)
                   if r.kind == "summary"), end) if job.status == "done" else end
    return (node.st_uid == os.geteuid() and not node.st_mode & 0o022
            and start <= getattr(node, "st_birthtime", node.st_ctime) <= end and node.st_ctime <= closed)


def _created(raw):
    # Docker uses RFC3339Nano, while Python 3.10 accepts exactly 3 or 6 fractional digits.
    stamp = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:\d\d)", raw)
    _require(stamp)
    micros = (stamp[2] or "").ljust(6, "0")[:6]
    return datetime.fromisoformat(stamp[1] + "." + micros + stamp[3].replace("Z", "+00:00"))


def _external_override(store, rows, job, path, cwd, peers):
    """Prove a private input to this stand, without adopting the file or its directory."""
    from . import path_purge

    folder = path.parent
    if (not job or job.status != "done" or folder.parent not in path_purge._roots()
            or not any(r["kind"] == "worktree" and r["ref"] == str(cwd)
                       and r["meta"].get("relation") == "owned" for r in rows)
            or not peers or not all(_FILES in p["labels"] for p in peers.values())):
        return False
    stands = [r for r in rows if r["kind"] == "compose" and r["ref"] == jobspace.compose_project(job.uid)]
    if len(stands) != 1:
        return False
    stand, = stands
    start, registered = (datetime.fromisoformat(ts).timestamp() for ts in (job.created_at, stand["created_at"]))
    labelled = all(p["labels"].get(jobspace.LABEL) == str(job.uid) for p in peers.values())
    if not labelled:
        # Older Compose runs predate the job label. Require the exact project
        # namespace, a stopped stand, and timestamps from the original containers.
        if (not folder.name.startswith(stand["ref"] + "-") or not all(
                p["labels"].get(_PROJECT) == stand["ref"] and jobspace.LABEL not in p["labels"]
                and p["status"] == "exited" and p["running"] is False for p in peers.values())):
            return False
        times = [_created(p["created"]).timestamp() for p in peers.values()]
        closed = next((datetime.fromisoformat(r.ts).timestamp() for r in reversed(job.records)
                       if r.kind == "summary"), 0)
        if not times or not start <= registered <= min(times) <= max(times) <= closed:
            return False
        registered = min(times)
    directory, file = folder.lstat(), path.lstat()
    if (directory.st_uid != os.geteuid() or stat.S_IMODE(directory.st_mode) != 0o700
            or file.st_uid != os.geteuid() or stat.S_IMODE(file.st_mode) != 0o600
            or not start <= getattr(directory, "st_birthtime", directory.st_ctime) <= registered
            or not start <= getattr(file, "st_birthtime", file.st_ctime) <= file.st_ctime <= registered):
        return False
    names = [str(folder)]
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    if folder.is_relative_to(home):
        names.append("~/" + str(folder.relative_to(home)))
    mention = re.compile(r"(?<![\w./-])(?:" + "|".join(map(re.escape, names)) + r")(?=/|[.,;:)]?(?:\s|$))")
    if (not any(mention.search(r.text) and datetime.fromisoformat(r.ts).timestamp() >= start
                and (labelled or datetime.fromisoformat(r.ts).timestamp() <= closed) for r in job.records)
            or any(store.conn.execute("SELECT 1 FROM job_records WHERE job_id!=? AND instr(text,?) LIMIT 1",
                                      (job.uid, name)).fetchone() for name in names)):
        return False
    resource_inventory._check_paths(store, dict(id=0, kind="path", ref=str(folder), meta={}))
    return True


def _project_labels(peers, project, uid):
    """Compose records the -f list used to create each service, including later overrides."""
    first = next(iter(peers.values()))["labels"]
    for row in peers.values():
        tags = row["labels"]
        _require(tags.get(_PROJECT) == project and _NAME.fullmatch(tags.get(_SERVICE, "")),
                 "Не подтверждены проект или сервис Compose.")
        _require(tags.get(jobspace.LABEL, uid) == uid and
                 (jobspace.LABEL in tags) == (jobspace.LABEL in first),
                 "Метки jwu.job различаются или указывают на другую работу.")
        _require(tags.get(_DIR) == first.get(_DIR) and (_DIR in tags) == (_DIR in first),
                 "У сервисов Compose разные рабочие каталоги.")
        _require((_FILES in tags) == (_FILES in first) and
                 tags.get(_FILES, "").partition(",")[0] == first.get(_FILES, "").partition(",")[0],
                 "У сервисов Compose разные основные файлы проекта.")
    return first


def _paths(store, rows, runner, peers, job):
    """Bind each ordered Compose file list to live owned roots, without reading YAML."""
    roots, stamps = [], {}
    for row in rows:
        if row["kind"] not in ("worktree", "path") or row["meta"].get("relation") != "owned":
            continue
        resource_inventory._check_paths(store, row)
        root = resource_paths.canonical(row["ref"])
        node = root.lstat()
        _require(root.parent != root and stat.S_ISDIR(node.st_mode))
        roots.append(root)
        stamps[str(root)] = [node.st_dev, node.st_ino]
        if row["kind"] == "worktree":
            meta = row["meta"]
            try:
                identity = jobspace._checked_worktree(root, Path(meta["repo"]), meta["branch"], runner)
            except jobspace.JobSpaceError as exc:
                raise jobcleanup._Keep("Git не подтвердил исходную рабочую копию и ветку.") from exc
            _require(all(meta[k] == v for k, v in identity.registration_meta().items()))
            stamps[str(root)].extend([identity.head, identity.nodes])
    configs = set()
    for peer in peers.values():
        labels = peer["labels"]
        if jobspace.LABEL in labels and _DIR not in labels and _FILES not in labels:
            continue
        _require(_DIR in labels and _FILES in labels, "Не указаны рабочий каталог и файлы Compose.")
        configs.add((labels[_DIR], labels[_FILES]))
    for directory, config in sorted(configs):
        cwd = resource_paths.canonical(directory)
        files = [resource_paths.canonical(value) for value in config.split(",")]
        _require(cwd in roots and files[0].parent == cwd and len(set(files)) == len(files),
                 "Не подтверждены рабочая папка и файлы Compose.")
        for idx, path in enumerate(files):
            _require(path.suffix in (".yml", ".yaml") and (any(root in path.parents for root in roots)
                     or (idx > 0 and len(configs) == 1 and (
                         _legacy_override(store, rows, job, path, cwd)
                         or _external_override(store, rows, job, path, cwd, peers)))),
                     "Не подтверждена привязка файла Compose к рабочей копии или каталогу работы.")
            node = path.lstat()
            _require(stat.S_ISREG(node.st_mode) and node.st_nlink == 1)
            stamps[str(path)] = [node.st_dev, node.st_ino, node.st_size, node.st_mtime_ns, node.st_ctime_ns]
    return roots, stamps


def _mounts(row):
    """Include configured sources on stopped peers even when Docker has no live mount."""
    volumes, paths = set(), set()
    for m in row["mounts"] + (row["configured"] or []):
        _require(m["Type"] in ("volume", "bind", "tmpfs"))
        if m["Type"] == "bind":
            paths.add(_source(m["Source"]))
        elif m["Type"] == "volume":
            name = m.get("Name") or m.get("Source")
            if name:
                _require(_NAME.fullmatch(name))
                volumes.add(name)
    for bind in row["binds"] or []:
        value, sep, _ = bind.partition(":")
        if sep:
            if value.startswith("/"):
                paths.add(_source(value))
            else:
                _require(_NAME.fullmatch(value))
                volumes.add(value)
    return volumes, paths


def _resources(docker, peers, project, uid, roots):
    nets, volumes, sources = {}, {}, set()
    for row in peers.values():
        _require(row["nets"] and row["mode"] in row["nets"] and not row["links"])
        _require(not any(row[k].startswith("container:") for k in ("ipc", "pid")))
        for name, nid in row["nets"].items():
            _require(_NAME.fullmatch(name) and name.startswith(project + "_"))
            if nid:
                _require(_ID.fullmatch(nid) and nets.setdefault(nid, name) == name)
            else:
                _require(row["status"] == "exited")
        for mount in row["mounts"]:
            if mount["Type"] == "volume":
                name, path = mount["Name"], _source(mount["Source"])
                _require(_NAME.fullmatch(name) and mount["Driver"] == "local"
                         and volumes.setdefault(name, path) == path)
            elif mount["Type"] == "bind":
                path = resource_paths.canonical(_source(mount["Source"]))
                _require(any(root == path or root in path.parents for root in roots))
                node = path.lstat()
                _require(stat.S_ISDIR(node.st_mode) or stat.S_ISREG(node.st_mode))
                sources.add((str(path), node.st_dev, node.st_ino))
        names, binds = _mounts(row)
        _require(names <= volumes.keys() and binds <= {s[0] for s in sources})
    # After stop Docker may clear NetworkID on every endpoint. Rebind each name to its full ID.
    by_name = _inspect(docker, "network", _NETWORK, {n for row in peers.values() for n in row["nets"]}, key="name")
    networks = {}
    for name, net in by_name.items():
        nid = net["id"]
        _require(_ID.fullmatch(nid) and nid not in networks)
        networks[nid] = net
        labels = net["labels"]
        _require(name == project + "_" + labels["com.docker.compose.network"]
                 and net["driver"] == "bridge" and net["scope"] == "local"
                 and labels[_PROJECT] == project and labels.get(jobspace.LABEL, uid) == uid)
        connected = {cid for cid, row in peers.items() if row["running"] and nid in row["nets"].values()}
        _require(set(net.pop("peers")) - {""} == connected, "Сеть имеет чужие или неподтверждённые подключения.")
    _require(all(by_name[name]["id"] == nid for nid, name in nets.items()))
    data = _inspect(docker, "volume", _VOLUME, volumes)
    for name, volume in data.items():
        labels = volume["labels"]
        _require(volume["scope"] == "local" and volume["driver"] == "local" and volume["custom"] is False
                 and volume["created"] and volume["path"] == volumes[name] and labels.get(jobspace.LABEL, uid) == uid)
        _require((_ID.fullmatch(name) and _PROJECT not in labels) or
                 (labels[_PROJECT] == project and name == project + "_" + labels["com.docker.compose.volume"]))
    return networks, data, sorted(sources)


def _registered_volume(meta, volume):
    # Compare the original RFC3339Nano spelling; datetime alone would discard nanoseconds.
    created = meta.get("volume_created_at")
    reason = "Нет подтверждённой исходной даты создания тома или том заменён."
    _require(isinstance(created, str) and created == volume["created"], reason)
    stamp = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.\d{1,9})?(Z|[+-]\d\d:\d\d)", created)
    _require(stamp, reason)
    try:
        parsed = datetime.fromisoformat(stamp[1] + stamp[2].replace("Z", "+00:00"))
    except ValueError as exc:
        raise jobcleanup._Keep(reason) from exc
    _require(parsed.year > 1, reason)


def _owned_registration(store, job, docker, reg, meta):
    """A second registration must prove the same owner and the same Docker instance."""
    _require(reg["workspace_id"] == store.workspace_id and reg["job_id"] == job.uid
             and meta.get("relation") == "owned"
             and meta.get("docker") == [docker.endpoint, docker.daemon, docker.socket]
             and not jobcleanup._reservation(store, reg["id"]), "Есть другая регистрация ресурса стенда.")


def _foreign(store, job, project, rows, peers, networks, data, roots, docker):
    names = {r["name"] for r in peers.values()}
    nets = {n["name"] for n in networks.values()}
    # A separate override is a dependency, never an allowed bind-mount root.
    configs = {Path(p) for peer in peers.values() for p in peer["labels"].get(_FILES, "").split(",")[1:]}
    for cid, row in rows.items():
        if cid in peers:
            continue
        labels = row["labels"]
        _require(labels.get(jobspace.LABEL) != str(job.uid) and not row["name"].startswith((project + "-", project + "_")))
        _require(not nets.intersection(row["nets"]) and not networks.keys() & set(row["nets"].values())
                 and row["mode"] not in nets and not any(row["mode"] and nid.startswith(row["mode"]) for nid in networks),
                 "У сети стенда есть другой потребитель.")
        for key in ("mode", "ipc", "pid"):
            if row[key].startswith("container:"):
                ref = row[key].split(":", 1)[1].lstrip("/")
                _require(ref not in names and not any(i.startswith(ref) for i in peers))
        for link in row["links"] or []:
            _require(link.partition(":")[0].lstrip("/") not in names)
        volumes, paths = _mounts(row)
        _require(not volumes.intersection(data), "У тома стенда есть другой потребитель.")
        paths.update(_source(m["Source"]) for m in row["mounts"] if m["Type"] == "volume")
        if _DIR in labels:
            paths.add(_source(labels[_DIR]))
        if _FILES in labels:
            paths.update(_source(p) for p in labels[_FILES].split(","))
        for path in paths:
            _require(not any(posixpath.commonpath([path, v["path"]]) in (path, v["path"]) for v in data.values()))
            resolved = Path(path).resolve()
            _require(not any(resource_paths.overlaps(root, resolved) for root in (*roots, *configs)),
                     "Путь стенда используется другим контейнером.")
    for reg in store.conn.execute("SELECT id,workspace_id,job_id,kind,ref,meta FROM job_resources WHERE removed_at='' "
                                  "AND kind IN ('container','network','volume')"):
        kind, ref = reg["kind"], reg["ref"].removeprefix("/")
        meta = json.loads(reg["meta"] or "{}")
        ids, aliases = {"container": (peers, names), "network": (networks, nets), "volume": ({}, data)}[kind]
        if ref in aliases or any(i.startswith(ref) for i in ids) or meta.get(kind + "_id") in ids:
            _owned_registration(store, job, docker, reg, meta)
            _require(not ids or meta.get(kind + "_id") in ids, "Есть другая регистрация ресурса стенда.")
            if kind == "volume":
                _registered_volume(meta, data[ref])


def _revision(store, number, rid, *, read_only=False):
    # A full daemon sync and MCP telemetry write to the same WAL. Bind the
    # operation to its authority, registrations and path locks, not every write.
    _, _, _, authority = _registration(store, number, rid, read_only=read_only)
    return jobcleanup._hash([authority, resource_inventory._registry(store)])


def _snapshot(store, number, rid, runner, *, observation=None):
    revision = _revision(store, number, rid, read_only=observation is not None)
    job, registrations, resource, authority = _registration(store, number, rid, read_only=observation is not None)
    project, uid = resource["ref"], str(job.uid)
    docker = jobcleanup._Docker(runner)
    _require(resource["meta"].get("docker") == [docker.endpoint, docker.daemon, docker.socket],
             "Исходный Docker-хост, daemon или сокет изменился.")
    rows = _containers(docker)
    peers = {cid: row for cid, row in rows.items() if row["labels"].get(_PROJECT) == project}
    _require(peers, "Контейнеры проекта не найдены.")
    labels = _project_labels(peers, project, uid)
    legacy = jobspace.LABEL not in labels
    for row in peers.values():
        _require(row["unstable"] is False and row["status"] in ("running", "exited")
                 and row["running"] is (row["status"] == "running") and row["started"] and row["finished"])
        if row["running"]:
            _require(row.get("auto") is False, "Не подтверждено, что автоудаление контейнера отключено.")
            _require(row.get("stop_signal") in _STOP_SIGNALS, "Не подтверждён штатный сигнал остановки контейнера.")
    if observation is not None:
        observation.update(project=project, legacy=legacy, containers=[
            dict(container_id=cid, name=row["name"], status=row["status"], service=row["labels"][_SERVICE],
                 depends_on=row["labels"].get(_DEPENDS, ""), networks=row["nets"],
                 volumes=sorted(_mounts(row)[0])) for cid, row in sorted(peers.items())])
    roots, stamps = _paths(store, registrations, runner, peers, job)
    networks, data, sources = _resources(docker, peers, project, uid, roots)
    if observation is not None:
        files = dict.fromkeys(path for row in peers.values() for path in row["labels"].get(_FILES, "").split(",") if path)
        observation.update(working_dir=labels.get(_DIR, ""), config_files=list(files),
                           networks={net["name"]: nid for nid, net in networks.items()},
                           volumes=sorted(data), binds=[s[0] for s in sources])
    _foreign(store, job, project, rows, peers, networks, data, roots, docker)
    # A peer can acquire a mount or join a network during the filesystem and Docker probes.
    _require(_containers(docker) == rows, _CHANGED)
    docker.check_daemon()
    _require(revision == _revision(store, number, rid, read_only=observation is not None), _CHANGED)
    return docker, peers, jobcleanup._hash(["compose-stop-v1", authority, registrations, stamps,
                                           networks, data, sources]), project, legacy


def _order(peers):
    running = {cid: r["labels"] for cid, r in peers.items() if r["running"]}
    while running:
        deps = {d.partition(":")[0] for tags in running.values() for d in tags.get(_DEPENDS, "").split(",")}
        ready = sorted(cid for cid, tags in running.items() if tags[_SERVICE] not in deps)
        _require(ready, "Циклическая зависимость сервисов.")
        for cid in ready:
            yield cid
            del running[cid]


def _plan(peers, order):
    return [dict(container_id=i, name=peers[i]["name"], service=peers[i]["labels"][_SERVICE]) for i in order]


def inventory(store, job_id, resource_id, *, runner=None) -> dict:
    """Read-only, no actor or stop token. Only a complete double observation has a stable plan."""
    result = dict(job_id=job_id, resource_id=resource_id, read_only=True, complete=False, can_apply=False,
                  containers=[], planned=[], reason="", limits="Проверены локальный Docker и реестр Jwu. "
                  "Внешние клиенты, ссылки и процессы вне Docker не проверены.")
    try:
        _require(type(job_id) is int and type(resource_id) is int)
        args = store, job_id, resource_id, runner or jobcleanup._run
        _, peers, scope, _, _ = _snapshot(*args, observation=result)
        _, current, version, _, _ = _snapshot(*args, observation={})
        _require(scope == version and current == peers, _CHANGED)
        result.update(complete=True, planned=_plan(peers, _order(peers)),
                      snapshot_digest=jobcleanup._hash(["inventory", scope, peers]))
    except jobcleanup._Keep as exc:
        result["reason"] = str(exc)
    except _ERRORS:
        result["reason"] = _UNKNOWN
    return result


def stop(store, job_id, resource_id, *, dry_run=True, preview_token="", runner=None) -> dict:
    """Actor comes from job_access.actor. A refused or uncertain operation never advances to the next ID."""
    runner = runner or jobcleanup._run
    result = dict(job_id=job_id, resource_id=resource_id, dry_run=dry_run, can_apply=False, preview_token="",
                  planned=[], stopped=[], uncertain=[], partial=False, reason="")
    try:
        _require(type(job_id) is int and type(resource_id) is int and type(dry_run) is bool)
        if not dry_run:
            _require(isinstance(preview_token, str) and _ID.fullmatch(preview_token), "Нужно точное превью остановки.")
            # A pinned SQLite read snapshot masks assignment changes on other connections.
            _require(not store.conn.in_transaction, "Применение требует свежего соединения вне транзакции.")
        docker, peers, scope, project, legacy = _snapshot(store, job_id, resource_id, runner)
        order = list(_order(peers))
        token = jobcleanup._hash([scope, peers, order])
        result.update(project=project, legacy=legacy, planned=_plan(peers, order))
        if not order and dry_run:
            return dict(result, already_stopped=True, reason="Все контейнеры уже остановлены.")
        _require(order, "Все контейнеры уже остановлены.")
        if not dry_run:
            _require(preview_token == token, _CHANGED)
        for cid in order:
            docker, current, version, _, _ = _snapshot(store, job_id, resource_id, runner)
            _require(version == scope and current == peers, _CHANGED)
            if dry_run:
                result.update(can_apply=True, preview_token=token)
                return result
            result["uncertain"].append(cid)
            # Infinite daemon grace period: never escalate to SIGKILL. The local client is bounded.
            code, _ = runner(docker.cmd("container", "stop", "--timeout", "-1", cid))
            _, after, version, _, _ = _snapshot(store, job_id, resource_id, runner)
            _require(code == 0 and version == scope and cid in after and after[cid]["status"] == "exited",
                     "Остановка не подтверждена. Повторите осмотр перед следующим действием.")
            expected = peers[cid]
            _require(expected["nets"].keys() == after[cid]["nets"].keys()
                     and all(not nid or nid == expected["nets"][k] for k, nid in after[cid]["nets"].items()))
            expected.update(status="exited", running=False, finished=after[cid]["finished"], nets=after[cid]["nets"])
            _require(peers == after, _CHANGED)
            result["uncertain"].clear()
            result["stopped"].append(cid)
    except jobcleanup._Keep as exc:
        result["reason"] = str(exc)
    except _ERRORS:
        result["reason"] = _UNKNOWN
    result["partial"] = bool(result["reason"] and (result["stopped"] or result["uncertain"]))
    return result
