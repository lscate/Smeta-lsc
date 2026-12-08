"""Per-chat serialization.

aiogram runs every update as its own task (`handle_as_tasks=True`), so two messages
sent in quick succession used to load the same session, work on it in parallel and
save it twice — the slower handler silently overwrote the faster one's changes. One
lock per chat makes a dialog strictly sequential without slowing other chats down.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import TelegramObject

logger = logging.getLogger(__name__)

MAX_TRACKED_CHATS = 1024


def chat_id_of(event: TelegramObject | None) -> int | None:
    """Chat behind any update shape.

    Duck-typed on purpose: the error handler receives whatever update failed, which is
    not always a Message or a CallbackQuery (edited messages, channel posts).
    """
    if event is None:
        return None
    chat = getattr(event, "chat", None)
    if chat is not None:
        return getattr(chat, "id", None)
    inner = getattr(event, "message", None)
    if inner is not None:
        return chat_id_of(inner)
    return None


class ChatLockMiddleware(BaseMiddleware):
    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}

    def _lock(self, chat_id: int) -> asyncio.Lock:
        lock = self._locks.get(chat_id)
        if lock is None:
            if len(self._locks) >= MAX_TRACKED_CHATS:
                self._prune()
            lock = self._locks[chat_id] = asyncio.Lock()
        return lock

    def _prune(self) -> None:
        for key in [key for key, lock in self._locks.items() if not lock.locked()]:
            del self._locks[key]

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat_id = chat_id_of(event)
        if chat_id is None:
            return await handler(event, data)
        async with self._lock(chat_id):
            return await handler(event, data)
