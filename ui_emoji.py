"""Оформление только интерфейса: проверенные ID, без сетевых запросов меню.

Наборы получены getStickerSet 2026-11-05, превью просмотрены вручную.
Исходный текст кнопок/FSM и текст пользовательских переписок не заменяем.
"""
from dataclasses import dataclass
import html
import logging
import re
import time

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardMarkup, MessageEntity

from config import APP_NAME, UI_CUSTOM_EMOJI


@dataclass(frozen=True)
class Emoji:
    id: str
    emoji: str
    fallback: str
    pack: str
    animated: bool = True


ICONS = {
    "reply": Emoji("5443038326535759644", "💬", "💬", "NewsEmoji"),
    "analysis": Emoji("5379679518740978720", "🔬", "🔬", "RestrictedEmoji"),
    "date": Emoji("5192959294470895031", "💐", "💐", "BirthdayCollection"),
    "new_dialogue": Emoji("5397916757333654639", "➕", "➕", "NewsEmoji"),
    "profile": Emoji("5373012449597335010", "👤", "👤", "RestrictedEmoji"),
    "friends": Emoji("5372926953978341366", "👥", "👥", "RestrictedEmoji"),
    "premium": Emoji("5217822164362739968", "👑", "👑", "NewsEmoji"),
    "gift": Emoji("5449800250032143374", "🎁", "🎁", "BirthdayCollection"),
    "activation": Emoji("5193018401810822951", "🎉", "🎉", "BirthdayCollection"),
    "settings": Emoji("5341715473882955310", "⚙️", "⚙️", "NewsEmoji"),
    "support": Emoji("5452069934089641166", "❓", "🆘", "NewsEmoji"),
    "home": Emoji("5416041192905265756", "🏠", "⬅️", "NewsEmoji"),
    "success": Emoji("5206607081334906820", "✔️", "✅", "NewsEmoji"),
    "waiting": Emoji("5451732530048802485", "⏳", "⏳", "RestrictedEmoji"),
    "warning": Emoji("5447644880824181073", "⚠️", "⚠️", "NewsEmoji"),
    "refresh": Emoji("5264727218734524899", "🔄", "🔄", "RestrictedEmoji"),
    "deleted": Emoji("5445267414562389170", "🗑", "🗑", "NewsEmoji"),
    "stars": Emoji("5438496463044752972", "⭐️", "⭐", "NewsEmoji"),
    "locked": Emoji("5296369303661067030", "🔒", "🔒", "NewsEmoji"),
    "welcome": Emoji("5472055112702629499", "👋", "👋", "RestrictedEmoji"),
    "warmth": Emoji("5213447602732813642", "💞", "💞", "MadEmoji2"),
    "media": Emoji("5305265301917549162", "📎", "💾", "NewsEmoji"),
    "edited": Emoji("5395444784611480792", "✏️", "✏️", "NewsEmoji"),
    "more": Emoji("5334544901428229844", "ℹ️", "🎬", "NewsEmoji"),
    "question": Emoji("5436113877181941026", "❓", "❓", "NewsEmoji"),
}

