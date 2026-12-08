"""The only module that knows aiogram exists.

It converts Telegram updates into `Conversation` calls, sends the resulting `Reply`,
and logs what was actually delivered. A failure anywhere below is caught by the error
handler, which always tells the manager something and always stops the button spinner.
"""

from __future__ import annotations

import io
import logging
import sys
from contextlib import asynccontextmanager

import httpx
from aiogram import Bot, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from aiogram.utils.chat_action import ChatActionSender

from catering_bot.app import replies
from catering_bot.app.conversation import Conversation
from catering_bot.app.middleware import chat_id_of
from catering_bot.app.replies import Reply

logger = logging.getLogger(__name__)

UNEXPECTED_ERROR = (
    "Что-то пошло не так на моей стороне. Я записал ошибку. "
    "Повторите последнее действие или напишите /status, чтобы увидеть текущее состояние."
)

# What the manager is told while a slow step runs. A `typing` action alone was reported
# as invisible twice: it only lives in the chat header, it disappears on its own and it
# never says what the bot is actually doing. These are real messages, removed as soon as
# the answer is ready.
THINKING = "Читаю сообщение и обновляю заказ…"
RECALCULATING = ("Пересчитываю смету…", "typing")
PROGRESS: dict[str, tuple[str, str]] = {
    "make_menu": ("Подбираю меню под бюджет…", "typing"),
    "rebuild_menu": ("Пересобираю меню с другими блюдами…", "typing"),
    "approve_menu": ("Собираю смету XLSX и оба варианта КП…", "upload_document"),
    "confirm_passport": ("Формирую договор…", "upload_document"),
    "edit:source:": RECALCULATING,
    "edit:target:": RECALCULATING,
    "edit:action:": RECALCULATING,
}


def progress_for(data: str) -> tuple[str | None, str]:
    """Label and chat action for a callback, longest prefix first.

    Only callbacks that really wait on something get a notice. Opening the editor or
    walking its sections is pure keyboard navigation, and a notice that appears and is
    deleted within the same millisecond is noise, not progress.
    """
    for prefix in sorted(PROGRESS, key=len, reverse=True):
        if data == prefix or data.startswith(prefix):
            return PROGRESS[prefix]
    return (None, "typing")


def keyboard_of(reply: Reply) -> InlineKeyboardMarkup | None:
    if not reply.buttons:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=button.text, callback_data=button.data)
         for button in row]
        for row in reply.buttons
    ])


@asynccontextmanager
async def chat_action(bot: Bot | None, chat_id: int, action: str, thread_id=None):
    """Show a renewable action without making the reply depend on it."""
    if bot is None:
        yield
        return
    sender = ChatActionSender(
        bot=bot, chat_id=chat_id, message_thread_id=thread_id, action=action
    )
    entered = False
    try:
        await sender.__aenter__()
        entered = True
    except Exception as error:  # noqa: BLE001 - never block the real answer
        logger.warning("Telegram chat action failed: %s", type(error).__name__)
    try:
        yield
    finally:
        if entered:
            try:
                await sender.__aexit__(*sys.exc_info())
            except Exception as error:  # noqa: BLE001
                logger.warning(
                    "Telegram chat action cleanup failed: %s", type(error).__name__
                )


