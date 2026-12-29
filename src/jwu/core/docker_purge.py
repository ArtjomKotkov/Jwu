"""Stop or remove one independently registered Docker object. Reconciliation is separate."""
import json
import re
import time
from datetime import datetime

from . import cleanup_instructions, compose_inventory, compose_purge, compose_stop, job_access, jobspace, resource_inventory
from . import jobcleanup as probe
from .job_transfer import pending_operations
from .jobremoval import Keep

_LOSSES = {
    "container": "Записываемый слой и журналы остановленного контейнера.",
    "image": "Локальный образ и его тег.",
    "network": "Локальная сеть и её настройки.",
    "volume": "Все данные тома. Docker удаляет том по имени, без атомарной проверки экземпляра.",
}
_INCOMPLETE = "Не удалось однозначно проверить объект Docker и всех его потребителей."
_SHARED = "Есть другая регистрация, потребитель или неоднозначная привязка Docker."
_CHANGED = "Нужно исходное точное превью: состояние или полномочия изменились."
_TTL = 180

# Project only dependency and identity fields. Other projects' command lines,
# environments, logs and health-check output must stay in the Docker client.
_CONTAINER = (
    '{"Id":{{json .Id}},"Name":{{json .Name}},"Image":{{json .Image}},"Created":{{json .Created}},'
    '"Config":{"Labels":{{json .Config.Labels}},"Image":{{json .Config.Image}},'
    '"StopSignal":{{if (index .Config "StopSignal")}}{{json .Config.StopSignal}}{{else}}""{{end}}},'
    '"State":{"Status":{{json .State.Status}},"Running":{{json .State.Running}},'
    '"Paused":{{json .State.Paused}},"Dead":{{json .State.Dead}},"Restarting":{{json .State.Restarting}},'
    '"StartedAt":{{json .State.StartedAt}},"FinishedAt":{{json .State.FinishedAt}}},'
    '"HostConfig":{"AutoRemove":{{json .HostConfig.AutoRemove}},"Binds":{{json .HostConfig.Binds}},'
    '"Mounts":{{json (index .HostConfig "Mounts")}},"Links":{{json .HostConfig.Links}},'
    '"VolumesFrom":{{json .HostConfig.VolumesFrom}},"NetworkMode":{{json .HostConfig.NetworkMode}},'
    '"PidMode":{{json .HostConfig.PidMode}},"IpcMode":{{json .HostConfig.IpcMode}}},'
    '"Mounts":{{json .Mounts}},"NetworkSettings":{"Networks":{{json .NetworkSettings.Networks}}}}'
)
_IMAGE = ('{"Id":{{json .Id}},"Config":{"Labels":{{json .Config.Labels}}},'
          '"RepoTags":{{json .RepoTags}},"RepoDigests":{{json .RepoDigests}}}')


def _require(ok, reason=_INCOMPLETE):
    if not ok:
        raise Keep(reason)


def _image_name(ref):
    name = ref.removeprefix("index.docker.io/").removeprefix("docker.io/").removeprefix("library/")
    return name if ":" in name.split("/")[-1] else name + ":latest"


def _image_alias(ref, name, identity):
    # containerd can publish a repo digest even for a purely local image.
    return ref.endswith("@sha256:" + identity) or bool(name and _image_name(ref) == _image_name(name))


def _unique(store, row, identity, name):
    kind = row["kind"]
    for peer in store.conn.execute(
        "SELECT ref,meta FROM job_resources WHERE kind=? AND id!=? AND removed_at=''",
        (kind, row["id"]),
    ):
        ref = peer["ref"].lstrip("/")
        meta = json.loads(peer["meta"] or "{}")
        _require(ref and ref not in (row["ref"], name), _SHARED)
        if kind != "volume":
            for value in (ref, meta.get(kind + "_id", ref)):
                _require(not identity.startswith(value.removeprefix("sha256:")), _SHARED)
        if kind == "image":
            _require(not _image_alias(ref, name, identity), _SHARED)


def _containers(docker):
    ids = probe._read(docker.runner, docker.cmd("container", "ls", "-aq", "--no-trunc"), _INCOMPLETE).split()
    _require(len(set(ids)) == len(ids) <= 128 and all(probe._FULL_ID.fullmatch(i) for i in ids))
    return list(compose_stop._inspect(docker, "container", _CONTAINER, ids, key="Id").values())


