"""Git-операции jwu под политикой (:mod:`gitpolicy`): то, что раньше модель делала голым git.

Каждая пишущая операция сначала спрашивает политику. Отказ — структурированный ответ
(:class:`Blocked`), git не запускается вовсе. Перед тем, что может что-то стереть (sync,
discard, history, undo), снимается backup-ссылка ``refs/jwu/backup/<время>-<операция>`` —
всё откатывается :func:`undo`. Каждое действие — в журнал политики и, если папка — рабочая
копия работы, в журнал этой работы.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import selectors
import signal
import sqlite3
import stat
import subprocess
import time
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from . import gitpolicy as gp
from . import linked_worktree, resource_paths
from .store import JobWorktreeConflict

if TYPE_CHECKING:
    from .bitbucket import BitbucketClient
    from .store import Store

BACKUP_PREFIX = "refs/jwu/backup/"
MAX_OUT = 60_000

Runner = Callable[[list[str]], tuple[int, str]]
Notify = Callable[["Store", dict], bool]


class GitOpError(RuntimeError):
    """Git не справился (не политика): нет репозитория, конфликт, сеть."""


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except FileNotFoundError:
        return 127, f"{cmd[0]}: не найден"
    except subprocess.TimeoutExpired:
        return 124, f"{' '.join(cmd)}: таймаут"
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


@dataclass
class Ctx:
    store: "Store"
    path: str
    root: str
    remote: str
    branch: str
    head: str
    where: str
    policy: gp.Policy
    job_id: Optional[int] = None
    runner: Runner = _run
    notify: Optional[Notify] = None

    def git(self, *args: str, check: bool = True) -> str:
        code, out = self.runner(["git", "-C", self.root, *args])
        if check and code != 0:
            raise GitOpError(f"git {' '.join(args[:3])}: {out[-600:]}")
        return out

    def ok(self, *args: str) -> bool:
        return self.runner(["git", "-C", self.root, *args])[0] == 0

    def refresh(self) -> None:
        self.branch = self.git("rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
        self.head = self.git("rev-parse", "HEAD", check=False).strip()


@dataclass
class Blocked(Exception):
    """Политика не пустила. ``to_dict`` — ответ агенту: что, почему и что делать."""

    op: str
    level: str
    rule: str
    reason: str
    ask_user: str
    retry: str = ""
    grant_id: Optional[int] = None
    extra: dict = field(default_factory=dict)

    def __str__(self) -> str:      # исключение-dataclass без args: иначе str() пустой
        return self.reason

    def to_dict(self) -> dict:
        out = {"ok": False, "blocked": self.level, "op": self.op, "rule": self.rule, "reason": self.reason,
               "ask_user": self.ask_user, "retry": self.retry}
        if self.grant_id:
            out["grant_id"] = self.grant_id
        return {**out, **self.extra}


def _job_of(store: "Store", root: str) -> Optional[int]:
    """Номер работы (в текущем воркспейсе), чья рабочая копия — ``root``."""
    try:
        rows = store.conn.execute(
            "SELECT j.num AS num, r.ref AS ref, r.id AS id FROM job_resources r JOIN jobs j ON j.id = r.job_id"
            " WHERE r.kind = 'worktree' AND r.removed_at = '' AND r.workspace_id = ?",
            (store.workspace_id,)).fetchall()
        real = Path(root).resolve()
        matches = [r for r in rows if r["num"] is not None and Path(r["ref"]).resolve() == real]
        if len(matches) != 1:
            return None
        row = matches[0]
        store.check_worktree_path(real, resource_id=row["id"])
        return int(row["num"])
    except Exception:  # noqa: BLE001
        return None


def context(store: "Store", path: str, *, runner: Runner = _run, notify: Optional[Notify] = None,
            register_policy: bool = True) -> Ctx:
    if not path or not Path(path).exists():
        raise GitOpError(f"Папки {path or '(пусто)'} нет")
    info = gp.repo_of(path, runner)
    if not info:
        raise GitOpError(f"{path}: не git-репозиторий")
    policy = gp.ensure(store) if register_policy else gp.load(store)
    if register_policy and info["remote"] and not policy.repo(info["remote"]):
        # незнакомый репозиторий — завести с наследованием всего: дальше его можно уточнять
        policy.repos.append(gp.Repo(remote=info["remote"], name=info["remote"].split("/")[-1],
                                    target=info.get("target", "")))
        policy = gp.save(store, policy)
    job_id = _job_of(store, info["root"])
    return Ctx(store=store, path=path, root=info["root"], remote=info["remote"], branch=info["branch"],
               head=info["head"], where="job" if job_id else gp.where_of(store, info["root"]), policy=policy,
               job_id=job_id, runner=runner, notify=notify)


def _record(ctx: Ctx, text: str) -> None:
    if ctx.job_id:
        try:
            ctx.store.add_job_record(ctx.job_id, f"git: {text}", "note")
        except Exception:  # noqa: BLE001 — журнал работы не повод ронять операцию
            pass


NOTIFIED = "grant:notified"


def _notified(ctx: Ctx, grant_id: int) -> bool:
    """Запрос допуска уже ушёл в бот (отметка в журнале политики)."""
    row = ctx.store.conn.execute(
        "SELECT 1 FROM git_audit WHERE workspace_id = ? AND decision = ? AND detail = ?",
        (ctx.store.workspace_id, NOTIFIED, f"запрос #{grant_id}")).fetchone()
    return row is not None


def gate(ctx: Ctx, op: str, *, branch: str = "", user_approved: bool = False, detail: str = "",
         record_block: bool = True) -> gp.Decision:
    """Решение политики + журнал. Не пустили — :class:`Blocked` (git не трогаем)."""
    branch = branch or ctx.branch
    d = gp.decide(ctx.policy, op, remote=ctx.remote, branch=branch, where=ctx.where)
    what = f"{gp.OP_TITLES[op]} в {ctx.remote or ctx.root}:{branch}"

    def block(reason: str, ask: str, retry: str = "", grant_id: Optional[int] = None) -> Blocked:
        gp.audit(ctx.store, op=op, decision=f"blocked:{d.level}", remote=ctx.remote, branch=branch, rule=d.rule,
                 detail=detail, job_id=ctx.job_id)
        if record_block:
            _record(ctx, f"⛔ политика: {what} — {reason}")
        return Blocked(op=op, level=d.level, rule=d.rule, reason=reason, ask_user=ask, retry=retry, grant_id=grant_id)

    if d.level == "deny":
        raise block(f"{what} запрещено политикой воркспейса ({d.rule})",
                    "Сделать это через jwu нельзя. Скажи пользователю, что политика запрещает, и спроси, как "
                    "быть: другая ветка или он сделает сам. Менять политику ты не можешь.")
    if d.level == "ask" and not user_approved:
        raise block(f"{what} — только с «да» пользователя ({d.rule})",
                    f"Покажи пользователю, что именно будет сделано ({detail or what}), и спроси меню «да / нет».",
                    "после «да» повтори вызов с user_approved=True")
    if d.level == "grant":
        if gp.consume_grant(ctx.store, remote=ctx.remote, branch=branch, op=op, head=ctx.head, policy=ctx.policy,
                            detail=detail, job_id=ctx.job_id):
            gp.audit(ctx.store, op=op, decision="allow:grant", remote=ctx.remote, branch=branch, rule=d.rule,
                     detail=detail, job_id=ctx.job_id)
            return d
        req = gp.request_grant(ctx.store, remote=ctx.remote, branch=branch, op=op, head=ctx.head,
                               detail=detail or what, job_id=ctx.job_id)
        sent = _notified(ctx, int(req["id"]))
        failed = dropped = False
        if not sent and ctx.notify is not None and "telegram" in ctx.policy.grant_via:
            try:
                sent = bool(ctx.notify(ctx.store, req))
            except Exception as exc:  # noqa: BLE001 — бот недоступен: дошлёт демон, остаётся CLI
                failed = True
                dropped = gp.notify_failed(ctx.store, req, exc)
            if sent:
                gp.audit(ctx.store, op=op, decision=NOTIFIED, remote=ctx.remote, branch=branch,
                         rule=d.rule, detail=f"запрос #{req['id']}", job_id=ctx.job_id)
        if dropped:
            raise block(f"{what} — нужен допуск, но бот не ответил {gp.NOTIFY_ATTEMPTS} раза: запрос #{req['id']} снят",
                        "Скажи пользователю, что Telegram не отвечает и запрос допуска снят. Повтори вызов позже "
                        "(будет новый запрос) или пусть пользователь даст допуск в терминале после повтора.",
                        "повтори тот же вызов позже — заведётся новый запрос")
        via = []
        if sent:
            via.append("кнопка в Telegram-боте (запрос отправлен)")
        elif failed:
            via.append("кнопка в Telegram-боте (сразу не ушло — демон jwu попробует ещё, "
                       f"всего {gp.NOTIFY_ATTEMPTS} попытки)")
        if "cli" in ctx.policy.grant_via:
            via.append(f"в своём терминале: `! jwu git grant {req['id']}`")
        raise block(f"{what} — нужен допуск пользователя, «да» в чате не хватает ({d.rule})",
                    "Нужен допуск: " + " или ".join(via) + ". Сам выдать допуск ты не можешь и не пытайся. "
                    f"Скажи это пользователю одной строкой и сразу жди ответа: jwu_git_grant_wait({req['id']}) — "
                    "вернётся, как только он ответит (pending — время вызова вышло, вызови ещё раз).",
                    "granted — повтори тот же вызов; denied, expired, dropped — скажи пользователю и не повторяй",
                    grant_id=int(req["id"]))
    gp.audit(ctx.store, op=op, decision="allow" if d.level == "allow" else "allow:approved", remote=ctx.remote,
             branch=branch, rule=d.rule, detail=detail, job_id=ctx.job_id)
    return d


# --------------------------------------------------------------------------- #
# Backup-ссылки
# --------------------------------------------------------------------------- #


def backup(ctx: Ctx, op: str) -> str:
    """Снять состояние: HEAD и (если есть) несохранённое — ``git stash create`` не трогает дерево."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    ref = f"{BACKUP_PREFIX}{stamp}-{op}"
    n = 1
    while ctx.ok("rev-parse", "--verify", "--quiet", ref):
        n += 1
        ref = f"{BACKUP_PREFIX}{stamp}-{op}-{n}"
    target = ctx.git("stash", "create", f"jwu backup before {op}", check=False).strip() or ctx.head
    if target:
        ctx.git("update-ref", ref, target)
    _prune_backups(ctx)
    return ref if target else ""


def _prune_backups(ctx: Ctx) -> None:
    edge = datetime.now(timezone.utc) - timedelta(days=ctx.policy.backup_days)
    for line in ctx.git("for-each-ref", "--format=%(refname)", BACKUP_PREFIX, check=False).splitlines():
        m = re.search(r"/(\d{8}-\d{6})-", line)
        if m and datetime.strptime(m.group(1), "%Y%m%d-%H%M%S").replace(tzinfo=timezone.utc) < edge:
            ctx.git("update-ref", "-d", line.strip(), check=False)


def backups(ctx: Ctx) -> list[dict]:
    out = ctx.git("for-each-ref", "--sort=-refname", "--format=%(refname) %(objectname:short) %(subject)",
                  BACKUP_PREFIX, check=False)
    rows = []
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) >= 2:
            rows.append({"ref": parts[0], "sha": parts[1], "subject": parts[2] if len(parts) > 2 else ""})
    return rows


# --------------------------------------------------------------------------- #
# Чтение
# --------------------------------------------------------------------------- #


def _clip(text: str, limit: int = MAX_OUT) -> str:
    return text if len(text) <= limit else text[:limit] + f"\n… (обрезано, всего {len(text)} символов)"


def status(ctx: Ctx) -> dict:
    porcelain = ctx.git("status", "--porcelain=v1", "--branch", check=False).splitlines()
    head_line = porcelain[0] if porcelain and porcelain[0].startswith("##") else ""
    ahead = re.search(r"ahead (\d+)", head_line)
    behind = re.search(r"behind (\d+)", head_line)
    files = [ln for ln in porcelain if not ln.startswith("##")]
    conflicts = [ln[3:] for ln in files if ln[:2] in ("UU", "AA", "DD", "AU", "UA", "UD", "DU")]
    state = ""
    gitdir = ctx.git("rev-parse", "--git-dir", check=False).strip()
    gd = Path(gitdir if Path(gitdir).is_absolute() else Path(ctx.root) / gitdir)
    if (gd / "rebase-merge").exists() or (gd / "rebase-apply").exists():
        state = "rebase"
    elif (gd / "MERGE_HEAD").exists():
        state = "merge"
    return {"ok": True, "repo": ctx.remote, "root": ctx.root, "where": ctx.where, "job_id": ctx.job_id,
            "branch": ctx.branch, "head": ctx.head[:12], "ahead": int(ahead.group(1)) if ahead else 0,
            "behind": int(behind.group(1)) if behind else 0, "files": files, "conflicts": conflicts,
            "in_progress": state, "target": gp.target_branch(ctx.policy, ctx.remote),
            "guard": gp.guard_on(ctx.policy, ctx.remote)}


