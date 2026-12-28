"""Клиент Jira Server / Data Center (REST API v2 + dev-status).

Авторизация — Personal Access Token: ``Authorization: Bearer <PAT>``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Callable, Optional

import httpx

from .http import new_client

from .models import Comment, Issue, link_inline_images

DEFAULT_FIELDS = "summary,status,assignee,reporter,priority,created,updated,resolution"
DETAIL_FIELDS = DEFAULT_FIELDS + ",description,comment,issuelinks,attachment"

# Системные поля, которые заполняет сам jwu: их отсутствие в запросе — не ошибка
# пользователя, даже если createmeta пометил их обязательными (project/issuetype
# всегда есть в payload, summary проверяем отдельно, reporter Jira ставит сама).
_META_IGNORED_FIELDS = {"project", "issuetype", "reporter"}


class JiraError(RuntimeError):
    """Ошибка обращения к Jira (с кодом ответа, если есть)."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class WorklogNotSent(JiraError):
    """Не удалось получить соединение для POST ворклога."""


def _describe_error_body(resp: httpx.Response) -> str:
    """Человекочитаемая расшифровка тела ошибки Jira.

    При 400 Jira возвращает ``{"errorMessages": [...], "errors": {"поле": "текст"}}`` —
    именно там лежит причина отказа (какого поля не хватает, чем не устроило значение).
    Без неё диагностировать нечего, поэтому показываем дословно, а не обрезком текста.
    """
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001 — не JSON (HTML гейта, plain text) — отдаём как есть
        return resp.text[:200]
    if not isinstance(data, dict):
        return resp.text[:200]
    parts = [str(m) for m in (data.get("errorMessages") or []) if m]
    errors = data.get("errors")
    if isinstance(errors, dict):
        parts.extend(f"{field}: {text}" for field, text in errors.items())
    return "; ".join(parts) if parts else resp.text[:200]


def build_create_fields(
    project: str,
    summary: str,
    *,
    description: str | None = None,
    issuetype: str = "Task",
    priority: str | None = None,
    assignee: str | None = None,
    labels: list[str] | None = None,
    components: list[str] | None = None,
    fix_versions: list[str] | None = None,
    parent: str | None = None,
) -> dict:
    """Собрать блок ``fields`` для ``POST /issue``.

    Функция чистая: тот же payload показывается в ``--dry-run`` и уходит в Jira, так что
    пользователь видит ровно то, что будет отправлено. Jira здесь серверная (REST v2),
    поэтому ``description`` — обычный wiki-текст, а не ADF; пользователи задаются логином
    (``name``), а не accountId, как в Cloud.
    """
    fields: dict = {
        "project": {"key": project},
        "summary": summary,
        "issuetype": {"name": issuetype},
    }
    if description:
        fields["description"] = description
    if priority:
        fields["priority"] = {"name": priority}
    if assignee:
        fields["assignee"] = {"name": assignee}
    if labels:
        fields["labels"] = list(labels)
    if components:
        fields["components"] = [{"name": c} for c in components]
    if fix_versions:
        fields["fixVersions"] = [{"name": v} for v in fix_versions]
    if parent:
        fields["parent"] = {"key": parent}
    return fields


def _allowed_index(field_meta: dict) -> dict[str, dict]:
    """Допустимые значения поля из createmeta: имя в нижнем регистре → сам элемент.

    Имя значения лежит то в ``name``, то в ``value`` (у разных типов полей по-разному),
    а идентификатор — всегда в ``id``. Индекс нужен и для проверки, и для резолва
    имени в id.
    """
    index: dict[str, dict] = {}
    for item in field_meta.get("allowedValues") or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("value")
            if name:
                index.setdefault(str(name).lower(), item)
    return index


def _allowed_names(field_meta: dict) -> list[str]:
    """Допустимые значения поля из createmeta, как их показывать пользователю."""
    out = []
    for item in field_meta.get("allowedValues") or []:
        if isinstance(item, dict):
            name = item.get("name") or item.get("value")
            if name:
                out.append(str(name))
    return out


def _by_id(item: dict, fallback_name: str) -> dict:
    """Ссылка на значение так, как её надёжнее всего понимает Jira Server: по ``id``.

    Имя инстанс может не разрезолвить: когда в нём несколько схем типов задач (или
    приоритетов) с одинаковыми именами, ``{"name": "Task"}`` неоднозначно, и Jira
    отвечает «The issue type selected is invalid», хотя тип в проекте есть. Идентификатор
    из ``createmeta`` однозначен всегда. Если id почему-то не пришёл — остаёмся на имени.
    """
    value_id = item.get("id")
    return {"id": str(value_id)} if value_id else {"name": fallback_name}


