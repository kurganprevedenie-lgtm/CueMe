"""Новогодний розыгрыш Premium: пост, участие по кнопке, билеты, победители.

Участник = нажал кнопку под постом (/start giveaway) и подписан на канал.
Билеты: 1 за участие + 1 за каждого нового друга по реф-ссылке за период.
«Купи подписку» условием намеренно не ставим: платный вход — уже лотерея.
"""
import asyncio
import hashlib
import html
import logging
import math
import secrets
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from aiogram import Bot, F
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.types import (
    CallbackQuery, CopyTextButton, FSInputFile, InlineKeyboardMarkup, LinkPreviewOptions, Message,
)
from aiogram.utils.keyboard import InlineKeyboardBuilder

from app_state import _answer_long, _is_admin, dp
from config import (
    GIVEAWAY_END, GIVEAWAY_START, PROMO_CHANNEL_USERNAME, REFERRAL_PAID_REWARD_DAYS,
    REFERRAL_REPLY_BONUS,
)
from handlers.stars_tribute import _referral_link
from storage import (
    get_giveaway_draw, get_or_create_referral_code, giveaway_friends, giveaway_standings,
    join_giveaway, record_event, save_giveaway_draw,
)
from ui_emoji import icon

_NO_PREVIEW = LinkPreviewOptions(is_disabled=True)
# Год — тому, кто позвал больше всех; остальные призы случайные, по билетам.
_TOP_DAYS = 365
_RANDOM_DAYS = [90] * 3 + [30] * 10


def _is_over() -> bool:
    return datetime.now(timezone.utc) >= datetime.fromisoformat(GIVEAWAY_END)


async def _is_subscribed(bot: Bot, telegram_id: str) -> bool | None:
    """None — проверить не удалось (сбой Telegram), это не «не подписан»."""
    try:
        member = await bot.get_chat_member(PROMO_CHANNEL_USERNAME, int(telegram_id))
    except Exception:
        logging.exception("giveaway: не удалось проверить подписку")
        return None
    return member.status in ("member", "administrator", "creator")


# ── Пост ─────────────────────────────────────────────────────────────────────

def giveaway_post_html(link: str) -> str:
    return (
        f"{icon('gift')} <b>НОВОГОДНИЙ РОЗЫГРЫШ CUEME</b> {icon('gift')}\n\n"
        f"<b>ДАРИМ 14 ПОДПИСОК PREMIUM</b> {icon('activation')}\n"
        f"Чтобы в новом году переписки доходили до встреч {icon('warmth')}\n\n"
        f"{icon('premium')} <b>ПРИЗЫ</b>\n"
        "<blockquote>"
        f"{icon('premium')} <b>ГОД PREMIUM</b> — тому, кто позовёт больше всех друзей\n"
        f"{icon('stars')} <b>3 МЕСЯЦА</b> — 3 случайным участникам\n"
        f"{icon('activation')} <b>1 МЕСЯЦ</b> — 10 случайным участникам"
        "</blockquote>\n\n"
        f"{icon('success')} <b>КАК УЧАСТВОВАТЬ</b>\n"
        "<blockquote>"
        f"<b>1.</b> Подпишись на {PROMO_CHANNEL_USERNAME}\n"
        f'<b>2.</b> Нажми <a href="{link}">«Принять участие»</a> — получишь 1 билет\n'
        "<b>3.</b> Скинь друзьям свою ссылку из бота"
        "</blockquote>\n\n"
        f"{icon('friends')} <b>+1 БИЛЕТ ЗА КАЖДОГО ДРУГА</b>\n"
        "Больше билетов — больше шансов. <b>ЛИМИТА НЕТ!</b>\n\n"
        f"{icon('reply')} <b>ПОДАРОК СРАЗУ, БЕЗ РОЗЫГРЫША</b>\n"
        "<blockquote>"
        f"<b>+{REFERRAL_REPLY_BONUS} ОТВЕТОВ</b> за каждого друга\n"
        f"<b>+{REFERRAL_PAID_REWARD_DAYS} ДНЕЙ PREMIUM</b>, если друг оформит подписку"
        "</blockquote>\n\n"
        f"{icon('waiting')} <b>ДО 31 ДЕКАБРЯ, 20:00 МСК</b>\n"
        "Победителей объявим в этот же вечер здесь, в канале\n\n"
        "<blockquote expandable><b>ПРАВИЛА</b>\n"
        "Считаем друзей, которые впервые запустили бота по твоей ссылке с 26 по 31 декабря. "
        "Фейковые аккаунты не считаются. На момент итогов нужно быть подписанным на канал. "
        "Один человек — один приз, его можно передать другу. "
        "Покупать ничего не нужно.</blockquote>"
    )


