from __future__ import annotations

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from catering_bot.config import Settings


def create_telegram_bot(settings: Settings) -> Bot:
    session = (
        AiohttpSession(proxy=settings.effective_tg_proxy_url)
        if settings.effective_tg_proxy_url
        else None
    )
    return Bot(settings.tg_bot_token, session=session)