def _volume_free(peer, name, path):
    host = peer["HostConfig"]
    _require(host["VolumesFrom"] in (None, []) and isinstance(peer["Mounts"], list), _SHARED)
    _require(host["Binds"] is None or isinstance(host["Binds"], list))
    for actual, mounts in ((True, peer["Mounts"]), (False, host.get("Mounts"))):
        _require(mounts is None or isinstance(mounts, list))
        for mount in mounts or []:
            _require(mount["Type"] in ("volume", "bind", "tmpfs"))
            if mount["Type"] == "volume":
                alias = mount["Name"] if actual else mount["Source"]
                _require(compose_stop._NAME.fullmatch(alias) and alias != name, _SHARED)
            if mount["Type"] == "bind" or (mount["Type"] == "volume" and actual):
                _require(not compose_inventory._overlap(compose_stop._source(mount["Source"]), path), _SHARED)
    for bind in host["Binds"] or []:
        source, sep, _ = bind.partition(":")
        _require(source and sep and source != name, _SHARED)
        if source.startswith("/"):
            _require(not compose_inventory._overlap(compose_stop._source(source), path), _SHARED)


def _unused(kind, obj, name, peers):
    for peer in peers:
        if kind == "image":
            _require(probe._FULL_ID.fullmatch(peer["Image"].removeprefix("sha256:")))
            _require(peer["Image"] not in (obj["Id"], obj["Id"][7:]), _SHARED)
            _require(not _image_alias(peer["Config"]["Image"], name, obj["Id"][7:]), _SHARED)
        elif kind == "volume":
            _volume_free(peer, name, obj["Mountpoint"])
        elif kind == "network":
            mode = peer["HostConfig"]["NetworkMode"]
            _require(isinstance(mode, str) and mode and mode != name and not obj["Id"].startswith(mode), _SHARED)
            for alias, network in peer["NetworkSettings"]["Networks"].items():
                nid = network["NetworkID"]
                _require(nid == "" or probe._FULL_ID.fullmatch(nid))
                _require(alias not in (name, obj["Id"]) and nid != obj["Id"], _SHARED)
        elif peer["Id"] != obj["Id"]:
            host = peer["HostConfig"]
            _require(peer["Name"].removeprefix("/") not in (name, obj["Id"]), _SHARED)
            for key in ("NetworkMode", "PidMode", "IpcMode"):
                mode = host[key]
                if mode.startswith("container:"):
                    ref = mode.split(":", 1)[1].lstrip("/")
                    _require(ref != name and not obj["Id"].startswith(ref), _SHARED)
            for ref in (host["VolumesFrom"] or []) + (host["Links"] or []):
                source = ref.split(":", 1)[0].lstrip("/")
                _require(source != name and not obj["Id"].startswith(source), _SHARED)


def _network(docker, identity, ref):
    obj, = docker.inspect("network", identity)
    _require(obj["Driver"] == "bridge" and obj["Scope"] == "local" and obj["Containers"] == {}
             and obj["Name"] not in ("bridge", "host", "none"), _SHARED)
    # A Docker network lookup can fall back from a full ID to a name.
    cmd = docker.cmd("network", "ls", "--no-trunc", "--format", "{{.ID}} {{.Name}}")
    matches = []
    for line in probe._read(docker.runner, cmd, _INCOMPLETE).splitlines():
        other, alias = line.split()
        _require(probe._FULL_ID.fullmatch(other))
        if other == identity or alias in (obj["Name"], identity, ref) or other.startswith(ref):
            matches.append((other, alias))
    _require(matches == [(identity, obj["Name"])], _SHARED)
    return obj


def _container(peers, identity, ref):
    obj, = [c for c in peers if c["Id"] == identity]
    _require(not any(c["Id"] != identity and (c["Id"].startswith(ref) or c["Name"].removeprefix("/") == ref)
                     for c in peers), _SHARED)
    state = obj["State"]
    _require(state["Status"] in ("running", "exited", "created") and obj["HostConfig"]["AutoRemove"] is False
             and state["Running"] is (state["Status"] == "running")
             and all(state[k] is False for k in ("Paused", "Dead", "Restarting")),
             "Не подтверждено устойчивое состояние контейнера без автоудаления.")
    obj["Mounts"].sort(key=probe._json)  # Docker does not guarantee mount order.
    return obj