_POST_IMAGE = Path(__file__).resolve().parent.parent / "assets" / "giveaway_2026.jpg"


async def _send_post(bot: Bot, chat_id: int | str) -> Message:
    link = f"https://t.me/{(await bot.get_me()).username}?start=giveaway"
    b = InlineKeyboardBuilder()
    b.button(text="🎁 ПРИНЯТЬ УЧАСТИЕ", url=link, style="success")  # зелёная
    return await bot.send_photo(
        chat_id, FSInputFile(_POST_IMAGE), caption=giveaway_post_html(link),
        parse_mode="HTML", reply_markup=b.as_markup(),
    )


@dp.message(Command("giveaway_post"))
async def cmd_giveaway_post(message: Message, bot: Bot) -> None:
    """Пост админу в личку и отдельно — кнопка публикации. При пересылке без
    имени отправителя Telegram убирает кнопку, поэтому бот может выложить пост
    в канал сам. Но анимированные эмодзи в канале Telegram даёт не всем ботам."""
    if not _is_admin(message.from_user.id):
        return
    await _send_post(bot, message.from_user.id)
    b = InlineKeyboardBuilder()
    b.button(text=f"📢 Опубликовать в {PROMO_CHANNEL_USERNAME}", callback_data="gw:publish")
    await bot.send_message(
        message.from_user.id,
        "Так выглядит пост. Чтобы эмодзи в канале двигались, перешли его туда сам, "
        "не скрывая отправителя.\n\nКнопка ниже сразу выложит пост от имени канала, без "
        "«Переслано от», но эмодзи там будут обычными: так Telegram ограничивает ботов.",
        reply_markup=b.as_markup(),
    )


@dp.callback_query(F.data == "gw:publish")
async def cb_giveaway_publish(call: CallbackQuery, bot: Bot) -> None:
    if not _is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer("Публикую…")
    # Кнопку убираем до отправки, чтобы двойное нажатие не дало два поста.
    try:
        await call.message.edit_text("Публикую…")
    except TelegramBadRequest:
        return
    try:
        post = await _send_post(bot, PROMO_CHANNEL_USERNAME)
    except TelegramAPIError as exc:
        logging.exception("giveaway: пост не опубликован")
        await call.message.edit_text(
            f"Не получилось опубликовать: {exc.message}\n\n"
            "Проверь, что бот — админ канала с правом «Публикация сообщений», "
            "и отправь /giveaway_post ещё раз."
        )
        return
    await call.message.edit_text(
        f"Опубликовано: https://t.me/{PROMO_CHANNEL_USERNAME.lstrip('@')}/{post.message_id}"
    )


# ── Участие ──────────────────────────────────────────────────────────────────