def diff(ctx: Ctx, *, staged: bool = False, ref: str = "", paths: Optional[list[str]] = None,
         stat: bool = False) -> dict:
    args = ["diff"] + (["--cached"] if staged else []) + (["--stat"] if stat else []) + ([ref] if ref else [])
    if paths:
        args += ["--", *paths]
    return {"ok": True, "diff": _clip(ctx.git(*args))}


def log(ctx: Ctx, *, n: int = 20, ref: str = "") -> dict:
    out = ctx.git("log", f"-{max(1, min(n, 200))}", "--format=%h\t%an\t%ad\t%s", "--date=short", *([ref] if ref else []))
    return {"ok": True, "commits": [dict(zip(("sha", "author", "date", "subject"), ln.split("\t", 3)))
                                    for ln in out.splitlines() if ln.strip()]}


# --------------------------------------------------------------------------- #
# Запись
# --------------------------------------------------------------------------- #


def _need_branch(ctx: Ctx) -> None:
    if not ctx.branch or ctx.branch == "HEAD":
        raise GitOpError(f"{ctx.root}: не на ветке (detached HEAD)")


def _registered_worktree(ctx: Ctx, job_id: int, *, rebase: bool = False) -> dict:
    root, path = Path(ctx.root).resolve(), Path(ctx.path)
    job = ctx.store.get_job(job_id)
    if (not path.is_absolute() or path.is_symlink() or path.resolve() != root
            or job is None or job.status != "active"):
        raise GitOpError(f"Нужна зарегистрированная рабочая копия активной работы #{job_id}")
    try:
        resource = ctx.store.job_worktree(job_id)
    except JobWorktreeConflict as exc:
        raise GitOpError(str(exc)) from exc
    if resource is None or ctx.job_id != job_id or Path(resource["ref"]).resolve() != root:
        raise GitOpError(f"Рабочая копия или ветка не совпадает с работой #{job_id}")
    _check_worktree_repo(ctx, job_id, resource, rebase=rebase)
    return resource


def _check_worktree_repo(ctx: Ctx, job_id: int, resource: dict, *, rebase: bool = False) -> None:
    source = resource["meta"]["repo"]
    try:
        identity = linked_worktree.identify(ctx.runner, Path(resource["ref"]), source=Path(source), detached=rebase)
        if rebase and (identity.branch or identity.head != ctx.head):
            raise GitOpError("Состояние HEAD изменилось во время rebase")
    except linked_worktree.WorktreeIdentityError as exc:
        raise GitOpError(str(exc)) from exc
    code, origin = ctx.runner(["git", "-C", source, "remote", "get-url", "origin"])
    if identity.root != Path(ctx.root) or code or not ctx.remote or gp.remote_slug(origin) != ctx.remote:
        raise GitOpError(f"Репозиторий не совпадает с работой #{job_id}")


def _check_commit_worktree(ctx: Ctx, job_id: int, *, rebase: bool = False) -> None:
    if _registered_worktree(ctx, job_id, rebase=rebase)["meta"].get("branch") != ctx.branch:
        raise GitOpError(f"Рабочая копия или ветка не совпадает с работой #{job_id}")


_REBIND_PENDING = ("MERGE_HEAD", "MERGE_AUTOSTASH", "AUTO_MERGE", "SQUASH_MSG", "CHERRY_PICK_HEAD",
                   "REVERT_HEAD", "REBASE_HEAD", "rebase-merge", "rebase-apply", "sequencer",
                   "BISECT_START", "HEAD.lock", "index.lock", "locked")
_REBIND_CONFLICTS = {"UU", "AA", "DD", "AU", "UA", "UD", "DU"}
_REBIND_SCAN_SECONDS = 10
_REBIND_GIT_BYTES = 32 * 1024 * 1024
_REBIND_FILE_BYTES = 64 * 1024 * 1024
_REBIND_CHANGED_PATHS = 10_000


class _RebindScan:
    def __init__(self, *, timeout: int = _REBIND_SCAN_SECONDS) -> None:
        self.deadline = time.monotonic() + timeout
        self.git_bytes = _REBIND_GIT_BYTES
        self.file_bytes = _REBIND_FILE_BYTES

    def remaining(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise GitOpError("Истёк лимит времени проверки рабочей копии — повтори превью")
        return remaining

    def git(self, cmd: list[str]) -> tuple[int, bytes, bytes]:
        self.remaining()
        env = {**os.environ, "GIT_NO_LAZY_FETCH": "1"}
        # This variable changes only `git config`, not the config read by `git status`.
        env.pop("GIT_CONFIG", None)
        with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              env=env, start_new_session=True) as proc, selectors.DefaultSelector() as pipes:
            try:
                stdout, stderr = bytearray(), bytearray()
                pipes.register(proc.stdout, selectors.EVENT_READ, stdout)
                pipes.register(proc.stderr, selectors.EVENT_READ, stderr)
                while pipes.get_map():
                    for key, _ in pipes.select(self.remaining()):
                        chunk = os.read(key.fd, min(65536, self.git_bytes + 1))
                        self.git_bytes -= len(chunk)
                        if self.git_bytes < 0:
                            raise GitOpError("Превышен лимит вывода Git для снимка рабочей копии")
                        if not chunk:
                            pipes.unregister(key.fileobj)
                        key.data.extend(chunk)
                try:
                    return proc.wait(timeout=self.remaining()), bytes(stdout), bytes(stderr)
                except subprocess.TimeoutExpired as exc:
                    raise GitOpError("Истёк лимит времени проверки рабочей копии — повтори превью") from exc
            except BaseException:
                # A filter started by Git may still have the pipes open after Git exits.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    # macOS can refuse to signal a group whose leader has exited.
                    # Process.kill() polls first and only signals a live child.
                    proc.kill()
                raise

    def run(self, cmd: list[str]) -> tuple[int, str]:
        code, stdout, stderr = self.git(cmd)
        return code, os.fsdecode(stdout + stderr).strip()

    def charge_file(self, size: int) -> None:
        self.remaining()
        self.file_bytes -= size
        if self.file_bytes < 0:
            raise GitOpError("Превышен лимит размера изменённых файлов для снимка рабочей копии")


def _rebind_path_stamp(path: Path) -> tuple:
    try:
        s = path.lstat()
    except FileNotFoundError:
        return ()
    return s.st_mode, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _rebind_checkout(ctx: Ctx, branch: str, owned: Optional[dict[Path, tuple]] = None) -> dict:
    ref = f"refs/heads/{branch}"
    if (not branch or ctx.branch != branch or not ctx.ok("check-ref-format", ref)
            or ctx.git("symbolic-ref", "--quiet", "--no-recurse", "HEAD", check=False) != ref
            or not ctx.head or ctx.git("rev-parse", "--verify", "HEAD") != ctx.head):
        raise GitOpError("Текущая ветка или HEAD не совпадают с ожидаемыми — повтори превью")
    fmt = ctx.git("rev-parse", "--show-ref-format")
    if fmt == "--show-ref-format":  # Git before 2.45, which introduced reftable and this flag.
        code, setting = ctx.runner(["git", "-C", ctx.root, "config", "--includes", "--get", "extensions.refstorage"])
        fmt = "files" if (code, setting) in ((1, ""), (0, "files")) else ""
    if fmt != "files":
        raise GitOpError("Не удалось подтвердить файловый формат ссылок Git для безопасной перепривязки")
    paths = ctx.git("rev-parse", "--path-format=absolute", "--absolute-git-dir",
                    "--git-common-dir", "--git-path", "index").splitlines()
    if len(paths) != 3:
        raise GitOpError("Не удалось подтвердить стандартные пути индекса и ссылок Git")
    gd, common, index = map(Path, paths)
    if gd.resolve() == common.resolve():
        raise GitOpError("Для перепривязки нужна отдельная зарегистрированная рабочая копия Git")
    root = Path(ctx.root)
    ref_path = common / ref
    try:
        if (gd != gd.resolve() or common != common.resolve() or index != gd / "index"
                or ref_path != ref_path.resolve()
                or ctx.runner(["git", "-C", ctx.root, "symbolic-ref", "--quiet", ref]) != (1, "")):
            raise GitOpError("Не удалось подтвердить стандартные пути индекса и ссылок Git")
        head, dotgit, index_stamp, backlink = map(_rebind_path_stamp, (gd / "HEAD", root / ".git", index, gd / "gitdir"))
        if not all(s and stat.S_ISREG(s[0]) for s in (head, dotgit, index_stamp, backlink)):
            raise GitOpError("Не удалось подтвердить стандартные файлы рабочей копии Git")
        for marker in (*(gd / name for name in _REBIND_PENDING), ref_path.with_name(ref_path.name + ".lock")):
            stamp = _rebind_path_stamp(marker)
            if (stamp[:3] if stamp else ()) != (owned or {}).get(marker, ()):
                raise GitOpError("В копии есть начатая операция Git или блокировка — перепривязка запрещена")
        dirs = tuple((s.st_dev, s.st_ino) for s in (gd.stat(), root.stat(), common.stat()))
    except OSError as exc:
        raise GitOpError("Не удалось проверить состояние рабочей копии") from exc
    return {"git_dir": str(gd), "ref": str(ref_path), "dirs": dirs, "head": head, "dotgit": dotgit,
            "index": index_stamp, "backlink": backlink}


@contextmanager
def _rebind_git_guard(ctx: Ctx, branch: str, resource: dict, snapshot: dict):
    """Take the files backend's locks without changing a ref, the index or the worktree."""
    checkout = snapshot["checkout"]
    gd, ref = Path(checkout["git_dir"]), Path(checkout["ref"])
    scan = _RebindScan()
    # Bound time spent holding Git locks; this is not a validity TTL for a snapshot.
    scan.deadline = min(scan.deadline, time.monotonic() + 2)
    bounded = replace(ctx, runner=scan.run)
    owned: dict[Path, tuple] = {}

    def release(path: Path, identity: tuple) -> None:
        if _rebind_path_stamp(path)[:3] == identity:
            path.unlink(missing_ok=True)

    with ExitStack() as locks:
        try:
            # Protect against regular checkout/index writers, ref-only writers and
            # worktree move/remove/prune. Do not wait on a competing Git writer.
            for path in (gd / "locked", gd / "index.lock", gd / "HEAD.lock", ref.with_name(ref.name + ".lock")):
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    s = os.fstat(fd)
                    owned[path] = (s.st_mode, s.st_dev, s.st_ino)
                    locks.callback(release, path, owned[path])
                finally:
                    os.close(fd)
            _check_worktree_repo(bounded, resource["job_id"], resource)
            if (Path(ctx.path).is_symlink() or Path(ctx.path).resolve() != Path(ctx.root)
                    or _rebind_checkout(bounded, branch, owned) != checkout
                    or _rebind_origins(bounded) != snapshot["origins"]
                    or any(_rebind_file(ctx.root, name, scan, deleted=deleted, content=False)[0] != stamp[0]
                           for name, deleted, stamp in snapshot["files"])):
                raise GitOpError("Состояние копии изменилось — повтори превью")
            _rebind_no_external_filters(bounded, scan)
        except (OSError, ValueError) as exc:
            raise GitOpError("Не удалось заблокировать и проверить рабочую копию Git — повтори превью") from exc
        scan.remaining()
        yield


def _repository_endpoint(address: str) -> tuple:
    from urllib.parse import urlsplit

    # HTTP credentials and ssh:// vs scp spelling do not identify different repositories.
    if "://" not in address and re.match(r"(?:[^/@:]+@)?[^/:]+:", address):
        address = "ssh://" + address.replace(":", "/", 1)
    parsed = urlsplit(address)
    if parsed.scheme not in ("ssh", "http", "https") or parsed.query or parsed.fragment:
        return (address,)
    return (parsed.scheme, parsed.hostname, parsed.port, parsed.path.rstrip("/").removesuffix(".git"),
            parsed.username if parsed.scheme == "ssh" else None)


def _rebind_origins(ctx: Ctx) -> list[list[tuple]]:
    return [[_repository_endpoint(url) for url in ctx.git("remote", "get-url", *mode, "--all", "origin").splitlines()]
            for mode in ((), ("--push",))]


