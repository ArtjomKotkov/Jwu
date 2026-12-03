"""Роль в уведомлениях: «МОЁ» / «УЧАСТВУЮ», кто перевёл статус, на ком задача (JWU-49)."""

import httpx
import respx

from jwu.core import notify
from jwu.core.jira import JiraClient
from jwu.core.models import Delta, Issue, Mention, PR

JIRA = "https://jira.test"
ME = ("demo-user", "Мой профиль")


def _issues():
    return {
        "DEMO-1": Issue(key="DEMO-1", assignee="Мой профиль", reporter="QA"),
        "DEMO-2": Issue(key="DEMO-2", assignee="Автор примера", reporter="QA"),
        "DEMO-3": Issue(key="DEMO-3", assignee="Редактор примера", reporter="Мой профиль"),
        "PROJ-1": Issue(key="PROJ-1", assignee="Коллега"),
        "PROJ-2": Issue(key="PROJ-2", assignee="Коллега"),
        "PROJ-3": Issue(key="PROJ-3", assignee=""),
    }


def _prs():
    mine = [PR(id=10, project="P", repository="r", source_branch="feature/PROJ-1-x")]
    review = [PR(id=20, project="P", repository="r", source_branch="bugfix/PROJ-2-y")]
    return mine, review


def test_role_priority():
    mine, review = _prs()
    roles = notify.resolve_roles(
        ["DEMO-1", "PROJ-1", "DEMO-3", "PROJ-2", "PROJ-3", "DEMO-2",
         "P/r#10", "P/r#20"],
        me=ME, issues=_issues(), my_prs=mine, review_prs=review, mention_keys=["PROJ-3"])
    got = {k: (r.label, r.mine) for k, r in roles.items()}
    assert got == {
        "DEMO-1": (notify.ROLE_ASSIGNEE, True),
        "PROJ-1": (notify.ROLE_MY_PR, True),            # задача моего PR
        "DEMO-3": (notify.ROLE_REPORTER, False),
        "PROJ-2": (notify.ROLE_REVIEWER, False),         # задача PR на моём ревью
        "PROJ-3": (notify.ROLE_MENTIONED, False),
        "DEMO-2": (notify.ROLE_WATCHER, False),
        "P/r#10": (notify.ROLE_MY_PR, True),
        "P/r#20": (notify.ROLE_REVIEWER, False),
    }
    assert roles["DEMO-1"].assignee_is_me and roles["DEMO-2"].assignee == "Автор примера"


def test_fresh_assignee_from_status_wins():
    roles = notify.resolve_roles(["DEMO-2"], me=ME, issues=_issues(),
                                 status={"DEMO-2": {"actor": "Demo Reviewer",
                                                             "assignee": "Мой профиль"}})
    role = roles["DEMO-2"]
    assert role.mine and role.label == notify.ROLE_ASSIGNEE and role.actor == "Demo Reviewer"


def _note():
    deltas = [
        Delta(key="DEMO-1", kind="returned_from_testing", summary="Пустой файл примера",
              detail="TESTING → DEFECT"),
        Delta(key="DEMO-2", kind="qa_comment", summary="Неверный порядок строк",
              detail="+1 комм. от Demo Reviewer"),
    ]
    mentions = [Mention(task_key="DEMO-3", author="Demo Reporter", text="[~demo-user] Стенд готов")]
    note = notify.build_notification("work", deltas, mentions)
    note.roles = notify.resolve_roles(
        ["DEMO-1", "DEMO-2", "DEMO-3"], me=ME, issues=_issues(),
        mention_keys=["DEMO-3"],
        status={"DEMO-1": {"actor": "Тестовый QA", "assignee": "Мой профиль"}})
    return note


def _plain(text):
    import html as _h
    import re as _re
    return " ".join(_h.unescape(_re.sub(r"<[^>]+>", "", text)).replace("\u200a", " ").split())


def test_format_two_messages_with_assignee_rows():
    mine, part = notify.format_messages(_note())               # «Моё» и «Участвую» — два сообщения
    assert "📌 Моё" in mine and "DEMO-1" in mine and "DEMO-2" not in mine
    assert "👥 Участвую" in part and "DEMO-2" in part
    assert "исполнитель" in _plain(mine) and "Тестовый QA" in _plain(mine)   # кто перевёл — у события статуса
    assert "исполнитель Автор примера" in _plain(part) and "исполнитель Редактор примера" in _plain(part)
    assert "наблюдаю" not in part and "<blockquote>" in mine
    assert "↩️ <b>вернули с тестов</b>" in mine and "📣 <b>упоминание</b>" in part


def test_status_change_unassigned_and_no_block_when_empty():
    note = notify.build_notification("work", [Delta(key="PROJ-3", kind="status_change", summary="t",
                                                    detail="Open → In Progress")],
                                     kinds=("status_change",))
    note.roles = notify.resolve_roles(["PROJ-3"], me=ME, issues=_issues(),
                                      status={"PROJ-3": {"actor": "Лид", "assignee": ""}})
    msgs = notify.format_messages(note)
    assert len(msgs) == 1 and "👥 Участвую" in msgs[0]          # пустое «Моё» не шлётся
    text = _plain(msgs[0])
    assert "исполнитель не назначена" in text and "Open → In Progress · Лид" in text


def test_without_roles_old_format():
    note = _note()
    note.roles = {}
    text = notify.format_message(note)
    assert "━━" not in text and "исполнитель" not in text and "DEMO-1" in text


@respx.mock
def test_jira_status_actor():
    respx.get(f"{JIRA}/rest/api/2/issue/DEMO-1").mock(return_value=httpx.Response(200, json={
        "fields": {"assignee": {"displayName": "Мой профиль"}},
        "changelog": {"histories": [
            {"author": {"displayName": "Старый"}, "created": "2020-01-01",
             "items": [{"field": "status", "fromString": "Open", "toString": "TESTING"}]},
            {"author": {"displayName": "Тестовый QA"}, "created": "2020-01-02",
             "items": [{"field": "status", "fromString": "TESTING", "toString": "DEFECT"}]},
            {"author": {"displayName": "Кто-то"}, "created": "2020-01-03",
             "items": [{"field": "assignee", "toString": "Мой профиль"}]},
        ]}}))
    client = JiraClient(JIRA, "tok")
    try:
        got = client.status_actor("DEMO-1")
    finally:
        client.close()
    assert got == {"actor": "Тестовый QA", "from": "TESTING", "to": "DEFECT", "at": "2020-01-02",
                   "assignee": "Мой профиль"}
    assert respx.calls.last.request.url.params["expand"] == "changelog"