def _target(docker, row, uid, peers):
    kind, ref, meta = row["kind"], row["ref"], row["meta"]
    if kind == "volume":
        _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]+", ref) and not probe._FULL_ID.fullmatch(ref))
        obj = compose_inventory._volume(docker, ref)
        _require(meta.get("volume_created_at") == obj["CreatedAt"], "Нет исходной даты создания тома или том заменён.")
        _require(datetime.fromisoformat(obj["CreatedAt"].replace("Z", "+00:00")).tzinfo)
        _require(obj["Driver"] == obj["Scope"] == "local" and obj["Options"] in (None, {})
                 and "com.docker.volume.anonymous" not in obj["Labels"])
        identity = name = ref
    else:
        identity = meta.get(kind + "_id", "")
        _require(probe._FULL_ID.fullmatch(identity), "Нет полного исходного ID Docker.")
        if kind == "image":
            iid = "sha256:" + identity
            obj = compose_stop._inspect(docker, kind, _IMAGE, [iid], key="Id")[iid]
            tags = obj["RepoTags"]
            _require(tags is None or isinstance(tags, list) and len(tags) <= 1, _SHARED)
            name = tags[0] if tags else ""
            digests = obj["RepoDigests"]
            _require(digests in (None, []) or (name and digests == [name.rpartition(":")[0] + "@" + iid]), _SHARED)
            _require(ref in (identity, obj["Id"]) or (name and _image_name(ref) == _image_name(name)))
        else:
            obj = _container(peers, identity, ref) if kind == "container" else _network(docker, identity, ref)
            name = obj["Name"].removeprefix("/")
            _require(compose_stop._NAME.fullmatch(name) and (ref == name or (len(ref) >= 12 and identity.startswith(ref))))
    labels = (obj["Config"] if kind in ("container", "image") else obj)["Labels"]
    _require(isinstance(labels, dict) and labels.get(jobspace.LABEL) == str(uid)
             and not any(k.startswith(("com.docker.compose.", "com.docker.swarm.", "com.docker.stack.")) for k in labels),
             "Нет точной метки работы или ресурс управляется Compose/Swarm.")
    _unused(kind, obj, name, peers)
    return obj, identity, name


def _no_builds(docker):
    # The daemon reports active cache records separately from ordinary containers.
    cmd = docker.cmd("system", "df", "--format", "{{json .}}")
    rows = [json.loads(line) for line in probe._read(docker.runner, cmd, _INCOMPLETE).splitlines()]
    active, = [row["Active"] for row in rows if row["Type"] == "Build Cache"]
    _require(str(active) == "0", _SHARED)


def _not_base(docker, images, target):
    # Parent is frequently empty with BuildKit. Reject a matching layer
    # prefix, including a derived image which only changed its configuration.
    template = '{"Id":{{json .Id}},"Layers":{{json .RootFS.Layers}}}'
    rows = compose_stop._inspect(docker, "image", template, images, key="Id")
    for row in rows.values():
        _require(isinstance(row["Layers"], list) and row["Layers"]
                 and all(compose_purge._IMAGE_ID.fullmatch(layer) for layer in row["Layers"]))
    layers = rows[target]["Layers"]
    _require(all(row["Layers"][:len(layers)] != layers for iid, row in rows.items() if iid != target), _SHARED)


def _check_recovered_use(docker, kind, obj, name, *, listed=None):
    """Recheck build dependencies on recovery and every subsequent stop/purge snapshot."""
    labels = (obj["Config"] if kind in ("container", "image") else obj)["Labels"]
    _require(not any(key.startswith(("com.docker.buildx.", "com.docker.buildkit.", "org.mobyproject.buildkit."))
                     for key in labels) and not name.startswith("buildx_buildkit_"), _SHARED)
    _no_builds(docker)
    if kind == "image":
        images = compose_purge._listing(docker, kind) if listed is None else listed
        _not_base(docker, images, obj["Id"])


