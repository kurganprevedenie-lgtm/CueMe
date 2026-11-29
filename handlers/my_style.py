"""Показ сохранённой общей карточки стиля по /me."""
import html
import logging
import re

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
)
from aiogram.filters import Command, CommandObject
from aiogram.types import InputRichMessage, Message

from app_state import _split_long_text, dp
from config import ADMIN_TELEGRAM_ID
from storage import find_user_ids_by_username, get_style_card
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


def _build_style_card_html(card: str, title: str = _TITLE) -> str:
    intro, *sections = _SECTION_HEADING.split(card.strip())
    blocks = [f"<h2>{icon('stars')} {html.escape(title)}</h2>", _render_style_section(intro)]
    for heading, body in zip(sections[::2], sections[1::2]):
        blocks.append(f"<h3>{icon(_SECTION_ICONS[heading])} {heading}</h3>")
        blocks.append(_render_style_section(body))
    return "\n".join(filter(None, blocks))


async def send_style_card(
    bot: Bot, chat_id: int, card: str, *, message_thread_id: int | None = None, title: str = _TITLE,
):
    rich_message = InputRichMessage(html=_build_style_card_html(card, title))
    try:
        return await bot.send_rich_message(
            chat_id=chat_id, message_thread_id=message_thread_id, rich_message=rich_message,
        )
    except (TelegramBadRequest, TelegramNotFound):
        logging.warning("/me: Telegram отклонил Rich Message, отправляем обычный текст")

    for chunk in _split_long_text(f"✨ {title}\n\n{card}", limit=2000):
        await bot.send_message(chat_id=chat_id, message_thread_id=message_thread_id, text=chunk)
    return None


async def _resolve_style_username(bot: Bot, username: str) -> str | None:
    for user_id in find_user_ids_by_username(username):
        try:
            chat = await bot.get_chat(int(user_id), request_timeout=8)
        except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound):
            continue
        if chat.type == ChatType.PRIVATE and (chat.username or "").lower() == username:
            return user_id
    return None


@dp.message(Command("me"))
async def cmd_me(message: Message, bot: Bot, command: CommandObject) -> None:
    if message.chat.type != ChatType.PRIVATE:
        await message.answer("Карточка стиля доступна в личном чате с CueMe.")
        return
    if message.from_user is None:
        return
    target_id = str(message.from_user.id)
    arg = (command.args or "").strip()
    if arg:
        if target_id != ADMIN_TELEGRAM_ID or (message.from_user.username or "").lower() != "furdokw":
            await message.answer("Чтобы посмотреть свою карточку, отправь /me без аргументов.")
            return
        if re.fullmatch(r"@[a-zA-Z0-9_]{1,32}", arg):
            try:
                target_id = await _resolve_style_username(bot, arg[1:].lower())
            except TelegramAPIError:
                await message.answer("Telegram не ответил на поиск. Попробуй ещё раз или укажи Telegram ID.")
                return
            if target_id is None:
                await message.answer("Не нашёл пользователя по этому нику. Попробуй /me с его Telegram ID.")
                return
        elif re.fullmatch(r"[1-9][0-9]{0,18}", arg):
            target_id = arg
        else:
            await message.answer("Использование: /me @username или /me telegram_id")
            return
    card = get_style_card(target_id)
    if not card or not card.strip():
        if arg:
            await message.answer("У этого пользователя пока нет сохранённой карточки стиля.")
            return
        await message.answer(
            "Карточка стиля ещё не готова. Подключи автоматизацию чатов через /connect "
            "или загрузи историю переписки через /start."
        )
        return
    thread = message.message_thread_id if message.is_topic_message else None
    title = f"Стиль общения · {arg}" if arg else _TITLE
    await send_style_card(bot, message.chat.id, card, message_thread_id=thread, title=title)
