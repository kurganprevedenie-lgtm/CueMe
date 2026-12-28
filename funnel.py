"""Путь человека по боту в таблице events — чтобы видеть, где теряются люди.

first_start      — новый человек; meta: direct | ref | giveaway | метка из ссылки ?start=…
paywall_shown    — показан экран оплаты; meta: quota | feature | menu
pay_click        — нажатие к оплате; meta: stars_menu | stars:day… | check
                   (кнопка Tribute — ссылка, о её нажатии Telegram не сообщает)
business_connected / business_disconnected — «Автоматизация чатов»
bot_blocked / bot_unblocked — пишет storage; meta: kicked | send_failed | start
msg_unhandled    — боту написали, а он промолчал; meta: text | photo | …
Тексты сообщений сюда не попадают."""
import asyncio
import logging
import re

import storage


async def track(telegram_id, event_type: str, meta: str = "") -> None:
    """Запись без остановки бота; сбой записи не мешает человеку."""
    try:
        await asyncio.to_thread(storage.record_event, str(telegram_id), event_type, meta[:40])
    except Exception:
        logging.exception("funnel: не удалось записать %s", event_type)


def start_source(payload: str) -> str:
    if not payload:
        return "direct"
    if payload.startswith("ref") and len(payload) > 3:
        return "ref"  # сам код уже есть в referrals
    return payload if re.fullmatch(r"[A-Za-z0-9_-]{1,32}", payload) else "other"
