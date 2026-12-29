"""Exact removal of one stopped Compose project. Registry reconciliation is separate."""
import fcntl
import json
import os
import re
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from . import compose_stop as stand
from . import jobcleanup, jobspace
from .compose_stop import _CHANGED, _ID, _NAME, _PROJECT, _SERVICE, _require

_TTL = 180
_ANON = "com.docker.volume.anonymous"
_IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
# Keep a labelled network visible to reconcile until even the unlabelled volumes are gone.
_KINDS = ("container", "volume", "image", "network")
_BAD_MANIFEST = "Не подтверждён исходный список объектов Compose. Сохраните регистрацию для ручной сверки."
_RISK = ("Удаление необратимо: будут потеряны слои и журналы контейнеров, собственные образы "
         "и все данные томов. Резервные копии и потребители вне Docker не проверены. "
         "Docker не обеспечивает атомарность: том удаляется по имени, возможна подмена между "
         "проверкой и удалением. При ошибке часть объектов может уже отсутствовать.")

# Never request the environment, build arguments, command lines, logs or volume options.
_USE = ('{"id":{{json .Id}},"image":{{json .Image}},"ref":{{json .Config.Image}},'
        '"auto":{{json .HostConfig.AutoRemove}},"created":{{json .Created}},'
        '"declared":{{json (index .Config "Volumes")}}}')
_IMAGE = ('{"id":{{json .Id}},"labels":' + stand._labels(".Config.Labels") +
          ',"tags":{{json .RepoTags}},"digests":{{json .RepoDigests}}}')
_VOLUME = (stand._VOLUME[:-1] +
           ',"anonymous":{{$anon := false}}{{range $k,$v := .Labels}}{{if eq $k "' +
           _ANON + '"}}{{$anon = true}}{{end}}{{end}}{{$anon}},'
           '"config":{{if .Labels}}{{json (index .Labels "com.docker.compose.config-hash")}}{{else}}null{{end}}}')


def _listing(docker, kind, project=None):
    args = [kind, "ls", "--quiet"]
    if kind in ("image", "container"):
        args.append("--all")
    if kind != "volume":
        args.append("--no-trunc")
    if project:
        args.extend(["--filter", f"label={_PROJECT}={project}"])
    refs = jobcleanup._read(docker.runner, docker.cmd(*args), stand._UNKNOWN).split()
    pattern = {"image": _IMAGE_ID, "volume": _NAME}.get(kind, _ID)
    _require(all(pattern.fullmatch(ref) for ref in refs) and (kind == "image" or len(refs) == len(set(refs))))
    return set(refs)


def _key(store, uid, rid):
    return store.workspace_meta_key(f"compose-purge:{uid}:{rid}")


def has_manifest(store, job_id, resource_id):
    """Route next to purge (not stop) if normal reconciliation found a remainder."""
    uid = store.job_uid(job_id)
    return uid is not None and store.get_meta(_key(store, uid, resource_id)) is not None


def _binding(store, job, row, *, legacy=False):
    from . import job_access
    if legacy:
        return jobcleanup._hash(["compose-purge-v2", str(store.path), store.workspace_id, job.uid, job.id,
                                 job.status, job.lifecycle_token, job.assigned_key, job_access.cleanup_origin(store, job), row])
    return jobcleanup._hash(["compose-purge-v3", store.get_meta("storage:database_id"), store.workspace_id,
                             job.uid, job.lifecycle_token, row])


def _load(store, job, row):
    raw = store.get_meta(_key(store, job.uid, row["id"]))
    if raw is None:
        return None
    try:
        saved = json.loads(raw)
        checksum = saved.pop("checksum")
        _require(checksum == jobcleanup._hash(saved) and saved["version"] in (1, 2, 3)
                 and saved["binding"] == _binding(store, job, row, legacy=saved["version"] < 3)
                 and set(saved["members"]) == set(saved["gone"]) == set(_KINDS)
                 and _ID.fullmatch(saved["roots"]) and _ID.fullmatch(saved["config"])
                 and re.fullmatch("[0-9a-f]{32}", saved["attempt"])
                 and saved["members"]["container"] and saved["members"]["network"], _BAD_MANIFEST)
        for kind, members in saved["members"].items():
            pattern = {"volume": _NAME, "image": _IMAGE_ID}.get(kind, _ID)
            _require(len(members) <= 128 and all(pattern.fullmatch(k) and _ID.fullmatch(v)
                                                 for k, v in members.items()), _BAD_MANIFEST)
            _require(set(saved["gone"][kind]) <= members.keys(), _BAD_MANIFEST)
        if saved["version"] >= 2:
            _require(saved["configs"].keys() == saved["members"]["container"].keys()
                     and all(_ID.fullmatch(v) for v in saved["configs"].values()), _BAD_MANIFEST)
        return saved
    except stand._ERRORS as exc:
        raise jobcleanup._Keep(_BAD_MANIFEST) from exc


