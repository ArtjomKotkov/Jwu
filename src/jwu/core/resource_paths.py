"""Conservative path ownership checks shared by registration and removal."""
from __future__ import annotations

import json
import stat
import unicodedata
from pathlib import Path


class PathConflict(ValueError):
    """The registry or filesystem does not prove the requested paths are disjoint."""


def canonical(ref: str) -> Path:
    """Accept a canonical absolute spelling, even for a not-yet-created resource."""
    if not isinstance(ref, str) or any(c in ref for c in "\0\r\n"):
        raise PathConflict("Нужен канонический абсолютный путь")
    path = Path(ref)
    if not path.is_absolute() or path.anchor == "//" or str(path) != ref or ".." in path.parts:
        raise PathConflict("Нужен канонический абсолютный путь")
    node = Path(path.anchor)
    for part in path.parts[1:]:
        node /= part
        try:
            mode = node.lstat().st_mode
        except FileNotFoundError:
            break  # the remaining suffix is lexical, beneath the first absent component
        except OSError as exc:
            raise PathConflict("Не удалось подтвердить канонический абсолютный путь") from exc
        if stat.S_ISLNK(mode) or (node != path and not stat.S_ISDIR(mode)):
            raise PathConflict("Нужен канонический абсолютный путь без симлинков и файлов в родительских каталогах")
    return path


def overlaps(left: Path, right: Path) -> bool:
    """Compare by components and include case/Unicode aliases on any volume."""
    def key(path: Path) -> tuple[str, ...]:
        return tuple(unicodedata.normalize("NFD", part).casefold() for part in path.parts)

    a, b = key(left), key(right)

    def nested(first: tuple[str, ...], second: tuple[str, ...]) -> bool:
        return first[:len(second)] == second or second[:len(first)] == first

    if nested(a, b):
        return True

    # Compare unmatched suffixes beneath filesystem aliases, including paths
    # not yet created. A common inode alone does not make siblings overlap.
    def ancestors(path: Path, parts: tuple[str, ...]):
        for index, parent in enumerate((path, *path.parents)):
            try:
                info = parent.lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise PathConflict("Не удалось проверить пересечение путей") from exc
            if stat.S_ISLNK(info.st_mode):
                raise PathConflict("При проверке пересечения появился симлинк")
            yield (info.st_dev, info.st_ino), parts[len(parts) - index:]

    left_nodes: dict[tuple[int, int], list[tuple[str, ...]]] = {}
    for identity, tail in ancestors(left, a):
        left_nodes.setdefault(identity, []).append(tail)
    return any(nested(tail, other) for identity, tail in ancestors(right, b) for other in left_nodes.get(identity, ()))


def check_removing(conn, path: Path, *, exclude_resource: int | None = None) -> None:
    """An armed job removal exclusively owns its original path."""
    for row in conn.execute("SELECT resource_id, entry FROM job_cleanup_reservations WHERE phase = 'removing'"):
        if row["resource_id"] == exclude_resource:
            continue
        try:
            entry = json.loads(row["entry"])
            resource = entry["resource"]
            if resource["id"] != row["resource_id"] or resource["kind"] not in {"worktree", "report"}:
                raise PathConflict("Некорректный ресурс незавершённого удаления")
            sources = [canonical(resource["ref"])]
            if resource["kind"] == "worktree":
                sources.append(canonical(entry["snapshot"]["admin"]))
        except (ValueError, KeyError, TypeError) as exc:
            raise PathConflict("Неоднозначная запись незавершённого удаления; нужна ручная сверка") from exc
        if any(overlaps(path, source) for source in sources):
            kind = "рабочей копии" if resource["kind"] == "worktree" else "отчёта"
            raise PathConflict(f"Путь пересекается с незавершённым удалением {kind}")


def check_job_removal(conn, resource_id: int, ref: str) -> None:
    """Prove that the source is disjoint from every other global registry claim."""
    source = canonical(ref)
    for row in conn.execute(
        "SELECT ref FROM job_resources WHERE removed_at = '' AND id != ? AND kind IN ('worktree', 'path', 'report') "
        "UNION ALL SELECT ref FROM job_worktree_reservations UNION ALL SELECT ref FROM worktree_removals "
        "UNION ALL SELECT admin FROM worktree_removals", (resource_id,),
    ):
        try:
            other = canonical(row["ref"])
        except PathConflict as exc:
            raise PathConflict("Неоднозначная историческая запись пути, копии или резервации; нужна ручная сверка") from exc
        if overlaps(source, other):
            raise PathConflict("Путь пересекается с другой зарегистрированной копией, путём или резервацией")
    check_removing(conn, source, exclude_resource=resource_id)
