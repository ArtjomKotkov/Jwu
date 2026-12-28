"""Источники чатов: общий вид и реестр адаптеров (встроенные + аддоны)."""

import types
from dataclasses import replace

import pytest

from jwu.core import addons, chats
from jwu.core.config import Config


class _EP:
    def __init__(self, name, module):
        self.name, self._module = name, module
        self.dist = types.SimpleNamespace(version="1")

    def load(self):
        return self._module


def test_message_is_new_unless_edit():
    assert chats.ChatMessage("$1", "@a", "текст").is_new
    assert chats.ChatMessage("$2", "@a", "", sealed=True).is_new          # текста нет, но сообщение есть
    assert not chats.ChatMessage("$3", "@a", "правка", edit_of="$1").is_new
    assert not chats.ChatMessage("$4", "@a", "").is_new


def test_sort_rooms_named_first():
    rooms = [chats.ChatRoom("!z"), chats.ChatRoom("!b", "бета"), chats.ChatRoom("!a", "Альфа")]
    assert [r.id for r in chats.sort_rooms(rooms)] == ["!a", "!b", "!z"]


def test_registry_from_addons_and_unknown(monkeypatch):
    made = []
    mod = types.ModuleType("fake")
    mod.JWU_API = 4
    mod.chat_sources = lambda: {"fakechat": lambda cfg: made.append(cfg) or "SRC",
                                "otherchat": lambda cfg: "OTHER"}
    monkeypatch.setattr(addons, "_entry_points", lambda: [_EP("fake", mod)])
    monkeypatch.setattr(addons, "_cache", None)
    try:
        cfg = replace(Config(), secrets=types.SimpleNamespace(get=lambda slot: slot))
        assert set(chats.factories()) == {"fakechat", "otherchat"}         # встроенных нет
        make = chats.factory("fakechat", cfg)
        assert not made
        assert make() == "SRC" and len(made) == 1
        assert made[0].secrets.get("fakechat.token") == "fakechat.token"
        with pytest.raises(ValueError, match="Секрет"):
            made[0].secrets.get("otherchat.token")
        assert made[0].addons == cfg.addons and not hasattr(made[0].secrets, "store")
        assert chats.factory("otherchat", cfg)() == "OTHER"
        assert chats.factory("nope", cfg)() is None                   # адаптера нет — как «не настроен»
    finally:
        addons._cache = None