def _present(docker, members, containers=None):
    """Unfiltered lists are essential: even anonymous volumes and untagged images count."""
    present = {}
    for kind, refs in members.items():
        current = containers if kind == "container" and containers is not None else _listing(docker, kind)
        present[kind] = refs.keys() & current
    return present


def verify_absent(store, job, row, runner):
    """Bind ordinary reconcile to a fresh independent absence proof, including crash windows."""
    try:
        saved = _load(store, job, row)
        if saved is None:
            return None
        docker = jobcleanup._Docker(runner)
        _require(row["meta"]["docker"] == [docker.endpoint, docker.daemon, docker.socket], _CHANGED)
        for _ in range(2):
            _require(not any(_present(docker, saved["members"]).values()),
                     "Остались объекты из исходного списка Compose. Повторите превью удаления.")
            docker.check_daemon()
        return jobcleanup._hash(saved)
    except stand._ERRORS as exc:
        raise jobcleanup._Keep(_BAD_MANIFEST) from exc


@contextmanager
def _exclusive(store, *, registration=False):
    # Registrations may coexist, but must not slip between the last scan and Docker rm.
    # The kernel releases this directory lock even on abrupt process death.
    fd = os.open(Path(store.path).parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            mode = fcntl.LOCK_SH if registration else fcntl.LOCK_EX
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            if registration:
                from .store import JobWorktreeConflict
                raise JobWorktreeConflict("Идёт уборка Compose. Повторите регистрацию после сверки.") from exc
            raise jobcleanup._Keep("Уже выполняется уборка Compose. Повторите осмотр позже.") from exc
        yield
    finally:
        os.close(fd)


def _checkpoint(store, number, rid, snapshot, revision, gone):
    """Commit provenance before the first rm. Never persist raw inspect data, paths or tokens."""
    with store.job_write():
        _require(stand._revision(store, number, rid) == revision, _CHANGED)
        job, _, row, _ = stand._registration(store, number, rid, read_only=False)
        prior = _load(store, job, row)
        _require(job.status == "done" and prior == snapshot["manifest"], _CHANGED)
        saved = dict(prior) if prior else {
            "version": 3, "binding": _binding(store, job, row), "configs": snapshot["configs"],
            "roots": snapshot["roots"], "config": snapshot["config"],
            "members": {k: {ref: jobcleanup._hash(obj) for ref, obj in snapshot[k].items()} for k in _KINDS},
        }
        saved["gone"] = {k: sorted(ref for ref in saved["members"][k]
                                   if ref not in snapshot[k] or (k, ref) in gone) for k in _KINDS}
        saved["attempt"] = prior["attempt"] if gone else uuid4().hex
        value = jobcleanup._json(dict(saved, checksum=jobcleanup._hash(saved)))
        store.conn.execute("INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                           (_key(store, job.uid, rid), value))
        revision = stand._revision(store, number, rid)
    snapshot["manifest"] = saved
    return revision


def _owners(peers, project, uid):
    _require(peers, "Нет остановленных контейнеров, подтверждающих принадлежность проекта.")
    stand._project_labels(peers, project, uid)
    for row in peers.values():
        _require(row["status"] == "exited" and row["running"] is False and row["unstable"] is False
                 and row["use"]["auto"] is False
                 and row["started"] and row["finished"], "Сначала отдельно остановите весь проект Compose.")


def _volumes(peers, data, volumes):
    _require(len({v["path"] for v in volumes.values()}) == len(volumes))
    for name, volume in volumes.items():
        _require({k: volume[k] for k in data[name]} == data[name], _CHANGED)
        _require(volume["anonymous"] is bool(_ID.fullmatch(name)))
        _require(volume["path"].endswith("/" + name + "/_data"))
        users = [(row, m) for row in peers.values() for m in row["mounts"]
                 if m["Type"] == "volume" and m["Name"] == name]
        _require(users and all(m["Source"] == volume["path"] for _, m in users))
        created = stand._created(volume["created"])
        if not volume["anonymous"]:
            continue
        # An anonymous label survives reuse by a later container. Require an implicit
        # Docker mount created together with its only consumer, never an explicit source.
        _require(len(users) == 1 and "com.docker.compose.volume" not in volume["labels"])
        row, mount = users[0]
        consumer = stand._created(row["use"]["created"])
        explicit, _ = stand._mounts({**row, "mounts": []})
        _require(abs((created - consumer).total_seconds()) < 1
                 and name not in explicit and isinstance(row["use"]["declared"], dict)
                 and mount["Destination"] in row["use"]["declared"],
                 "Не подтверждено создание анонимного тома этим контейнером.")


def _repo(ref):
    ref = ref.removeprefix("index.docker.io/").removeprefix("docker.io/").removeprefix("library/")
    return ref.split("@")[0].split(":")[0]


def _images(store, job, docker, project, images, peers, uses, *, verified):
    uid = str(job.uid)
    aliases = {}
    digests = {}
    for iid, image in images.items():
        labels = image["labels"]
        service = labels[_SERVICE]
        repo = project + "-" + service
        _require(labels[_PROJECT] == project and labels.get(jobspace.LABEL, uid) == uid
                 and _NAME.fullmatch(service) and image["tags"] == [repo + ":latest"]
                 and (image["digests"] is None or isinstance(image["digests"], list))
                 and all(d.startswith(repo + "@") and _IMAGE_ID.fullmatch(d.partition("@")[2])
                         for d in image["digests"] or [])
                 and (verified or any(r["labels"][_SERVICE] == service and r["use"]["image"] == iid
                                      and r["use"]["ref"] in (repo, repo + ":latest") for r in peers.values())),
                 "Нет точного подтверждения собственного образа сервиса или есть другие теги.")
        _require(repo not in aliases, "Неоднозначный образ сервиса Compose.")
        aliases[repo] = iid
        for digest in image["digests"] or []:
            digests[digest.partition("@")[2]] = iid
    for row in peers.values():
        use = row["use"]
        if _repo(use["ref"]).startswith(project + "-"):
            _require(aliases.get(_repo(use["ref"])) == use["image"],
                     "Образ с именем проекта не подтверждён по полному ID и меткам Compose.")
    for cid, use in uses.items():
        _require(_IMAGE_ID.fullmatch(use["image"]) and use["ref"])
        if cid not in peers:
            _require(use["image"] not in images and _repo(use["ref"]) not in aliases,
                     "Образ используется другим контейнером.")
    # Keep the registry intact. The normal next step reconciles the image only
    # once the Compose manifest and an independent Docker listing prove absence.
    registered = {}
    for reg in store.conn.execute("SELECT id,workspace_id,job_id,ref,meta FROM job_resources "
                                  "WHERE kind='image' AND removed_at=''"):
        ref = reg["ref"]
        meta = json.loads(reg["meta"] or "{}")
        stable = meta.get("image_id", "")
        by_name = aliases.get(_repo(ref))
        by_digest = digests.get(ref.rpartition("@")[2])
        matches = {iid for iid in images if iid in (by_name, by_digest) or iid[7:].startswith(ref.removeprefix("sha256:"))
                   or (stable and iid[7:].startswith(stable.removeprefix("sha256:"))) or ref.endswith("@" + iid)}
        if not matches:
            continue
        stand._owned_registration(store, job, docker, reg, meta)
        iid = "sha256:" + stable
        _require(matches == {iid} and iid not in registered
                 and (ref in (iid, stable) or (by_name == iid and ref in (_repo(ref), _repo(ref) + ":latest"))),
                 "Не подтверждена однозначная регистрация образа Compose по полному ID.")
        registered[iid] = reg["id"]
    return registered


def _scan(store, number, rid, runner, original=None, gone=(), *, read_only=False):
    """Rebuild the authorized remainder, retaining original provenance after container removal."""
    revision = stand._revision(store, number, rid, read_only=read_only)
    job, registrations, resource, authority = stand._registration(store, number, rid, read_only=read_only)
    # _registration already authenticates mutations. Inventory must work before recovery.
    _require(job.status == "done", "Нужна закрытая работа.")
    saved = _load(store, job, resource)
    if original:
        _require(saved == original["manifest"], _CHANGED)
    project, uid = resource["ref"], str(job.uid)
    docker = jobcleanup._Docker(runner)
    _require(resource["meta"].get("docker") == [docker.endpoint, docker.daemon, docker.socket],
             "Исходный Docker-хост, daemon или сокет изменился.")
    rows = stand._containers(docker)
    uses = stand._inspect(docker, "container", _USE, rows)
    peers = {cid: dict(row, use=uses[cid]) for cid, row in rows.items() if row["labels"].get(_PROJECT) == project}
    owners = original["container"] if original else peers
    if owners or not saved:
        _owners(owners, project, uid)
    roots, stamps = stand._paths(store, registrations, runner, owners, job)
    root_identity = jobcleanup._hash([[r for r in registrations if r["kind"] in ("path", "worktree")],
                                     {str(path): stamps[str(path)] for path in roots}])
    config = jobcleanup._hash(stamps)
    # A restart may leave only services that never used an already removed peer's override.
    configs = {cid: jobcleanup._hash([(p, stamps[p]) for p in row["labels"].get(stand._FILES, "").split(",") if p])
               for cid, row in owners.items()}
    scope = jobcleanup._hash([str(store.path), number, rid, authority, registrations, stamps])
    if saved:
        # Once every container has gone no file label is available or needed:
        # the immutable daemon identities and registered roots remain the authority.
        _require(root_identity == saved["roots"], _CHANGED)
        if saved["version"] == 1:
            _require(not owners or config == saved["config"], _CHANGED)
        else:
            _require(all(saved["configs"].get(cid) == proof for cid, proof in configs.items()), _CHANGED)
        live = _present(docker, saved["members"], rows.keys())
        _require(all(live[k].isdisjoint(saved["gone"][k]) for k in _KINDS),
                 "Ранее удалённый объект появился снова. Нужна отдельная сверка.")
        names = live["volume"]
    if original:
        _require(scope == original["scope"], _CHANGED)
        expected = {kind: {k: v for k, v in original[kind].items() if (kind, k) not in gone}
                    for kind in _KINDS}
        _require(peers == expected["container"], _CHANGED)
        if not saved:
            names = expected["volume"].keys()
    elif not saved:
        networks, data, _ = stand._resources(docker, peers, project, uid, roots)
        names = data.keys()

    nets = stand._inspect(docker, "network", stand._NETWORK, _listing(docker, "network", project))
    for net in nets.values():
        _require(set(net.pop("peers")) <= {""}, "Сеть ещё используется.")
    images = stand._inspect(docker, "image", _IMAGE, _listing(docker, "image", project))
    _require(_listing(docker, "volume", project) == {n for n in names if not _ID.fullmatch(n)},
             "Состав именованных томов не совпадает с подтверждёнными подключениями.")
    volumes = stand._inspect(docker, "volume", _VOLUME, names)
    objects = dict(container=peers, network=nets, image=images, volume=volumes)
    if saved:
        # A missing consumer never narrows the manifest. A surviving object must match
        # its original fingerprint and still pass the live sharing checks below.
        for kind, entries in objects.items():
            _require(entries.keys() == live[kind] and all(
                jobcleanup._hash(obj) == saved["members"][kind][ref] for ref, obj in entries.items()
            ), _CHANGED)
    if original:
        _require(objects == expected, _CHANGED)
    elif not saved:
        _require(networks == nets, "Состав сетей проекта изменился или есть неподтверждённая сеть.")
        _volumes(peers, data, volumes)
    # Retain even the removed identities to detect replacement consumers or registrations.
    source = original or objects
    stand._foreign(store, job, project, rows, owners, source["network"], source["volume"], roots, docker)
    registered = _images(store, job, docker, project, source["image"], owners, uses, verified=saved is not None)
    _require(stand._containers(docker) == rows, _CHANGED)
    docker.check_daemon()
    _require(revision == stand._revision(store, number, rid, read_only=read_only), _CHANGED)
    return docker, dict(objects, project=project, scope=scope, roots=root_identity, config=config,
                        configs=configs, manifest=saved, registered_images=registered), revision


def _plan(snapshot):
    for kind in _KINDS:
        for ref, row in sorted(snapshot[kind].items()):
            item = dict(kind=kind, ref=ref)
            if kind == "volume":
                item.update(anonymous=row["anonymous"], created_at=row["created"])
            elif kind == "image":
                item.update(tags=row["tags"])
                if ref in snapshot["registered_images"]:
                    item["image_resource_id"] = snapshot["registered_images"][ref]
            else:
                item.update(name=row["name"])
            yield item


def inventory(store, job_id, resource_id, *, runner=None):
    """Explain eligibility without issuing any authority to a different session."""
    args = store, job_id, resource_id, runner or jobcleanup._run
    try:
        _, snapshot, _ = _scan(*args, read_only=True)
        _scan(*args, snapshot, read_only=True)
        return {"complete": True, "planned": list(_plan(snapshot)), "warning": _RISK,
                "resuming": snapshot["manifest"] is not None}
    except jobcleanup._Keep as exc:
        return {"complete": False, "reason": str(exc)}
    except stand._ERRORS:
        return {"complete": False, "reason": stand._UNKNOWN}


def purge(store, job_id, resource_id, *, dry_run=True, preview_token="", runner=None):
    """A fresh preview and the closing actor are required. Never stop or force an object."""
    runner = runner or jobcleanup._run
    result = dict(job_id=job_id, resource_id=resource_id, dry_run=dry_run, can_apply=False, preview_token="",
                  planned=[], removed=[], remaining=[], uncertain=[], partial=False, success=False,
                  reason="", warning=_RISK, reconcile_required=False, applied=False)
    try:
        _require(type(job_id) is int and type(resource_id) is int and min(job_id, resource_id) > 0 and type(dry_run) is bool
                 and not store.conn.in_transaction)
        issued = int(time.time())
        if not dry_run:
            _require(isinstance(preview_token, str) and _ID.fullmatch(preview_token), "Нужно точное превью удаления.")
            issued = int(preview_token[:8], 16)
        _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
        args = store, job_id, resource_id, runner
        _, snapshot, _ = _scan(*args)
        token = f"{issued:08x}" + jobcleanup._hash(["compose-purge-v2", issued, snapshot])[:56]
        plan = list(_plan(snapshot))
        result.update(project=snapshot["project"], planned=plan, remaining=plan.copy(), expires_at=issued + _TTL,
                      resuming=snapshot["manifest"] is not None)
        _require(dry_run or preview_token == token, _CHANGED)
        gone = set()
        if dry_run:
            _scan(*args, snapshot)
            if not plan:
                return dict(result, needs_reconcile=True, reconcile_required=True,
                            reason="Все объекты отсутствуют. Сверьте регистрацию Compose.")
            _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
            result.update(can_apply=True, preview_token=token)
            return result
        _require(plan, _CHANGED)
        with _exclusive(store):
            docker, _, revision = _scan(*args, snapshot)
            _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
            revision = _checkpoint(store, job_id, resource_id, snapshot, revision, gone)
            for item in plan:
                kind, ref = item["kind"], item["ref"]
                if kind == "volume":
                    # Docker has no compare-and-remove API; minimize the name-reuse window.
                    _require(stand._inspect(docker, kind, _VOLUME, [ref])[ref] == snapshot[kind][ref], _CHANGED)
                docker.check_daemon()
                _require(revision == stand._revision(store, job_id, resource_id), _CHANGED)
                _require(0 <= time.time() - issued < _TTL, "Срок превью истёк.")
                result["uncertain"] = [item]
                flags = ["--no-prune"] if kind == "image" else []
                code, _ = runner(docker.cmd(kind, "rm", *flags, ref))
                gone.add((kind, ref))
                # The postcondition is also the fresh precondition for the next single deletion.
                docker, _, revision = _scan(*args, snapshot, gone)
                revision = _checkpoint(store, job_id, resource_id, snapshot, revision, gone)
                result["removed"].append(item)
                result["remaining"].remove(item)
                result["uncertain"].clear()
                _require(code == 0, "Docker сообщил об ошибке удаления. Нужна отдельная сверка.")
        result.update(success=True, applied=True, reconcile_required=True)
    except jobcleanup._Keep as exc:
        result["reason"] = str(exc)
    except stand._ERRORS:
        result["reason"] = stand._UNKNOWN
    result["partial"] = bool(result["reason"] and (result["removed"] or result["uncertain"]))
    return result
