"""Кнопки/маршруты, безопасные заголовки, откат при отказе Telegram."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage, SendRichMessage
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, InputRichMessage

import main
import ui_emoji as ui


def test_ids_match_real_get_sticker_set_response():
    catalog = json.loads((Path(__file__).parent / "fixtures/ui_emoji_selection.json").read_text(encoding="utf-8"))
    assert set(catalog) == set(ui.ICONS)
    for role, icon in ui.ICONS.items():
        actual = catalog[role]
        assert actual["custom_emoji_id"] == icon.id
        assert actual["emoji"] == icon.emoji
        assert actual["set"] == icon.pack
        assert actual["is_animated"] and not actual["is_video"]
    assert {i.pack for i in ui.ICONS.values()} == {"BirthdayCollection", "NewsEmoji", "RestrictedEmoji", "MadEmoji2"}


def test_main_menu_callbacks_unchanged_and_one_icon_per_button():
    kb = main.main_menu_kb()
    assert [len(row) for row in kb.inline_keyboard] == [1, 1, 1, 1, 2]
    buttons = [b for row in kb.inline_keyboard for b in row]
    assert [b.callback_data for b in buttons] == ["mm:unified", "mm:deep", "mm:date", "watch:menu", "show_premium", "mm:support"]
    assert all(b.icon_custom_emoji_id and "<tg-emoji" not in b.text for b in buttons)
    assert buttons[0].text == "Ответ с CueMe"


def test_plain_fallback_retains_original_button_text_and_actions(monkeypatch):
    monkeypatch.setattr(ui, "UI_CUSTOM_EMOJI", False)
    assert ui.icon("success") == "✅"
    markup = main.main_menu_kb()
    assert markup.inline_keyboard[0][0].text == main.BTN_UNIFIED
    assert markup.inline_keyboard[0][0].icon_custom_emoji_id is None


def test_contact_names_never_decorated(monkeypatch):
    from handlers import profile
    monkeypatch.setattr(profile, "contact_last_message_at", lambda owner: {})
    contacts = [{"id": 7, "display_name": "💬 Ответ с CueMe", "user_telegram_id": "1"}]
    kb = main.unified_contacts_kb(contacts)
    first = kb.inline_keyboard[0][0]
    assert first.text == "💬 Ответ с CueMe" and first.icon_custom_emoji_id is None
    assert first.callback_data == "unified_contact:7"
    assert kb.inline_keyboard[1][0].callback_data == "unified_contact:new"
    assert kb.inline_keyboard[1][0].icon_custom_emoji_id == ui.ICONS["new_dialogue"].id


def test_theme_does_not_mutate_shared_markup():
    original = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Вернуться в меню", callback_data="back_to_menu")]])
    themed = ui.theme_keyboard(original)
    assert original.inline_keyboard[0][0].text == "⬅️ Вернуться в меню"
    assert original.inline_keyboard[0][0].icon_custom_emoji_id is None
    assert themed.inline_keyboard[0][0].text == "Вернуться в меню"


def test_heading_escapes_but_does_not_replace_llm_or_quote_emojis():
    raw = '💐 Идеальное свидание — <Имя>\n\n💬 "Мой ответ" <tg-emoji emoji-id="1">👑</tg-emoji>'
    result = ui.plain_heading(raw, "date")
    assert result.count("<tg-emoji ") == 1
    assert "💬 &quot;Мой ответ&quot;" in result
    assert "&lt;Имя&gt;" in result and "&lt;tg-emoji" in result


def test_transport_fallback_retains_callback_url_and_original_copy():
    method = SendMessage(chat_id=1, text=ui.icon("success") + " Готово", parse_mode="HTML", reply_markup=main.main_menu_kb())
    plain = ui.ordinary_method(method)
    assert plain.text == "✅ Готово"
    assert plain.reply_markup.inline_keyboard[0][0].text == main.BTN_UNIFIED
    assert plain.reply_markup.inline_keyboard[0][0].callback_data == "mm:unified"
    assert method.reply_markup.inline_keyboard[0][0].icon_custom_emoji_id


def test_unsupported_custom_emoji_retries_once_then_uses_plain_ui():
    async def run():
        calls = []
        middleware = ui.UiEmojiFallback()
        method = SendMessage(chat_id=1, text=ui.icon("warning"), parse_mode="HTML")
        async def request(bot, sent):
            calls.append(sent)
            if len(calls) == 1:
                raise TelegramBadRequest(method=sent, message="CUSTOM_EMOJI_NOT_ALLOWED")
            return "ok"
        assert await middleware(request, None, method) == "ok"
        assert len(calls) == 2 and calls[-1].text == "⚠️"
        assert not middleware.available
        await middleware(request, None, method)
        assert calls[-1].text == "⚠️"
    asyncio.run(run())


@pytest.mark.parametrize("error", ["chat not found", "message is not modified"])
def test_unrelated_errors_are_not_masked(error):
    async def run():
        calls = []
        method = SendMessage(chat_id=1, text=ui.icon("success"))
        async def request(bot, sent):
            calls.append(sent)
            raise TelegramBadRequest(method=sent, message=error)
        with pytest.raises(TelegramBadRequest):
            await ui.UiEmojiFallback()(request, None, method)
        assert len(calls) == 1
    asyncio.run(run())


def test_network_error_does_not_duplicate_message():
    async def run():
        calls = []
        method = SendMessage(chat_id=1, text=ui.icon("success"))
        async def request(bot, sent):
            calls.append(sent)
            raise TelegramNetworkError(method=sent, message="timeout")
        with pytest.raises(TelegramNetworkError):
            await ui.UiEmojiFallback()(request, None, method)
        assert len(calls) == 1
    asyncio.run(run())


def test_arbitrary_user_custom_emoji_untouched():
    text = '<tg-emoji emoji-id="111">😎</tg-emoji>'
    method = SendMessage(chat_id=1, text=text)
    assert ui.ordinary_method(method).text == text
    assert ui.decorate(method) == method


def test_silent_stripping_does_not_duplicate_and_disables_custom_ui():
    async def run():
        calls = []
        middleware = ui.UiEmojiFallback()
        method = SendMessage(chat_id=1, text=ui.icon("success"), parse_mode="HTML")
        async def request(bot, sent):
            calls.append(sent)
            return SimpleNamespace(entities=[], caption_entities=None)
        await middleware(request, None, method)
        assert len(calls) == 1 and not middleware.available
        await middleware(request, None, method)
        assert calls[-1].text == "✅"
    asyncio.run(run())


def test_emoji_preview_denies_non_admin(monkeypatch):
    from handlers import service_cmds
    called = []
    monkeypatch.setattr(service_cmds, "_is_admin", lambda uid: False)
    async def send(*args):
        called.append(args)
    import tools.preview_ui_emoji as preview
    monkeypatch.setattr(preview, "send_preview", send)
    asyncio.run(service_cmds.cmd_emoji_preview(SimpleNamespace(from_user=SimpleNamespace(id=999)), object()))
    assert called == []


def test_emoji_preview_from_group_always_goes_to_admin_private_chat(monkeypatch):
    from handlers import service_cmds
    import tools.preview_ui_emoji as preview
    monkeypatch.setattr(service_cmds, "_is_admin", lambda uid: True)
    called = []
    async def send(bot, uid):
        called.append(uid)
    monkeypatch.setattr(preview, "send_preview", send)
    message = SimpleNamespace(from_user=SimpleNamespace(id=123), chat=SimpleNamespace(id=-100))
    asyncio.run(service_cmds.cmd_emoji_preview(message, object()))
    assert called == [123]


def test_long_llm_text_is_split_before_html_escaping():
    async def run():
        calls = []
        class Message:
            async def edit_text(self, text, **kwargs):
                calls.append(("edit", text, kwargs))
            async def answer(self, text, **kwargs):
                calls.append(("answer", text, kwargs))
        content = "💐 Идеальное свидание — <Аня>\n\n" + "&💬<" * 3000
        keyboard = main.main_menu_kb()
        await ui.edit_plain_ui_long(Message(), content, "date", keyboard)
        assert calls[0][0] == "edit" and all(c[0] == "answer" for c in calls[1:])
        assert sum(c[1].count("<tg-emoji ") for c in calls) == 1
        assert all(c[2]["parse_mode"] == "HTML" for c in calls)
        assert calls[-1][2]["reply_markup"] is keyboard
        assert all(c[2]["reply_markup"] is None for c in calls[:-1])
        import html
        for _, text, _ in calls:
            assert len(html.unescape(ui.re.sub(r"<tg-emoji[^>]*>|</tg-emoji>", "", text)).encode("utf-16-le")) <= 4096 * 2
    asyncio.run(run())


def test_rich_message_fallback_keeps_other_formatting():
    rich = f"<p><b>{ui.icon('analysis')} Анализ</b></p><blockquote>💬 Цитата</blockquote>"
    method = SendRichMessage(chat_id=1, rich_message=InputRichMessage(html=rich))
    assert ui.ordinary_method(method) != method
    plain = ui.ordinary_method(method)
    assert plain.rich_message.html == "<p><b>🔬 Анализ</b></p><blockquote>💬 Цитата</blockquote>"
    assert method.rich_message.html == rich


def test_tariff_buttons_keep_payment_payload_and_label(monkeypatch):
    from handlers import subscription
    monkeypatch.setattr(ui, "UI_CUSTOM_EMOJI", False)
    plain = subscription.stars_tariff_kb()
    monkeypatch.setattr(ui, "UI_CUSTOM_EMOJI", True)
    themed = subscription.stars_tariff_kb()
    assert [b.callback_data for row in themed.inline_keyboard for b in row] == [
        b.callback_data for row in plain.inline_keyboard for b in row]
    restored = ui.ordinary_method(SendMessage(chat_id=1, text="Тарифы", reply_markup=themed))
    assert restored.reply_markup.model_dump() == plain.model_dump()


def test_premium_feature_list_uses_matching_custom_icons():
    from handlers import premium_screen
    text = premium_screen._PREMIUM_FEATURES_HTML
    assert text.startswith("<blockquote>") and text.endswith("</blockquote>")
    assert text.count("<tg-emoji ") == 4
    for role in ("reply", "analysis", "date", "deleted"):
        assert ui.ICONS[role].id in text


@pytest.mark.parametrize("prefix,role", [("🎁", "gift"), ("⭐", "stars"), ("💎", "premium")])
def test_premium_expiry_icon_is_not_escaped(monkeypatch, prefix, role):
    from handlers import premium_screen
    async def premium(*args):
        return True
    monkeypatch.setattr(premium_screen, "_is_premium", premium)
    monkeypatch.setattr(premium_screen, "_premium_expiry_line", lambda tid: f"{prefix} Срок <тест> & дата")
    text = asyncio.run(premium_screen._premium_status_text(object(), "1"))
    assert f'{ui.icon(role)} Срок &lt;тест&gt; &amp; дата' in text
    assert "&lt;tg-emoji" not in text


@pytest.mark.parametrize("edit", [False, True])
def test_help_custom_icons_and_commands_preserved(edit):
    from handlers import service_cmds
    calls = []
    class Message:
        async def answer(self, text, **kwargs):
            calls.append(("answer", text, kwargs))
        async def edit_text(self, text, **kwargs):
            calls.append(("edit", text, kwargs))
    asyncio.run(service_cmds._show_help(Message(), edit=edit))
    action, text, kwargs = calls[0]
    assert action == ("edit" if edit else "answer")
    assert kwargs["parse_mode"] == "HTML"
    assert any(
        button.callback_data == "help:documents"
        for row in kwargs["reply_markup"].inline_keyboard
        for button in row
    )
    for role in ("support", "reply", "analysis", "date", "media", "edited", "premium", "gift", "settings", "more"):
        assert ui.icon(role) in text
    for command in ("/reply", "/deep_analysis", "/invite", "/contacts", "/connect", "/progress", "/redeem", "/myref", "/premium", "/rebuild", "/delete", "/start", "/help"):
        assert command in text
    assert "&lt;tg-emoji" not in text


def test_help_documents_links_and_back():
    from unittest.mock import AsyncMock, Mock

    from handlers import service_cmds

    message = Mock(spec=service_cmds.Message)
    message.edit_text = AsyncMock()
    call = Mock(message=message, data="help:documents", answer=AsyncMock())

    asyncio.run(service_cmds.cb_help_documents(call))

    call.answer.assert_awaited_once()
    markup = message.edit_text.await_args.kwargs["reply_markup"]
    agreement, privacy, back = (row[0] for row in markup.inline_keyboard)
    assert agreement.url == "https://telegra.ph/Polzovatelskoe-soglashenie-CueMe-11-27"
    assert privacy.url == "https://telegra.ph/Politika-konfidencialnosti-CueMe-11-27"

    call.data = back.callback_data
    asyncio.run(service_cmds.cb_help_documents(call))

    assert "Помощь" in message.edit_text.await_args.args[0]


def _run_stripped(middleware, chat_id, chat_type):
    """Telegram доставил сообщение, но убрал custom_emoji."""
    from types import SimpleNamespace as NS
    from aiogram.methods import SendMessage

    async def request(bot, method):
        return NS(entities=[], chat=NS(type=chat_type))
    asyncio.run(middleware(request, None, SendMessage(chat_id=chat_id, text=ui.icon("gift"))))


@pytest.mark.parametrize("chat_id,chat_type,still_on", [
    ("@CueMee", "channel", True), (-100123, "channel", True), (1, "private", False),
])
def test_channel_strip_does_not_disable_private_chats(chat_id, chat_type, still_on):
    middleware = ui.UiEmojiFallback()
    _run_stripped(middleware, chat_id, chat_type)
    assert middleware.available is still_on


def test_custom_emoji_retried_after_pause(monkeypatch):
    middleware = ui.UiEmojiFallback()
    _run_stripped(middleware, 1, "private")
    assert not middleware.available
    now = ui.time.monotonic()
    monkeypatch.setattr(ui.time, "monotonic", lambda: now + ui._RETRY_AFTER_SECONDS + 1)
    assert middleware.available


def test_connect_screen_support_button_has_icon():
    from handlers import start_menu
    support = start_menu.business_connect_kb().inline_keyboard[-1][0]
    assert support.text == "Поддержка" and support.icon_custom_emoji_id


def test_glyph_ids_match_sticker_set_response():
    catalog = json.loads((Path(__file__).parent / "fixtures/ui_emoji_glyphs.json").read_text(encoding="utf-8"))
    for glyph, actual in catalog.items():
        assert ui.GLYPHS[glyph] == actual["custom_emoji_id"] and actual["is_animated"]
    assert set(ui.GLYPHS.values()) <= {a["custom_emoji_id"] for a in catalog.values()} | set(ui._IDS)


def test_decorate_html_skips_quotes_code_and_mid_sentence():
    source = ("👀 <b>Пример</b>\n<blockquote>👀 чужое</blockquote>\n<code>🔥 ответ</code>\n"
              "<b>📈 Динамика</b>\nпридёт 🔥 завтра\nнажми «👀 Показать»\nГотово ✅")
    out = ui._decorate_html(source)
    assert out.count("<tg-emoji") == 4
    assert "<blockquote>👀 чужое</blockquote>" in out and "<code>🔥 ответ</code>" in out
    assert "придёт 🔥 завтра" in out
    import re
    assert re.sub(r"</?tg-emoji[^>]*>", "", out) == source
    assert ui._decorate_html(ui.icon("gift") + " x") == ui.icon("gift") + " x"


def test_decorate_plain_text_uses_utf16_entities_and_keeps_existing():
    from aiogram.types import MessageEntity
    text = "🗑 Удалено\n\n👤 Автор: Аня\n\n👀 привет\n\n⚠️ Конец"
    quote = MessageEntity(type="blockquote", offset=ui._u16(text[:text.index("👀")]), length=9)
    method = SendMessage(chat_id=1, text=text, entities=[quote])
    out = ui.decorate(method)
    assert out.text == text and out.entities[0] == quote and method.entities == [quote]
    raw = text.encode("utf-16-le")
    covered = [raw[e.offset * 2:(e.offset + e.length) * 2].decode("utf-16-le") for e in out.entities[1:]]
    assert covered == ["🗑", "👤", "⚠️"]


def test_decorate_buttons_but_not_contacts_channels_or_business():
    kb = InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="👀 Показать", callback_data="delrev:1"),
        InlineKeyboardButton(text="👀 Аня", callback_data="reply:7"),
        InlineKeyboardButton(text="🎁 УЧАСТВОВАТЬ", url="https://t.me/x", style="success")]])
    a, b, c = ui.decorate(SendMessage(chat_id=1, text="x", reply_markup=kb)).reply_markup.inline_keyboard[0]
    assert a.text == "Показать" and a.icon_custom_emoji_id == ui.GLYPHS["👀"] and a.callback_data == "delrev:1"
    assert b.text == "👀 Аня" and not b.icon_custom_emoji_id
    assert c.style == "success" and c.url == "https://t.me/x" and c.icon_custom_emoji_id
    assert kb.inline_keyboard[0][0].text == "👀 Показать"
    for extra in ({"chat_id": "@CueMee"}, {"chat_id": 1, "business_connection_id": "b"}):
        method = SendMessage(text="👀 x", reply_markup=kb, **extra)
        assert ui.decorate(method) is method


def test_rejected_decoration_sends_original_text_and_foreign_error_does_not_pause():
    async def run(fail_times):
        calls, middleware = [], ui.UiEmojiFallback()
        method = SendMessage(chat_id=1, text="👀 Привет")
        async def request(bot, sent):
            calls.append(sent)
            if len(calls) <= fail_times:
                raise TelegramBadRequest(method=sent, message="not enough rights")
            return "ok"
        try:
            await middleware(request, None, method)
        except TelegramBadRequest:
            pass
        return calls, middleware.available
    calls, available = asyncio.run(run(1))
    assert calls[0].entities and calls[1] == method_plain("👀 Привет") and not available
    calls, available = asyncio.run(run(2))
    assert len(calls) == 2 and available


def method_plain(text):
    return SendMessage(chat_id=1, text=text)