# Обычный символ → анимированный из тех же наборов: ставит decorate() во всех
# исходящих сообщениях. В комментарии — чем рисуется, если точного нет в наборах.
# Без анимации остались: 🎲 👩 👨 🙋 📸 ⬜ ⬅️ ⚖️ ⏸️ и номера шагов.
GLYPHS = {
    "👀": "5210956306952758910",
    "✨": "5325547803936572038",
    "⚡": "5456140674028019486",
    "⛔": "5260293700088511294",
    "❓": "5436113877181941026",
    "💭": "5467538555158943525",
    "📊": "5231200819986047254",
    "📈": "5244837092042750681",
    "❌": "5210952531676504517",
    "🔥": "5424972470023104089",
    "🔍": "5231012545799666522",
    "🔗": "5271604874419647061",
    "💎": "5427168083074628963",
    "✉": "5253742260054409879",
    "💡": "5422439311196834318",
    "🙂": "5371073319107827779",
    "😏": "5370976574969486150",
    "👉": "5471978009449731768",
    "👆": "5469718869536940860",
    "👇": "5470177992950946662",
    "✍": "5470060791883374114",
    "🤷": "5395517004486551976",
    "💫": "5469741319330996757",
    "🚀": "5445284980978621387",
    "📱": "5407025283456835913",
    "📺": "5373330964372004748",
    "🧭": "5433825729060018456",
    "📨": "5406631276042002796",
    "📬": "5350421256627838238",
    "📂": "5431721976769027887",
    "💘": "5452140079495518256",
    "🎯": "5350460637182993292",
    "📅": "5413879192267805083",  # 🗓
    "📢": "5424818078833715060",  # 📣
    "📄": "5334882760735598374",  # 📝
    "🧩": "5237799019329105246",  # 🧠
    "🔓": "5330115548900501467",  # 🔑
    "🕒": "5413704112220949842",  # ⏰
    "⏱": "5413704112220949842",  # ⏰
    "📋": "5271604874419647061",  # 🔗
    **{ICONS[role].fallback.replace("\ufe0f", ""): ICONS[role].id for role in (
        "reply", "analysis", "date", "new_dialogue", "profile", "friends", "premium",
        "gift", "activation", "settings", "support", "success", "waiting", "warning",
        "refresh", "deleted", "stars", "locked", "welcome", "warmth", "media", "edited")},
}


def icon(role: str) -> str:
    item = ICONS[role]
    return (f'<tg-emoji emoji-id="{item.id}">{item.emoji}</tg-emoji>'
            if UI_CUSTOM_EMOJI else item.fallback)


def plain_heading(text: str, role: str) -> str:
    """Только явно выбранный UI-заголовок; остальное экранируем, не заменяем."""
    _, separator, tail = text.partition(" ")
    return f"{icon(role)} {html.escape(tail)}" if separator else html.escape(text)


async def edit_plain_ui_long(message, text: str, role: str, reply_markup=None):
    """Сначала режем обычный текст, затем экранируем HTML каждого куска.

    Не разрываем &amp;/tg-emoji и не меняем эмодзи в теле LLM-ответа.
    Клавиатура, как у _edit_or_answer_long, только у последнего куска.
    """
    chunks = []
    while text:
        encoded = text.encode("utf-16-le")
        chunk = encoded[:4000 * 2].decode("utf-16-le", errors="ignore")
        if len(chunk) < len(text):
            cut = max(chunk.rfind("\n\n"), chunk.rfind("\n"))
            if cut > 0:
                chunk = chunk[:cut]
        chunks.append(chunk)
        text = text[len(chunk):].lstrip()
    for i, chunk in enumerate(chunks):
        formatted = plain_heading(chunk, role) if i == 0 else html.escape(chunk)
        send = message.edit_text if i == 0 else message.answer
        await send(formatted, parse_mode="HTML", reply_markup=reply_markup if i == len(chunks) - 1 else None)


# Только статические UI-подписи. Не используем для имён контактов/LLM-текста.
_BUTTON_ROLES = {
    f"💬 Ответ с {APP_NAME}": "reply", "🔬 Анализ собеседника": "analysis",
    "💐 Идеальное свидание": "date", "👑 Подписка": "premium",
    "🗑 Удалённые сообщения": "deleted", "🆘 Помощь": "support",
    "🆘 Написать в поддержку": "support", "🆘 Поддержка": "support", "👥 Реферальная система": "friends",
    "➕ Другой человек": "new_dialogue", "👥 Ответ для другого собеседника": "friends",
    "🔄 Другие варианты": "refresh", "🔄 Попробовать ещё раз": "refresh",
    "🔄 Обновить анализ": "refresh", "🔄 Другая идея": "refresh",
    "👑 Разблокировать полный анализ": "premium", "👑 Разблокировать подарки": "premium",
    "⬅️ Вернуться в меню": "home", "👑 Оформить Premium": "premium",
    "💎 Оформить подписку": "premium", "⭐ Оплатить Stars": "stars",
    "✅ Я оплатил(а) — проверить": "success", "🎯 Живой коучинг": "reply",
    "🎲 Готовые фразы для начала": "new_dialogue",
}


