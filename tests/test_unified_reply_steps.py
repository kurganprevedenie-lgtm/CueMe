"""«Ответ с CueMe»: каждый следующий вопрос — новое сообщение внизу чата, а не
правка старого, которое выше присланной переписки."""
import asyncio
from datetime import datetime, timezone

import pytest
from aiogram import Bot
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.methods import EditMessageText, SendMessage
from aiogram.types import Chat, Message, Update

import main
import storage
from handlers import reply


@pytest.fixture
def chat(tmp_path, monkeypatch):
    monkeypatch.setattr(storage, "DB_PATH", tmp_path / "bot.db")
    storage.init_db()
    storage.upsert_user("1", "user1")
    storage.set_gender("1", "male")
    monkeypatch.setattr(reply, "_UNIFIED_INPUT_DEBOUNCE_SECONDS", 0.01)
    monkeypatch.setattr(main.dp.fsm, "storage", MemoryStorage())
    calls, got = [], []

    async def call(self, method, request_timeout=None):
        calls.append(method)
        return Message(message_id=100 + len(calls), date=datetime.now(timezone.utc), chat=Chat(id=1, type="private"))

    async def process(message, state, bot, text, user_id, **kw):
        got.append(text)
    monkeypatch.setattr(Bot, "__call__", call)
    monkeypatch.setattr(reply, "_process_live_incoming", process)

    def run(*steps):
        async def go():
            bot = Bot("123:TEST")
            user = {"id": 1, "is_bot": False, "first_name": "A"}
            base = {"chat": {"id": 1, "type": "private"}, "date": 1}
            for i, step in enumerate(steps):
                raw = ({"callback_query": {"id": "1", "from": user, "chat_instance": "1", "data": step[4:],
                                           "message": {**base, "message_id": 5}}} if step.startswith("btn:")
                       else {"message": {**base, "message_id": 10 + i, "from": user, "text": step}})
                await main.dp.feed_update(bot, Update.model_validate({"update_id": i + 1, **raw}, context={"bot": bot}))
                await asyncio.sleep(0.05)
        asyncio.run(go())
        return calls, got
    return run


def test_new_person_sees_every_step_below(chat):
    calls, got = chat("btn:qs:yes", "привет, ты где", "Аня")
    assert not [c for c in calls if isinstance(c, EditMessageText)]
    texts = [c.text for c in calls if isinstance(c, SendMessage)]
    assert len(texts) == 3
    assert texts[1] == reply._UNIFIED_NAME_PROMPT and texts[2].startswith("Готово — «Аня»")
    assert got == ["привет, ты где"]


def test_contact_choice_comes_as_new_message_with_buttons(chat):
    storage.get_or_create_contact("1", "user5", "Аня")
    calls, _ = chat("btn:qs:yes", "привет, ты где")
    last = [c for c in calls if isinstance(c, SendMessage)][-1]
    assert last.text == "Кому отвечаем?" and last.reply_markup.inline_keyboard
    assert not [c for c in calls if isinstance(c, EditMessageText)]