def _custom_value(field: dict, value: str):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("нужно непустое строковое значение")
    schema = field.get("schema") or {}
    kind = schema.get("type")
    choices = field.get("allowedValues") or []
    if choices:
        matches = [x for x in choices if isinstance(x, dict) and value in
                   (x.get("name"), x.get("value"), str(x.get("id", "")))]
        if len(matches) != 1:
            raise ValueError("значение отсутствует в списке или неоднозначно")
        if kind == "option" and matches[0].get("id"):
            return {"id": str(matches[0]["id"])}
    if kind == "user" and not any(c.isspace() for c in value):
        return {"name": value}
    epic = str(schema.get("custom", "")).endswith(":gh-epic-link")
    if kind == "issue" or epic:
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*-[1-9]\d*", value):
            raise ValueError("нужен ключ задачи")
        return value if epic else {"key": value}
    if kind == "string":
        return value
    raise ValueError("тип поля или значение не поддерживается")


def check_create_fields(meta: dict, fields: dict, custom_fields: dict | None = None) -> dict:
    """Сверить будущий payload с ``createmeta`` проекта ДО отправки и привести его к id.

    У разных проектов свои обязательные поля и свои наборы типов задач, поэтому вслепую
    задача просто не создастся, а Jira ответит сырой 400-й. Здесь же видно заранее, чего
    не хватает и какие значения допустимы.

    Заодно значения, заданные ИМЕНАМИ (тип задачи, приоритет, компоненты, версии),
    заменяются на идентификаторы из ``createmeta``: пользователь по-прежнему пишет
    ``-t Task``, а в Jira уходит ``{"id": "10002"}``. Иначе на инстансе с несколькими
    схемами типов имя не резолвится и создание падает уже после «всё в порядке» в dry-run.

    Возвращает ``{"ok", "problems", "fields", "issue_types", "required", "project"}``:
    ``problems`` — готовые к показу строки, пустой список значит «можно отправлять»,
    ``fields`` — payload, который и надо отправлять (при проблемах — исходный).
    """
    issue_types = [str(t.get("name", "")) for t in (meta.get("issuetypes") or []) if t.get("name")]
    wanted_type = (fields.get("issuetype") or {}).get("name", "")
    result: dict = {
        "ok": False,
        "problems": [],
        "fields": dict(fields),
        "project": meta.get("key", "") or "",
        "issue_types": issue_types,
        "required": [],
    }
    problems: list[str] = result["problems"]
    resolved: dict = result["fields"]

    if not meta:
        project_key = (fields.get("project") or {}).get("key", "?")
        problems.append(
            f"Проект {project_key} недоступен для создания задач: его нет, "
            f"либо у пользователя нет права Create Issue в нём."
        )
        return result

    if result["project"].casefold() != fields["project"]["key"].casefold():
        problems.append("Метаданные другого проекта")
        return result
    matches = [t for t in meta.get("issuetypes") or [] if str(t.get("name", "")).casefold() == wanted_type.casefold()]
    if len(matches) > 1:
        problems.append("Неоднозначное имя типа задачи")
        return result
    type_meta = matches[0] if matches else None
    if type_meta is None:
        problems.append(
            f"Тип задачи «{wanted_type}» недоступен в проекте {result['project']}. "
            f"Доступные: {', '.join(issue_types) or '—'}"
        )
        return result
    # Имя типа из Jira: регистр приводим к тому, что знает инстанс, а в payload
    # подставляем id — по имени этот инстанс тип может и не найти.
    result["issuetype"] = str(type_meta.get("name", wanted_type))
    resolved["issuetype"] = _by_id(type_meta, result["issuetype"])

    meta_fields: dict = type_meta.get("fields") or {}
    if (not isinstance(meta_fields, dict) or "summary" not in meta_fields
            or any(not isinstance(v, dict) or type(v.get("required")) is not bool for v in meta_fields.values())):
        problems.append("Неполные метаданные полей Jira: отправка остановлена")
        return result
    if custom_fields is not None and not isinstance(custom_fields, dict):
        raise ValueError("custom_fields должен быть объектом")
    for key, value in (custom_fields or {}).items():
        if not re.fullmatch(r"customfield_[0-9]+", key) or key not in meta_fields:
            problems.append(f"Недоступное пользовательское поле: {key}")
            continue
        if "set" not in meta_fields[key].get("operations", ["set"]):
            problems.append(f"Запись поля {key} недоступна")
            continue
        try:
            resolved[key] = _custom_value(meta_fields[key], value)
        except ValueError as exc:
            problems.append(f"{key}: {exc}")
    for field_id, field_meta in meta_fields.items():
        if field_id in _META_IGNORED_FIELDS:
            continue
        title = str(field_meta.get("name", field_id))
        allowed = _allowed_names(field_meta)
        if field_meta.get("required"):
            result["required"].append(title)
            if (field_id not in resolved or resolved.get(field_id) in ("", [], None)
                    or isinstance(resolved.get(field_id), str) and not resolved[field_id].strip()):
                problems.append(
                    f"Не заполнено обязательное поле «{title}» ({field_id})"
                    + (f". Допустимые значения: {', '.join(allowed)}" if allowed else "")
                )
        # Значения, которых поле не принимает, — вторая по частоте причина 400-й.
        if not allowed or field_id not in fields:
            continue
        index = _allowed_index(field_meta)
        value = fields[field_id]
        items = value if isinstance(value, list) else [value]
        converted: list[dict] = []
        for entry in items:
            name = entry.get("name") if isinstance(entry, dict) else None
            if not name:
                converted.append(entry)
                continue
            if sum(n.casefold() == str(name).casefold() for n in allowed) > 1:
                problems.append(f"Неоднозначное значение {field_id}: {name}")
                continue
            match = index.get(str(name).lower())
            if match is None:
                problems.append(
                    f"Поле «{title}» ({field_id}) не принимает значение «{name}». "
                    f"Допустимые: {', '.join(allowed)}"
                )
                converted.append(entry)
                continue
            converted.append(_by_id(match, str(match.get("name") or match.get("value"))))
        resolved[field_id] = converted if isinstance(value, list) else converted[0]

    result["ok"] = not problems
    return result


