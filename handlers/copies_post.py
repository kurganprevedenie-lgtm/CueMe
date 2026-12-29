"""Пост для канала о ботах-копиях CueMe: /copies_post (только админ).

Бот присылает готовый пост админу в личку, админ пересылает его в канал сам:
так анимированные эмодзи сохраняются (см. cmd_giveaway_post). Эмодзи в тексте
обычные — анимацию подставляет ui_emoji.decorate() при отправке."""
from pathlib import Path

from aiogram import Bot
from aiogram.filters import Command
from aiogram.types import FSInputFile, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app_state import _is_admin, dp
from config import PROMO_CHANNEL_USERNAME

_IMAGE = Path(__file__).resolve().parent.parent / "assets" / "copies_warning.jpg"
# Без «@»: упоминание стало бы ссылкой, а <code> только копируется.
COPIES = ("cuemechatbot_bot", "cuemechatbothbot", "cuemechatbotcbot", "cuemechatbotbot")


def copies_post_html(username: str) -> str:
    copies = "\n".join(f"<code>{name}</code>" for name in COPIES)
    return (
        "⚠️ <b>ОСТОРОЖНО: ПОДДЕЛКИ CUEME</b> ⚠️\n\n"
        "В поиске Telegram появились боты, которые копируют наше имя и аватарку. "
        "К нам они отношения не имеют.\n\n"
        f"✅ <b>Настоящий бот один: @{username}</b>\n\n"
        f"❌ <b>Копии:</b>\n<blockquote>{copies}</blockquote>\n\n"
        "🔒 <b>Чем это опасно</b>\n"
        "Если подключить чужого бота к своим чатам, его владелец сможет читать твою переписку.\n\n"
        "📢 <b>ПОМОГИ ИХ УБРАТЬ, ЭТО МИНУТА</b>\n"
        "<blockquote>"
        "<b>1.</b> Найди копию в поиске по имени из списка\n"
        "<b>2.</b> Открой её профиль, «Старт» не нажимай\n"
        "<b>3.</b> Нажми ⋯ → «Пожаловаться» и выбери подходящую причину\n"
        "<b>4.</b> Повтори с остальными"
        "</blockquote>\n\n"
        "👀 <b>Уже подключил копию?</b>\n"
        "Настройки → Изменить → Автоматизация чатов → удали её. Ничего ей не плати.\n\n"
        "💬 Скинь пост другу, который пользуется CueMe. Спасибо, что помогаешь 💞"
    )


@dp.message(Command("copies_post"))
async def cmd_copies_post(message: Message, bot: Bot) -> None:
    if not _is_admin(message.from_user.id):
        return
    username = (await bot.get_me()).username
    b = InlineKeyboardBuilder()
    b.button(text="✅ ОТКРЫТЬ НАСТОЯЩЕГО БОТА", url=f"https://t.me/{username}?start=copies", style="success")
    await bot.send_photo(
        message.from_user.id, FSInputFile(_IMAGE), caption=copies_post_html(username),
        parse_mode="HTML", reply_markup=b.as_markup(),
    )
    await bot.send_message(
        message.from_user.id,
        f"Перешли пост выше в {PROMO_CHANNEL_USERNAME}, не скрывая отправителя: "
        "тогда эмодзи будут двигаться, а кнопка останется. Потом закрепи его.",
    )
