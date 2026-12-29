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
        "⚠️ <b>МОШЕННИКИ КРАДУТ АККАУНТЫ ПОД ИМЕНЕМ CUEME</b> ⚠️\n\n"
        "Они сделали ботов с нашим именем и аватаркой. Там просят «подтвердить аккаунт»: "
        "ввести <b>номер телефона</b> и <b>код из SMS</b>. "
        "С этим кодом они войдут в твой Telegram.\n\n"
        f"✅ <b>Настоящий бот один: @{username}</b>\n"
        "Мы <b>никогда</b> не просим номер и код.\n\n"
        "📢 <b>ПОЖАЛУЙСЯ НА НИХ, ЭТО МИНУТА</b>\n"
        "<blockquote>"
        "<b>1.</b> Нажми на имя, оно скопируется:\n"
        f"{copies}\n"
        "<b>2.</b> Вставь его в поиск и открой профиль бота. «Старт» не нажимай\n"
        "<b>3.</b> ⋯ → «Пожаловаться» → мошенничество\n"
        "<b>4.</b> Повтори с остальными"
        "</blockquote>\n"
        "Чем больше жалоб, тем выше шанс, что их удалят. Пожаловался — ставь 🔥\n\n"
        "🔒 <b>УЖЕ ВВЁЛ КОД? ДЕЙСТВУЙ СЕЙЧАС</b>\n"
        "<blockquote>"
        "<b>1.</b> Настройки → Устройства → «Завершить все другие сеансы»\n"
        "<b>2.</b> Конфиденциальность → включи облачный пароль, а если он был, смени"
        "</blockquote>\n\n"
        "💬 Перешли друзьям, чтобы у них не украли аккаунт"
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