def _rebind_file(root: str, name: str, scan: _RebindScan, *, deleted: bool, content: bool = True) -> tuple:
    # Walk without following symlinks in parent directories; a symlink entry
    # itself contributes its target text, not the target's contents.
    parts = name.split("/")
    if not all(part not in ("", ".", "..") for part in parts):
        raise GitOpError("Не удалось однозначно прочитать путь изменённого файла")
    scan.remaining()
    with ExitStack() as fds:
        def open_fd(path: str, flags: int, parent: Optional[int] = None) -> int:
            fd = os.open(path, flags | os.O_NOFOLLOW, dir_fd=parent)
            fds.callback(os.close, fd)
            return fd

        def identity(s: os.stat_result) -> tuple:
            return s.st_mode, s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns

        try:
            directory = open_fd(root, os.O_RDONLY | os.O_DIRECTORY)
            for part in parts[:-1]:
                scan.remaining()
                directory = open_fd(part, os.O_RDONLY | os.O_DIRECTORY, directory)
            leaf = parts[-1]
            info = os.stat(leaf, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            if deleted:
                return ("deleted",), ""
            raise
        before = identity(info)
        if not content:
            return before, ""
        if stat.S_ISLNK(info.st_mode):
            target = os.fsencode(os.readlink(leaf, dir_fd=directory))
            scan.charge_file(len(target))
            checksum = hashlib.sha256(target).hexdigest()
        elif stat.S_ISREG(info.st_mode):
            if info.st_size > scan.file_bytes:
                raise GitOpError("Превышен лимит размера изменённых файлов для снимка рабочей копии")
            fd = open_fd(leaf, os.O_RDONLY | os.O_NONBLOCK, directory)
            if identity(os.fstat(fd)) != before:
                raise GitOpError("Файл изменился во время проверки — повтори превью")
            digest = hashlib.sha256()
            while chunk := os.read(fd, min(1024 * 1024, scan.file_bytes + 1)):
                scan.charge_file(len(chunk))
                digest.update(chunk)
            checksum = digest.hexdigest()
        else:
            raise GitOpError("Нельзя безопасно снять состояние подмодуля, вложенного репозитория или специального файла")
        if identity(os.stat(leaf, dir_fd=directory, follow_symlinks=False)) != before:
            raise GitOpError("Файл изменился во время проверки — повтори превью")
        return before, checksum


def _rebind_git_output(ctx: Ctx, scan: _RebindScan, args: tuple[str, ...]) -> str:
    # The usual runner strips outer whitespace and normalizes line endings. A
    # porcelain XY prefix can start with a space; NUL-delimited paths are bytes.
    code, stdout, stderr = scan.git(["git", "-C", ctx.root, *args])
    if code or stderr:
        raise GitOpError("Не удалось прочитать состояние Git")
    return os.fsdecode(stdout)


def _rebind_no_external_filters(ctx: Ctx, scan: _RebindScan, *, action: str = "перепривязка") -> None:
    # Status can execute even a non-required filter. Read effective config with
    # includes (and config from the environment), not just .git/config.
    code, output, errors = scan.git(["git", "-C", ctx.root, "config", "--includes", "--name-only", "-z",
                                    "--get-regexp", r"^filter\..*\.(clean|process)$"])
    if code == 0 and output and not errors:
        raise GitOpError(f"Настроен внешний clean/process-фильтр Git — {action} запрещена")
    if (code, output, errors) != (1, b"", b""):
        raise GitOpError(f"Не удалось проверить настройки фильтров Git — {action} запрещена")


def _rebind_snapshot(ctx: Ctx, job_id: int, branch: str, resource: dict) -> tuple[dict, dict]:
    scan = _RebindScan()
    ctx = replace(ctx, runner=scan.run)
    # Do not let Git fold distinct directory entries into a tracked spelling.
    # On a case-insensitive volume a case-only rename is conservatively dirty.
    status_args = ("--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                   "-c", "core.ignoreCase=false",
                   "-c", "core.ignoreStat=false", "-c", "core.checkStat=default", "-c", "core.trustctime=true",
                   "-c", "core.filemode=true", "-c", "core.symlinks=true", "status", "--porcelain=v1", "-z",
                   "--no-renames", "--untracked-files=all", "--ignore-submodules=none")
    index_args = ("--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "--stage", "-v", "-z")

    def checkout_state() -> dict:
        if Path(ctx.path).resolve() != Path(ctx.root) or Path(resource["ref"]).resolve() != Path(ctx.root):
            raise GitOpError("Путь рабочей копии изменился — повтори превью")
        _check_worktree_repo(ctx, job_id, resource)
        return _rebind_checkout(ctx, branch)

    def status() -> str:
        _rebind_no_external_filters(ctx, scan)
        return _rebind_git_output(ctx, scan, status_args)

    try:
        checkout = checkout_state()
        origins = _rebind_origins(ctx)
        index = _rebind_git_output(ctx, scan, index_args)
        if index and not index.endswith("\0"):
            raise GitOpError("Не удалось прочитать состояние Git")
        for entry in index.split("\0")[:-1]:
            scan.remaining()
            fields = entry.partition("\t")[0].split(" ")
            if len(fields) != 4:
                raise GitOpError("Не удалось прочитать состояние Git")
            tag, mode, _, stage = fields
            if stage != "0":
                raise GitOpError("В копии есть конфликты Git — перепривязка запрещена")
            # -v lowercases assume-unchanged; S marks skip-worktree (including sparse checkouts).
            if tag != "H" or mode == "160000":
                raise GitOpError("Не удалось проверить чистоту копии: скрывающие флаги индекса или подмодуль")
        porcelain = status()
        counts = dict(staged=0, unstaged=0, untracked=0)
        entries = []
        if porcelain and not porcelain.endswith("\0"):
            raise GitOpError("Не удалось прочитать состояние Git")
        if porcelain.count("\0") > _REBIND_CHANGED_PATHS:
            raise GitOpError("Превышен лимит числа изменённых путей для снимка рабочей копии")
        for entry in porcelain.split("\0")[:-1]:
            xy, name = entry[:2], entry[3:]
            if xy in _REBIND_CONFLICTS:
                raise GitOpError("В копии есть конфликты Git — перепривязка запрещена")
            if entry[2:3] != " " or not name:
                raise GitOpError("Не удалось прочитать состояние Git")
            if xy == "??":
                counts["untracked"] += 1
            else:
                counts["staged"] += xy[0] != " "
                counts["unstaged"] += xy[1] != " "
            entries.append((name, "D" in xy, _rebind_file(ctx.root, name, scan, deleted="D" in xy)))
        if (status() != porcelain
                or _rebind_git_output(ctx, scan, index_args) != index
                or checkout_state() != checkout or _rebind_origins(ctx) != origins
                or any(_rebind_file(ctx.root, name, scan, deleted=deleted, content=False)[0] != stamp[0]
                       for name, deleted, stamp in entries)):
            raise GitOpError("Состояние копии изменилось во время проверки — повтори превью")
        scan.remaining()
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise GitOpError("Не удалось безопасно проверить состояние копии — повтори превью") from exc
    return counts, {"checkout": checkout, "origins": origins, "status": porcelain, "index": index, "files": entries}


def _rebind_repo_part(value: str) -> bool:
    return isinstance(value, str) and value not in (".", "..") and bool(re.fullmatch(r"[\w.~@-]+", value))


def _rebind_pr_link(ctx: Ctx, job_id: int, pr_id: int, project: str, repo: str) -> tuple[str, str, int]:
    job = ctx.store.get_job(job_id)
    links = [p for p in job.prs if p.pr_id == pr_id and (not project or p.project == project)
             and (not repo or p.repo == repo)] if job and job.status == "active" else []
    if len(links) != 1 or not all(_rebind_repo_part(s) for s in (links[0].project, links[0].repo)):
        raise GitOpError("Нужен однозначно связанный PR активной работы (pr_id, pr_project, pr_repo)")
    return links[0].project, links[0].repo, pr_id


def _rebind_pr_source(ctx: Ctx, link: tuple[str, str, int], branch: str, pr_client) -> dict:
    try:
        bb = pr_client() if pr_client is not None else None
        if bb is None:
            raise GitOpError("Для этой перепривязки нужен доступ к Bitbucket в указанном воркспейсе")
        raw = bb.pr_raw(*link)
        source = raw.get("fromRef") or {}
        if raw.get("id") != link[2] or raw.get("state") != "OPEN":
            raise GitOpError("Нужен открытый связанный Bitbucket PR")
        if source.get("id") != f"refs/heads/{branch}":
            raise GitOpError("Исходная ветка PR не совпадает с фактической веткой копии")
        repository = source.get("repository") or {}
        project, slug = (repository.get("project") or {}).get("key"), repository.get("slug")
        if not all(_rebind_repo_part(s) for s in (project, slug)) or f"{project}/{slug}".lower() != ctx.remote:
            raise GitOpError("Исходный репозиторий PR не совпадает с репозиторием копии")
        clone_urls = [u["href"] for u in (repository.get("links") or {}).get("clone", []) if u.get("href")]
        if not clone_urls:
            clone_urls = bb.clone_urls(project, slug)
        trusted = {_repository_endpoint(url) for url in clone_urls}
        origins = _rebind_origins(replace(ctx, runner=_RebindScan().run))
        if any(len(urls) != 1 or urls[0] not in trusted for urls in origins):
            raise GitOpError("Адрес origin не соответствует исходному Bitbucket-репозиторию PR")
        return {"link": link, "source_repo": ctx.remote, "source_branch": branch,
                "source_head": source.get("latestCommit") or "", "origins": origins}
    except GitOpError:
        raise
    except Exception as exc:  # Unavailable or incomplete live proof must never authorise a dirty rebind.
        raise GitOpError("Не удалось подтвердить исходную ветку и репозиторий PR через Bitbucket") from exc


def rebind_worktree(ctx: Ctx, job_id: int, branch: str, *, dry_run: bool = True,
                    expected_branch: str = "", expected_head: str = "", expected_state: str = "",
                    user_approved: bool = False, pr_id: Optional[int] = None, pr_project: str = "", pr_repo: str = "",
                    pr_client: Optional[Callable[[], Optional["BitbucketClient"]]] = None) -> dict:
    """Change Jwu metadata only. A dirty checkout requires live proof of the linked PR source."""
    bounded = replace(ctx, runner=_RebindScan().run)
    resource = _registered_worktree(bounded, job_id)
    old = resource["meta"].get("branch")
    if not old:
        raise GitOpError("У рабочей копии нет зарегистрированной ветки")
    if not dry_run and old != branch and (not user_approved or expected_branch != old
                                          or expected_head != ctx.head or not expected_state):
        raise GitOpError("Нужно подтверждение точного превью: прежняя ветка, полный HEAD и expected_state")
    if pr_id is None and (pr_project or pr_repo):
        raise GitOpError("Параметры pr_project и pr_repo требуют pr_id")
    _rebind_checkout(bounded, branch)
    link = _rebind_pr_link(ctx, job_id, pr_id, pr_project, pr_repo) if pr_id is not None else None
    proof = _rebind_pr_source(ctx, link, branch, pr_client) if link else None
    counts, snapshot = _rebind_snapshot(ctx, job_id, branch, resource)
    if proof and proof["origins"] != snapshot["origins"]:
        raise GitOpError("Адрес origin изменился — повтори превью")
    dirty = any(counts.values())
    if dirty and not proof:
        raise GitOpError("Для перепривязки грязной копии укажи связанный открытый Bitbucket PR (pr_id)")
    state = hashlib.sha256(json.dumps([ctx.store.workspace_id, resource, ctx.root, branch, ctx.head, snapshot, proof],
                                     sort_keys=True).encode()).hexdigest()
    result = {"ok": True, "job_id": job_id, "resource_id": resource["id"], "path": ctx.root,
              "old_branch": old, "branch": branch, "head": ctx.head, "changed": False, "dry_run": dry_run,
              "dirty": dirty, **counts, "expected_state": state}
    if link and proof:
        result.update(pr_project=link[0], pr_repo=link[1], pr_id=link[2], source_repo=proof["source_repo"])
    if dry_run or old == branch:
        return result
    if expected_state != state:
        raise GitOpError("Состояние копии или PR изменилось — повтори превью")
    if ctx.store.conn.in_transaction:
        raise GitOpError("Перепривязка требует отдельной транзакции")
    gate(ctx, "worktree", branch=branch, user_approved=user_approved,
         detail=f"перепривязать копию работы #{job_id}: {old} → {branch} ({ctx.head})")
    if link and _rebind_pr_source(ctx, link, branch, pr_client) != proof:
        raise GitOpError("Исходное состояние PR изменилось — повтори превью")
    # Keep the full scan and Bitbucket outside both write locks. Then verify
    # the checkout under Git's locks and do a short, no-wait SQLite transaction.
    latest = _rebind_snapshot(ctx, job_id, branch, resource)[1]
    if latest != snapshot:
        raise GitOpError("Состояние копии изменилось — повтори превью")
    try:
        with _rebind_git_guard(ctx, branch, resource, snapshot):
            changed = ctx.store.rebind_job_worktree(
                job_id, resource, branch, worktrees=[resource], pr_link=link, pr_project=pr_project, pr_repo=pr_repo,
                note=f"git: перепривязал копию {ctx.root}: {old} → {branch} ({ctx.head})",
            )
    except sqlite3.OperationalError as exc:
        if (getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_BUSY", "SQLITE_LOCKED"))
                or str(exc) in ("database is locked", "database table is locked")):  # Python 3.10 fallback.
            raise GitOpError("База Jwu занята — перепривязка не сохранена, повтори превью") from exc
        raise GitOpError("Не удалось сохранить перепривязку и запись в журнале работы") from exc
    except JobWorktreeConflict as exc:
        raise GitOpError(f"Запись рабочей копии изменилась — повтори превью. {exc}") from exc
    except sqlite3.Error as exc:
        raise GitOpError("Не удалось сохранить перепривязку и запись в журнале работы") from exc
    if not changed:
        raise GitOpError("Запись рабочей копии изменилась или связь с PR не совпадает — повтори превью")
    return {**result, "changed": True}


def _check_commit_index(ctx: Ctx, files: Optional[list[str]], *, merge: bool) -> dict[str, bytes]:
    # A merge commits the whole index, including gitlinks hidden by diff config.
    args = ["git", "-C", ctx.root, "diff", "--cached", "--no-renames", "--name-status", "-z"]
    if merge:
        args.append("--ignore-submodules=none")
    # The text runner translates CR/LF and mixes stderr into these literal paths.
    try:
        staged = subprocess.run(args, capture_output=True, timeout=600, check=True).stdout
    except subprocess.CalledProcessError as exc:
        raise GitOpError(f"Не удалось проверить индекс: {exc.stderr[-600:].decode(errors='replace')}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitOpError(f"Не удалось проверить индекс: {exc}") from exc
    fields = staged.split(b"\0")
    statuses, paths = fields[:-1:2], fields[1:-1:2]
    if (fields[-1] or len(fields) % 2 != 1 or not all(paths)
            or any(status not in (b"A", b"D", b"M", b"T", b"U", b"X", b"B") for status in statuses)):
        raise GitOpError("Не удалось проверить индекс: неожиданный формат git diff")
    entries = {os.fsdecode(path): status for path, status in zip(paths, statuses)}
    if files is not None:
        extra = entries.keys() - set(files)
        if extra:
            raise GitOpError("Лишние файлы в индексе: " + ", ".join(repr(p) for p in sorted(extra)))
    return entries


def commit(ctx: Ctx, message: str, *, files: Optional[list[str]] = None,
           user_approved: bool = False, job_id: Optional[int] = None) -> dict:
    state = _sync_state_path(ctx)
    gd = state.parent
    merging = (gd / "MERGE_HEAD").is_file()
    if state.is_file() and (merging or (gd / "rebase-merge").is_dir() or (gd / "rebase-apply").is_dir()):
        raise GitOpError("Идёт синхронизация Jwu: для продолжения вызови jwu_git_sync(action='continue')")
    _need_branch(ctx)
    if not (message or "").strip():
        raise GitOpError("Пустое сообщение коммита — его пишет jwu-commit-message")
    if job_id is not None:
        _check_commit_worktree(ctx, job_id)
        if not user_approved:
            raise GitOpError("Для коммита работы требуется явное подтверждение пользователя")
        if files is None:
            raise GitOpError("Для коммита работы перечисли точные файлы")
    merge = files is not None and merging
    if files is not None:
        if not files:
            raise GitOpError("Перечисли хотя бы один файл для коммита")
        for name in files:
            path = Path(name)
            full = Path(ctx.root) / path
            if (not name or name == "." or path.is_absolute() or path.as_posix() != name
                    or ".." in path.parts or (full.is_dir() and not full.is_symlink())):
                raise GitOpError(f"Нужен точный путь файла от корня репозитория: {name!r}")
    entries = _check_commit_index(ctx, files, merge=merge)
    conflicts = [name for name, kind in entries.items() if kind == b"U"]
    if conflicts:
        # Like sync_continue, let Git recognise the repository's conflict markers.
        # Whitespace in an ordinary conflict resolution is not a reason to refuse it.
        ctx.git("--literal-pathspecs", "-c", "core.whitespace=-trailing-space,-space-before-tab",
                "diff", "--check", "HEAD", "--", *conflicts)
    submodules = ["--ignore-submodules=none"] if merge else []
    status_options = [*submodules, "--untracked-files=all"] if merge else []
    changed = ctx.git("--literal-pathspecs", "status", "--porcelain", *status_options,
                      "--", *(files or [])).splitlines()
    if not changed and not merge:
        return {"ok": True, "committed": False, "reason": "нечего коммитить"}
    gate(ctx, "commit", user_approved=user_approved, detail=f"{len(changed)} файлов: {message.splitlines()[0][:80]}")
    if files is not None:
        to_add = files
        if merge:
            entries = _check_commit_index(ctx, files, merge=True)
            deleted = {name for name, kind in entries.items() if kind == b"D"}
            if any(os.path.lexists(Path(ctx.root) / name) for name in deleted):
                raise GitOpError("Удалённый в индексе файл появился снова: сначала уточни состав слияния")
            # A merge may only record ancestry, with nothing new to stage.
            to_add = [name for name in files if name not in deleted] if changed else []
        if to_add:
            ctx.git("--literal-pathspecs", "add", "--", *to_add)
        _check_commit_index(ctx, files, merge=merge)
    else:
        ctx.git("add", "-A")
    staged = ctx.git("diff", "--cached", "--name-status", *submodules).splitlines()
    if files is not None and not merge:
        ctx.git("--literal-pathspecs", "commit", "-q", "-m", message, "--only", "--", *files)
    else:
        ctx.git("commit", "-q", "-m", message)
    ctx.refresh()
    _record(ctx, f"коммит {ctx.head[:8]} «{message.splitlines()[0][:80]}» ({len(staged)} файлов)")
    return {"ok": True, "committed": True, "sha": ctx.head[:12], "branch": ctx.branch, "files": staged}


def switch(ctx: Ctx, branch: str, *, create: bool = False, base: str = "", user_approved: bool = False) -> dict:
    if not branch or branch.startswith("-"):
        raise GitOpError("Нужно имя ветки")
    gate(ctx, "switch", branch=branch, user_approved=user_approved,
         detail=f"{'создать ' if create else ''}{branch}{' от ' + base if base else ''}")
    if create:
        ctx.git("switch", "-c", branch, *([base] if base else []))
    else:
        ctx.git("switch", branch)
    ctx.refresh()
    _record(ctx, f"ветка {branch}{' (новая)' if create else ''}")
    return {"ok": True, "branch": ctx.branch, "head": ctx.head[:12]}


def _sync_conflicts(ctx: Ctx) -> list[str]:
    entries = ctx.git("ls-files", "--unmerged", "-z").split("\0")
    return sorted({entry.split("\t", 1)[1] for entry in entries if entry})


def _sync_state_path(ctx: Ctx) -> Path:
    return Path(ctx.git("rev-parse", "--absolute-git-dir")) / "jwu-sync.json"


def _sync_index(ctx: Ctx, conflicts: list[str]) -> str:
    # Git itself stages non-conflicting changes. Pin their modes, blobs and paths,
    # not merely their names: an altered auto-merged file is foreign too.
    import hashlib

    diff = ctx.git("diff", "--cached", "--raw", "--no-renames", "--no-abbrev", "-z").split("\0")
    allowed = set(conflicts)
    digest = hashlib.sha256()
    for change, path in zip(diff[::2], diff[1::2]):
        if "\n" in path:  # The text runner normalises CR/LF; do not alias filenames.
            raise GitOpError("Нельзя проверить имя файла с переводом строки")
        if path not in allowed:
            digest.update(f"{change}\0{path}\0".encode())
    return digest.hexdigest()


def _sync_snapshot(ctx: Ctx, mode: str, conflicts: list[str]) -> dict:
    return {"step": ctx.git("rev-parse", "--verify", "MERGE_HEAD" if mode == "merge" else "REBASE_HEAD"),
            "head": ctx.head, "mode": mode, "index": _sync_index(ctx, conflicts), "conflicts": conflicts,
            "job_id": ctx.job_id, "workspace_id": ctx.store.workspace_id}


def _save_sync_step(ctx: Ctx, mode: str, conflicts: list[str]) -> None:
    import json

    _sync_state_path(ctx).write_text(json.dumps(_sync_snapshot(ctx, mode, conflicts)))


def _sync_context(ctx: Ctx, mode: str, job_id: Optional[int]) -> Ctx:
    # rebase temporarily detaches HEAD; policy and ownership use its named branch.
    from dataclasses import replace

    bound = ctx
    if mode == "rebase":
        gd = Path(ctx.git("rev-parse", "--absolute-git-dir"))
        state = gd / ("rebase-merge" if (gd / "rebase-merge").is_dir() else "rebase-apply")
        ref = (state / "head-name").read_text().rstrip("\n")
        if not ref.startswith("refs/heads/"):
            raise GitOpError("Не удалось определить ветку rebase")
        bound = replace(ctx, branch=ref.removeprefix("refs/heads/"))
    if job_id is not None:
        _check_commit_worktree(bound, job_id, rebase=(mode == "rebase"))
    return bound


def sync(ctx: Ctx, *, target: str = "", mode: str = "", user_approved: bool = False,
         job_id: Optional[int] = None) -> dict:
    """Подтянуть целевую ветку в текущую (merge|rebase из политики). Конфликт — не откатываем сами."""
    _need_branch(ctx)
    target = target or gp.target_branch(ctx.policy, ctx.remote)
    if job_id is not None:
        _check_commit_worktree(ctx, job_id)
    if not target:
        raise GitOpError("Не знаю целевую ветку: укажи target или задай её репозиторию (jwu git repo set --target)")
    mode = mode or gp.sync_mode(ctx.policy, ctx.remote)
    if mode not in gp.SYNC_MODES:
        raise GitOpError(f"mode: {', '.join(gp.SYNC_MODES)}")
    if status(ctx)["in_progress"] or ctx.git("status", "--porcelain").strip():
        raise GitOpError("Есть несохранённое — сначала коммит (jwu_git_commit) или stash")
    gate(ctx, "sync", user_approved=user_approved, detail=f"{mode} origin/{target} → {ctx.branch}")
    ctx.git("fetch", "origin", target)
    ref = backup(ctx, "sync")
    code, out = ctx.runner(["git", "-C", ctx.root, *(["merge", "--no-edit", f"origin/{target}"] if mode == "merge"
                                                      else ["rebase", f"origin/{target}"])])
    ctx.refresh()
    if code != 0:
        conflicts = _sync_conflicts(ctx)
        if conflicts:
            _save_sync_step(ctx, mode, conflicts)
        _record(ctx, f"{mode} origin/{target}: конфликты в {len(conflicts)} файлах (backup {ref})")
        return {"ok": False, "conflicts": conflicts, "mode": mode, "target": target, "backup": ref,
                "next": "реши конфликты и вызови jwu_git_sync(action='continue', files=..., "
                        "job_id=..., user_approved=True), либо action='abort'", "output": out[-1500:]}
    _record(ctx, f"{mode} origin/{target} → {ctx.head[:8]} (backup {ref})")
    return {"ok": True, "mode": mode, "target": target, "head": ctx.head[:12], "backup": ref}


def sync_continue(ctx: Ctx, *, files: Optional[list[str]] = None, job_id: Optional[int] = None,
                  user_approved: bool = False) -> dict:
    import json

    st = status(ctx)
    if not st["in_progress"]:
        raise GitOpError("Ни merge, ни rebase не идут")
    if job_id is None:
        job_id = ctx.job_id
    bound = _sync_context(ctx, st["in_progress"], job_id)
    conflicts = _sync_conflicts(ctx)
    if files is not None:
        if job_id is None or not user_approved:
            raise GitOpError("Для принятия конфликтов нужны зарегистрированная активная работа и подтверждение пользователя")
        if not conflicts or sorted(files) != conflicts:
            raise GitOpError(f"Перечисли точные пути всех нерешённых конфликтов: {conflicts!r}")
        if any((Path(ctx.root) / p).is_dir() for p in files):
            raise GitOpError("Нельзя индексировать каталог как разрешение конфликта")
        ctx.git("--literal-pathspecs", "diff", "--check", "HEAD", "--", *files)
    elif conflicts:
        return {"ok": False, "conflicts": conflicts, "next": "сначала реши конфликты"}
    state = _sync_state_path(ctx)
    if not state.is_file():
        raise GitOpError("Нет снимка индекса jwu для этого конфликта; безопасный continue невозможен")
    saved = json.loads(state.read_text())
    approved = saved["conflicts"]
    if not set(conflicts) <= set(approved) or saved != _sync_snapshot(ctx, st["in_progress"], approved):
        raise GitOpError("Шаг sync или посторонние файлы в индексе изменились")
    paths = [f":(top,exclude,literal){p}" for p in conflicts]
    if not ctx.ok("diff", "--quiet", "--", *paths):
        raise GitOpError("Есть посторонние неиндексированные изменения")
    gate(bound, "sync", user_approved=user_approved, detail=f"continue {st['in_progress']}: {conflicts!r}")
    if files:
        ctx.git("--literal-pathspecs", "add", "--", *files)
        if _sync_conflicts(ctx) or _sync_index(ctx, approved) != saved["index"]:
            raise GitOpError("Индекс изменился при принятии конфликта")
    if st["in_progress"] == "rebase":
        code, out = ctx.runner(["git", "-C", ctx.root, "-c", "core.editor=true", "rebase", "--continue"])
    else:
        code, out = ctx.runner(["git", "-C", ctx.root, "commit", "--no-edit", "-q"])
    ctx.refresh()
    if code != 0:
        remaining = _sync_conflicts(ctx)
        if remaining and st["in_progress"] == "rebase" and ctx.git("rev-parse", "REBASE_HEAD") != saved["step"]:
            _save_sync_step(ctx, "rebase", remaining)
        return {"ok": False, "output": out[-1500:], "conflicts": remaining}
    state.unlink(missing_ok=True)
    _record(ctx, f"{st['in_progress']} завершён → {ctx.head[:8]}")
    return {"ok": True, "head": ctx.head[:12]}


def sync_abort(ctx: Ctx, *, job_id: Optional[int] = None, user_approved: bool = False) -> dict:
    st = status(ctx)
    if not st["in_progress"]:
        raise GitOpError("Ни merge, ни rebase не идут")
    bound = _sync_context(ctx, st["in_progress"], job_id)
    gate(bound, "sync", user_approved=user_approved, detail=f"abort {st['in_progress']}")
    ctx.git(st["in_progress"], "--abort")
    _sync_state_path(ctx).unlink(missing_ok=True)
    ctx.refresh()
    _record(ctx, f"{st['in_progress']} отменён")
    return {"ok": True, "head": ctx.head[:12]}


def stash(ctx: Ctx, action: str = "push", *, message: str = "", user_approved: bool = False) -> dict:
    if action == "list":
        return {"ok": True, "stashes": ctx.git("stash", "list", check=False).splitlines()}
    if action not in ("push", "pop", "apply"):
        raise GitOpError("action: push | pop | apply | list")
    gate(ctx, "stash", user_approved=user_approved, detail=f"stash {action}")
    out = ctx.git("stash", action, *(["-u", "-m", message] if action == "push" and message else
                                     (["-u"] if action == "push" else [])))
    _record(ctx, f"stash {action}")
    return {"ok": True, "output": out[-800:]}


def discard(ctx: Ctx, *, files: Optional[list[str]] = None, untracked: bool = False,
            user_approved: bool = False) -> dict:
    dirty = ctx.git("status", "--porcelain", check=False).splitlines()
    if not dirty:
        return {"ok": True, "discarded": False, "reason": "нечего выкидывать"}
    gate(ctx, "discard", user_approved=user_approved,
         detail=f"{len(files) if files else len(dirty)} файлов{' + неотслеживаемые' if untracked else ''}")
    ref = backup(ctx, "discard")
    if files:
        ctx.git("restore", "--staged", "--worktree", "--", *files)
    else:
        ctx.git("reset", "-q", "--hard")
    if untracked:
        ctx.git("clean", "-fd", *(["--", *files] if files else []))
    _record(ctx, f"выкинул несохранённое (backup {ref})")
    return {"ok": True, "discarded": True, "backup": ref,
            "note": "неотслеживаемые файлы в backup не попадают" if untracked else ""}


def _pushed(ctx: Ctx, since: str) -> int:
    """Сколько коммитов из since..HEAD уже есть на origin (переписывать их — force)."""
    total = ctx.git("rev-list", "--count", f"{since}..HEAD").strip()
    local = ctx.git("rev-list", "--count", f"{since}..HEAD", "--not", "--remotes=origin").strip()
    return int(total or 0) - int(local or 0)


def amend(ctx: Ctx, message: str = "", *, user_approved: bool = False) -> dict:
    _need_branch(ctx)
    has_parent = ctx.ok("rev-parse", "--verify", "--quiet", "HEAD~1")
    if (_pushed(ctx, "HEAD~1") if has_parent else int(not ctx.git("branch", "-r", "--contains", "HEAD",
                                                                  check=False).strip() == "")):
        raise GitOpError("Последний коммит уже на origin — его amend потребует force-пуша; сделай новый коммит")
    gate(ctx, "history", user_approved=user_approved, detail="amend последнего коммита")
    ref = backup(ctx, "amend")
    ctx.git("add", "-A")
    ctx.git("commit", "-q", "--amend", *(["-m", message] if message else ["--no-edit"]))
    ctx.refresh()
    _record(ctx, f"amend → {ctx.head[:8]} (backup {ref})")
    return {"ok": True, "sha": ctx.head[:12], "backup": ref}


def reset_to(ctx: Ctx, ref: str, *, keep_changes: bool = True, user_approved: bool = False) -> dict:
    """Откатить ветку на ref (незапушенное): keep_changes — правки остаются в дереве (--soft/--mixed)."""
    _need_branch(ctx)
    if not ctx.ok("rev-parse", "--verify", "--quiet", ref):
        raise GitOpError(f"Нет такого коммита: {ref}")
    if not ctx.ok("merge-base", "--is-ancestor", ref, "HEAD"):
        raise GitOpError(f"{ref} не предок HEAD — это не откат, а переход на другую историю")
    if _pushed(ctx, ref):
        raise GitOpError("Часть этих коммитов уже на origin — откат потребует force-пуша; сделай revert")
    gate(ctx, "history", user_approved=user_approved, detail=f"reset на {ref}{'' if keep_changes else ' (--hard)'}")
    bref = backup(ctx, "reset")
    ctx.git("reset", "-q", "--mixed" if keep_changes else "--hard", ref)
    ctx.refresh()
    _record(ctx, f"reset на {ref} (backup {bref})")
    return {"ok": True, "head": ctx.head[:12], "backup": bref}


def push(ctx: Ctx, *, force: bool = False, dry_run: bool = False, user_approved: bool = False,
         expected_branch: str = "") -> dict:
    """Пуш текущей ветки в одноимённую на origin. force — только --force-with-lease."""
    _need_branch(ctx)
    branch = ctx.branch
    if expected_branch and branch != expected_branch:
        raise GitOpError(f"Копия на ветке {branch}, а ожидалась {expected_branch}; переключать молча не буду")
    if ctx.git("status", "--porcelain", check=False).strip():
        raise GitOpError("Есть незакоммиченное — сначала коммит")
    code, out = ctx.runner(["git", "-C", ctx.root, "fetch", "origin", branch])
    remote_exists = code == 0
    if not remote_exists and "couldn't find remote ref" not in out.lower():
        raise GitOpError(f"git fetch origin {branch}: {out[-300:]}")
    diverged = remote_exists and not ctx.ok("merge-base", "--is-ancestor", f"origin/{branch}", "HEAD")
    if diverged and not force:
        raise GitOpError(f"origin/{branch} ушла вперёд или разошлась с копией — сначала jwu_git_sync "
                         f"(или force-пуш, если переписывали свою ветку)")
    rng = [f"origin/{branch}..HEAD"] if remote_exists else ["HEAD", "--not", "--remotes=origin"]
    commits = [ln for ln in ctx.git("log", "--format=%h %s", *rng, check=False).splitlines() if ln.strip()]
    result = {"ok": True, "repo": ctx.remote, "path": ctx.root, "branch": branch, "new_branch": not remote_exists,
              "commits": commits, "force": bool(force and diverged), "pushed": False}
    if not commits and not (force and diverged):
        return {**result, "reason": "нечего пушить"}
    if dry_run:
        return result
    op = "force_push" if force and diverged else "push"
    gate(ctx, op, user_approved=user_approved,
         detail=f"{len(commits)} коммитов → origin/{branch}: " + "; ".join(c.split(' ', 1)[-1] for c in commits[:3]))
    cmd = ["push", "-u", "origin", f"HEAD:refs/heads/{branch}"]
    if op == "force_push":
        cmd.insert(1, f"--force-with-lease=refs/heads/{branch}")
    ctx.git(*cmd)
    _record(ctx, f"{'force-' if op == 'force_push' else ''}пуш {branch}: {len(commits)} коммитов")
    from . import todo

    todo.mark_dirty(ctx.store, branch=(ctx.remote, branch))   # доска дотянет PR ветки, не дожидаясь синка
    return {**result, "pushed": True}


def push_pr_source(ctx: Ctx, *, job_id: int, source_repo: str, branch: str, clone_urls: list[str],
                   dry_run: bool, user_approved: bool, expected_head: str,
                   expected_remote_sha: str, expected_destination: str, live_sha: str,
                   before_send: Optional[Callable[[], None]] = None) -> dict:
    """Fast-forward one existing PR ref from an exact reviewed commit (never set upstream)."""
    _need_branch(ctx)
    _check_commit_worktree(ctx, job_id)
    ref = f"refs/heads/{branch}"
    if not branch or not ctx.ok("check-ref-format", ref) or ctx.git("status", "--porcelain").strip():
        raise GitOpError("Некорректная ветка PR или есть незакоммиченное")
    urls = ctx.git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or ctx.remote != source_repo.lower() or gp.remote_slug(urls[0]) != ctx.remote:
        raise GitOpError("origin не совпадает с исходным репозиторием PR")
    url = urls[0]
    if _repository_endpoint(url) not in {_repository_endpoint(u) for u in clone_urls}:
        raise GitOpError("Адрес origin не соответствует Bitbucket-репозиторию PR")
    head = ctx.git("rev-parse", "HEAD").strip()
    if head != ctx.head:
        raise GitOpError("HEAD изменился — повтори превью")
    advertised = ctx.git("ls-remote", "--refs", "--", url, ref).splitlines()
    if len(advertised) != 1 or advertised[0].split()[1:] != [ref]:
        raise GitOpError("Исходная ветка PR не существует на origin")
    remote = advertised[0].split()[0]
    destination = f"{ctx.remote}:{ref}"
    if live_sha and live_sha != remote:
        raise GitOpError("Bitbucket и Git показывают разные SHA исходной ветки PR")
    if not dry_run and (expected_head != head or expected_destination != destination
                        or not re.fullmatch(r"[0-9a-f]{%d}" % len(head), expected_remote_sha)
                        or (remote != expected_remote_sha and remote != head)):
        raise GitOpError("Назначение, HEAD или SHA ветки PR не совпадает с превью")
    if not ctx.ok("cat-file", "-e", remote):
        ctx.git("fetch", "--no-tags", "--no-write-fetch-head", "--", url, ref)
    contained = ctx.ok("--no-replace-objects", "merge-base", "--is-ancestor", head, remote)
    if not contained and not ctx.ok("--no-replace-objects", "merge-base", "--is-ancestor", remote, head):
        raise GitOpError("Не fast-forward: сначала синхронизируй ветку PR")
    commits = ctx.git("log", "--format=%h %s", f"{remote}..{head}").splitlines()
    result = {"ok": True, "repo": ctx.remote, "path": ctx.root, "branch": branch, "work_branch": ctx.branch,
              "expected_destination": destination, "expected_head": head, "expected_remote_sha": remote,
              "commits": commits, "new_branch": False,
              "force": False, "pushed": False}
    if dry_run or contained:
        return result
    # Resolve hard denials, missing consent and missing grants before spending any one-shot grant.
    def priority(name: str) -> int:
        level = gp.decide(ctx.policy, "push", remote=ctx.remote, branch=name, where=ctx.where).level
        if level == "deny":
            return 0
        if level == "ask" and not user_approved:
            return 1
        if level == "grant" and not gp.available_grant(ctx.store, remote=ctx.remote, branch=name, op="push",
                                                      head=head, policy=ctx.policy):
            return 2
        return 3

    for name in sorted(dict.fromkeys((branch, ctx.branch)), key=priority):
        gate(ctx, "push", branch=name, user_approved=user_approved, detail=f"{head} → {ctx.remote}:{branch} ({remote})")
    if ctx.git("rev-parse", "HEAD").strip() != head or ctx.git("symbolic-ref", "--short", "HEAD").strip() != ctx.branch:
        raise GitOpError("Рабочая копия изменилась после превью")
    # The lease is a compare-and-swap, not permission to rewrite: ancestry was checked on these exact OIDs.
    if before_send is not None:
        before_send()
    out = ctx.git("push", "--porcelain", "--no-follow-tags", "--recurse-submodules=no", f"--force-with-lease={ref}:{remote}",
                  "--", url, f"{head}:{ref}")
    if any(line.startswith("=\t") for line in out.splitlines()):
        raise GitOpError("SHA ветки PR изменился во время пуша — повтори превью")
    _record(ctx, f"пуш в исходную ветку PR {ctx.remote}:{branch}: {remote} → {head}")
    from . import todo

    todo.mark_dirty(ctx.store, branch=(ctx.remote, branch))
    return {**result, "pushed": True}


def delete_branch(ctx: Ctx, branch: str, *, remote: bool = False, user_approved: bool = False) -> dict:
    if branch == ctx.branch:
        raise GitOpError("Нельзя удалить текущую ветку — сначала переключись")
    busy = next((p for p, b in _linked_trees(ctx).items() if b == branch), "")
    if busy:
        raise GitOpError(f"Ветка {branch} занята рабочей копией {busy} — убери копию: "
                         f"jwu_git_worktree_remove(path=«{busy}») (ветку она удалит сама)")
    gate(ctx, "delete_branch", branch=branch, user_approved=user_approved,
         detail=f"удалить {branch}{' и на origin' if remote else ''}")
    ref = f"{BACKUP_PREFIX}{datetime.now(timezone.utc):%Y%m%d-%H%M%S}-delete-{branch.replace('/', '_')}"
    if ctx.ok("rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"):
        ctx.git("update-ref", ref, f"refs/heads/{branch}")
        ctx.git("branch", "-D", branch)
    if remote:
        ctx.git("push", "origin", "--delete", branch)
    _record(ctx, f"удалил ветку {branch}{' (и на origin)' if remote else ''}")
    return {"ok": True, "deleted": branch, "backup": ref}


def tag(ctx: Ctx, name: str, *, message: str = "", push_tag: bool = False, user_approved: bool = False) -> dict:
    if not name or name.startswith("-"):
        raise GitOpError("Нужно имя тега")
    gate(ctx, "tag", user_approved=user_approved, detail=f"тег {name}{' + пуш' if push_tag else ''}")
    ctx.git("tag", *(["-a", name, "-m", message] if message else [name]))
    if push_tag:
        ctx.git("push", "origin", f"refs/tags/{name}")
    _record(ctx, f"тег {name}{' (запушен)' if push_tag else ''}")
    return {"ok": True, "tag": name}


def undo(ctx: Ctx, ref: str = "", *, user_approved: bool = False) -> dict:
    """Вернуть ветку и дерево к backup-ссылке. Без ref — список. Всегда с «да» пользователя."""
    items = backups(ctx)
    if not ref:
        return {"ok": True, "backups": items}
    if not ref.startswith(BACKUP_PREFIX):
        ref = BACKUP_PREFIX + ref
    if not any(b["ref"] == ref for b in items):
        raise GitOpError(f"Нет такой backup-ссылки: {ref}")
    if "-worktree-" in ref:
        raise GitOpError(f"{ref} — бэкап убранной копии, а не этой ветки: вернуть правки — "
                         f"`git stash apply {ref}` или патч из ответа jwu_git_worktree_remove (git apply)")
    if not user_approved:
        raise Blocked(op="undo", level="ask", rule="откат всегда с «да»", reason="откат меняет ветку и дерево",
                      ask_user=f"Покажи пользователю, к чему откатываемся ({ref}), и спроси «да / нет».",
                      retry="после «да» повтори с user_approved=True")
    before = backup(ctx, "undo")
    is_stash = "jwu backup before" in ctx.git("log", "-1", "--format=%s", ref, check=False)
    base = f"{ref}^1" if is_stash else ref
    ctx.git("reset", "-q", "--hard", base)
    if is_stash:
        ctx.git("stash", "apply", ref, check=False)
    ctx.refresh()
    _record(ctx, f"откат к {ref} (прежнее состояние — {before})")
    return {"ok": True, "head": ctx.head[:12], "restored": ref, "backup": before}


def _squash_base(ctx: Ctx, onto: str) -> str:
    """База сквоша: onto или точка ответвления от целевой ветки (после её мержей — сдвигается вперёд)."""
    if onto:
        if not ctx.ok("rev-parse", "--verify", "--quiet", f"{onto}^{{commit}}"):
            raise GitOpError(f"Нет такого коммита: {onto}")
        if not ctx.ok("merge-base", "--is-ancestor", onto, "HEAD"):
            raise GitOpError(f"{onto} не предок HEAD — сквошить не на что")
        return ctx.git("rev-parse", f"{onto}^{{commit}}").strip()
    target = gp.target_branch(ctx.policy, ctx.remote)
    if not target:
        raise GitOpError("Не знаю целевую ветку: укажи onto или задай её репозиторию (jwu git repo set --target)")
    if ctx.branch == target:
        raise GitOpError(f"{ctx.branch} — сама целевая ветка, её не сквошат")
    ctx.git("fetch", "origin", target)
    base = ctx.git("merge-base", "HEAD", f"origin/{target}", check=False).strip()
    if not base:
        raise GitOpError(f"У {ctx.branch} нет общей истории с origin/{target} — укажи onto")
    return base


def _backup_branch(ctx: Ctx) -> str:
    """Видимая копия ветки до сквоша: backup/<ветка>-<время> — в IDE и git branch, удаляется руками."""
    name = f"backup/{ctx.branch}-{datetime.now():%Y%m%d-%H%M%S}"
    candidate, n = name, 1
    while ctx.ok("rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}"):
        n += 1
        candidate = f"{name}-{n}"
    return candidate if ctx.ok("branch", candidate, "HEAD") else ""


def squash(ctx: Ctx, message: str = "", *, onto: str = "", dry_run: bool = False,
           user_approved: bool = False) -> dict:
    """Склеить коммиты ветки после базы в один. Перед этим — backup-ссылка и видимая ветка backup/…;
    после — сверка дерева с бэкапом (разошлось — откат и ошибка)."""
    _need_branch(ctx)
    if ctx.git("status", "--porcelain", check=False).strip():
        raise GitOpError("Есть несохранённое — сначала коммит (jwu_git_commit) или stash")
    base = _squash_base(ctx, onto)
    commits = [ln for ln in ctx.git("log", "--reverse", "--format=%h %s", f"{base}..HEAD",
                                    check=False).splitlines() if ln.strip()]
    result = {"ok": True, "branch": ctx.branch, "base": base[:12], "commits": commits,
              "files": ctx.git("diff", "--name-status", base, "HEAD", check=False).splitlines(),
              "pushed": _pushed(ctx, base), "squashed": False}
    if len(commits) < 2:
        return {**result, "reason": "сквошить нечего — после базы меньше двух коммитов"}
    if dry_run:
        return result
    if not (message or "").strip():
        raise GitOpError("Пустое сообщение коммита — его пишет jwu-commit-message")
    gate(ctx, "history", user_approved=user_approved,
         detail=f"сквош {len(commits)} коммитов {ctx.branch} на {base[:8]}")
    old = ctx.head
    ref = backup(ctx, "squash")
    keep = _backup_branch(ctx)
    try:
        ctx.git("reset", "-q", "--soft", base)
        ctx.git("commit", "-q", "-m", message)
        if not ctx.ok("diff", "--quiet", old, "HEAD"):
            raise GitOpError("после сквоша дерево разошлось с исходным")
    except GitOpError as exc:
        ctx.git("reset", "-q", "--hard", old, check=False)
        ctx.refresh()
        raise GitOpError(f"Сквош не удался, ветка возвращена на {old[:8]}: {exc}") from exc
    ctx.refresh()
    _record(ctx, f"сквош {len(commits)} коммитов → {ctx.head[:8]} «{message.splitlines()[0][:80]}» "
                 f"(backup {ref}{', ветка ' + keep if keep else ''})")
    out = {**result, "squashed": True, "sha": ctx.head[:12], "backup": ref, "backup_branch": keep}
    if result["pushed"]:
        out["next"] = ("часть коммитов уже на origin — пуш только force: "
                       "jwu_git_push(force=True) после «да»")
    return out


# --------------------------------------------------------------------------- #
# Рабочие копии (git worktree): убрать копию агента или работы
# --------------------------------------------------------------------------- #

AGENT_TREES = Path(".claude") / "worktrees"     # куда harness Claude Code кладёт копии субагентов


def patch_dir() -> Path:
    from .config import data_dir

    return data_dir() / "git-backups"


def _prune_patches(days: int) -> None:
    root = patch_dir()
    edge = datetime.now(timezone.utc).timestamp() - days * 86400
    for f in root.glob("*/*.patch") if root.is_dir() else []:
        try:
            if f.stat().st_mtime < edge:
                f.unlink()
        except OSError:
            pass


def _linked_trees(ctx: Ctx) -> dict[str, str]:
    """Связанные копии репозитория: путь (resolved) → ветка ('' — detached)."""
    out: dict[str, str] = {}
    cur = ""
    for line in ctx.git("worktree", "list", "--porcelain", check=False).splitlines():
        if line.startswith("worktree "):
            cur = str(Path(line[9:]).resolve())
            out[cur] = ""
        elif line.startswith("branch ") and cur:
            out[cur] = line[7:].removeprefix("refs/heads/")
    out.pop(str(Path(ctx.root).resolve()), None)
    return out


CLAUDE_LOCK = re.compile(r"^claude agent\b")      # замок harness: «claude agent agent-<id> (pid … start …)»


def tree_lock(repo: str, path: str, runner: Runner = _run) -> Optional[str]:
    """Причина git-замка копии (``''`` — замок без причины); ``None`` — не заблокирована."""
    want = str(Path(path).resolve())
    cur, lock = "", None
    code, out = runner(["git", "-C", repo, "worktree", "list", "--porcelain"])
    for line in out.splitlines() if code == 0 else []:
        if line.startswith("worktree "):
            if cur == want:
                break
            cur, lock = str(Path(line[9:]).resolve()), None
        elif cur and (line == "locked" or line.startswith("locked ")):
            lock = _unquote(line[7:].strip())
    return lock if cur == want else None


def _unquote(text: str) -> str:
    """Строка porcelain в C-кавычках (git так пишет не-ASCII: ``"\\320\\264…"``) → как есть."""
    if len(text) < 2 or not (text.startswith('"') and text.endswith('"')):
        return text
    import codecs

    return codecs.escape_decode(text[1:-1].encode())[0].decode("utf-8", "replace")


def claude_lock(repo: str, path: str, runner: Runner = _run) -> Optional[str]:
    """Замок, который jwu вправе снять перед уборкой копии; ``None`` — замка нет.

    Claude Code вешает на копию субагента замок «claude agent …» с pid своей сессии и не
    снимает его, пока сессия жива (днями), — ``worktree remove --force`` на нём падает.
    Снимаем замок harness (по причине) и замок без причины на копии в ``.claude/worktrees/``;
    чужой замок с иной причиной — отказ: копию кто-то держит намеренно.
    """
    return _claude_unlockable(repo, path, tree_lock(repo, path, runner))


def _claude_unlockable(repo: str, path: str, lock: Optional[str]) -> Optional[str]:
    if lock is None:
        return None
    harness_place = str(Path(path).resolve()).startswith(str(Path(repo).resolve() / AGENT_TREES) + "/")
    if CLAUDE_LOCK.match(lock) or (not lock and harness_place):
        return lock
    raise GitOpError(f"{path}: копия заблокирована не Claude Code (git worktree lock: «{lock or 'без причины'}») — "
                     "не трогаю; сними замок сам (git worktree unlock), если копия больше не нужна")


def release_claude_lock(repo: str, path: str, runner: Runner = _run) -> Optional[str]:
    """Снять замок Claude Code с копии (см. ``claude_lock``); вернуть его причину или ``None``."""
    lock = claude_lock(repo, path, runner)
    if lock is not None:
        code, out = runner(["git", "-C", repo, "worktree", "unlock", str(path)])
        if code != 0:
            raise GitOpError(f"{path}: git worktree unlock: {out.strip()[-300:]}")
    return lock


def allowed_place(store: "Store", repo_root: str, path: Path) -> bool:
    """Копия лежит там, где jwu может её убирать: ``.claude/worktrees/`` репо или каталог работ."""
    from . import jobspace

    roots = [Path(repo_root).resolve() / AGENT_TREES]
    jobs = jobspace.jobs_dir(store, store.workspace_id)
    if jobs:
        roots.append(Path(jobs).resolve())
    return any(path != r and str(path).startswith(str(r) + "/") for r in roots)


def main_repo_of(path: str, runner: Runner = _run) -> str:
    """Корень основного репозитория для папки (в т.ч. для связанной копии)."""
    code, out = runner(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"])
    if code != 0 or not out.strip():
        return ""
    common = Path(out.strip().splitlines()[-1])
    return str(common.parent if common.name == ".git" else common)


def registered_component(store: "Store", path: Path) -> tuple[int, str] | None:
    """Prove which component owns a registered linked checkout before routing work."""
    from .gitinfo import find_repo_root

    root = find_repo_root(path)
    if root is None or not (root / ".git").is_file():
        return None
    rows = store.conn.execute(
        "SELECT id, workspace_id, meta FROM job_resources"
        " WHERE kind = 'worktree' AND removed_at = '' AND ref = ?",
        (str(root),),
    ).fetchall()
    if not rows:
        return None
    if len(rows) != 1:
        raise GitOpError(f"Неоднозначная регистрация рабочей копии: {root}")
    row = rows[0]
    try:
        store.check_worktree_path(root, resource_id=row["id"])
        repo = Path(json.loads(row["meta"])["repo"])
        identity = linked_worktree.identify(_run, root, source=repo, detached=True)
        if identity.main != repo:
            raise ValueError("Не совпал основной репозиторий")
    except (JobWorktreeConflict, ValueError, KeyError, TypeError) as exc:
        raise GitOpError(f"Не подтверждена регистрация рабочей копии: {root}") from exc
    return row["workspace_id"], str(repo)


def worktree_remove(store: "Store", path: str, *, delete_branch: bool = True, user_approved: bool = False,
                    runner: Runner = _run, notify: Optional[Notify] = None, job_id: int | None = None,
                    resource_id: int | None = None, preview_token: str = "") -> dict:
    """Убрать рабочую копию: бэкап несохранённого → точный worktree remove; ветку сохранить.

    Без явного режима работы зарегистрированные копии не удаляются.
    Только копии в ``<репо>/.claude/worktrees/`` (субагенты Claude Code) и в каталоге работ jwu.
    Несохранённое в копии — норма (агент оставляет правки в индексе): оно уходит в бэкап
    (патч в каталоге данных jwu + backup-ссылка), а не мешает удалению. ``path`` = корень
    репозитория — только отчёт о кандидатах на prune; записи Git не меняются.

    При ``delete_branch=True`` ответ отдельно объясняет, почему ветка сохранена.
    """
    if job_id is not None or resource_id is not None or preview_token:
        if type(job_id) is not int or job_id < 1 or type(resource_id) is not int or resource_id < 1:
            raise GitOpError("Для удаления копии работы укажите её точные job_id, resource_id и абсолютный path")
        return _remove_job_worktree(store, path, job_id, resource_id, preview_token, user_approved, runner, notify)
    target = Path(path).expanduser().absolute()
    try:
        real_target = target.resolve()
        # Cheap refusal before Git/policy. Admission repeats this under the registry lock.
        store.check_worktree_path(real_target)
        real = linked_worktree.root_path(target)
        rows = linked_worktree.entries(runner, real)
        main = rows[0].path
        if main == real:
            return _worktree_prune(rows)
        identity = linked_worktree.identify(runner, target, source=main, detached=True)
        if identity.root != real or identity.main != main:
            raise GitOpError("Рабочая копия изменилась — удаление не выполнено")
        ctx = context(store, str(identity.main), runner=runner, notify=notify)
        if not allowed_place(store, ctx.root, real):
            raise GitOpError(f"{path}: убираю только копии в {AGENT_TREES}/ репозитория и в каталоге работ jwu")
        branch = identity.branch
        lock = _claude_unlockable(ctx.root, str(real), identity.entry.lock)
        gate(ctx, "worktree", user_approved=user_approved, detail=f"убрать копию {real.name}")
        attempt = store.reserve_worktree_removal(identity.root, identity.main, identity.admin, branch, identity.head)
        try:
            if (linked_worktree.identify(runner, target, source=main, detached=True) != identity
                    or not allowed_place(store, ctx.root, real)):
                raise GitOpError("Рабочая копия изменилась — удаление не выполнено")
            store.check_worktree_removal(real, attempt)
        except (GitOpError, JobWorktreeConflict, linked_worktree.WorktreeIdentityError, OSError, sqlite3.Error):
            # No backup or Git mutation was attempted. Release our exact reservation only.
            try:
                store.finish_worktree_removal(real, attempt)
            except (JobWorktreeConflict, sqlite3.Error) as exc:
                raise _removal_uncertain(real, attempt, exc) from exc
            raise

        try:
            result = _backup_and_remove(ctx, identity, lock, attempt)
            _verify_worktree_removed(ctx, identity)
            if delete_branch and branch:
                # branch -D cannot compare an expected object ID. update-ref -d
                # can, but bypasses Git's guard for branches used by worktrees.
                result["branch_kept"] = ("Ветка сохранена: Git не может одним действием проверить, что она "
                                         "не сдвинулась и не занята другой копией, и удалить её.")
            store.finish_worktree_removal(real, attempt)
        except (GitOpError, JobWorktreeConflict, linked_worktree.WorktreeIdentityError, OSError, sqlite3.Error) as exc:
            # Do not release after partial Git/backup activity on an ambiguous outcome.
            raise _removal_uncertain(real, attempt, exc) from exc
    except JobWorktreeConflict as exc:
        raise GitOpError(f"{exc} Зарегистрированная копия не изменена.") from exc
    except (linked_worktree.WorktreeIdentityError, OSError) as exc:
        raise GitOpError(f"{path}: это не рабочая копия с подтверждённой связью Git ({exc})") from exc
    except sqlite3.Error as exc:
        raise GitOpError("Не удалось сериализовать удаление с реестром рабочих копий Jwu; проверьте состояние копии") from exc

    ref = result["backup"]["ref"]
    _record(ctx, f"убрал копию {real.name}"
            + (f"; снял замок Claude Code ({result['unlocked']})" if lock is not None else "")
            + (f"; бэкап {ref}" if ref else ""))
    return result


_JOB_REMOVAL_GIT = ("--no-optional-locks", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false",
                    "-c", "protocol.allow=never")


def _job_removal_snapshot(ctx: Ctx, identity: linked_worktree.Identity) -> tuple[str, list[dict], list[str], bool]:
    # Share the existing bounded reader and mount probe, not the job-cleanup flow.
    from .jobremoval import Keep, _Native, _stamp

    scan = _RebindScan()
    try:
        native = _Native()
    except Keep as exc:
        raise GitOpError(str(exc)) from exc
    scan.file_bytes = 512 * 1024 * 1024
    stamps = {}
    algorithm = "sha256" if len(identity.head) == 64 else "sha1"

    def walk(path: Path, parent: int, name: str, mount, manifest: dict, *, checkout: bool, prefix: str = "") -> None:
        scan.remaining()
        if len(stamps) >= 50_000 or len(path.parts) > 100:
            raise GitOpError("Слишком много файлов или уровней каталогов для точного превью")
        node = os.stat(name, dir_fd=parent, follow_symlinks=False)
        stamp = stamps[path] = _stamp(node)
        if checkout and prefix and name.casefold() == ".git" and prefix != ".git":
            raise GitOpError("Вложенная рабочая копия Git не удаляется")
        if not checkout and (name.endswith(".lock") or name in _REBIND_PENDING):
            raise GitOpError("В копии есть незавершённая операция Git или замок")
        blob = hashlib.new(algorithm, f"blob {node.st_size}\0".encode())
        if stat.S_ISLNK(node.st_mode) and checkout and prefix != ".git":
            mode = "120000"
            blob.update(os.fsencode(os.readlink(name, dir_fd=parent)))
        else:
            directory = stat.S_ISDIR(node.st_mode)
            if not directory and not stat.S_ISREG(node.st_mode):
                raise GitOpError("Специальный файл или неподтверждённый путь Git не удаляется")
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK |
                         (os.O_DIRECTORY if directory else 0), dir_fd=parent)
            try:
                if native.mount(fd) != mount or _stamp(os.fstat(fd)) != stamp:
                    raise GitOpError("Путь изменился или найдено отдельное монтирование")
                if directory:
                    mode = "directory"
                    with os.scandir(fd) as children:
                        for child in children:
                            rel = f"{prefix}/{child.name}" if prefix else child.name
                            walk(path / child.name, fd, child.name, mount, manifest, checkout=checkout, prefix=rel)
                else:
                    mode = "100755" if node.st_mode & stat.S_IXUSR else "100644"
                    if node.st_size > scan.file_bytes:
                        raise GitOpError("Превышен лимит размера файлов для точного превью")
                    while chunk := os.read(fd, min(1024 * 1024, scan.file_bytes + 1)):
                        scan.charge_file(len(chunk))
                        blob.update(chunk)
                if _stamp(os.fstat(fd)) != stamp:
                    raise GitOpError("Содержимое изменилось во время проверки")
            finally:
                os.close(fd)
        manifest[prefix] = (mode, blob.hexdigest())

    def tree(root: Path, *, checkout: bool) -> dict:
        manifest: dict = {}
        parent = os.open(root.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            walk(root, parent, root.name, native.mount(parent), manifest, checkout=checkout)
        finally:
            os.close(parent)
        return manifest

    def git(*args: str) -> str:
        return _rebind_git_output(ctx, scan, (*_JOB_REMOVAL_GIT, *args))

    def names(raw: str) -> list[str]:
        if raw and not raw.endswith("\0"):
            raise GitOpError("Не удалось прочитать точный список путей Git")
        return raw.split("\0")[:-1]

    def path_batches(paths):
        # Keep argv small even for deeply nested / non-UTF-8 names on macOS.
        batch, size = [], 0
        for name in paths:
            length = len(os.fsencode(name)) + 1
            if batch and size + length > 16 * 1024:
                yield batch
                batch, size = [], 0
            batch.append(name)
            size += length
        if batch:
            yield batch

    def filter_overrides(index: dict) -> tuple[str, ...]:
        code, output, errors = scan.git(["git", "-C", ctx.root, *_JOB_REMOVAL_GIT, "config", "--includes",
                                        "-z", "--get-regexp", r"^filter\..*\.(clean|process)$"])
        if (code, output, errors) == (1, b"", b""):
            return ()
        if code or not output or errors:
            raise GitOpError("Не удалось проверить настройки фильтров Git — операция удаления запрещена")
        commands = {}
        for record in names(os.fsdecode(output)):
            key, sep, value = record.partition("\n")
            if not sep:
                raise GitOpError("Не удалось прочитать настройки фильтров Git")
            commands[key] = value
        active = {key.rsplit(".", 1)[0][len("filter."):] for key, value in commands.items() if value}

        def regular(name: str) -> bool:
            if name in files:
                return files[name][0] in {"100644", "100755"}
            # Git looks up index paths by their spelling: on case-insensitive or
            # Unicode-normalizing filesystems the actual dirent can differ.
            try:
                stamp, _ = _rebind_file(ctx.root, name, scan, deleted=True, content=False)
            except OSError as exc:
                if exc.errno not in (errno.ENOTDIR, errno.ELOOP):
                    raise
                return False
            return stamp != ("deleted",) and stat.S_ISREG(stamp[0])

        if active:
            for batch in path_batches(name for name in index if regular(name)):
                attrs = names(git("check-attr", "-z", "--all", "--", *batch))
                if len(attrs) % 3:
                    raise GitOpError("Не удалось проверить атрибуты фильтров Git")
                if any(attr == "filter" and driver in active for attr, driver in zip(attrs[1::3], attrs[2::3])):
                    raise GitOpError("Применяется внешний clean/process-фильтр Git — операция удаления запрещена")
        # Neutralize the inspected commands as well, in case attributes change
        # before Git reads them again. The snapshot itself is checked below.
        return tuple(arg for key in commands for arg in ("-c", f"{key}="))

    try:
        files, admin = tree(identity.root, checkout=True), tree(identity.admin, checkout=False)
        index = {}
        for line in names(git("ls-files", "--stage", "-z")):
            header, _, name = line.partition("\t")
            match = re.fullmatch(r"(100644|100755|120000) ([0-9a-f]+) 0", header)
            if not match or not name or name in index:
                raise GitOpError("Индекс содержит конфликт или подмодуль; безопасное удаление не подтверждено")
            index[name] = match.groups()
        overrides = filter_overrides(index)
        staged = set(names(git("diff", "--cached", "--name-only", "--no-renames", "--no-ext-diff", "--no-textconv",
                               "-z", identity.head, "--")))
        ignored = set(names(git("ls-files", "--others", "--ignored", "--exclude-standard", "-z")))
        status = git(*overrides, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignore-submodules=none")
        files.pop("")
        files.pop(".git")
        # Git's status can skip files due to index flags/stat cache. Compare
        # mismatching regular files using Git's clean-side built-in conversions,
        # but retain the raw manifest unchanged for the consent digest.
        normalized = {}
        for batch in path_batches(name for name, (mode, blob) in index.items()
                                  if mode != "120000" and name in files and files[name][0] == mode
                                  and files[name][1] != blob):
            hashes = git(*overrides, "hash-object", "--", *batch).splitlines()
            if len(hashes) != len(batch) or any(len(blob) != len(identity.head) or not re.fullmatch(r"[0-9a-f]+", blob)
                                                for blob in hashes):
                raise GitOpError("Не удалось сравнить содержимое файлов с индексом Git")
            normalized.update(zip(batch, hashes))
        parents = {str(parent) for name in files.keys() | index.keys() for parent in Path(name).parents}
        losses = []
        for name in sorted(files.keys() | index.keys() | staged):
            kinds = ["staged"] if name in staged else []
            if name in index and files.get(name) != index[name] and normalized.get(name) != index[name][1]:
                kinds.append("unstaged")
            elif name in files and name not in index and (files[name][0] != "directory" or name not in parents):
                kinds.append("ignored" if name in ignored or name + "/" in ignored else "untracked")
            if kinds:
                losses.append({"path": name, "types": kinds})
        admin_paths = sorted(name for name, (mode, _) in admin.items() if mode != "directory"
                             and name not in {"HEAD", "commondir", "gitdir", "index"})
        if len(json.dumps([losses, admin_paths], ensure_ascii=True)) > 32_768:
            raise GitOpError("Список локальных потерь слишком велик, чтобы показать его целиком")
        if any(_stamp(path.lstat()) != stamp for path, stamp in stamps.items()):
            raise GitOpError("Содержимое изменилось во время проверки")
        snapshot = json.dumps([asdict(identity), ctx.remote, files, admin, index, losses, status,
                               [(str(path), stamp) for path, stamp in sorted(stamps.items())]],
                              default=str, ensure_ascii=True, sort_keys=True)
        return hashlib.sha256(snapshot.encode("ascii")).hexdigest(), losses, admin_paths, bool(status and losses)
    except (OSError, Keep) as exc:
        raise GitOpError("Не удалось безопасно прочитать содержимое рабочей копии") from exc


def _remove_job_worktree(store: "Store", path: str, job_id: int, resource_id: int, preview_token: str,
                         user_approved: bool, runner: Runner, notify: Optional[Notify]) -> dict:
    from . import jobspace

    try:
        root = resource_paths.canonical(path)
        target = store.job_worktree_removal_target(job_id, resource_id, path)
        meta = target.resource["meta"]
        repo = resource_paths.canonical(meta["repo"])
        jobs_dir = jobspace.jobs_dir(store, store.workspace_id)
        job = store.get_job(job_id)
        if (job is None or job.uid != target.uid or jobs_dir is None
                or root != jobs_dir.resolve(strict=True) / jobspace.worktree_name(repo, job)
                or any(a.casefold() == ".openclaw" and b.casefold() == "worktrees"
                       for a, b in zip(root.parts, root.parts[1:]))):
            raise GitOpError("Путь не принадлежит штатной копии этой работы Jwu")

        def identify() -> linked_worktree.Identity:
            current = linked_worktree.identify(runner, root, source=repo)
            registered = current.registration_meta()
            if (current.root != root or current.main != repo or current.branch != meta["branch"]
                    or current.entry.lock is not None or root in repo.parents
                    or any(meta[key] != value for key, value in registered.items() if key in meta)
                    or (meta.get("relation") == "owned" and not registered.keys() <= meta.keys())):
                raise GitOpError("Git не подтвердил точную регистрацию незаблокированной рабочей копии")
            return current

        identity = identify()
        ctx = context(store, path, runner=runner, notify=notify, register_policy=False)
        if (ctx.root, ctx.branch, ctx.head) != (path, identity.branch, identity.head):
            raise GitOpError("Рабочая копия изменилась — нужно новое превью")
        ctx.job_id, ctx.where = job_id, "job"
        digest, losses, admin_paths, needs_force = _job_removal_snapshot(ctx, identity)
        token = hashlib.sha256(json.dumps(["job-worktree-remove-v1", asdict(target), digest], sort_keys=True,
                                           ensure_ascii=True).encode("ascii")).hexdigest()
        policy = gp.decide(ctx.policy, "worktree", remote=ctx.remote, branch=ctx.branch, where=ctx.where)
        preview = {"job_id": job_id, "resource_id": resource_id, "path": path, "branch": identity.branch,
                   "head": identity.head, "local_losses": losses, "git_admin_paths": admin_paths,
                   "preview_token": token, "policy": policy.level,
                   "notice": "Ветка и коммиты на ней сохраняются; локальные файлы и данные этой копии Git "
                             "(включая её reflog) будут удалены без бэкапа. Новая копия не создаётся."}
        detail = (f"{gp.JOB_WORKTREE_REMOVE_GRANT_PREFIX}#{job_id}, ресурс #{resource_id}, "
                  f"{path!r}, ветка {identity.branch!r}, HEAD {identity.head}, превью {token}")

        def check_policy(approved: bool) -> None:
            try:
                gate(ctx, "worktree", user_approved=approved, detail=detail, record_block=False)
            except Blocked as exc:
                exc.extra.update(preview)
                if exc.level == "ask":
                    exc.ask_user = ("Покажи путь, ветку, HEAD, local_losses, git_admin_paths и notice из превью; "
                                    "спроси «да / нет».")
                    exc.retry = "После «да» повтори тот же вызов с этим preview_token и user_approved=True."
                raise

        if policy.level == "deny":
            check_policy(False)
        if preview_token and preview_token != token:
            raise GitOpError("Состояние копии изменилось после превью — запросите новое превью и согласие")
        if not (preview_token and user_approved):
            if policy.level == "ask":
                check_policy(False)
            return {"ok": True, "preview_only": True, "confirmation_required": True, **preview}

        check_policy(True)
        attempt = store.reserve_worktree_removal(root, repo, identity.admin, identity.branch, identity.head, job=target)
    except (JobWorktreeConflict, linked_worktree.WorktreeIdentityError, OSError, resource_paths.PathConflict) as exc:
        raise GitOpError(str(exc)) from exc
    except sqlite3.Error as exc:
        raise GitOpError("Не удалось проверить реестр рабочих копий; Git не запускался для удаления") from exc

    def unchanged() -> None:
        if (gp.repo_of(path, runner).get("remote") != ctx.remote
                or gp.decide(gp.load(store), "worktree", remote=ctx.remote, branch=ctx.branch, where=ctx.where) != policy
                or identify() != identity or _job_removal_snapshot(ctx, identity)[0] != digest or identify() != identity):
            raise GitOpError("Состояние копии или политика изменились после превью")
        store.check_worktree_removal(root, attempt, job=target)

    errors = (GitOpError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError)
    try:
        unchanged()
    except errors as exc:
        try:
            store.finish_worktree_removal(root, attempt)
        except errors as release_error:
            raise _job_removal_uncertain(root, attempt) from release_error
        raise GitOpError(f"Удаление не начиналось: {exc}") from exc

    try:
        force = ("--force",) if needs_force else ()
        # The path reservation serializes Jwu, not editors or Git run outside Jwu.
        # No lazy fetch; a timeout or an unverified completion retains the reservation.
        remove = _RebindScan(timeout=60).run if runner is _run else runner
        code, _ = remove(["git", "-C", str(repo), *_JOB_REMOVAL_GIT, "worktree", "remove", *force, "--", path])
        if code:
            if code < 0 or code == 124:
                raise GitOpError("Git был прерван или не подтвердил завершение")
            # A retry is safe only if Git, contents and registry all prove no change.
            unchanged()
            store.finish_worktree_removal(root, attempt)
        else:
            _verify_worktree_removed(ctx, identity)
            main = replace(ctx, root=str(repo))
            if main.git("rev-parse", "--verify", f"refs/heads/{identity.branch}") != identity.head:
                raise GitOpError("Не удалось подтвердить сохранение ветки")
            store.finish_worktree_removal(root, attempt, removed_job=target)
    except errors as exc:
        raise _job_removal_uncertain(root, attempt) from exc
    if code:
        raise GitOpError(f"git worktree remove завершился с кодом {code}; копия и регистрация не изменились. "
                         "Устраните ошибку и повторите с актуальным превью.")
    return {**preview, "ok": True, "removed": path, "resource_retired": True, "branch_deleted": False}


def _job_removal_uncertain(path: Path, attempt: str) -> GitOpError:
    return GitOpError(f"Исход удаления {path} не подтверждён (операция {attempt}). "
                      "Не повторяйте удаление: нужна ручная сверка Git, брони и регистрации.")


def _removal_uncertain(path: Path, attempt: str, exc: Exception) -> GitOpError:
    return GitOpError(f"Не удалось подтвердить исход операции {attempt} для {path}: {exc}. "
                      "Не повторяйте удаление или prune; сверьте путь, запись Git и бэкап вручную.")


def _verify_worktree_removed(ctx: Ctx, identity: linked_worktree.Identity) -> None:
    # Success needs independent proof: Git may have partly removed the tree, or the path
    # may have been replaced. lstat also sees a dangling symlink at the old path.
    for path in (identity.root, identity.admin):
        try:
            path.lstat()
        except FileNotFoundError:
            continue
        raise GitOpError(f"После удаления остался путь {path}")
    common = linked_worktree.common_dir(ctx.runner, identity.main)
    st = common.lstat()
    rows = linked_worktree.entries(ctx.runner, identity.main)
    if (common != identity.common or (st.st_dev, st.st_ino) != identity.nodes[1]
            or rows[0].path != identity.main or any(row.path.resolve() == identity.root for row in rows[1:])):
        raise GitOpError("Git не подтвердил отсутствие рабочей копии в исходном репозитории")


def _worktree_prune(rows: list[linked_worktree.Entry]) -> dict:
    # Git cannot compare an approved set of entries and prune only that exact set.
    # A SQLite lock cannot protect it from Git processes outside Jwu either.
    return {"ok": True, "report_only": True, "pruned": [], "removed": None,
            "prunable": sorted({str(row.path) for row in rows[1:] if row.prunable}),
            "message": "Только отчёт: записи Git не удалены; список кандидатов не разрешает удаление."}


def _backup_and_remove(ctx: Ctx, identity: linked_worktree.Identity, lock: Optional[str], attempt: str) -> dict:
    real, branch = identity.root, identity.branch

    # бэкап: всё несохранённое (вместе с неотслеживаемым) одним патчем + ссылка на состояние
    wt = replace(ctx, path=str(real), root=str(real), branch=branch, head=identity.head, job_id=None)
    wt.git("add", "-A")
    patch_text = wt.git("diff", "--cached", "--binary", "HEAD") if wt.head else ""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    patch = ""
    if patch_text.strip():
        folder = patch_dir() / (ctx.remote.replace("/", "_") or Path(ctx.root).name)
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"{stamp}-{real.name}.patch"
        f.write_text(patch_text + ("" if patch_text.endswith("\n") else "\n"), encoding="utf-8")
        patch = str(f)
    state = wt.git("stash", "create", f"jwu backup before worktree {real.name}").strip() or wt.head
    ref = ""
    if state:
        ref = f"{BACKUP_PREFIX}{stamp}-worktree-{real.name}"
        if not ctx.ok("check-ref-format", ref):
            # Git can list a checkout with spaces and other characters illegal in refs.
            ref = f"{BACKUP_PREFIX}{stamp}-worktree-path-{hashlib.sha256(os.fsencode(real)).hexdigest()}"
        ctx.git("update-ref", ref, state)
    _prune_backups(ctx)
    _prune_patches(ctx.policy.backup_days)

    if linked_worktree.identify(ctx.runner, real, source=identity.main, detached=True) != identity:
        raise GitOpError("Рабочая копия изменилась во время подготовки бэкапа — удаление не выполнено")
    ctx.store.check_worktree_removal(real, attempt)
    if lock is not None:
        ctx.git("worktree", "unlock", str(real))
    ctx.git("worktree", "remove", "--force", str(real))
    files = len([ln for ln in patch_text.splitlines() if ln.startswith("diff --git")])
    result = {"ok": True, "removed": str(real), "branch": branch, "branch_deleted": False,
              "backup": {"ref": ref, "patch": patch, "files": files, "keep_days": ctx.policy.backup_days,
                         "restore": (f"git apply --index {patch}" if patch else "")
                         or (f"git stash apply {ref}" if ref else "")}}
    if lock is not None:
        result["unlocked"] = lock or "без причины"
    return result
