"""Read-only, workspace-scoped evidence for an owner reviewing Compose data losses."""
import json
import posixpath
import re
import subprocess

from . import cleanup_instructions, jobcleanup, jobspace

_PROJECT = "com.docker.compose.project"
_VOLUME = "com.docker.compose.volume"
_LIMIT = 128
_INCOMPLETE = "Не удалось сверить всех потребителей и исходный локальный Docker. Объекты сохранены."
_BLOCK = ("Docker удаляет том по имени без условия на проверенный экземпляр. Между проверкой и удалением "
          "возможны подмена тома или новый потребитель; удаление пары не атомарно.")
_LOSSES = [
    "Контейнер: его записываемый слой, локальные журналы и состояние будут потеряны.",
    "Том: все сохранённые данные, включая данные стенда, будут потеряны. Содержимое и резервная копия не проверены.",
]


def _require(value):
    if not value:
        raise jobcleanup._Keep(_INCOMPLETE)


def _read(docker, *args):
    return jobcleanup._read(docker.runner, docker.cmd(*args), _INCOMPLETE)


def _containers(docker):
    ids = sorted(_read(docker, "container", "ls", "-aq", "--no-trunc").split())
    _require(len(ids) == len(set(ids)) <= _LIMIT and all(jobcleanup._FULL_ID.fullmatch(i) for i in ids))
    result = {}
    for obj in docker.inspect("container", *ids) if ids else ():
        # Never return environment, command line, bind paths, or unrelated labels.
        labels = obj["Config"]["Labels"]
        if labels is None:
            labels = {}
        state = obj["State"]
        mounts = obj["Mounts"]
        host = obj["HostConfig"]
        _require(isinstance(labels, dict) and isinstance(mounts, list) and isinstance(host, dict))
        _require(isinstance(state["Status"], str) and isinstance(obj["Name"], str) and obj["Name"])
        for key in ("Binds", "Mounts", "VolumesFrom"):
            _require(host.get(key) is None or isinstance(host[key], list))
        for key in ("Running", "Paused", "Restarting", "Dead"):
            _require(type(state[key]) is bool)
        for mount in mounts:
            _require(mount["Type"] in {"volume", "bind", "tmpfs"})
            if mount["Type"] == "volume":
                _require(isinstance(mount["Name"], str) and mount["Name"])
            if mount["Type"] != "tmpfs":
                _require(isinstance(mount["Source"], str) and mount["Source"].startswith("/"))
        result[obj["Id"]] = {
            "name": obj["Name"].removeprefix("/"), "project": labels.get(_PROJECT), "job": labels.get(jobspace.LABEL),
            "status": state["Status"], "exited": state["Status"] == "exited" and
            not any(state[k] for k in ("Running", "Paused", "Restarting", "Dead")),
            # Docker returns the mounts of one container in arbitrary order.
            "mounts": sorted(mounts, key=lambda m: json.dumps(m, sort_keys=True)),
            "binds": host["Binds"], "configured": host.get("Mounts"),
            "from": host["VolumesFrom"], "finished": state["FinishedAt"],
        }
    return result


def _volume(docker, name):
    rows = jobcleanup._decode(_read(docker, "volume", "inspect", name), _INCOMPLETE)
    _require(isinstance(rows, list) and len(rows) == 1 and rows[0]["Name"] == name)
    volume = rows[0]
    _require(isinstance(volume["Labels"], dict) and isinstance(volume["CreatedAt"], str) and volume["CreatedAt"])
    _require(isinstance(volume["Mountpoint"], str) and volume["Mountpoint"].startswith("/"))
    return volume


def _overlap(source, target):
    _require(isinstance(source, str) and source.startswith("/"))
    return posixpath.commonpath([source, target]) in (posixpath.normpath(source), posixpath.normpath(target))


def _exclusive(containers, cid, volume):
    name, path = volume["Name"], volume["Mountpoint"]
    seen = False
    for key, peer in containers.items():
        if peer["from"]:
            return False  # Inherited volumes can obscure the original consumer.
        for mount in peer["mounts"]:
            if mount["Type"] == "volume" and mount["Name"] == name:
                if key != cid or mount["Source"] != path or mount["Driver"] != "local":
                    return False
                seen = True
            elif mount["Type"] != "tmpfs" and _overlap(mount["Source"], path):
                return False
        for bind in peer["binds"] or []:
            source, sep, _ = bind.partition(":")
            _require(source and sep)
            if (source == name and key != cid) or (source.startswith("/") and _overlap(source, path)):
                return False
        for mount in peer["configured"] or []:
            _require(mount["Type"] in {"volume", "bind", "tmpfs"})
            if mount["Type"] == "volume" and mount.get("Source") == name and key != cid:
                return False
            if mount["Type"] == "bind" and _overlap(mount["Source"], path):
                return False
    return seen


def _other_registration(store, resource, cid, container, name):
    for row in store.conn.execute(
        "SELECT kind,ref,meta FROM job_resources WHERE removed_at='' AND id!=? "
        "AND kind IN ('compose','container','volume')", (resource["id"],)
    ):
        if row["kind"] == "container":
            meta = json.loads(row["meta"] or "{}")
            if (row["ref"].removeprefix("/") == container["name"] or cid.startswith(row["ref"])
                    or meta.get("container_id") == cid):
                return True
        elif row["ref"] == (name if row["kind"] == "volume" else resource["ref"]):
            return True
    return False


