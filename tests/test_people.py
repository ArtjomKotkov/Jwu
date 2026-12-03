"""Человек по словам: транслит, уменьшительные, опечатки в окончаниях."""

from jwu.core import people

MAKS = {"name": "demoquartz", "display_name": "Maks Testovsky"}
MISHA = {"name": "sampleblue", "display_name": "Mikhail Primer"}
OTHER = {"name": "mockreader", "display_name": "Demo Reader"}


def test_score_cyrillic_names_and_nicknames():
    assert people.score("Макс Тестовский", MAKS) == 2
    assert people.score("Миша Пример", MISHA) == 2
    assert people.score("Пример", MISHA) == 1
    assert people.score("Миша Пример", OTHER) == 0
    assert people.score("sampleblue", MISHA) == 1
    assert people.score("sampleblue", OTHER) == 0


def test_search_keys_tolerate_endings():
    keys = people.search_keys("Тестовский")
    assert "testo" in keys


def test_find_people_prefers_usual_then_searches(monkeypatch):
    from jwu.core.service import Service

    class FakeClient:
        calls = []

        def users(self, q):
            self.calls.append(q)
            return [OTHER, {"name": "examplebox", "display_name": "Nikolay Maket"}] if q.startswith("maket") else []

    svc = Service.__new__(Service)
    fake = FakeClient()
    monkeypatch.setattr(Service, "usual_reviewers", lambda self, limit=6: [{**MAKS, "prs": 3}, {**MISHA, "prs": 2}])
    monkeypatch.setattr(Service, "_require_prs", lambda self: fake)
    assert svc.find_people("Миша Пример") == [{"name": "sampleblue", "display_name": "Mikhail Primer"}]
    assert fake.calls == []                                   # нашли среди обычных — без поиска
    assert svc.find_people("Коля Макет") == [{"name": "examplebox", "display_name": "Nikolay Maket"}]
    assert fake.calls