class TelegramAdapter:
    def __init__(self, conversation: Conversation):
        self.conversation = conversation
        self.dialog_log = conversation.dialog_log

    @asynccontextmanager
    async def progress(self, message: Message, text: str | None, action: str = "typing"):
        """Say what is happening for as long as it happens, then clean up after itself.

        The notice is deliberately not written to the dialog journal: it is throw-away UI
        that gets deleted, and the journal is the record of the conversation itself.
        Neither posting nor deleting it may ever break the real answer. `text=None` keeps
        just the chat action, for steps too fast to be worth a message.
        """
        notice = None
        try:
            if text:
                notice = await message.answer(text)
        except Exception as error:  # noqa: BLE001 - never block the real answer
            logger.warning("Could not post the progress notice: %s", type(error).__name__)
        try:
            async with chat_action(message.bot, message.chat.id, action):
                yield
        finally:
            if notice is not None:
                try:
                    await notice.delete()
                except Exception as error:  # noqa: BLE001
                    logger.debug(
                        "Could not remove the progress notice: %s", type(error).__name__
                    )

    def router(self) -> Router:
        router = Router()
        router.message.register(self.start, CommandStart())
        router.message.register(self.new_order, Command("new"))
        router.message.register(self.status, Command("status"))
        router.message.register(self.chat_info, Command("id"))
        router.message.register(self.reissue_contract, Command("contract"))
        router.message.register(self.receive_file, F.photo | F.document)
        router.message.register(self.receive_voice, F.voice)
        router.callback_query.register(self.callback)
        router.message.register(self.receive_text, F.text)
        return router

    # ------------------------------------------------------------------ delivery

    async def _deliver(self, message: Message, reply: Reply) -> None:
        """Send text, then documents; the keyboard rides on the last thing sent."""
        markup = keyboard_of(reply)
        texts = [
            chunk
            for part in (reply.text, *reply.extra_texts) if part
            for chunk in replies.split_message(part)
        ]
        for index, text in enumerate(texts):
            last = index == len(texts) - 1
            attach = markup if last and not reply.documents else None
            sent = await message.answer(text, reply_markup=attach)
            self._log_out(reply, text, sent.message_id)
        if reply.documents:
            async with chat_action(message.bot, message.chat.id, "upload_document"):
                for index, document in enumerate(reply.documents):
                    last = index == len(reply.documents) - 1
                    sent = await message.answer_document(
                        FSInputFile(document.path),
                        caption=document.caption,
                        reply_markup=markup if last else None,
                    )
                    if reply.dialog_id:
                        self.dialog_log.sent_file(
                            reply.dialog_id, document.path,
                            metadata={
                                "caption": document.caption,
                                "telegram_message_id": sent.message_id,
                            },
                        )
                    self._log_out(reply, document.caption, sent.message_id, kind="caption")

    def _log_out(
        self, reply: Reply, text: str, message_id: int, *, kind: str = "text"
    ) -> None:
        if reply.dialog_id:
            self.dialog_log.message(
                reply.dialog_id, direction="sent", kind=kind,
                text=text, telegram_message_id=message_id,
            )

    # ------------------------------------------------------------------ handlers

    async def start(self, message: Message) -> None:
        await self._deliver(
            message, await self.conversation.start(
                message.chat.id, message_id=message.message_id
            )
        )

    async def new_order(self, message: Message) -> None:
        await self.start(message)

    async def status(self, message: Message) -> None:
        await self._deliver(
            message, await self.conversation.status(
                message.chat.id, message_id=message.message_id
            )
        )

    async def chat_info(self, message: Message) -> None:
        await self._deliver(
            message, await self.conversation.chat_info(
                message.chat.id, message_id=message.message_id
            )
        )

    async def reissue_contract(self, message: Message) -> None:
        async with self.progress(message, "Перевыпускаю договор…", "upload_document"):
            reply = await self.conversation.reissue_contract(
                message.chat.id, message_id=message.message_id
            )
        await self._deliver(message, reply)

    async def receive_text(self, message: Message) -> None:
        if not message.text:
            return
        async with self.progress(message, THINKING):
            reply = await self.conversation.on_text(
                message.chat.id,
                message.text,
                message_id=message.message_id,
                author_name=message.from_user.full_name if message.from_user else None,
                user_id=message.from_user.id if message.from_user else None,
            )
        await self._deliver(message, reply)

    async def receive_voice(self, message: Message, bot: Bot) -> None:
        voice = message.voice
        if voice is None:
            return
        if voice.duration >= 30 or (voice.file_size and voice.file_size > 1_000_000):
            await message.answer("Голосовое сообщение должно быть короче 30 секунд и меньше 1 МБ.")
            return
        telegram_file = await bot.get_file(voice.file_id)
        buffer = io.BytesIO()
        await bot.download_file(telegram_file.file_path, destination=buffer)
        audio = buffer.getvalue()
        if len(audio) > 1_000_000:
            await message.answer("Голосовое сообщение больше лимита распознавания 1 МБ.")
            return

        settings = self.conversation.services.settings
        try:
            async with self.progress(message, "Распознаю голосовое сообщение через Яндекс…"):
                async with httpx.AsyncClient(timeout=35) as client:
                    response = await client.post(
                        f"{settings.v2_api_url.rstrip('/')}/api/speech/transcribe",
                        params={"audio_format": "oggopus"},
                        headers={"Content-Type": "audio/ogg"},
                        content=audio,
                    )
                    response.raise_for_status()
                    recognized_text = response.json()["text"].strip()
                reply = await self.conversation.on_text(
                    message.chat.id,
                    recognized_text,
                    message_id=message.message_id,
                    author_name=message.from_user.full_name if message.from_user else None,
                    user_id=message.from_user.id if message.from_user else None,
                )
        except (httpx.HTTPError, KeyError, ValueError) as error:
            logger.warning("Voice recognition failed: %s", type(error).__name__)
            await message.answer(
                "Не удалось распознать голосовое сообщение. Попробуйте ещё раз или отправьте текст."
            )
            return
        await self._deliver(message, reply)

    async def receive_file(self, message: Message, bot: Bot) -> None:
        if not self.conversation.expects_document(message.chat.id):
            # Do not download or archive files that are not part of the contract flow.
            reply = await self.conversation.on_file(
                message.chat.id, b"", "", "", message_id=message.message_id
            )
            await self._deliver(message, reply)
            return
        if message.photo:
            file_id, mime_type = message.photo[-1].file_id, "image/jpeg"
        elif message.document:
            file_id = message.document.file_id
            mime_type = message.document.mime_type or "application/octet-stream"
        else:
            return
        telegram_file = await bot.get_file(file_id)
        buffer = io.BytesIO()
        await bot.download_file(telegram_file.file_path, destination=buffer)
        filename = (
            message.document.file_name
            if message.document and message.document.file_name
            else f"passport_{message.message_id}.jpg"
        )
        async with self.progress(message, "Распознаю документ…"):
            reply = await self.conversation.on_file(
                message.chat.id, buffer.getvalue(), mime_type, filename,
                message_id=message.message_id,
            )
        await self._deliver(message, reply)

    async def callback(self, callback: CallbackQuery) -> None:
        if not callback.message or not callback.data:
            await callback.answer()
            return
        notice, action = progress_for(callback.data)
        async with self.progress(callback.message, notice, action):
            reply = await self.conversation.on_callback(
                callback.message.chat.id, callback.data
            )
        if reply.alert:
            await callback.answer(reply.alert, show_alert=True)
            return
        await callback.answer(reply.notice or None)
        if not reply.is_empty:
            await self._deliver(callback.message, reply)

    # --------------------------------------------------------------------- errors

    async def on_error(self, event: ErrorEvent) -> bool:
        """Never leave the manager with silence and a spinning button."""
        logger.exception(
            "Unhandled error while processing update", exc_info=event.exception
        )
        update = event.update
        callback = getattr(update, "callback_query", None)
        if callback is not None:
            try:
                await callback.answer(UNEXPECTED_ERROR[:200], show_alert=True)
                return True
            except Exception:  # noqa: BLE001
                logger.warning("Could not answer the failed callback")
        chat_id = chat_id_of(
            getattr(update, "message", None) or getattr(update, "callback_query", None)
        )
        bot = getattr(update, "bot", None)
        if chat_id is not None and bot is not None:
            try:
                await bot.send_message(chat_id, UNEXPECTED_ERROR)
            except Exception:  # noqa: BLE001
                logger.warning("Could not notify chat %s about the failure", chat_id)
        return True