async def _giveaway_screen(
    bot: Bot, telegram_id: str, subscribed: bool,
) -> tuple[str, InlineKeyboardMarkup]:
    b = InlineKeyboardBuilder()
    if not subscribed:
        b.button(text="📢 Открыть канал", url=f"https://t.me/{PROMO_CHANNEL_USERNAME.lstrip('@')}")
        b.button(text="✅ Я подписался", callback_data="gw:check")
        b.adjust(1)
        return (
            f"{icon('gift')} <b>ОСТАЛСЯ ОДИН ШАГ</b>\n\n"
            f"Подпишись на {PROMO_CHANNEL_USERNAME} и нажми «Я подписался» — "
            "ты в розыгрыше."
        ), b.as_markup()
    link = await _referral_link(bot, get_or_create_referral_code(telegram_id))
    friends = giveaway_friends(telegram_id, GIVEAWAY_START, GIVEAWAY_END)
    share = quote("Подскажет, что ответить в переписке. Первый ответ бесплатно", safe="")
    b.button(text="📨 Позвать друзей", url=f"https://t.me/share/url?url={quote(link, safe='')}&text={share}")
    b.button(text="📋 Скопировать ссылку", copy_text=CopyTextButton(text=link))
    b.button(text="🔄 Обновить билеты", callback_data="gw:check")
    b.adjust(1)
    return (
        f"{icon('activation')} <b>ТЫ УЧАСТВУЕШЬ!</b>\n\n"
        f"<b>Твои билеты: {friends + 1}</b>\n"
        f"1 за участие + {friends} за друзей\n\n"
        f"{icon('friends')} <b>+1 билет</b> за каждого друга, который запустит бота по ссылке:\n"
        f"{link}\n\n"
        f"{icon('premium')} Кто позовёт больше всех, получит <b>год Premium</b>\n"
        f"{icon('waiting')} Итоги 31 декабря в 20:00 МСК в {PROMO_CHANNEL_USERNAME}"
    ), b.as_markup()


def _join(telegram_id: str) -> None:
    join_giveaway(telegram_id)
    record_event(telegram_id, "giveaway_join")


async def _show_giveaway(message: Message, bot: Bot, telegram_id: str) -> None:
    if _is_over():
        await message.answer(f"Розыгрыш завершён. Итоги — в {PROMO_CHANNEL_USERNAME}")
        return
    subscribed = bool(await _is_subscribed(bot, telegram_id))
    if subscribed:
        _join(telegram_id)
    text, kb = await _giveaway_screen(bot, telegram_id, subscribed)
    await message.answer(text, reply_markup=kb, parse_mode="HTML", link_preview_options=_NO_PREVIEW)


@dp.callback_query(F.data == "gw:check")
async def cb_giveaway_check(call: CallbackQuery, bot: Bot) -> None:
    telegram_id = str(call.from_user.id)
    if _is_over():
        await call.answer(f"Розыгрыш завершён. Итоги — в {PROMO_CHANNEL_USERNAME}", show_alert=True)
        return
    subscribed = await _is_subscribed(bot, telegram_id)
    if not subscribed:
        await call.answer(
            "Не вижу подписки — подпишись и попробуй снова" if subscribed is False
            else "Не получилось проверить подписку — попробуй через минуту", show_alert=True,
        )
        return
    _join(telegram_id)
    text, kb = await _giveaway_screen(bot, telegram_id, True)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML", link_preview_options=_NO_PREVIEW)
    except TelegramBadRequest as exc:
        if "message is not modified" not in exc.message.lower():
            raise
    await call.answer("Билеты посчитаны")


# ── Админ: статистика и победители ───────────────────────────────────────────

def _who(row) -> str:
    return f"@{html.escape(row['username'])}" if row["username"] else f"id{row['telegram_id']}"


def _friends_note(row) -> str:
    return f"друзей {row['friends']}, из них пользовались ботом {row['active']}"


@dp.message(Command("giveaway"))
async def cmd_giveaway_stats(message: Message) -> None:
    if not _is_admin(message.from_user.id):
        return
    rows = await asyncio.to_thread(giveaway_standings, GIVEAWAY_START, GIVEAWAY_END)
    friends = sum(r["friends"] for r in rows)
    top = [f"{i}. {_who(r)} — {_friends_note(r)}"
           for i, r in enumerate((r for r in rows[:10] if r["friends"]), 1)]
    await message.answer(
        f"{icon('gift')} <b>РОЗЫГРЫШ</b>\n\n"
        f"Участников: {len(rows)}\nПриведено друзей: {friends}\nБилетов: {len(rows) + friends}\n\n"
        "<b>Кто позвал больше всех:</b>\n" + ("\n".join(top) or "пока никто")
        + "\n\nПосле 31.12 20:00 МСК: /giveaway_draw",
        parse_mode="HTML",
    )