def theme_keyboard(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    """Копия, без мутации общих кнопок. callback_data, URL и оплата неизменны.

    Кнопки выбора контакта специально исключены: их текст — пользовательские данные.
    Reply-клавиатуры намеренно не принимаются: их text — часть маршрутизации.
    Стрелки «Назад» остаются обычными: среди четырёх наборов нет левой стрелки.
    """
    if not UI_CUSTOM_EMOJI:
        return markup
    result = markup.model_copy(deep=True)
    for row in result.inline_keyboard:
        for button in row:
            cb = button.callback_data or ""
            if cb.startswith(_CONTACT_CALLBACKS):
                continue
            if cb.startswith("unified_contact:") and cb != "unified_contact:new":
                continue
            role = _BUTTON_ROLES.get(button.text)
            if cb.startswith("stars_buy:") and button.text.startswith("⭐ "):
                role = "stars"
            if cb.startswith("watch:toggle:") and button.text.startswith("✅ "):
                role = "success"
            if cb == "watch:locked" and button.text.startswith("🔒 "):
                role = "locked"
            if role:
                button.icon_custom_emoji_id = ICONS[role].id
                button.text = button.text.split(" ", 1)[1]
    return result


_IDS = {item.id: item for item in ICONS.values()}
_ALL_IDS = set(_IDS) | set(GLYPHS.values())
_GLYPH_RE = re.compile("(" + "|".join(map(re.escape, GLYPHS)) + ")(?!\u200d)\ufe0f?")
_TAG_RE = re.compile(r"(<[^>]+>)")
# Внутри них — цитаты собеседников, готовые ответы и уже анимированные значки.
_SKIP_TAGS = {"blockquote", "code", "pre", "a", "tg-emoji"}
_SKIP_ENTITIES = {"blockquote", "expandable_blockquote", "code", "pre", "text_link", "custom_emoji"}
# Кнопки с именами контактов: их текст — данные пользователя.
_CONTACT_CALLBACKS = ("deepan:", "idealdate:", "mystyle:", "reply:", "setup:", "del:")


def _glyph_matches(text: str) -> list[re.Match]:
    """Служебные значки: в начале или конце строки и в названиях кнопок «👀 …».
    Эмодзи посреди фразы (обычно это живой текст) не трогаем."""
    found = []
    for m in _GLYPH_RE.finditer(text):
        before, after = text[:m.start()].rstrip(" "), text[m.end():].lstrip(" ")
        if not before or before[-1] in "\n«" or not after or after[0] == "\n":
            found.append(m)
    return found


def _decorate_html(source: str) -> str:
    parts, skip, plain, spans = _TAG_RE.split(source), [], "", []
    for i, part in enumerate(parts):
        if i % 2:
            name = re.match(r"</?\s*([\w-]+)", part)
            if name and name[1].lower() in _SKIP_TAGS:
                if part.startswith("</"):
                    if skip:
                        skip.pop()
                else:
                    skip.append(name[1])
            elif name and name[1].lower() in {"br", "p", "h1", "h2", "h3", "h4", "li", "div", "summary"}:
                plain += "\n"  # rich HTML: блок начинается с новой строки
        else:
            spans.append((i, len(plain), bool(skip)))
            plain += part
    matches = _glyph_matches(plain)
    for i, start, skipped in spans:
        if skipped:
            continue
        part, out, pos = parts[i], "", 0
        for m in matches:
            a, b = m.start() - start, m.end() - start
            if 0 <= a and b <= len(part):
                out += part[pos:a] + f'<tg-emoji emoji-id="{GLYPHS[m[1]]}">{m[0]}</tg-emoji>'
                pos = b
        parts[i] = out + part[pos:]
    return "".join(parts)


def _u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _decorate_entities(text: str, entities) -> list[MessageEntity]:
    entities = list(entities or [])
    busy = [(e.offset, e.offset + e.length) for e in entities if e.type in _SKIP_ENTITIES]
    added = []
    for m in _glyph_matches(text):
        offset, length = _u16(text[:m.start()]), _u16(m[0])
        if not any(a < offset + length and offset < b for a, b in busy):
            added.append(MessageEntity(type="custom_emoji", offset=offset, length=length,
                                       custom_emoji_id=GLYPHS[m[1]]))
    return entities + added


def _decorate_keyboard(markup: InlineKeyboardMarkup) -> InlineKeyboardMarkup:
    rows = []
    for row in markup.inline_keyboard:
        new_row = []
        for button in row:
            cb = button.callback_data or ""
            contact = cb.startswith(_CONTACT_CALLBACKS) or (
                cb.startswith("unified_contact:") and cb != "unified_contact:new")
            m = None if contact or button.icon_custom_emoji_id else _GLYPH_RE.match(button.text)
            label = button.text[m.end():].strip() if m else ""
            new_row.append(button.model_copy(update={
                "icon_custom_emoji_id": GLYPHS[m[1]], "text": label}) if label else button)
        rows.append(new_row)
    return markup.model_copy(update={"inline_keyboard": rows})


def _decorate_body(obj, field: str, entities_field: str) -> dict:
    text = getattr(obj, field, None)
    if not isinstance(text, str) or not text:
        return {}
    mode = getattr(obj, "parse_mode", None)
    entities = getattr(obj, entities_field, None)
    if isinstance(mode, str) and not entities:
        return {field: _decorate_html(text)} if mode.lower() == "html" else {}
    decorated = _decorate_entities(text, entities)
    return {entities_field: decorated} if len(decorated) > len(entities or []) else {}


def decorate(method):
    """Анимированные значки в тексте, подписи и на кнопках исходящего сообщения.
    Не трогаем каналы (там ботам нельзя) и сообщения от имени пользователя
    (business_connection_id). Исходный method не меняем — он нужен для отката."""
    if (not UI_CUSTOM_EMOJI or _is_channel(method)
            or getattr(method, "business_connection_id", None)):
        return method
    update = {}
    if hasattr(method, "entities"):
        update |= _decorate_body(method, "text", "entities")
    if hasattr(method, "caption_entities"):
        update |= _decorate_body(method, "caption", "caption_entities")
    media = getattr(method, "media", None)
    if hasattr(media, "caption_entities") and (body := _decorate_body(media, "caption", "caption_entities")):
        update["media"] = media.model_copy(update=body)
    rich = getattr(method, "rich_message", None)
    if rich is not None and isinstance(getattr(rich, "html", None), str):
        update["rich_message"] = rich.model_copy(update={"html": _decorate_html(rich.html)})
    markup = getattr(method, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        update["reply_markup"] = _decorate_keyboard(markup)
    return method.model_copy(update=update) if update else method


def _sent_custom_text(method) -> bool:
    """В тексте или подписи есть наши анимированные значки."""
    for field in ("text", "caption"):
        if any(i in _ALL_IDS for i in re.findall(r'emoji-id="(\d+)"', getattr(method, field, None) or "")):
            return True
    return any(e.custom_emoji_id in _ALL_IDS for field in ("entities", "caption_entities")
               for e in getattr(method, field, None) or [])


def ordinary_method(method):
    """Откат только оформленных нами полей; сущности цитат/LLM не меняются."""
    # Только поверхностная копия: deep=True копирует и привязанный бот/сессию
    # (asyncio.Future внутри) и падает "cannot pickle '_asyncio.Future'" — после
    # первого отказа custom_emoji это ломало все экраны с иконками, включая /start.
    # Всё, что меняем ниже, пересоздаём через model_copy(update=...), оригинал не трогаем.
    result = method.model_copy()
    for field in ("text", "caption"):
        text = getattr(result, field, None)
        if isinstance(text, str):
            for item in ICONS.values():
                text = re.sub(r'<tg-emoji emoji-id="' + item.id + r'">.*?</tg-emoji>',
                              lambda _: item.fallback, text, flags=re.DOTALL)
            setattr(result, field, text)
    rich = getattr(result, "rich_message", None)
    if rich is not None and isinstance(getattr(rich, "html", None), str):
        rich_html = rich.html
        for item in ICONS.values():
            rich_html = re.sub(r'<tg-emoji emoji-id="' + item.id + r'">.*?</tg-emoji>',
                               lambda _: item.fallback, rich_html, flags=re.DOTALL)
        result.rich_message = rich.model_copy(update={"html": rich_html})
    media = getattr(result, "media", None)
    if media is not None and isinstance(getattr(media, "caption", None), str):
        caption = media.caption
        for item in ICONS.values():
            caption = re.sub(r'<tg-emoji emoji-id="' + item.id + r'">.*?</tg-emoji>',
                             lambda _: item.fallback, caption, flags=re.DOTALL)
        result.media = media.model_copy(update={"caption": caption})
    markup = getattr(result, "reply_markup", None)
    if isinstance(markup, InlineKeyboardMarkup):
        rows = []
        for row in markup.inline_keyboard:
            new_row = []
            for button in row:
                item = _IDS.get(button.icon_custom_emoji_id)
                if item:
                    button = button.model_copy(update={
                        "icon_custom_emoji_id": None,
                        "text": f"{item.fallback} {button.text}",
                    })
                new_row.append(button)
            rows.append(new_row)
        result.reply_markup = markup.model_copy(update={"inline_keyboard": rows})
    return result


_RETRY_AFTER_SECONDS = 10 * 60


def _is_channel(method, result=None) -> bool:
    """В каналах Telegram не даёт ботам анимированные эмодзи даже при Premium у
    владельца — такой отказ ничего не говорит о личных чатах."""
    chat = getattr(result, "chat", None)
    return (getattr(chat, "type", None) == "channel"
            or str(getattr(method, "chat_id", "")).startswith("@"))


class UiEmojiFallback(BaseRequestMiddleware):
    """При отказе Telegram один повтор обычными эмодзи, далее — обычный UI
    на _RETRY_AFTER_SECONDS, потом пробуем снова (Premium владельца мог вернуться).
    Отказ в канале оформление в личных чатах не выключает.

    Сетевые ошибки/429 не повторяем: нельзя продублировать доставленное сообщение.
    """
    def __init__(self):
        self._off_until = 0.0

    @property
    def available(self) -> bool:
        return UI_CUSTOM_EMOJI and time.monotonic() >= self._off_until

    def _pause(self) -> None:
        self._off_until = time.monotonic() + _RETRY_AFTER_SECONDS

    async def __call__(self, make_request, bot, method):
        decorated = decorate(method)
        plain = ordinary_method(method)
        if decorated == plain:
            return await make_request(bot, method)
        if not self.available:
            return await make_request(bot, plain)
        try:
            result = await make_request(bot, decorated)
        except TelegramBadRequest as exc:
            error = exc.message.lower()
            if not any(part in error for part in ("emoji", "premium", "button_icon", "not enough rights")):
                raise
            # Если и обычный вид отклонён, дело не в наших значках — ошибка уйдёт наружу.
            result = await make_request(bot, plain)
            logging.warning("UI: Telegram отклонил кастомные эмодзи; использую обычные")
            if not _is_channel(method, result):
                self._pause()
            return result
        # Некоторые версии API молча убирают custom_emoji. Уже доставленное
        # сообщение не повторяем, следующие экраны показываем обычными.
        if _sent_custom_text(decorated) and hasattr(result, "entities"):
            returned = list(result.entities or []) + list(getattr(result, "caption_entities", None) or [])
            if not any(e.type == "custom_emoji" and e.custom_emoji_id in _ALL_IDS for e in returned) \
                    and not _is_channel(method, result):
                self._pause()
                logging.warning("UI: Telegram не сохранил custom_emoji; следующие экраны — обычными")
        return result


def install_ui_emoji(bot):
    middleware = UiEmojiFallback()
    bot.session.middleware(middleware)
    return middleware
