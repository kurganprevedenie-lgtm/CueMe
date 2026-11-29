import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest

from main import handlers

my_style = handlers.my_style


def test_style_card_renders_sections_and_escapes_card_text():
    text = my_style._build_style_card_html(
        "🧱 Что в тебе постоянно\n• Пишешь <коротко>\n• Любишь чай & кофе\n\n"
        "💪 Твои сильные стороны\n• Легко начинаешь разговор"
    )
    assert text.count("<h3>") == 2
    assert "<ul><li>Пишешь &lt;коротко&gt;</li><li>Любишь чай &amp; кофе</li></ul>" in text
    assert "Легко начинаешь разговор" in text


def test_me_uses_own_card_only_in_private_chat(monkeypatch):
    lookup = Mock(return_value="Карточка")
    send = AsyncMock()
    monkeypatch.setattr(my_style, "get_style_card", lookup)
    monkeypatch.setattr(my_style, "send_style_card", send)
    bot = object()
    message = SimpleNamespace(
        chat=SimpleNamespace(id=42, type=ChatType.GROUP),
        from_user=SimpleNamespace(id=42), answer=AsyncMock(), is_topic_message=False,
    )
    asyncio.run(my_style.cmd_me(message, bot))
    lookup.assert_not_called()
    message.answer.assert_awaited_once()

    message.chat.type = ChatType.PRIVATE
    asyncio.run(my_style.cmd_me(message, bot))
    lookup.assert_called_once_with("42")
    send.assert_awaited_once_with(bot, 42, "Карточка", message_thread_id=None)


def test_style_card_falls_back_to_plain_text():
    bot = SimpleNamespace(
        send_rich_message=AsyncMock(side_effect=TelegramBadRequest(method=None, message="rejected")),
        send_message=AsyncMock(),
    )
    asyncio.run(my_style.send_style_card(bot, 42, "Пишешь коротко"))
    assert bot.send_message.await_args.kwargs["text"].endswith("Пишешь коротко")
