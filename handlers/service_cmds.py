"""/rebuild, /progress, /help.

Вынесено из main.py без изменения логики (строки 9970–10120 исходного файла).
Порядок регистрации хендлеров задаёт main.py порядком импорта модулей —
этот модуль нельзя импортировать раньше предыдущих (см. tests/test_handler_registry.py)."""
import html
import logging
from ui_emoji import icon
from aiogram import Bot, F
from aiogram.filters import Command
from aiogram.types import CallbackQuery, LinkPreviewOptions, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder
from config import (
    FIRST_BUILD_THRESHOLD,
    PROMO_CHANNEL_USERNAME,
    PROMO_CHANNEL_REPLY_BONUS,
    PROMO_CHANNEL_ANALYSIS_BONUS,
    PROMO_CHANNEL_DATE_BONUS,
    BACKGROUND_REBUILD_THRESHOLD,
    ON_DEMAND_REBUILD_THRESHOLD,
    REFERRAL_REPLY_BONUS,
    REFERRAL_ANALYSIS_BONUS,
    REFERRAL_DATE_BONUS,
    REFERRAL_PAID_REWARD_DAYS,
)
from llm import RateLimitError, build_overall_style
from storage import (
    count_biz_messages_for_contact,
    count_imported_messages,
    get_all_per_contact_style_cards,
    get_my_style_last_rebuild_count,
    get_my_style_per_contact,
    list_contacts,
    save_style_card,
)
from app_state import _contact_name, _is_admin, dp
from handlers.subscription import _require_premium
from handlers.cards import _rebuild_contact
from handlers.start_menu import help_kb, support_kb


# ── /rebuild — принудительная пересборка всех карточек ───────────────────────

@dp.message(Command("rebuild"))
async def cmd_rebuild(message: Message, bot: Bot) -> None:
    telegram_id = str(message.from_user.id)
    if not await _require_premium(bot, message, telegram_id):
        return
    contacts = list_contacts(telegram_id)
    if not contacts:
        await message.answer("Нет контактов для пересборки.")
        return

    n = len(contacts)
    names = [_contact_name(c) for c in contacts]

    def _progress(done: int, current: str = "", mark: str = "⏳") -> str:
        lines = [f"Пересборка {done}/{n}\n"]
        for i, nm in enumerate(names):
            if i < done:
                lines.append(f"✅ {nm}")
            elif nm == current:
                lines.append(f"{mark} {nm} — обрабатываю...")
            else:
                lines.append(f"⬜ {nm}")
        return "\n".join(lines)

    status = await message.answer(_progress(0, names[0]))

    rebuilt = 0
    for i, c in enumerate(contacts):
        try:
            await status.edit_text(_progress(rebuilt, names[i]))
            ok = await _rebuild_contact(telegram_id, c["id"])
            if ok:
                rebuilt += 1
        except RateLimitError as e:
            await status.edit_text(_progress(rebuilt) + f"\n\n⛔ Дальше упёрлись в лимит.\n{e}")
            return
        except Exception:
            logging.exception("rebuild failed for contact_id=%s", c["id"])

    await status.edit_text(_progress(rebuilt))

    per_contact = get_all_per_contact_style_cards(telegram_id)
    if not per_contact:
        await message.answer(
            f"Пересобрано: {rebuilt}/{n}. "
            "Пока нет данных для общего портрета (нужны сообщения в обе стороны)."
        )
        return

    try:
        await message.answer("Собираю общий портрет...")
        overall = await build_overall_style(per_contact)
        save_style_card(telegram_id, overall)
        await message.answer(f"✅ Готово. Пересобрано: {rebuilt}/{n}. Общий портрет обновлён.")
    except RateLimitError as e:
        await message.answer(
            f"Контакты пересобраны ({rebuilt}/{n}), но общий портрет не успел — {e}"
        )


# ── /progress — прогресс накопления по каждому реальному контакту ────────────

def _progress_line(name: str, done: int, threshold: int, is_first: bool) -> str:
    done = min(done, threshold)
    suffix = ("почти готово" if done >= threshold * 0.7 else "готовится") if is_first \
        else "до обновления"
    return f"▪️ <b>{html.escape(name)}</b> — {done}/{threshold} · {suffix}"