def _ticket_rank(seed: str, telegram_id: str, tickets: int) -> float:
    """Взвешенный случайный порядок (шанс пропорционален билетам). При том же
    seed порядок не меняется, поэтому исключение накрутчика не перетасует остальных."""
    digest = hashlib.sha256(f"{seed}:{telegram_id}".encode()).digest()
    u = (int.from_bytes(digest[:8], "big") + 1) / (2 ** 64 + 2)
    return math.log(u) / tickets


async def _pick_winners(bot: Bot, rows: list, draw: dict) -> tuple[list, int]:
    """[(дней, row)] и число тех, чью подписку Telegram не дал проверить.
    Проверяем подписку только у кандидатов на приз; проверенных запоминаем."""
    failed = 0

    async def ok(row) -> bool:
        nonlocal failed
        tid = row["telegram_id"]
        if tid in draw["verified"]:
            return True
        subscribed = await _is_subscribed(bot, tid)
        failed += subscribed is None
        if subscribed:
            draw["verified"].append(tid)
        return bool(subscribed)

    pool = [r for r in rows if r["telegram_id"] not in draw["excluded"] and not _is_admin(int(r["telegram_id"]))]
    winners = []
    for row in pool:  # уже по убыванию друзей, при равенстве — кто раньше вступил
        if not row["friends"]:
            break
        if await ok(row):
            winners.append((_TOP_DAYS, row))
            break
    taken = {r["telegram_id"] for _, r in winners}
    ranked = sorted((r for r in pool if r["telegram_id"] not in taken), reverse=True,
                    key=lambda r: _ticket_rank(draw["seed"], r["telegram_id"], r["friends"] + 1))
    prizes = list(_RANDOM_DAYS)
    for row in ranked:
        if not prizes:
            break
        if await ok(row):
            winners.append((prizes.pop(0), row))
    return winners, failed


@dp.message(Command("giveaway_draw"))
async def cmd_giveaway_draw(message: Message, command: CommandObject, bot: Bot) -> None:
    """/giveaway_draw — победители; /giveaway_draw @ник — убрать накрутчика и
    показать новый список. Повторный вызов даёт тот же результат."""
    if not _is_admin(message.from_user.id):
        return
    if not _is_over():
        await message.answer("Розыгрыш ещё идёт — победителей выберу после 31.12 20:00 МСК. Статистика: /giveaway")
        return
    rows = await asyncio.to_thread(giveaway_standings, GIVEAWAY_START, GIVEAWAY_END)
    draw = get_giveaway_draw() or {"seed": secrets.token_hex(16), "excluded": [], "verified": []}
    for arg in (command.args or "").split():
        name = arg.lstrip("@").lower()
        found = [r["telegram_id"] for r in rows
                 if (r["username"] or "").lower() == name or r["telegram_id"] == name.removeprefix("id")]
        if not found:
            await message.answer(f"Не нашёл участника {arg}")
            return
        draw["excluded"] += [t for t in found if t not in draw["excluded"]]
    save_giveaway_draw(draw)  # seed фиксируем до проверок: сбой не даст «перекрутить»
    winners, failed = await _pick_winners(bot, rows, draw)
    save_giveaway_draw(draw)
    titles = {365: "ГОД PREMIUM", 90: "3 МЕСЯЦА", 30: "1 МЕСЯЦ"}
    lines = [f"<b>{titles[days]}</b> — {_who(r)} ({_friends_note(r)})\n"
             f"<code>/gift_premium {r['telegram_id']} {days}</code>" for days, r in winners]
    note = (f"\n\n⚠️ У {failed} не удалось проверить подписку, они пропущены. "
            "Повтори команду, прежде чем объявлять итоги." if failed else "")
    await _answer_long(
        message,
        f"{icon('activation')} <b>ПОБЕДИТЕЛИ</b>\n\n" + ("\n\n".join(lines) or "Подходящих участников нет")
        + note + "\n\nПохоже на накрутку? /giveaway_draw @ник — уберу и выберу следующего.",
        parse_mode="HTML",
    )