def _recovery_observation(store, job, row, runner):
    kind, ref, meta = row["kind"], row["ref"], row["meta"]
    docker = probe._Docker(runner)
    _require(meta["docker"] == [docker.endpoint, docker.daemon, docker.socket],
             "Текущий Docker-хост не совпадает с записью")
    listed = compose_purge._listing(docker, kind)
    identity = ref if kind == "volume" else meta[kind + "_id"]
    target = "sha256:" + identity if kind == "image" else identity
    if target not in listed:
        # A missing immutable ID alone cannot rule out reuse of the registered name.
        _no_builds(docker)
        _unique(store, row, identity, ref)
        resource_inventory._absent_docker(row, runner)
        docker.check_daemon()
        return {"state": "absent"}

    obj, identity, name = _target(docker, row, job.uid, _containers(docker))
    _unique(store, row, identity, name)
    _check_recovered_use(docker, kind, obj, name, listed=listed)
    state = "present"
    if kind == "container":
        state = "running" if obj["State"]["Running"] else "stopped"
        if state == "running":
            _require(obj["Config"].get("StopSignal", "") in ("", "TERM", "SIGTERM", "15"),
                     "Не подтверждён штатный сигнал SIGTERM для остановки.")
    docker.check_daemon()
    return {"state": state, "identity": probe._hash([store.workspace_id, job.uid, row, obj])}


def recovery_identity(store, job, row, runner=None):
    """Observe a lost registration. The digest is evidence only, never a purge token."""
    from . import cleanup_proof

    try:
        kind, meta, rid = row["kind"], row["meta"], row["id"]
        _require(kind in _LOSSES and meta["relation"] == "owned" and row["removed_at"] == ""
                 and type(rid) is int and rid > 0 and row["job_id"] == job.id)
        if kind == "volume":
            _require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]+", row["ref"])
                     and not probe._FULL_ID.fullmatch(row["ref"])
                     and datetime.fromisoformat(meta["volume_created_at"].replace("Z", "+00:00")).tzinfo)
        else:
            _require(probe._FULL_ID.fullmatch(meta[kind + "_id"]))

        def check_binding():
            _require(store.job_uid(job.id) == job.uid and cleanup_proof.matches(store, job, row)
                     and not store.conn.execute("SELECT 1 FROM job_resources WHERE id=?", (rid,)).fetchone()
                     and not resource_inventory._shared(store, job, row), _SHARED)

        before = resource_inventory._registry(store)
        check_binding()
        args = store, job, row, runner or probe._run
        result = _recovery_observation(*args)
        _require(_recovery_observation(*args) == result, _CHANGED)
        check_binding()
        _require(resource_inventory._registry(store) == before, _CHANGED)
        return result
    except (*compose_stop._ERRORS, OverflowError, RuntimeError):
        raise Keep(_INCOMPLETE) from None


def _snapshot(store, job_id, resource_id, runner, stopping, manual=None):
    before = resource_inventory._registry(store)
    job = store.get_job(job_id)
    workspace = store.get_workspace(store.workspace_id)
    _require(workspace and not workspace.archived and job and job.status == "done" and
             (manual is not None or job_access.cleanup_session(store, job) not in ("", "без имени")),
             "Нужна закрытая назначенная работа в действующем workspace.")
    try:
        job_access.require_write(store, job_id, external=True, reconcile_closed=True)
    except ValueError as exc:
        raise Keep(str(exc)) from exc
    _require(not pending_operations(store, job), "У работы есть незавершённая операция.")
    row = next((r for r in store.job_resources(job_id) if r["id"] == resource_id), None)
    _require(row and row["kind"] in _LOSSES and row["meta"].get("relation") == "owned",
             "Нет отдельной собственной регистрации Docker за этой работой.")
    kind = row["kind"]
    if manual is not None:
        _require(not stopping and kind in ("container", "volume")
                 and manual[:3] == (job.uid, job.lifecycle_token, row) and row["meta"].get("owner_verified") is True,
                 _CHANGED)
    _require(not stopping or kind == "container", "Остановить можно только отдельный контейнер.")
    docker = probe._Docker(runner)
    _require(row["meta"].get("docker") == [docker.endpoint, docker.daemon, docker.socket],
             "Исходный Docker-хост, daemon или сокет не совпадает.")
    obj, identity, name = _target(docker, row, job.uid, _containers(docker))
    if row["meta"].get("owner_verified") is True:
        _require(probe._hash(obj) == row["meta"].get("owner_fingerprint"), _CHANGED)
    if manual is not None:
        _require(cleanup_instructions.scope(store, job) == manual[3], _CHANGED)
    _unique(store, row, identity, name)
    if row["meta"].get("recovered") is True:
        _check_recovered_use(docker, kind, obj, name)
    target = name if kind == "volume" else obj["Id"]
    cmd = docker.cmd(kind, "rm", *(["--no-prune"] if kind == "image" else []), target)
    item = {**probe._identity(row), "action": "remove", "docker_id": target, "name": name,
            "daemon": docker.daemon, "losses": [_LOSSES[kind]]}
    if kind == "container":
        running = obj["State"]["Running"]
        _require(stopping or not running, "Сначала отдельно остановите контейнер.")
        if stopping:
            if running:
                _require(obj["Config"].get("StopSignal", "") in ("", "TERM", "SIGTERM", "15"),
                         "Не подтверждён штатный сигнал SIGTERM для остановки.")
            item.update(action="stop", status=obj["State"]["Status"], losses=[])
            cmd = docker.cmd("container", "stop", "--timeout", "-1", identity)
    if kind == "volume":
        item["created_at"] = obj["CreatedAt"]
    scope = probe._hash(["docker-purge-v2", str(store.path), store.workspace_id, workspace.slug, job.uid,
                         job.lifecycle_token, job.assigned_key, job.closing_session, cleanup_instructions.scope(store, job),
                         row, name, cmd, obj.get("State", {}).get("StartedAt")])
    digest = probe._hash([scope, obj, item])
    docker.check_daemon()
    _require(before == resource_inventory._registry(store) and not pending_operations(store, job), _CHANGED)
    job_access.require_write(store, job_id, external=True, reconcile_closed=True)
    return item, digest, cmd, scope


