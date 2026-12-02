"""Git-операции jwu под политикой (:mod:`gitpolicy`): то, что раньше модель делала голым git.

Каждая пишущая операция сначала спрашивает политику. Отказ — структурированный ответ
(:class:`Blocked`), git не запускается вовсе. Перед тем, что может что-то стереть (sync,
discard, history, undo), снимается backup-ссылка ``refs/jwu/backup/<время>-<операция>`` —
всё откатывается :func:`undo`. Каждое действие — в журнал политики и, если папка — рабочая
копия работы, в журнал этой работы.
"""

from __future__ import annotations

import os
import re
import subprocess
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Optional

from . import gitpolicy as gp

if TYPE_CHECKING:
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
            "SELECT j.num AS num, r.ref AS ref FROM job_resources r JOIN jobs j ON j.id = r.job_id"
            " WHERE r.kind = 'worktree' AND r.removed_at = '' AND r.workspace_id = ?",
            (store.workspace_id,)).fetchall()
    except Exception:  # noqa: BLE001
        return None
    real = str(Path(root).resolve())
    return next((int(r["num"]) for r in rows if r["num"] is not None and str(Path(r["ref"]).resolve()) == real), None)


def context(store: "Store", path: str, *, runner: Runner = _run, notify: Optional[Notify] = None) -> Ctx:
    if not path or not Path(path).exists():
        raise GitOpError(f"Папки {path or '(пусто)'} нет")
    info = gp.repo_of(path, runner)
    if not info:
        raise GitOpError(f"{path}: не git-репозиторий")
    policy = gp.ensure(store)
    if info["remote"] and not policy.repo(info["remote"]):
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


def gate(ctx: Ctx, op: str, *, branch: str = "", user_approved: bool = False, detail: str = "") -> gp.Decision:
    """Решение политики + журнал. Не пустили — :class:`Blocked` (git не трогаем)."""
    branch = branch or ctx.branch
    d = gp.decide(ctx.policy, op, remote=ctx.remote, branch=branch, where=ctx.where)
    what = f"{gp.OP_TITLES[op]} в {ctx.remote or ctx.root}:{branch}"

    def block(reason: str, ask: str, retry: str = "", grant_id: Optional[int] = None) -> Blocked:
        gp.audit(ctx.store, op=op, decision=f"blocked:{d.level}", remote=ctx.remote, branch=branch, rule=d.rule,
                 detail=detail, job_id=ctx.job_id)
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
        if gp.consume_grant(ctx.store, remote=ctx.remote, branch=branch, op=op, head=ctx.head, policy=ctx.policy):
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


def _check_commit_worktree(ctx: Ctx, job_id: int) -> None:
    root, path = Path(ctx.root).resolve(), Path(ctx.path)
    job = ctx.store.get_job(job_id)
    if (not path.is_absolute() or path.resolve() != root or ctx.job_id != job_id
            or job is None or job.status != "active"):
        raise GitOpError(f"Нужна зарегистрированная рабочая копия активной работы #{job_id}")
    matches = [r for r in ctx.store.job_resources(job_id)
               if r["kind"] == "worktree" and Path(r["ref"]).resolve() == root]
    if len(matches) != 1 or matches[0]["meta"].get("branch") != ctx.branch:
        raise GitOpError(f"Рабочая копия или ветка не совпадает с работой #{job_id}")
    source = matches[0]["meta"].get("repo")
    origin = gp.repo_of(source, ctx.runner) if source else None
    args = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if not origin or not ctx.remote or origin["remote"] != ctx.remote:
        raise GitOpError(f"Репозиторий не совпадает с работой #{job_id}")
    code, common = ctx.runner(["git", "-C", origin["root"], *args])
    if code or not common or Path(common).resolve() != Path(ctx.git(*args)).resolve():
        raise GitOpError(f"Репозиторий не совпадает с работой #{job_id}")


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
        _check_commit_worktree(bound, job_id)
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
                   expected_remote_sha: str, expected_destination: str, live_sha: str) -> dict:
    """Fast-forward one existing PR ref from an exact reviewed commit (never set upstream)."""
    from urllib.parse import urlsplit

    _need_branch(ctx)
    _check_commit_worktree(ctx, job_id)
    ref = f"refs/heads/{branch}"
    if not branch or not ctx.ok("check-ref-format", ref) or ctx.git("status", "--porcelain").strip():
        raise GitOpError("Некорректная ветка PR или есть незакоммиченное")
    urls = ctx.git("remote", "get-url", "--push", "--all", "origin").splitlines()
    if len(urls) != 1 or ctx.remote != source_repo.lower() or gp.remote_slug(urls[0]) != ctx.remote:
        raise GitOpError("origin не совпадает с исходным репозиторием PR")
    url = urls[0]
    def endpoint(address: str) -> tuple:
        # HTTP credentials and ssh:// vs scp spelling do not identify different repositories.
        if "://" not in address and re.match(r"(?:[^/@:]+@)?[^/:]+:", address):
            address = "ssh://" + address.replace(":", "/", 1)
        parsed = urlsplit(address)
        if parsed.scheme not in ("ssh", "http", "https") or parsed.query or parsed.fragment:
            return (address,)
        return (parsed.scheme, parsed.hostname, parsed.port, parsed.path.rstrip("/").removesuffix(".git"),
                parsed.username if parsed.scheme == "ssh" else None)

    if endpoint(url) not in {endpoint(u) for u in clone_urls}:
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
HARNESS_BRANCH = re.compile(r"^worktree-")      # их ветки: worktree-agent-<id>, worktree-<имя>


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
    lock = tree_lock(repo, path, runner)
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


