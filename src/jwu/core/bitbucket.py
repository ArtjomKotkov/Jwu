"""Клиент Bitbucket Server / Data Center (REST API 1.0).

Авторизация — Bearer PAT или HTTP Basic по HTTPS (если разрешён сервером).
Вью задаём через dashboard-эндпоинт по роли: AUTHOR (мои PR) / REVIEWER (на ревью).
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import httpx

from .config import Config, bitbucket_login, bitbucket_token
from .http import new_client
from .models import PR, BitbucketPRComment, BuildStatus, PRAttachment, PRComment, PRTask, _get, pr_attachment_refs

# роль в dashboard/pull-requests
ROLE_BY_VIEW = {"mine": "AUTHOR", "review": "REVIEWER"}

_SEG_PREFIX = {"ADDED": "+", "REMOVED": "-", "CONTEXT": " "}


def _diff_lines(diff: dict) -> list[dict]:
    """Строки диффа с префиксом и номерами (source/destination) для поиска якоря."""
    out: list[dict] = []
    for hunk in diff.get("hunks", []) or []:
        for seg in hunk.get("segments", []) or []:
            prefix = _SEG_PREFIX.get(seg.get("type", "CONTEXT"), " ")
            for ln in seg.get("lines", []) or []:
                out.append({
                    "text": prefix + (ln.get("line", "") or ""),
                    "source": ln.get("source"),
                    "destination": ln.get("destination"),
                })
    return out


def _anchor_index(lines: list[dict], anchor: dict) -> int:
    """Индекс в lines, соответствующий прокомментированной строке (по line + fileType)."""
    target = anchor.get("line")
    if target is None:
        return -1
    field = "source" if anchor.get("fileType") == "FROM" else "destination"
    for i, ln in enumerate(lines):
        if ln.get(field) == target:
            return i
    return -1


def _flatten_comment(
    c: dict, comments: list[PRComment], *, file: str, line, thread_id: str,
    parent_id: str | None = None, depth: int = 0, lines: list[dict] | None = None,
    anchor_idx: int = -1, truncated: bool = False,
) -> None:
    """Добавить коммент и рекурсивно его ответы (replies лежат в comment.comments)."""
    if c.get("id") is None:
        raise ValueError("Нет id комментария")
    lines = lines or []
    start = max(0, min(anchor_idx - 12, len(lines) - 24))
    window = lines[start:start + 24]
    comments.append(
        BitbucketPRComment(
            id=str(c["id"]),
            thread_id=thread_id,
            parent_id=parent_id,
            author=_get_dn(c),
            text=c.get("text", "") or "",
            created=int(c.get("createdDate", 0) or 0),
            file=file,
            line=line,
            depth=depth,
            context=[ln["text"] for ln in window],
            context_start=start,
            context_end=start + len(window),
            context_total=len(lines),
            context_truncated=truncated or len(window) < len(lines),
            anchor_idx=anchor_idx - start,
            tasks=[PRTask.from_bitbucket(t) for t in c.get("tasks", []) or []],
            attachments=pr_attachment_refs(c.get("text", "") or "", comment_id=str(c.get("id", ""))),
        )
    )
    for reply in c.get("comments", []) or []:
        _flatten_comment(reply, comments, file=file, line=line, thread_id=thread_id,
                         parent_id=str(c["id"]), depth=depth + 1)


def render_unified_diff(data: dict) -> str:
    """JSON-дифф Bitbucket → unified diff (то, что читают люди и `git apply --check`)."""
    out: list[str] = []
    for diff in data.get("diffs", []) or []:
        src = (diff.get("source") or {}).get("toString") or ""
        dst = (diff.get("destination") or {}).get("toString") or ""
        out.append(f"diff --git a/{src or dst} b/{dst or src}")
        if not src:
            out.append("new file")
        elif not dst:
            out.append("deleted file")
        if diff.get("binary"):
            out.append("Binary files differ")
            if diff.get("truncated"):
                out.append("\\ ... (файл обрезан Bitbucket)")
            continue
        out.append(f"--- {'a/' + src if src else '/dev/null'}")
        out.append(f"+++ {'b/' + dst if dst else '/dev/null'}")
        for hunk in diff.get("hunks", []) or []:
            out.append(
                f"@@ -{hunk.get('sourceLine', 0)},{hunk.get('sourceSpan', 0)} "
                f"+{hunk.get('destinationLine', 0)},{hunk.get('destinationSpan', 0)} @@"
            )
            for seg in hunk.get("segments", []) or []:
                prefix = {"ADDED": "+", "REMOVED": "-"}.get(seg.get("type"), " ")
                for ln in seg.get("lines", []) or []:
                    out.append(prefix + (ln.get("line", "") or ""))
                if seg.get("truncated"):
                    out.append("\\ ... (сегмент обрезан Bitbucket)")
            if hunk.get("truncated"):
                out.append("\\ ... (хунк обрезан Bitbucket)")
        if diff.get("truncated"):
            out.append("\\ ... (файл обрезан Bitbucket)")
    if data.get("truncated"):
        out.append("\\ ... (дифф обрезан Bitbucket: слишком большой)")
    return "\n".join(out) + ("\n" if out else "")


def _get_dn(c: dict) -> str:
    author = c.get("author") or {}
    return author.get("displayName", "") or author.get("name", "")


class BitbucketError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def validate_basic_login(base_url: str, username: str) -> None:
    try:
        url = httpx.URL(base_url)
    except httpx.InvalidURL:
        raise BitbucketError("Некорректный адрес Bitbucket") from None
    if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
        raise BitbucketError("Для входа в Bitbucket по паролю нужен HTTPS-адрес без учётных данных")
    if not username.strip() or ":" in username or any(ord(ch) < 32 for ch in username):
        raise BitbucketError("Некорректный логин Bitbucket")


class _ServerBasicAuth(httpx.BasicAuth):
    """Проверять реальный адрес запроса до добавления заголовка, включая внешний клиент."""

    def __init__(self, base_url: str, login: tuple[str, str]) -> None:
        super().__init__(*login)
        self._base = httpx.URL(base_url)

    def auth_flow(self, request: httpx.Request):
        url = request.url
        if (url.scheme != "https" or url.host != self._base.host or url.port != self._base.port
                or url.userinfo):
            raise BitbucketError("Отказ отправлять пароль на другой сервер")
        yield from super().auth_flow(request)


def client_from_config(cfg: Config, *, timeout: float | None = None) -> BitbucketClient:
    """Единый выбор способа входа для сервиса, MCP и аддонов."""
    login = bitbucket_login(cfg)
    options = {} if timeout is None else {"timeout": timeout}
    if login is not None:
        return BitbucketClient(cfg.bitbucket.base_url, login=login, **options)
    return BitbucketClient(cfg.bitbucket.base_url, bitbucket_token(cfg), **options)


class BitbucketClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        login: tuple[str, str] | None = None,
        client: Optional[httpx.Client] = None,
        timeout: float | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self.username = login[0] if login is not None else ""
        headers = {"Accept": "application/json"}
        self._basic = login is not None
        if login is not None:
            validate_basic_login(self.base_url, login[0])
            if token or not login[1]:
                raise BitbucketError("Укажи либо PAT, либо логин и пароль Bitbucket")
            self._request_options = {"auth": _ServerBasicAuth(self.base_url, login), "follow_redirects": False}
        else:
            headers["Authorization"] = f"Bearer {token}"
            self._request_options = {}
        self._client = client or new_client(
            base_url=f"{self.base_url}/rest/api/1.0",
            headers=headers,
            timeout=timeout,
        )

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "BitbucketClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _check_response(self, resp: httpx.Response) -> None:
        if resp.status_code == 401:
            if self._basic:
                raise BitbucketError("401: Bitbucket отклонил логин и пароль или не разрешает Basic Auth", 401)
            raise BitbucketError("401: токен Bitbucket невалиден", 401)
        if resp.status_code == 403:
            raise BitbucketError("403: нет прав в Bitbucket", 403)
        if self._basic and resp.status_code >= 300:
            raise BitbucketError(f"Bitbucket: HTTP {resp.status_code}, проверь адрес и поддержку Basic Auth",
                                  resp.status_code)
        if resp.status_code >= 400:
            raise BitbucketError(f"{resp.status_code}: {resp.text[:200]}", resp.status_code)

    def _get(self, path: str, params: dict | None = None) -> dict:
        try:
            resp = self._client.get(path, params=params, **self._request_options)
        except httpx.HTTPError as exc:
            raise BitbucketError(f"Сеть/Bitbucket недоступен: {exc}") from exc
        self._check_response(resp)
        return resp.json()

    def _send(self, method: str, path: str, payload: dict | None = None) -> dict:
        """Запись (POST/PUT/DELETE) с той же обработкой ошибок, что у ``_get``."""
        try:
            resp = self._client.request(method, path, json=payload, **self._request_options)
        except httpx.HTTPError as exc:
            raise BitbucketError(f"Сеть/Bitbucket недоступен: {exc}") from exc
        self._check_response(resp)
        return resp.json() if resp.content else {}

    def _paged(self, path: str, params: dict | None = None, *, strict: bool = False) -> list[dict]:
        """Собрать все страницы Bitbucket (values / isLastPage / nextPageStart)."""
        params = dict(params or {})
        start = 0
        out: list[dict] = []
        while True:
            params["start"] = start
            params.setdefault("limit", 50)
            data = self._get(path, params=params)
            if strict and not isinstance(data.get("values"), list):
                raise BitbucketError("Нет списка значений Bitbucket")
            out.extend(data.get("values", []) or [])
            if data.get("isLastPage", True):
                break
            following = data.get("nextPageStart")
            if strict and (type(following) is not int or following <= start or not data["values"]):
                raise BitbucketError("Неполный ответ Bitbucket")
            start = following
            if start is None:
                break
        return out

    # --- API ------------------------------------------------------------- #

    def addon_request(self, method: str, path: str, payload: dict | None) -> tuple[int, object]:
        """REST плагина от корня Bitbucket, без передачи заголовков вызывающему коду."""
        url = self.base_url + "/" + path.lstrip("/")
        resp = self._client.request(method.upper(), url, json=payload, **self._request_options)
        if self._basic and resp.status_code >= 300:
            return resp.status_code, f"Bitbucket: HTTP {resp.status_code}"
        try:
            return resp.status_code, resp.json()
        except ValueError:
            return resp.status_code, resp.text[:500]

    def ping(self) -> dict:
        """Проверка доступа: user-scoped эндпоинт, требует авторизации."""
        return self._get("/dashboard/pull-requests", params={"limit": 1})

    def is_own_open_pr(self, project: str, repo: str, pr_id: int, author: str) -> bool:
        """Проверка от имени владельца реальных credentials, в том числе для PAT и форков."""
        for row in self._paged('/dashboard/pull-requests', params={'role': 'AUTHOR', 'state': 'OPEN'}):
            target = _get(row, 'toRef', 'repository', default={}) or {}
            if (row.get('id') == pr_id and row.get('state') == 'OPEN' and target.get('slug') == repo
                    and _get(target, 'project', 'key') == project
                    and _get(row, 'author', 'user', 'name') == author):
                return True
        return False

    def dashboard_prs(self, view: str, *, state: str = "OPEN") -> list[PR]:
        """Мои PR (AUTHOR) или на моё ревью (REVIEWER) по всем репозиториям."""
        role = ROLE_BY_VIEW.get(view)
        if role is None:
            raise BitbucketError(f"Неизвестный вью PR: {view!r} (mine|review)")
        raw = self._paged(
            "/dashboard/pull-requests", params={"role": role, "state": state}
        )
        prs = [PR.from_bitbucket(r) for r in raw]
        for pr in prs:
            self._fill_attachment_urls(pr.project, pr.repository, pr.attachments)
        return prs

    def attachment_url(self, project: str, repo: str, path: str) -> str:
        """Прямой URL вложения PR: веб-роут ``/projects/K/repos/S/attachments/<hash>/<имя>``.

        REST-роут на этом инстансе (6.1) отдаёт 400 на закодированный слэш и 404 без
        него; веб-роут с обычным слэшем отвечает файлом — но только без follow-redirect.
        """
        return f"{self.base_url}/projects/{project}/repos/{repo}/attachments/{path}"

    def _fill_attachment_urls(self, project: str, repo: str, items: list[PRAttachment]) -> None:
        for a in items:
            if not a.url:
                a.url = self.attachment_url(project, repo, a.path)

    def download_attachment(self, url: str, dest: Path, *, expected=None, reserve=0) -> Path:
        """Скачать вложение PR в dest (стримингом; файл пишется только при успехе)."""
        from .attachments import save

        target, base = httpx.URL(url), httpx.URL(self.base_url)
        if target.userinfo or (target.scheme, target.host, target.port) != (base.scheme, base.host, base.port):
            raise BitbucketError("Вложение не принадлежит настроенному серверу Bitbucket")
        try:
            options = {**self._request_options, "follow_redirects": False}
            with self._client.stream("GET", target, headers={"Accept": "*/*"}, **options) as resp:
                if resp.status_code != 200:
                    if self._basic:
                        self._check_response(resp)
                    raise BitbucketError(f"{resp.status_code}: не скачать вложение Bitbucket", resp.status_code)
                return save(resp, dest, expected=expected, reserve=reserve)
        except httpx.HTTPError as exc:
            raise BitbucketError("Не удалось получить вложение Bitbucket") from exc

    def pr(self, project: str, repo: str, pr_id: int, *, with_merge: bool = True) -> PR:
        """Детали PR + (опционально) статус merge-конфликта."""
        raw = self._get(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}"
        )
        pull = PR.from_bitbucket(raw)
        self._fill_attachment_urls(project, repo, pull.attachments)
        if with_merge:
            try:
                pull.apply_merge_status(self.merge_status(project, repo, pr_id))
            except BitbucketError:
                pass
        return pull

    def merge_status(self, project: str, repo: str, pr_id: int) -> dict:
        return self._get(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/merge"
        )

    def build_statuses(
        self, commit_sha: str, *, project: str = "", repo: str = ""
    ) -> list[BuildStatus]:
        """Статусы CI-сборок по коммиту (build-status API — то, что рисуется на странице PR).

        Эндпоинт живёт под ``/rest/build-status/1.0`` (вне базового ``/rest/api/1.0``),
        поэтому дёргаем абсолютным URL. Bitbucket иногда задваивает запись по одной сборке
        (чистый ключ + ключ с экранированными слэшами) — дедуплицируем по URL, предпочитая
        запись без ``\\`` в ключе.

        ``project``/``repo`` здесь не нужны (поиск идёт по всему инстансу) и приняты
        только ради общего контракта с GitHub, где сборки ищутся внутри репозитория.
        """
        url = f"{self.base_url}/rest/build-status/1.0/commits/{commit_sha}"
        by_url: dict[str, BuildStatus] = {}
        for raw in self._paged(url, strict=True):
            bs = BuildStatus.from_bitbucket(raw)
            existing = by_url.get(bs.url)
            if existing is None or ("\\" in existing.key and "\\" not in bs.key):
                by_url[bs.url] = bs
        return list(by_url.values())

    def latest_commit(self, project: str, repo: str, pr_id: int) -> str:
        """ID последнего коммита PR (дёшево, для детекта новых коммитов)."""
        data = self._get(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/commits",
            params={"limit": 1},
        )
        values = data.get("values", []) or []
        return values[0].get("id", "") if values else ""

    def pr_commits(self, project: str, repo: str, pr_id: int, *, limit: int = 25) -> list[dict]:
        """Список коммитов PR (id, displayId, message, author) — для экрана PR."""
        data = self._get(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/commits",
            params={"limit": limit},
        )
        return self._commits(data.get("values", []) or [])

    @staticmethod
    def _commits(values: list[dict]) -> list[dict]:
        out = []
        for c in values:
            out.append({
                "id": c.get("displayId", c.get("id", "")),
                "message": (c.get("message", "") or "").strip(),
                "author": _get(c, "author", "name") or _get(c, "author", "displayName") or "",
                "ts": int(c.get("committerTimestamp") or c.get("authorTimestamp") or 0),
            })
        return out

    def my_review_at(self, project: str, repo: str, pr_id: int, login: str) -> int | None:
        """Дата (epoch ms) последнего ревью-действия пользователя в PR.

        Берётся из activities: action ``APPROVED`` / ``REVIEWED`` (= needs work) /
        ``UNAPPROVED``. В массиве reviewers даты нет — поэтому тянем ленту активностей.
        Возвращает None, если пользователь не оставлял ревью-действий.
        """
        acts = self._paged(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/activities"
        )
        best: int | None = None
        for a in acts:
            if (a.get("user") or {}).get("name") != login:
                continue
            if a.get("action") not in ("APPROVED", "REVIEWED", "UNAPPROVED"):
                continue
            ts = int(a.get("createdDate") or 0)
            if best is None or ts > best:
                best = ts
        return best

    # --- дифф и ревью --------------------------------------------------------- #

    def pr_diff(self, project: str, repo: str, pr_id: int, *, path: str | None = None,
                context: int = 3, ignore_whitespace: bool = False) -> str:
        """Дифф PR в unified-виде, собранный из JSON-ответа ``/diff``.

        Текстовый вариант (``.diff``, ``Accept: text/plain``) на 6.1 отдаёт 406, поэтому
        берём JSON с хунками и рендерим сами: ``--- a/…``, ``+++ b/…``, ``@@ … @@`` и
        строки с префиксами. ``path`` — только один файл.
        """
        url = f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/diff"
        if path:
            url += "/" + path.lstrip("/")
        params: dict[str, object] = {"contextLines": context}
        if ignore_whitespace:
            params["whitespace"] = "ignore-all"
        data = self._get(url, params=params)
        if ignore_whitespace:
            mode = data.get("whiteSpace") or data.get("whitespace") or ""
            if str(mode).lower().replace("_", "-") != "ignore-all":
                raise ValueError("Bitbucket не подтвердил whitespace=ignore-all")
        return render_unified_diff(data)

    def pr_review(self, project: str, repo: str, pr_id: int, user_slug: str, status: str) -> dict:
        """Поставить свой статус ревью: APPROVED | NEEDS_WORK | UNAPPROVED (снять)."""
        status = status.upper()
        if status not in ("APPROVED", "NEEDS_WORK", "UNAPPROVED"):
            raise BitbucketError(f"Неизвестный статус ревью {status!r}")
        return self._send(
            "PUT",
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/participants/{user_slug}",
            {"user": {"name": user_slug}, "approved": status == "APPROVED", "status": status},
        )

    def pr_create(self, project: str, repo: str, *, source: str, target: str, title: str,
                  description: str = "", reviewers: list[str] | None = None) -> PR:
        """Создать PR из ветки ``source`` в ``target`` того же репозитория."""
        ref = {"repository": {"slug": repo, "project": {"key": project}}}
        payload = {
            "title": title, "description": description or "",
            "fromRef": {"id": f"refs/heads/{source}", **ref},
            "toRef": {"id": f"refs/heads/{target}", **ref},
            "reviewers": [{"user": {"name": r}} for r in (reviewers or []) if r],
        }
        raw = self._send("POST", f"/projects/{project}/repos/{repo}/pull-requests", payload)
        pull = PR.from_bitbucket(raw)
        self._fill_attachment_urls(project, repo, pull.attachments)
        return pull

    def users(self, query: str, limit: int = 25) -> list[dict]:
        """Люди Bitbucket по подстроке (логин, имя, почта) — для выбора ревьюверов PR."""
        raw = self._get("/users", {"filter": query, "limit": limit}).get("values") or []
        return [{"name": u.get("name") or u.get("slug"), "display_name": u.get("displayName") or ""}
                for u in raw if u.get("active", True)]

    # --- задачи на комментах (Bitbucket Server tasks API) ------------------ #

    def pr_tasks(self, project: str, repo: str, pr_id: int) -> list[PRTask]:
        """Все задачи PR (открытые и закрытые), с привязкой к комменту-якорю."""
        raw = self._paged(f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/tasks")
        return [PRTask.from_bitbucket(t) for t in raw]

    def pr_task_count(self, project: str, repo: str, pr_id: int) -> tuple[int, int]:
        """(открытых, закрытых) — один дешёвый запрос, для синка."""
        data = self._get(f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/tasks/count")
        return int(data.get("open", 0) or 0), int(data.get("resolved", 0) or 0)

    def task_create(self, comment_id: int | str, text: str) -> PRTask:
        """Повесить задачу на коммент. Текст — как есть: проверка длины лежит выше."""
        raw = self._send("POST", "/tasks", {
            "anchor": {"id": int(comment_id), "type": "COMMENT"},
            "text": text,
        })
        return PRTask.from_bitbucket(raw)

    def task_set_state(self, task_id: int, state: str) -> PRTask:
        """Закрыть (RESOLVED) или снова открыть (OPEN) задачу."""
        raw = self._send("PUT", f"/tasks/{int(task_id)}", {"id": int(task_id), "state": state})
        return PRTask.from_bitbucket(raw)

    def pr_comment_add(
        self, project: str, repo: str, pr_id: int, text: str, *,
        parent_id: int | str | None = None, path: str | None = None,
        line: int | None = None, line_type: str = "CONTEXT", file_type: str = "TO",
    ) -> dict:
        """Оставить коммент: общий, ответ в тред (``parent_id``) или на строку файла.

        У inline-коммента ``line_type`` — ADDED | REMOVED | CONTEXT, ``file_type`` — TO
        (правая сторона диффа, новая версия) | FROM. Возвращает сырой коммент Bitbucket
        (нужен его ``id`` — на него вешаются задачи).
        """
        payload: dict = {"text": text}
        if parent_id is not None:
            payload["parent"] = {"id": int(parent_id)}
        elif path:
            payload["anchor"] = {"path": path, "lineType": line_type, "fileType": file_type}
            if line is not None:
                payload["anchor"]["line"] = int(line)
        return self._send(
            "POST", f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/comments", payload
        )

    def pr_comment_get(self, project: str, repo: str, pr_id: int, comment_id: int | str) -> dict:
        """Один коммент (сырой): нужен ``version`` для удаления и ``author`` для проверки «мой»."""
        return self._get(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/comments/{int(comment_id)}"
        )

    def pr_comment_delete(self, project: str, repo: str, pr_id: int, comment_id: int | str,
                          version: int) -> None:
        """Удалить коммент. Bitbucket требует его текущую ``version`` (защита от гонки правок)."""
        self._send(
            "DELETE",
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/comments/{int(comment_id)}"
            f"?version={int(version)}",
        )

    def pr_comment_update(self, project: str, repo: str, pr_id: int, comment_id: int | str,
                          text: str, version: int) -> dict:
        """Заменить текст коммента; ``version`` — текущая версия (защита от гонки правок)."""
        return self._send(
            "PUT",
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/comments/{int(comment_id)}",
            {"text": text, "version": int(version)},
        )

    def clone_urls(self, project: str, repo: str) -> list[str]:
        """Get the authoritative clone addresses when fromRef embeds only repository identity."""
        data = self._get(f"/projects/{project}/repos/{repo}")
        return [u["href"] for u in (data.get("links") or {}).get("clone", []) if u.get("href")]

    def pr_raw(self, project: str, repo: str, pr_id: int) -> dict:
        return self._get(f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}")

    def set_reviewers(self, project: str, repo: str, pr_id: int, snapshot: dict, names: list[str]) -> None:
        payload = {key: snapshot[key] for key in ("version", "title", "description", "toRef")
                   if key in snapshot}
        payload["reviewers"] = [{"user": {"name": name}} for name in names]
        self._send("PUT", f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}", payload)

    def pr_update(self, project: str, repo: str, pr_id: int, *, title: str | None = None,
                  description: str | None = None) -> dict:
        """Поправить заголовок/описание PR. Ревьюеры передаются текущие — иначе Bitbucket
        Server при PUT без списка их снимает."""
        raw = self.pr_raw(project, repo, pr_id)
        payload = {
            "version": raw.get("version", 0),
            "title": raw.get("title", "") if title is None else title,
            "description": raw.get("description", "") if description is None else description,
            "reviewers": [{"user": {"name": (r.get("user") or {}).get("name", "")}}
                          for r in raw.get("reviewers", []) or []],
        }
        return self._send("PUT", f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}", payload)

    def task_get(self, task_id: int) -> dict:
        return self._get(f"/tasks/{int(task_id)}")

    def task_update_text(self, task_id: int, text: str) -> PRTask:
        raw = self._send("PUT", f"/tasks/{int(task_id)}", {"id": int(task_id), "text": text})
        return PRTask.from_bitbucket(raw)

    def task_delete(self, task_id: int) -> None:
        self._send("DELETE", f"/tasks/{int(task_id)}")

    def pr_comments(self, project: str, repo: str, pr_id: int) -> list[PRComment]:
        """Комментарии PR из activities: общие + inline (с file:line и куском диффа)."""
        acts = self._paged(
            f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/activities"
        )
        return self._comments(project, repo, acts)

    def _comments(self, project: str, repo: str, acts: list[dict]) -> list[PRComment]:
        # каждый тред (коммент + ответы) собираем в группу.
        # activities приходят новыми сверху — сохраняем этот порядок групп
        # (свежие треды первыми), не трогая порядок внутри треда.
        groups: list[list[PRComment]] = []
        for a in acts:
            if a.get("action") != "COMMENTED":
                continue
            c = a.get("comment") or {}
            anchor = a.get("commentAnchor") or {}
            diff = a.get("diff") or {}
            lines = _diff_lines(diff) if diff else []
            group: list[PRComment] = []
            _flatten_comment(
                c,
                group,
                file=anchor.get("path", "") or "",
                line=anchor.get("line"),
                lines=lines,
                thread_id=str(c["id"]),
                truncated=bool(diff.get("truncated")),
                anchor_idx=_anchor_index(lines, anchor) if anchor else -1,
                depth=0,
            )
            groups.append(group)
        comments = [comment for group in groups for comment in group]
        for c in comments:
            self._fill_attachment_urls(project, repo, c.attachments)
        return comments

    def pr_section(self, project: str, repo: str, pr_id: int, section: str, *,
                   start: int = 0, limit: int = 50, single_page: bool = False) -> tuple[list, dict]:
        """Курсор Bitbucket относится к activities, включая события без комментариев."""
        endpoint = {"threads": "activities", "commits": "commits"}[section]
        path = f"/projects/{project}/repos/{repo}/pull-requests/{pr_id}/{endpoint}"
        items: list = []
        cursor = start
        seen: set[tuple[str, str]] = set()
        meta = {"start": start, "limit": limit, "complete": False, "next_start": None}
        while True:
            try:
                data = self._get(path, params={"start": cursor, "limit": limit})
                values = data["values"]
                if not isinstance(values, list):
                    raise ValueError("Нет списка значений Bitbucket")
                actual = data.get("start", cursor)
                if (type(actual) is not int or actual != cursor
                        or (not values and data.get("isLastPage") is False)):
                    meta.update(error="invalid_pagination", retry_start=cursor)
                    break
                batch = (self._comments(project, repo, values) if section == "threads"
                         else self._commits(values))
                # У событий может не быть id. Ответы проверяем вместе с корнями,
                # а коммиты различаем по полному SHA даже при одинаковом displayId.
                if section == "threads":
                    ids = [("activity", str(v["id"])) for v in values if v.get("id") is not None]
                    ids.extend(("comment", c.id) for c in batch)
                else:
                    ids = [("commit", str(v.get("id") or v.get("displayId") or "")) for v in values]
                if any(not key for _, key in ids) or len(set(ids)) != len(ids) or seen.intersection(ids):
                    meta.update(error="invalid_pagination", retry_start=cursor)
                    break
                seen.update(ids)
            except Exception as exc:
                # Не раскрывать URL/тело ошибки. Повторить именно несчитанную страницу.
                meta.update(error=type(exc).__name__, next_start=cursor)
                break
            items.extend(batch)
            if data.get("isLastPage") is True:
                meta["complete"] = True
                break
            following = data.get("nextPageStart")
            if data.get("isLastPage") is not False or type(following) is not int or following <= cursor:
                meta.update(error="invalid_pagination", retry_start=cursor)
                break
            cursor = following
            if single_page:
                meta["next_start"] = cursor
                break
        return items, meta
