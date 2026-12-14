"""Повтор запроса к Telegram после 429 (flood control) с коротким retry_after.

Инцидент 2026-12-14: один пользователь пересылал сообщения пачками, бот
отвечал на каждое и упёрся в flood control своего чата — 346 ошибок за
день, из них 40 — «Ответ с CueMe», не показавший результат (падал уже на
отправке кадра прогресса), остальные — необработанные ошибки хендлеров.

429 от Telegram означает, что запрос НЕ выполнен, поэтому повтор не
дублирует сообщение (в отличие от сетевых ошибок, которые UiEmojiFallback
справедливо не повторяет). Ждём столько, сколько просит Telegram, но только
если это недолго: долгое ожидание держит хендлер и копит задачи — тогда
ошибка уходит наружу, как раньше.
"""
import asyncio
import logging

from aiogram.client.session.middlewares.base import BaseRequestMiddleware
from aiogram.exceptions import TelegramRetryAfter

FLOOD_RETRY_MAX_WAIT = 10  # секунд; дольше — не ждём
FLOOD_RETRY_ATTEMPTS = 2


class FloodRetry(BaseRequestMiddleware):
    def __init__(self, sleep=asyncio.sleep):
        self._sleep = sleep

    async def __call__(self, make_request, bot, method):
        for attempt in range(FLOOD_RETRY_ATTEMPTS + 1):
            try:
                return await make_request(bot, method)
            except TelegramRetryAfter as exc:
                if attempt >= FLOOD_RETRY_ATTEMPTS or exc.retry_after > FLOOD_RETRY_MAX_WAIT:
                    raise
                logging.info("Telegram flood control: %s, жду %s с (повтор %d)",
                             type(method).__name__, exc.retry_after, attempt + 1)
                await self._sleep(exc.retry_after)


def install_flood_retry(bot):
    middleware = FloodRetry()
    bot.session.middleware(middleware)
    return middleware