def worktree_remove(store: "Store", path: str, *, delete_branch: bool = True, user_approved: bool = False,
                    runner: Runner = _run, notify: Optional[Notify] = None) -> dict:
    """Убрать рабочую копию: бэкап несохранённого → worktree remove --force → prune → ветка копии.

    Только копии в ``<репо>/.claude/worktrees/`` (субагенты Claude Code) и в каталоге работ jwu.
    Несохранённое в копии — норма (агент оставляет правки в индексе): оно уходит в бэкап
    (патч в каталоге данных jwu + backup-ссылка), а не мешает удалению. ``path`` = корень
    репозитория — только ``git worktree prune`` (убрать записи о пропавших копиях).

    Служебная ветка копии (``worktree-*``, её создаёт harness) уходит вместе с копией по
    решению ``worktree``; любую другую ветку (например, ветку работы) — только по решению
    ``delete_branch`` для неё самой.
    """
    target = Path(path).expanduser()
    probe = str(target if target.exists() else target.parent)
    main = main_repo_of(probe, runner)
    if not main:
        raise GitOpError(f"{path}: не git-репозиторий и не копия")
    ctx = context(store, main, runner=runner, notify=notify)
    if target.exists() and target.resolve() == Path(ctx.root).resolve():
        gate(ctx, "worktree", user_approved=user_approved, detail="git worktree prune")
        before = set(_linked_trees(ctx))
        ctx.git("worktree", "prune")
        gone = sorted(before - set(_linked_trees(ctx)))
        _record(ctx, f"worktree prune: убрано записей {len(gone)}")
        return {"ok": True, "pruned": gone, "removed": None}
    real = target.resolve()
    trees = _linked_trees(ctx)
    if str(real) not in trees:
        raise GitOpError(f"{path}: это не рабочая копия {ctx.remote or ctx.root} (git worktree list её не знает)")
    if not allowed_place(store, ctx.root, real):
        raise GitOpError(f"{path}: убираю только копии в {AGENT_TREES}/ репозитория и в каталоге работ jwu")
    branch = trees[str(real)]
    lock = claude_lock(ctx.root, str(real), runner)     # чужой замок — отказ до бэкапа и вопроса
    gate(ctx, "worktree", user_approved=user_approved, detail=f"убрать копию {real.name}"
         + (f" и ветку {branch}" if delete_branch and branch else ""))

    # бэкап: всё несохранённое (вместе с неотслеживаемым) одним патчем + ссылка на состояние
    wt = Ctx(store=store, path=str(real), root=str(real), remote=ctx.remote, branch=branch, head="",
             where=ctx.where, policy=ctx.policy, runner=runner)
    wt.head = wt.git("rev-parse", "HEAD", check=False).strip()
    wt.git("add", "-A", check=False)
    patch_text = wt.git("diff", "--cached", "--binary", "HEAD", check=False) if wt.head else ""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    patch = ""
    if patch_text.strip():
        folder = patch_dir() / (ctx.remote.replace("/", "_") or Path(ctx.root).name)
        folder.mkdir(parents=True, exist_ok=True)
        f = folder / f"{stamp}-{real.name}.patch"
        f.write_text(patch_text + ("" if patch_text.endswith("\n") else "\n"), encoding="utf-8")
        patch = str(f)
    state = wt.git("stash", "create", f"jwu backup before worktree {real.name}", check=False).strip() or wt.head
    ref = ""
    if state:
        ref = f"{BACKUP_PREFIX}{stamp}-worktree-{real.name}"
        ctx.git("update-ref", ref, state)
    _prune_backups(ctx)
    _prune_patches(ctx.policy.backup_days)

    if lock is not None:
        ctx.git("worktree", "unlock", str(real))
    ctx.git("worktree", "remove", "--force", str(real))
    ctx.git("worktree", "prune", check=False)
    files = len([ln for ln in patch_text.splitlines() if ln.startswith("diff --git")])
    result = {"ok": True, "removed": str(real), "branch": branch, "branch_deleted": False,
              "backup": {"ref": ref, "patch": patch, "files": files, "keep_days": ctx.policy.backup_days,
                         "restore": (f"git apply --index {patch}" if patch else "")
                         or (f"git stash apply {ref}" if ref else "")}}
    if lock is not None:
        result["unlocked"] = lock or "без причины"
    if delete_branch and branch and branch != ctx.branch:
        try:
            if not HARNESS_BRANCH.match(branch):
                gate(ctx, "delete_branch", branch=branch, user_approved=user_approved, detail=f"удалить {branch}")
            ctx.git("branch", "-D", branch)
            result["branch_deleted"] = True
        except Blocked as b:
            result["branch_blocked"] = b.to_dict()
        except GitOpError as exc:
            result["branch_error"] = str(exc)
    _record(ctx, f"убрал копию {real.name}" + (f" и ветку {branch}" if result["branch_deleted"] else "")
            + (f"; снял замок Claude Code ({result['unlocked']})" if lock is not None else "")
            + (f"; бэкап {ref}" if ref else ""))
    return result
