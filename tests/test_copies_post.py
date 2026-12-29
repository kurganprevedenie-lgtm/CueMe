"""/copies_post: только админу, подпись влезает в лимит, все эмодзи анимируются."""
import asyncio
import re
from types import SimpleNamespace as NS

from aiogram.methods import SendPhoto

import main  # noqa: F401
import ui_emoji
from handlers import copies_post as cp


class Bot:
    def __init__(self):
        self.photos, self.texts = [], []

    async def get_me(self):
        return NS(username="CueMeChatBot")

    async def send_photo(self, chat_id, photo, **kw):
        assert photo.path.is_file()
        self.photos.append((chat_id, photo, kw))

    async def send_message(self, chat_id, text, **kw):
        self.texts.append((chat_id, text))


def _run(monkeypatch, uid):
    monkeypatch.setattr(cp, "_is_admin", lambda u: u == 999)
    bot = Bot()
    asyncio.run(cp.cmd_copies_post(NS(from_user=NS(id=uid)), bot))
    return bot


def test_stranger_gets_nothing(monkeypatch):
    bot = _run(monkeypatch, 5)
    assert bot.photos == bot.texts == []


def test_admin_gets_post_with_animated_emoji(monkeypatch):
    monkeypatch.setattr(ui_emoji, "UI_CUSTOM_EMOJI", True)
    bot = _run(monkeypatch, 999)
    (chat, photo, kw), = bot.photos
    assert chat == 999 and bot.texts[0][0] == 999
    assert kw["reply_markup"].inline_keyboard[0][0].url == "https://t.me/CueMeChatBot?start=copies"
    plain = re.sub(r"<[^>]+>", "", kw["caption"])
    assert len(plain.encode("utf-16-le")) // 2 <= 1024  # лимит подписи к фото
    assert re.findall(r"@\w+", plain) == ["@CueMeChatBot"]  # копии — не ссылками
    assert "код из SMS" in plain and "Пожаловаться" in plain and "Завершить все другие сеансы" in plain
    assert all(name in plain for name in cp.COPIES)
    sent = ui_emoji.decorate(SendPhoto(chat_id=chat, photo=photo, **kw)).caption
    assert sent.count("<tg-emoji ") == 7
    assert not re.search("[⚠✅📢🔥🔒💬]", re.sub(r"<tg-emoji.*?</tg-emoji>", "", sent))


def test_command_reaches_its_handler(monkeypatch, tmp_path):
    """Через настоящий диспетчер: команду не перехватывает общий обработчик текста."""
    import storage
    from aiogram import Bot as RealBot
    from aiogram.types import Update

    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    storage.upsert_user("999", "user999")
    storage.set_gender("999", "male")
    monkeypatch.setattr(cp, "_is_admin", lambda u: u == 999)
    sent = []

    async def call(self, method, request_timeout=None):
        sent.append(type(method).__name__)
        return NS(username="CueMeChatBot")
    monkeypatch.setattr(RealBot, "__call__", call)
    bot = RealBot("123:TEST")
    raw = {"update_id": 1, "message": {
        "message_id": 1, "date": 1, "chat": {"id": 999, "type": "private"},
        "from": {"id": 999, "is_bot": False, "first_name": "A"}, "text": "/copies_post",
        "entities": [{"type": "bot_command", "offset": 0, "length": 12}]}}
    asyncio.run(main.dp.feed_update(bot, Update.model_validate(raw, context={"bot": bot})))
    assert [m for m in sent if m.startswith("Send")] == ["SendPhoto", "SendMessage"]
