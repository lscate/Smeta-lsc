"""Entry point: build the services, wire the dispatcher, start polling.

The dialog itself lives in `catering_bot.app.conversation`; Telegram specifics live in
`catering_bot.app.handlers`. This module only assembles them.
"""

from __future__ import annotations

import asyncio
import logging
import threading

from aiogram import Dispatcher

from catering_bot.admin import start as start_admin
from catering_bot.app.conversation import Conversation, Services
from catering_bot.app.handlers import TelegramAdapter
from catering_bot.app.middleware import ChatLockMiddleware
from catering_bot.config import Settings, get_settings
from catering_bot.telegram_client import create_telegram_bot

logger = logging.getLogger(__name__)


def build_dispatcher(settings: Settings) -> Dispatcher:
    conversation = Conversation(Services.build(settings))
    adapter = TelegramAdapter(conversation)
    dispatcher = Dispatcher()
    lock = ChatLockMiddleware()
    dispatcher.message.outer_middleware(lock)
    dispatcher.callback_query.outer_middleware(lock)
    dispatcher.include_router(adapter.router())
    dispatcher.errors.register(adapter.on_error)
    dispatcher["conversation"] = conversation
    return dispatcher


async def run() -> None:
    settings = get_settings()
    if not settings.tg_bot_token:
        raise RuntimeError("Не задан TG_BOT_TOKEN")
    dispatcher = build_dispatcher(settings)
    bot = create_telegram_bot(settings)
    admin = start_admin(settings, dispatcher["conversation"].services.db)
    if admin:
        threading.Thread(target=admin.serve_forever, name="admin-http", daemon=True).start()
        logger.info("Закрытая админка запущена на %s:%s", settings.admin_host, settings.admin_port)
    mirror = dispatcher["conversation"].services.mirror
    # Started here rather than in the factory: the task needs the running loop, and
    # `build_dispatcher` is also used by tests and smoke checks that never poll.
    mirror.start()
    if mirror.enabled:
        logger.info("Архив диалогов зеркалируется в Google Drive")
    try:
        await dispatcher.start_polling(
            bot, allowed_updates=dispatcher.resolve_used_update_types()
        )
    finally:
        if admin:
            admin.shutdown()
            admin.server_close()
        # Flush whatever the last messages produced before the process exits.
        await mirror.stop()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    asyncio.run(run())


if __name__ == "__main__":
    main()