@dp.message(Command("progress"))
async def cmd_progress(message: Message) -> None:
    telegram_id = str(message.from_user.id)
    contacts = list_contacts(telegram_id)
    if not contacts:
        await message.answer(
            "Пока нет реальных контактов для отслеживания прогресса — подключи "
            "Автоматизацию чатов (/connect) или загрузи JSON-экспорт."
        )
        return

    lines = ["📊 <b>Прогресс по разбору стиля:</b>\n"]
    for c in contacts:
        name = _contact_name(c)
        total = count_biz_messages_for_contact(telegram_id, c["id"])
        is_first = get_my_style_per_contact(c["id"]) is None
        if is_first:
            done = total + count_imported_messages(c["id"])
            lines.append(_progress_line(name, done, FIRST_BUILD_THRESHOLD, is_first=True))
        else:
            last = get_my_style_last_rebuild_count(c["id"])
            done = max(total - last, 0)
            # Было: REBUILD_THRESHOLD (50, общий с фоном). Для пользователя карточка
            # обновляется при обращении после ON_DEMAND_REBUILD_THRESHOLD новых.
            threshold = ON_DEMAND_REBUILD_THRESHOLD or BACKGROUND_REBUILD_THRESHOLD
            lines.append(_progress_line(name, done, threshold, is_first=False))

    await message.answer("\n".join(lines), parse_mode="HTML")


# ── /help ────────────────────────────────────────────────────────────────────

async def _show_help(message: Message, edit: bool = False) -> None:
    """edit=True (из главного меню, BTN_SUPPORT/mm:support) — редактирует ТО
    ЖЕ сообщение (как «Подписка»), с «⬅️ Назад» в меню (help_kb). edit=False
    (/help, BTN_HELP по тексту со старой клавиатуры) — новое сообщение, без
    Назад в главное меню."""
    text = (
        f"{icon('support')} Помощь\n\n"
        f"Вот что я умею. На главном экране — кнопка «{icon('reply')} Ответ с CueMe» плюс "
        f"«{icon('analysis')} Анализ собеседника», «{icon('date')} Идеальное свидание» и «{icon('premium')} Подписка»:\n\n"
        f"{icon('reply')} Ответ с CueMe — перешли сообщение или вставь текст: если контакт "
        "уже есть — несколько вариантов ответа (Флирт/Дружески/Уверенно и "
        "т.п.); если нет — заведём новый диалог (живой коучинг с нуля)\n"
        "/reply — ответить на его сообщение\n\n"
        f"<b>{icon('analysis')} Анализ собеседника</b> (кнопка в меню)\n"
        "/deep_analysis — совместимость, как писать этому человеку, стиль и "
        "флаги, готовое сообщение\n\n"
        f"<b>{icon('date')} Идеальное свидание</b> (кнопка в меню) — идея свидания и подарков под человека\n\n"
        f"<b>{icon('media')} Исчезающие медиа</b> (Premium) — чтобы сохранить исчезающее фото/видео/"
        "кружок/голосовое, ответь на него — бот пришлёт копию сюда\n\n"
        f"<b>{icon('edited')} Изменённые сообщения</b> (Premium) — если собеседник исправил "
        "сообщение, пришлю, что было и что стало\n\n"
        f"<b>{icon('premium')} Подписка</b> (кнопка в меню) — статус подписки + "
        f"{icon('gift')} Пригласить друга (/invite) — получить свой код, за друга по коду дадим "
        f"+{REFERRAL_REPLY_BONUS} «Ответить за меня», +{REFERRAL_ANALYSIS_BONUS} "
        f"«Анализ собеседника», +{REFERRAL_DATE_BONUS} «Идеальное свидание», а когда друг "
        f"оформит Premium — тебе {REFERRAL_PAID_REWARD_DAYS} дней Premium\n\n"
        f"<b>{icon('settings')} Аккаунт</b>\n"
        "/me — моя карточка стиля общения\n"
        "/contacts — список загруженных чатов\n"
        "/connect — как подключить Автоматизацию чатов (живой поток переписки)\n"
        "/progress — сколько накопилось до разбора/следующего обновления\n"
        "/redeem — ввести код друга\n"
        "/myref — сколько друзей привёл и активна ли награда\n"
        "/premium — статус подписки\n"
        "/rebuild — принудительно пересобрать все карточки заново\n"
        "/delete — удалить свои данные\n\n"
        f"<b>{icon('more')} Остальное</b>\n"
        "/start — начало работы\n"
        "/help — это сообщение\n\n"
        f"{icon('gift')} Подпишись на {PROMO_CHANNEL_USERNAME} — бесплатно откроешь "
        f"{PROMO_CHANNEL_REPLY_BONUS} ответов, {PROMO_CHANNEL_ANALYSIS_BONUS} анализа и "
        f"{PROMO_CHANNEL_DATE_BONUS} идеи свидания; дальше — по подписке. Статус — /premium."
    )
    if edit:
        await message.edit_text(text, parse_mode="HTML", reply_markup=help_kb())
    else:
        await message.answer(text, parse_mode="HTML", reply_markup=support_kb())