def _project(store, job, resource, docker, containers):
    project = resource["ref"]
    peers = {cid: obj for cid, obj in containers.items() if obj["project"] == project}
    if not peers or any(not obj["exited"] or obj["job"] != str(job.uid) for obj in peers.values()):
        return [], ["Нет подтверждённого остановленного стенда: проверьте состояние и обе метки всех контейнеров проекта."]
    proposals, excluded = [], []
    for cid, container in peers.items():
        names = sorted({m["Name"] for m in container["mounts"] if m["Type"] == "volume"})
        for name in names:
            if not re.fullmatch(re.escape(project) + r"_[A-Za-z0-9][A-Za-z0-9_.-]*", name):
                excluded.append("Анонимный или внешний том: не подтверждено имя проекта.")
                continue
            volume = _volume(docker, name)
            labels = volume["Labels"]
            if (volume["Driver"] != "local" or volume["Scope"] != "local" or volume["Options"]
                    or labels.get(_PROJECT) != project or labels.get(jobspace.LABEL, str(job.uid)) != str(job.uid)
                    or "com.docker.volume.anonymous" in labels
                    or (_VOLUME in labels and project + "_" + labels[_VOLUME] != name)):
                excluded.append("Не подтверждены происхождение или локальное хранение именованного тома.")
                continue
            if (not _exclusive(containers, cid, volume)
                    or _other_registration(store, resource, cid, container, name)):
                excluded.append("Другая регистрация, общий том или неоднозначная привязка потребителя.")
                continue
            _require(_volume(docker, name) == volume)
            item = {"workspace": store.get_workspace(store.workspace_id).slug, "job_id": job.id,
                    "uid": job.uid, "resource_id": resource["id"], "project": project,
                    "container_id": cid, "state": "exited", "volume": name, "created_at": volume["CreatedAt"],
                    "daemon": docker.daemon, "consumer_count": 1, "losses": list(_LOSSES),
                    "evidence": {"container_job": str(job.uid), "container_project": project,
                                 "volume_project": labels[_PROJECT], "volume_job": labels.get(jobspace.LABEL),
                                 "mounted_by": [cid], "finished_at": container["finished"]},
                    "can_apply": False, "reason": _BLOCK}
            item["preview_token"] = jobcleanup._hash([
                "compose-review-v1", store.workspace_id, job.lifecycle_token, resource, item, container,
                volume, cleanup_instructions.scope(store), cleanup_instructions.read(store),
            ])
            proposals.append(item)
    if not proposals and not excluded:
        excluded.append("У остановленного контейнера не найдено именованных томов.")
    return proposals, excluded


def inspect_closed(store, jobs, runner=None):
    """Read all local consumers twice, expose evidence only for scoped closed registrations."""
    from .job_transfer import pending_operations

    result = {"proposals": [], "excluded": [], "complete": True, "can_apply": False,
              "scope": "Только смонтированные тома закрытых собственных Compose-проектов. "
                       "Проверка охватывает контейнеры исходного daemon, включая остановленные. "
                       "Внешние процессы, другие хосты и потребители вне Docker не проверяются."}
    generation = store.conn.execute("PRAGMA data_version").fetchone()[0]
    targets = []
    for jid in jobs:
        job = store.get_job(jid)
        if not job or job.status not in ("done", "cancelled"):
            continue
        for resource in store.job_resources(jid):
            if resource["kind"] != "compose":
                continue
            if (resource["ref"] != jobspace.compose_project(job.uid)
                    or resource["meta"].get("relation") != "owned" or pending_operations(store, job)):
                result["excluded"].append({"job_id": jid, "resource_id": resource["id"],
                                           "reason": "Нет точной собственной регистрации Compose или есть незавершённая операция."})
                continue
            targets.append((job, resource))
    if not targets:
        return result
    try:
        docker = jobcleanup._Docker(runner or jobcleanup._run)
        consumers = None
        for job, resource in targets:
            if resource["meta"].get("docker") != [docker.endpoint, docker.daemon, docker.socket]:
                result["complete"] = False
                reasons = ["Исходный Docker-хост, daemon или сокет не совпадает с регистрацией."]
            else:
                if consumers is None:
                    consumers = _containers(docker)
                rows, reasons = _project(store, job, resource, docker, consumers)
                result["proposals"].extend(rows)
            result["excluded"].extend({"job_id": job.id, "resource_id": resource["id"], "reason": reason}
                                      for reason in reasons)
        if consumers is not None:
            _require(consumers == _containers(docker))
        docker.check_daemon()
        _require(store.conn.execute("PRAGMA data_version").fetchone()[0] == generation)
    except (jobcleanup._Keep, KeyError, TypeError, ValueError, AttributeError, OSError, RecursionError,
            subprocess.TimeoutExpired):
        result.update(complete=False, proposals=[], error=_INCOMPLETE)
    return result


def verify(store, job_id, container_id, volume, preview_token, *, runner=None):
    result = inspect_closed(store, [job_id], runner)
    for item in result["proposals"]:
        if (item["container_id"], item["volume"], item["preview_token"]) == (container_id, volume, preview_token):
            return item
    raise ValueError("Пара не подтверждена или снимок изменился. Повторите обзор и проверку потерь.")