def purge(store, job_id, resource_id, *, dry_run=True, preview_token="", runner=None):
    """A successful command still requires an independent absence check by the caller."""
    return _operate(store, job_id, resource_id, dry_run, preview_token, runner, stopping=False)


def stop(store, job_id, resource_id, *, dry_run=True, preview_token="", runner=None):
    """Stop one running container without escalation. Never remove it in this step."""
    return _operate(store, job_id, resource_id, dry_run, preview_token, runner, stopping=True)


def _operate(store, job_id, resource_id, dry_run, preview_token, runner, *, stopping, manual=None):
    runner = runner or probe._run
    result = dict(job_id=job_id, resource_id=resource_id, dry_run=dry_run, can_apply=False,
                  planned=[], kept=[], reason="", preview_token="", applied=False, uncertain=[], reconcile_required=False)
    if stopping:
        result["already_stopped"] = False
    try:
        _require(type(dry_run) is bool and type(job_id) is int and type(resource_id) is int
                 and min(job_id, resource_id) > 0 and not store.conn.in_transaction)
        _require(dry_run or (isinstance(preview_token, str) and probe._FULL_ID.fullmatch(preview_token)), _CHANGED)
        issued = int(time.time()) if dry_run else int(preview_token[:8], 16)
        _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
        args = store, job_id, resource_id, runner, stopping, manual
        item, digest, cmd, scope = _snapshot(*args)
        token = f"{issued:08x}" + probe._hash([issued, digest])[:56]
        _require(dry_run or token == preview_token, _CHANGED)
        _require(_snapshot(*args) == (item, digest, cmd, scope), _CHANGED)
        _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
        if stopping and item["status"] != "running":
            return {**result, "already_stopped": True}
        result.update(planned=[item], expires_at=issued + _TTL)
        if dry_run:
            return {**result, "can_apply": True, "preview_token": token}
        result.update(uncertain=[item], reconcile_required=not stopping)
        code, _ = runner(cmd)
        if stopping:
            after, _, _, current = _snapshot(*args)
            _require(code == 0 and current == scope and after["status"] == "exited",
                     "Остановка исходного контейнера не подтверждена. Нужна повторная проверка.")
            return {**result, "applied": True, "already_stopped": True, "uncertain": []}
        _require(code == 0, "Docker не подтвердил удаление. Сверьте объект и регистрацию.")
        return {**result, "applied": True, "uncertain": []}
    except Keep as exc:
        reason = str(exc)
    except compose_stop._ERRORS:
        reason = _INCOMPLETE
    if not result["uncertain"]:
        result["kept"].append({"resource_id": resource_id, "reason": reason})
    return {**result, "reason": reason}