class JiraClient:
    def __init__(
        self,
        base_url: str,
        token: str = "",
        *,
        proxy_basic: Optional[tuple[str, str]] = None,
        session_login: Optional[tuple[str, str]] = None,
        client: Optional[httpx.Client] = None,
        timeout: float | None = None,
    ) -> None:
        """Три режима авторизации:

        - ``session_login`` задан → за Jira стоит nginx Basic-гейт (``proxy_basic``):
          Basic уходит nginx в заголовке, а сама Jira авторизуется cookie-сессией.
        - иначе ``token`` → обычный PAT через ``Authorization: Bearer`` (гейта нет).
        - ``client`` можно подсунуть в тестах (тогда авторизацию не настраиваем).
        """
        self.base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._session_login = session_login
        if client is not None:
            self._client = client
        else:
            headers = {"Accept": "application/json"}
            auth = None
            if session_login is not None:
                if proxy_basic is not None:
                    auth = httpx.BasicAuth(*proxy_basic)
            else:
                headers["Authorization"] = f"Bearer {token}"
            self._client = new_client(
                base_url=f"{self.base_url}/rest",
                headers=headers,
                auth=auth,
                timeout=timeout,
            )
            if session_login is not None:
                self._login(*session_login)

    def _login(self, username: str, password: str) -> None:
        """Создать сессию Jira (cookie JSESSIONID оседает в cookie jar клиента)."""
        try:
            resp = self._client.post(
                "/auth/1/session",
                json={"username": username, "password": password},
            )
        except httpx.HTTPError as exc:
            raise JiraError(f"Сеть/Jira недоступна при логине: {exc}") from exc
        if resp.status_code == 401:
            raise JiraError("401: не удалось залогиниться в Jira (логин/пароль или гейт)", 401)
        if resp.status_code >= 400:
            raise JiraError(f"Логин в Jira не удался: {resp.status_code}: {resp.text[:200]}", resp.status_code)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def __enter__(self) -> "JiraClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _send(self, send: "Callable[[], httpx.Response]", *, retry_login: bool = True) -> httpx.Response:
        """Выполнить запрос, при протухшей сессии — перелогиниться и повторить ОДИН раз.

        Сессия Jira (JSESSIONID) живёт ограниченное время, а процесс jwu — долго:
        MCP-сервер поднимается один раз на сессию Claude Code и висит часами. Через
        какое-то время каждый его запрос начинал отвечать 401, хотя логин и пароль
        в порядке — «ключ протух». Здесь это лечится само: 401 при сессионной
        авторизации означает «сессию пора переустановить», а не «креды неверны».

        Создание ворклога после отказа требует нового согласования, без автоповтора.
        Повтор ровно один: если и после логина 401, дело в самих кредах, и второй
        круг только зациклит. При PAT-авторизации перелогиниться нечем — 401
        отдаётся сразу, с подсказкой, что токен пора обновить.
        """
        try:
            resp = send()
        except httpx.HTTPError as exc:  # сетевые ошибки
            raise JiraError(f"Сеть/Jira недоступна: {exc}") from exc
        if resp.status_code == 401 and self._session_login is not None:
            if not retry_login:
                raise JiraError("401: сессия Jira истекла, обновите авторизацию", 401)
            self._login(*self._session_login)
            try:
                resp = send()
            except httpx.HTTPError as exc:
                raise JiraError(f"Сеть/Jira недоступна: {exc}") from exc
        return resp

    def _raise_for(self, resp: httpx.Response) -> None:
        """Общая трактовка кодов ответа Jira (401 — уже после попытки перелогина)."""
        if resp.status_code == 401:
            raise JiraError(
                "401: сессия Jira не восстановилась — проверь логин/пароль (jwu configure)"
                if self._session_login is not None else
                "401: токен Jira невалиден или истёк — обнови: jwu configure --jira-token",
                401,
            )
        if resp.status_code == 403:
            raise JiraError("403: нет прав в Jira", 403)
        if resp.status_code >= 400:
            raise JiraError(f"{resp.status_code}: {_describe_error_body(resp)}", resp.status_code)

    def _get(self, path: str, params: dict | None = None) -> dict:
        resp = self._send(lambda: self._client.get(path, params=params))
        self._raise_for(resp)
        return resp.json()

    def _post(self, path: str, json_body: dict, params: dict | None = None, *, worklog: bool = False) -> dict:
        def post():
            if not worklog:
                return self._client.post(path, json=json_body, params=params)
            try:
                return self._client.post(path, json=json_body, params=params, follow_redirects=False)
            except (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError) as exc:
                raise WorklogNotSent("Соединение с Jira не установлено, ворклог не отправлен") from exc

        resp = self._send(post, retry_login=not worklog)
        self._raise_for(resp)
        return resp.json() if resp.content else {}

    def _put(self, path: str, json_body: dict, params: dict | None = None) -> dict:
        resp = self._send(lambda: self._client.put(path, json=json_body, params=params))
        self._raise_for(resp)
        return resp.json() if resp.content else {}

    def _delete(self, path: str, params: dict | None = None) -> None:
        resp = self._send(lambda: self._client.delete(path, params=params))
        self._raise_for(resp)

    # --- API ------------------------------------------------------------- #

    def get_comment(self, key: str, comment_id: str | int) -> dict:
        return self._get(f"/api/2/issue/{key}/comment/{comment_id}")

    def update_comment(self, key: str, comment_id: str | int, body: str) -> dict:
        """Заменить текст комментария (``PUT /issue/{key}/comment/{id}``)."""
        return self._put(f"/api/2/issue/{key}/comment/{comment_id}", {"body": body})

    def delete_comment(self, key: str, comment_id: str | int) -> None:
        self._delete(f"/api/2/issue/{key}/comment/{comment_id}")

    def get_worklog(self, key: str, worklog_id: str | int) -> dict:
        return self._get(f"/api/2/issue/{key}/worklog/{worklog_id}")

    def update_worklog(self, key: str, worklog_id: str | int, *, time_spent: str | None = None,
                       started: str | None = None, comment: str | None = None) -> dict:
        """Поправить ворклог: время, начало, описание (None — не трогать)."""
        body: dict = {}
        if time_spent is not None:
            body["timeSpent"] = time_spent
        if started is not None:
            body["started"] = started
        if comment is not None:
            body["comment"] = comment
        return self._put(f"/api/2/issue/{key}/worklog/{worklog_id}", body,
                         params={"adjustEstimate": "auto"})

    def delete_worklog(self, key: str, worklog_id: str | int) -> None:
        self._delete(f"/api/2/issue/{key}/worklog/{worklog_id}", params={"adjustEstimate": "auto"})

    def update_issue(self, key: str, fields: dict) -> None:
        """Поправить поля задачи (``PUT /issue/{key}``). Удаления задач в jwu нет."""
        self._put(f"/api/2/issue/{key}", {"fields": fields})

    def add_worklog(
        self,
        key: str,
        time_spent: str,
        *,
        comment: str | None = None,
        started: str | None = None,
    ) -> dict:
        """Залогировать время по задаче (worklog).

        ``time_spent`` — в формате Jira: ``"2h 30m"``, ``"45m"``, ``"1d 4h"``.
        ``started`` — ISO ``"2026-06-15T09:00:00.000+0000"``; по умолчанию Jira ставит
        текущий момент. ``comment`` — описание работы (попадает в карточку worklog).
        """
        body: dict = {"timeSpent": time_spent}
        if comment:
            body["comment"] = comment
        if started:
            body["started"] = started
        return self._post(f"/api/2/issue/{key}/worklog", body, worklog=True)

    def worklogs(self, key: str) -> list[dict]:
        """Все worklog-записи задачи (значения из /issue/{key}/worklog)."""
        path = f"/api/2/issue/{key}/worklog"
        logs = []
        seen = set()
        total = None
        while True:
            page = self._page(path, "worklogs", len(logs), 100)
            if total is not None and total != page["total"]:
                raise JiraError("Число ворклогов изменилось во время чтения")
            total = page["total"]
            for row in page["items"]:
                if "id" in row:
                    ident = str(row["id"])
                    if ident in seen:
                        raise JiraError("Jira повторила ворклог при чтении страниц")
                    seen.add(ident)
            logs.extend(page["items"])
            if page["next"] is None:
                return logs

    def add_comment(self, key: str, body: str) -> dict:
        """Добавить комментарий к задаче (``POST /issue/{key}/comment``).

        Текст — обычный wiki-текст Jira Server. Возвращает созданный комментарий как
        его отдаёт Jira (id, author, created).
        """
        return self._post(f"/api/2/issue/{key}/comment", {"body": body})

    def _create_pages(self, path: str) -> list[dict]:
        rows = []
        total = None
        while True:
            page = self._get(path, params={"startAt": len(rows), "maxResults": 50})
            values = page.get("values")
            if (not isinstance(values, list) or page.get("startAt") != len(rows)
                    or type(page.get("total")) is not int or (total is not None and total != page["total"])
                    or any(not isinstance(v, dict) for v in values)):
                raise JiraError("Неполная или изменившаяся страница createmeta")
            total = page["total"]
            rows.extend(values)
            if len(rows) == total:
                return rows
            if not values or len(rows) > total or page.get("isLast"):
                raise JiraError("Не удалось прочитать все страницы createmeta")

    def create_meta(self, project: str, issuetype: str = "") -> dict:
        """Метаданные создания задач проекта: типы задач и их обязательные поля.

        Читает все страницы типов и полей. На старых серверах (404/405 списка типов)
        использует ``/issue/createmeta?projectKeys=<KEY>&expand=projects.issuetypes.fields``.
        Пустой словарь — проекта нет или на создание в нём нет прав (Jira в этом случае
        возвращает не 403, а просто пустой список проектов).
        """
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", project):
            raise ValueError("Некорректный ключ проекта Jira")
        path = f"/api/2/issue/createmeta/{project}/issuetypes"
        try:
            types = self._create_pages(path)
        except JiraError as exc:
            if exc.status_code not in (404, 405):
                raise
        else:
            seen = set()
            for item in types:
                type_id = str(item.get("id", ""))
                if not type_id.isdigit() or type_id in seen or not item.get("name"):
                    raise JiraError("Некорректный список типов createmeta")
                seen.add(type_id)
                if issuetype and item["name"].casefold() != issuetype.casefold():
                    continue
                fields = {}
                for field in self._create_pages(f"{path}/{type_id}"):
                    key = field.get("fieldId") or field.get("key")
                    if not key or key in fields or type(field.get("required")) is not bool:
                        raise JiraError("Неполные или повторяющиеся поля createmeta")
                    fields[key] = field
                item["fields"] = fields
            return {"key": project, "issuetypes": types}
        data = self._get(
            "/api/2/issue/createmeta",
            params={"projectKeys": project, "expand": "projects.issuetypes.fields"},
        )
        projects = data.get("projects") or []
        return next((p for p in projects if p.get("key", "").casefold() == project.casefold()), {})

    def create_issue(self, fields: dict) -> dict:
        """Создать задачу из готового набора полей (``POST /issue``).

        ``fields`` собирается ``build_create_fields`` — сюда приходит уже готовым, чтобы
        один и тот же payload можно было показать в ``--dry-run`` и отправить.
        Возвращает ``{"key", "id", "url"}``: ключ созданной задачи и ссылку на неё.
        """
        created = self._post("/api/2/issue", {"fields": fields})
        key = created.get("key", "") or ""
        if not key:
            raise JiraError("Ответ без ключа задачи. Сверьте результат в Jira без повторной отправки")
        return {"key": key, "id": created.get("id", ""), "url": self.browse_url(key)}

    def transitions(self, key: str) -> list[dict]:
        """Доступные СЕЙЧАС переходы задачи по процессу.

        Список зависит от текущего статуса и схемы проекта, поэтому спрашивать его
        нужно каждый раз, а не помнить: «In Progress» из одного статуса есть,
        из другого — нет.
        """
        data = self._get(f"/api/2/issue/{key}/transitions",
                         params={"expand": "transitions.fields"})
        return [
            {
                "id": str(t.get("id", "")),
                "name": str(t.get("name", "")),
                "to": str((t.get("to") or {}).get("name", "")),
            }
            for t in data.get("transitions", []) or []
        ]

    def do_transition(self, key: str, transition_id: str) -> dict:
        """Выполнить переход по его id (``POST /issue/{key}/transitions``)."""
        self._post(f"/api/2/issue/{key}/transitions", {"transition": {"id": transition_id}})
        return {"key": key, "transition": transition_id}

    def add_attachment(self, key: str, path: Path) -> list[dict]:
        """Приложить файл к задаче (``POST /issue/{key}/attachments``).

        Jira требует заголовок ``X-Atlassian-Token: no-check`` (защита от CSRF) и
        multipart-поле именно с именем ``file`` — без этого запрос отвергается
        с невнятной ошибкой. Тело ответа — список созданных вложений.
        """
        def _upload() -> httpx.Response:
            # Файл открывается на каждую попытку: после первого чтения курсор в конце,
            # и повтор запроса отправил бы пустое тело.
            with path.open("rb") as fh:
                return self._client.post(
                    f"/api/2/issue/{key}/attachments",
                    files={"file": (path.name, fh)},
                    headers={"X-Atlassian-Token": "no-check"},
                )

        try:
            resp = self._send(_upload)
        except OSError as exc:
            raise JiraError(f"Не прочитать файл {path}: {exc}") from exc
        self._raise_for(resp)
        data = resp.json() if resp.content else []
        return data if isinstance(data, list) else [data]

    def link_types(self) -> list[dict]:
        """Типы связей между задачами (``Relates``, ``Blocks``, …) — как их знает инстанс."""
        data = self._get("/api/2/issueLinkType")
        return data.get("issueLinkTypes", []) or []

    def link_issues(self, inward: str, outward: str, link_type: str) -> dict:
        """Связать две задачи (``POST /issueLink``).

        Направление как в API Jira: ``inward`` — задача, к которой применяется inward-описание
        типа связи («is blocked by»), ``outward`` — та, к которой outward («blocks»).
        Тело ответа Jira при успехе пустое, поэтому возвращаем описание связи сами.
        """
        self._post(
            "/api/2/issueLink",
            {
                "type": {"name": link_type},
                "inwardIssue": {"key": inward},
                "outwardIssue": {"key": outward},
            },
        )
        return {"type": link_type, "inward": inward, "outward": outward}

    def browse_url(self, key: str) -> str:
        """Ссылка на задачу в вебе: ``<host>/browse/<KEY>``."""
        return f"{self.base_url}/browse/{key}" if key else ""

    def myself(self) -> dict:
        """Текущий пользователь — заодно проверка токена."""
        return self._get("/api/2/myself")

    def _page(self, path: str, field: str, offset: int, limit: int, **params) -> dict:
        if type(offset) is not int or offset < 0 or type(limit) is not int or limit <= 0:
            raise ValueError("Нужны целые offset >= 0 и limit > 0")
        data = self._get(path, params={**params, "startAt": offset, "maxResults": limit})
        if not isinstance(data, dict):
            raise JiraError("Jira: неверный формат страницы")
        rows, total, start = data.get(field), data.get("total"), data.get("startAt")
        if field == "worklogs" and offset == 0 and set(data) == {field} and isinstance(rows, list):
            # Старые версии Jira возвращают список целиком без метаданных страницы.
            if not all(isinstance(row, dict) for row in rows):
                raise JiraError("Неверный формат ворклогов")
            return {"items": rows, "offset": 0, "total": len(rows), "next": None}
        identity = "key" if field == "issues" else "id"
        # Jira Server может проигнорировать лимит и вернуть сразу всю историю задачи.
        complete = (field == "worklogs" and offset == 0 and isinstance(rows, list)
                    and len(rows) == total and data.get("maxResults") == total)
        if (type(start) is not int or start != offset or type(total) is not int or total < 0
                or not isinstance(rows, list) or (len(rows) > limit and not complete)
                or any(not isinstance(row, dict) or row.get(identity) in (None, "") for row in rows)
                or len({str(row[identity]) for row in rows}) != len(rows)
                or (rows and start + len(rows) > total) or (not rows and start < total)):
            raise JiraError(f"Jira: неполная или неверная страница {field}, offset={offset}")
        end = start + len(rows)
        if field == "worklogs":
            size = data.get("maxResults", limit)
            if type(size) is not int or len(rows) > size or ("isLast" in data and data["isLast"] is not (end == total)):
                raise JiraError("Неверные границы страницы ворклогов")
        return {"items": rows, "offset": start, "total": total, "next": end if end < total else None}

    def search_page(self, jql: str, *, offset: int = 0, limit: int = 50,
                    fields: str = DEFAULT_FIELDS) -> dict:
        page = self._page("/api/2/search", "issues", offset, limit, jql=jql, fields=fields)
        page["items"] = [Issue.from_jira(raw) for raw in page["items"]]
        return page

    def search(
        self,
        jql: str,
        *,
        fields: str = DEFAULT_FIELDS,
        max_results: int = 50,
    ) -> list[Issue]:
        """Поиск задач по JQL с пагинацией."""
        issues: list[Issue] = []
        start_at = 0
        while start_at is not None:
            page = self.search_page(jql, offset=start_at, limit=max_results, fields=fields)
            issues.extend(page["items"])
            start_at = page["next"]
        return issues

    def issue_brief(self, key: str) -> dict:
        raw = self._get(f"/api/2/issue/{key}", params={"fields": "summary,status,assignee,priority,updated"})
        return {**Issue.from_jira(raw).brief(),
                "omitted": ["description", "comments", "attachments", "links", "dev", "notes", "jobs", "ci"]}

    def comments_page(self, key: str, *, offset: int = 0, limit: int = 10) -> dict:
        page = self._page(f"/api/2/issue/{key}/comment", "comments", offset, limit)
        page["items"] = [Comment.from_jira(raw) for raw in page["items"]]
        return page

    def _complete_comments(self, key: str, issue: Issue, embedded: dict | None) -> None:
        # Старые ответы без пагинации содержат только comments.
        if (isinstance(embedded, dict) and set(embedded) == {"comments"}
                and isinstance(embedded["comments"], list)):
            return
        total = embedded.get("total") if isinstance(embedded, dict) else None
        start = embedded.get("startAt", 0) if isinstance(embedded, dict) else None
        offset = len(issue.comments) if start == 0 else 0
        try:
            if (type(total) is not int or total < len(issue.comments) or type(start) is not int
                    or start < 0 or not isinstance(embedded.get("comments"), list)):
                raise JiraError("Некорректные метаданные комментариев")
            seen = {c.id for c in issue.comments} if not start else set()
            if not start and (len(seen) != offset or "" in seen):
                raise JiraError("Некорректные id комментариев")
            # Если вложен хвост, читаем заново с начала, не приписывая его к префиксу.
            while offset < total:
                page = self.comments_page(key, offset=offset, limit=50)
                ids = {c.id for c in page["items"]}
                if page["total"] != total or seen.intersection(ids):
                    raise JiraError("Набор комментариев изменился")
                if offset == 0:
                    issue.comments = []
                seen.update(ids)
                issue.comments.extend(page["items"])
                offset = len(issue.comments)
            issue.comments_incomplete = None
        except (JiraError, ValueError):
            issue.comments_incomplete = {"total": total if type(total) is int else None,
                                         "received": len(issue.comments), "next": offset}
        link_inline_images(issue.description, issue.comments, issue.attachments)

    def issue(self, key: str, *, with_dev: bool = True) -> Issue:
        """Полная карточка задачи: поля, описание, комментарии, links + dev-панель."""
        raw = self._get(f"/api/2/issue/{key}", params={"fields": DETAIL_FIELDS})
        issue = Issue.from_jira(raw)
        self._complete_comments(key, issue, (raw.get("fields") or {}).get("comment"))
        if with_dev:
            issue_id = raw.get("id")
            if issue_id:
                detail, ok = self._dev_status(str(issue_id))
                issue.apply_dev_status(detail)
                issue.dev_ok = ok
            else:
                issue.dev_ok = False
        else:
            issue.dev_ok = False  # dev-панель не запрашивали — pr/branches недостоверны
        return issue

    def status_actor(self, key: str) -> dict:
        """Кто последним менял статус задачи и на ком она сейчас — для уведомлений.

        Один запрос: карточка с ``expand=changelog`` и только полями status/assignee.
        → ``{"actor", "from", "to", "at", "assignee"}``; пустые строки, если истории нет.
        """
        raw = self._get(f"/api/2/issue/{key}",
                        params={"fields": "status,assignee", "expand": "changelog"})
        fields = raw.get("fields") or {}
        out = {"actor": "", "from": "", "to": "", "at": "",
               "assignee": ((fields.get("assignee") or {}).get("displayName", "") or "")}
        for history in reversed((raw.get("changelog") or {}).get("histories") or []):
            item = next((i for i in history.get("items") or [] if i.get("field") == "status"), None)
            if item is None:
                continue
            author = history.get("author") or {}
            out.update(actor=author.get("displayName", "") or author.get("name", "") or "",
                       at=history.get("created", "") or "",
                       **{"from": item.get("fromString", "") or "", "to": item.get("toString", "") or ""})
            break
        return out

    def download_attachment(self, url: str, dest: Path, *, expected=None, reserve=0) -> Path:
        """Скачать файл вложения по абсолютному content-URL в dest (стримингом).

        URL — абсолютный (на хосте Jira), а у клиента base_url указывает на /rest;
        httpx при абсолютном URL игнорирует base_url, но заголовки авторизации/куки
        сессии остаются на клиенте и применяются. Каталог dest.parent создаётся.
        """
        from .attachments import save

        target, base = httpx.URL(url), httpx.URL(self.base_url)
        if target.userinfo or (target.scheme, target.host, target.port) != (base.scheme, base.host, base.port):
            raise JiraError("Вложение не принадлежит настроенному серверу Jira")

        try:
            for attempt in range(2):
                with self._client.stream("GET", target, follow_redirects=False) as resp:
                    if resp.status_code == 200:
                        return save(resp, dest, expected=expected, reserve=reserve)
                    if resp.status_code != 401 or attempt or self._session_login is None:
                        raise JiraError(f"{resp.status_code}: не скачать вложение Jira", resp.status_code)
                self._login(*self._session_login)
        except httpx.HTTPError as exc:
            raise JiraError("Не удалось получить вложение Jira") from exc

    def _dev_status(self, issue_id: str) -> tuple[dict, bool]:
        """Слить ветки (dataType=branch), коммиты (repository) и PR (pullrequest).

        Jira отдаёт ветки отдельным dataType=branch — у repository только коммиты.
        Ошибки dev-status не критичны (плагин может быть недоступен) — глотаем, но
        возвращаем ok=False, если хоть один запрос упал: иначе пустой из-за сбоя
        список PR неотличим от «PR реально нет» и порождает фантомные дельты.
        """
        merged: dict = {"branches": [], "repositories": [], "pullRequests": []}
        ok = True
        for data_type in ("branch", "repository", "pullrequest"):
            try:
                data = self._get(
                    "/dev-status/1.0/issue/detail",
                    params={
                        "issueId": issue_id,
                        "applicationType": "stash",
                        "dataType": data_type,
                    },
                )
            except JiraError:
                ok = False
                continue
            for entry in data.get("detail", []) or []:
                # dataType=branch кладёт ветки прямо в detail[] (repository вложен в ветку),
                # а dataType=repository — в repositories[].branches. Собираем оба варианта.
                merged["branches"].extend(entry.get("branches", []) or [])
                merged["repositories"].extend(entry.get("repositories", []) or [])
                merged["pullRequests"].extend(entry.get("pullRequests", []) or [])
        return merged, ok