@dp.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await _show_help(message)


@dp.callback_query(F.data.in_(("help:documents", "help:back")))
async def cb_help_documents(call: CallbackQuery) -> None:
    await call.answer()
    if not isinstance(call.message, Message):
        return
    if call.data == "help:back":
        await _show_help(call.message, edit=True)
        return

    builder = InlineKeyboardBuilder()
    builder.button(
        text="Пользовательское соглашение",
        url="https://telegra.ph/Polzovatelskoe-soglashenie-CueMe-11-27",
    )
    builder.button(
        text="Политика конфиденциальности",
        url="https://telegra.ph/Politika-konfidencialnosti-CueMe-11-27",
    )
    builder.button(text="⬅️ Назад", callback_data="help:back")
    builder.adjust(1)
    await call.message.edit_text("📄 Документы CueMe", reply_markup=builder.as_markup())


@dp.message(Command("emoji_preview"))
async def cmd_emoji_preview(message: Message, bot: Bot) -> None:
    if not _is_admin(message.from_user.id):
        return
    # Даже вызов из админской группы отправляет предпросмотр только в личку.
    from tools.preview_ui_emoji import send_preview
    await send_preview(bot, message.from_user.id)


# ── /giveaway_post — готовый пост новогоднего розыгрыша (только админу) ──────
# Пост уходит админу в личку, в канал он пересылает его сам: так сохраняются
# анимированные эмодзи. Билет = новый друг по реф-ссылке (таблица referrals).
# Условие «купи подписку» намеренно не ставим: платный вход — уже лотерея.

def giveaway_post_html(bot_username: str) -> str:
    bot_link = f'<a href="https://t.me/{bot_username}">бота CueMe</a>'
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
        f"<b>2.</b> Открой {bot_link} и отправь /invite\n"
        "<b>3.</b> Скинь свою ссылку друзьям"
        "</blockquote>\n\n"
        f"{icon('friends')} <b>1 ДРУГ = 1 БИЛЕТ</b>\n"
        "Позвал десятерых — десять шансов. <b>ЛИМИТА НЕТ!</b>\n\n"
        f"{icon('reply')} <b>ПОДАРОК СРАЗУ, БЕЗ РОЗЫГРЫША</b>\n"
        "<blockquote>"
        f"<b>+{REFERRAL_REPLY_BONUS} ОТВЕТОВ</b> за каждого друга\n"
        f"<b>+{REFERRAL_PAID_REWARD_DAYS} ДНЕЙ PREMIUM</b>, если друг оформит подписку"
        "</blockquote>\n\n"
        f"{icon('waiting')} <b>ДО 31 ДЕКАБРЯ, 20:00 МСК</b>\n"
        "Победителей объявим в этот же вечер здесь, в канале\n\n"
        "<blockquote expandable><b>ПРАВИЛА</b>\n"
        "Считаем друзей, которые впервые запустили бота по твоей ссылке после выхода "
        "этого поста. Фейковые аккаунты не считаются. На момент итогов нужно быть "
        "подписанным на канал. Один человек — один приз, его можно передать другу. "
        "Покупать ничего не нужно.</blockquote>"
    )


@dp.message(Command("giveaway_post"))
async def cmd_giveaway_post(message: Message, bot: Bot) -> None:
    if not _is_admin(message.from_user.id):
        return
    me = await bot.get_me()
    await bot.send_message(
        message.from_user.id, giveaway_post_html(me.username), parse_mode="HTML",
        link_preview_options=LinkPreviewOptions(is_disabled=True),
    )
