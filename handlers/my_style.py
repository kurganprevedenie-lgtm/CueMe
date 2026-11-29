"""Показ сохранённой общей карточки стиля по /me."""
import html
import logging
import re

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest, TelegramNotFound
from aiogram.filters import Command
from aiogram.types import InputRichMessage, Message

from app_state import _split_long_text, dp
from storage import get_style_card
from ui_emoji import icon


_TITLE = "Мой стиль общения"
_SECTION_ICONS = {
    "Что в тебе постоянно": "settings",
    "Как меняется твой стиль": "edited",
    "Как ты подстраиваешься": "reply",
    "Твои сильные стороны": "activation",
}
_SECTION_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:\*\*)?(?:[🧱🎚🔀💪]\ufe0f?[ \t]*)?"
    r"(" + "|".join(_SECTION_ICONS) + r")(?:\*\*)?:?[ \t]*$",
    re.MULTILINE,
)
_BULLET_START = re.compile(r"(?m)^[ \t]*[•*\-][ \t]+")


def _render_style_section(text: str) -> str:
    parts = _BULLET_START.split(text.strip())
    intro = html.escape(parts[0].strip()).replace("\n", "<br>")
    bullets = [f"<li>{html.escape(item.strip())}</li>" for item in parts[1:] if item.strip()]
    return (f"<p>{intro}</p>" if intro else "") + (
        "<ul>" + "".join(bullets) + "</ul>" if bullets else ""
    )


def _build_style_card_html(card: str) -> str:
    intro, *sections = _SECTION_HEADING.split(card.strip())
    blocks = [f"<h2>{icon('stars')} {_TITLE}</h2>", _render_style_section(intro)]
    for heading, body in zip(sections[::2], sections[1::2]):
        blocks.append(f"<h3>{icon(_SECTION_ICONS[heading])} {heading}</h3>")
        blocks.append(_render_style_section(body))
    return "\n".join(filter(None, blocks))


async def send_style_card(
    bot: Bot, chat_id: int, card: str, *, message_thread_id: int | None = None,
):
    rich_message = InputRichMessage(html=_build_style_card_html(card))
    try:
        return await bot.send_rich_message(
            chat_id=chat_id, message_thread_id=message_thread_id, rich_message=rich_message,
        )
    except (TelegramBadRequest, TelegramNotFound):
        logging.warning("/me: Telegram отклонил Rich Message, отправляем обычный текст")

    for chunk in _split_long_text(f"✨ {_TITLE}\n\n{card}", limit=2000):
        await bot.send_message(chat_id=chat_id, message_thread_id=message_thread_id, text=chunk)
    return None


@dp.message(Command("me"))
async def cmd_me(message: Message, bot: Bot) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Карточка стиля доступна в личном чате с CueMe.")
        return
    if message.from_user is None:
        return
    card = get_style_card(str(message.from_user.id))
    if not card or not card.strip():
        await message.answer(
            "Карточка стиля ещё не готова. Подключи автоматизацию чатов через /connect "
            "или загрузи историю переписки через /start."
        )
        return
    thread = message.message_thread_id if message.is_topic_message else None
    await send_style_card(bot, message.chat.id, card, message_thread_id=thread)
