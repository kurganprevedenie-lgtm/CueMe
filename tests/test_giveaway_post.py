import asyncio
import re
from types import SimpleNamespace

import main  # noqa: F401
from handlers import service_cmds
import ui_emoji


class Bot:
    def __init__(self):
        self.sent = []

    async def get_me(self):
        return SimpleNamespace(username="TestBot")

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))


def _run(monkeypatch, admin):
    monkeypatch.setattr(service_cmds, "_is_admin", lambda uid: admin)
    bot = Bot()
    msg = SimpleNamespace(from_user=SimpleNamespace(id=5), chat=SimpleNamespace(id=-100))
    asyncio.run(service_cmds.cmd_giveaway_post(msg, bot))
    return bot.sent


def test_only_admin_gets_post_in_private(monkeypatch):
    assert _run(monkeypatch, False) == []
    sent = _run(monkeypatch, True)
    assert [c for c, _ in sent] == [5]


def test_post_has_animated_emoji_and_fits(monkeypatch):
    monkeypatch.setattr(ui_emoji, "UI_CUSTOM_EMOJI", True)
    text = service_cmds.giveaway_post_html("TestBot")
    assert text.count("<tg-emoji ") >= 10 and "https://t.me/TestBot" in text
    assert len(re.sub(r"<[^>]+>", "", text)) < 4096
