import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from catering_bot.app.handlers import TelegramAdapter, chat_action
from catering_bot.app.middleware import ChatLockMiddleware


class FakeMessage:
    """Enough of a Telegram message for the middleware to find the chat."""

    def __init__(self, chat_id: int):
        self.chat = SimpleNamespace(id=chat_id)


@pytest.mark.asyncio
async def test_same_chat_is_serialized_but_other_chats_run_in_parallel():
    """aiogram runs every update as its own task; one chat must still be sequential."""
    middleware = ChatLockMiddleware()
    active = 0
    overlaps: list[int] = []

    async def handler(event, data):
        nonlocal active
        active += 1
        overlaps.append(active)
        await asyncio.sleep(0.01)
        active -= 1

    same_chat = [middleware(handler, FakeMessage(1), {}) for _ in range(4)]
    await asyncio.gather(*same_chat)
    assert max(overlaps) == 1

    overlaps.clear()
    other_chats = [middleware(handler, FakeMessage(i), {}) for i in range(4)]
    await asyncio.gather(*other_chats)
    assert max(overlaps) > 1


@pytest.mark.asyncio
async def test_unlocked_chats_are_pruned(monkeypatch):
    monkeypatch.setattr("catering_bot.app.middleware.MAX_TRACKED_CHATS", 4)
    middleware = ChatLockMiddleware()

    async def handler(event, data):
        return None

    for chat_id in range(20):
        await middleware(handler, FakeMessage(chat_id), {})

    assert len(middleware._locks) <= 4


@pytest.mark.asyncio
async def test_error_handler_answers_the_callback_so_the_spinner_stops():
    adapter = TelegramAdapter(SimpleNamespace(dialog_log=None))
    callback = SimpleNamespace(answer=AsyncMock())
    event = SimpleNamespace(
        exception=RuntimeError("boom"),
        update=SimpleNamespace(callback_query=callback, message=None),
    )

    assert await adapter.on_error(event) is True
    callback.answer.assert_awaited_once()
    assert callback.answer.await_args.kwargs["show_alert"] is True


@pytest.mark.asyncio
async def test_error_handler_messages_the_chat_when_there_is_no_callback():
    adapter = TelegramAdapter(SimpleNamespace(dialog_log=None))
    bot = SimpleNamespace(send_message=AsyncMock())
    message = SimpleNamespace(chat=SimpleNamespace(id=77))
    event = SimpleNamespace(
        exception=RuntimeError("boom"),
        update=SimpleNamespace(callback_query=None, message=message, bot=bot),
    )

    assert await adapter.on_error(event) is True
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args[0] == 77


@pytest.mark.asyncio
async def test_chat_action_starts_and_stops_around_work(monkeypatch):
    events = []

    class Sender:
        def __init__(self, **kwargs):
            events.append(("created", kwargs["action"], kwargs["chat_id"]))

        async def __aenter__(self):
            events.append(("start",))

        async def __aexit__(self, *_):
            events.append(("stop",))

    monkeypatch.setattr("catering_bot.app.handlers.ChatActionSender", Sender)

    async with chat_action(object(), 42, "typing"):
        events.append(("work",))

    assert events == [("created", "typing", 42), ("start",), ("work",), ("stop",)]


@pytest.mark.asyncio
async def test_chat_action_failure_never_blocks_the_answer(monkeypatch):
    class Broken:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            raise RuntimeError("telegram is unhappy")

        async def __aexit__(self, *_):
            raise AssertionError("must not be exited when entering failed")

    monkeypatch.setattr("catering_bot.app.handlers.ChatActionSender", Broken)
    done = False

    async with chat_action(object(), 1, "typing"):
        done = True

    assert done


# The batch of 2026-09-07: «не работают уведомления от бота что он выполняет процесс».
# The chat action was reported as invisible twice, so these drive the real dispatcher
# with a fake session and assert on the API calls that actually leave the process.


@pytest.mark.parametrize(("data", "expected"), [
    ("make_menu", "Подбираю меню под бюджет…"),
    ("rebuild_menu", "Пересобираю меню с другими блюдами…"),
    ("approve_menu", "Собираю смету XLSX и оба варианта КП…"),
    ("confirm_passport", "Формирую договор…"),
    ("edit:action:replace:492", "Пересчитываю смету…"),
    ("edit:target:437", "Пересчитываю смету…"),
])
def test_slow_callbacks_announce_what_they_are_doing(data, expected):
    from catering_bot.app.handlers import progress_for

    notice, action = progress_for(data)
    assert notice == expected
    assert action in {"typing", "upload_document"}


@pytest.mark.parametrize("data", [
    "edit:open", "edit:sec:deadbeef", "edit:item:492", "edit:cancel",
    "edit:undo", "start_contract", "cancel_passport",
])
def test_instant_callbacks_do_not_flash_a_notice(data):
    """A message posted and deleted in the same millisecond is noise, not progress."""
    from catering_bot.app.handlers import progress_for

    assert progress_for(data)[0] is None


def _fake_bot(calls):
    """A Bot whose session records every API method instead of calling Telegram."""
    import datetime

    from aiogram import Bot
    from aiogram.client.session.base import BaseSession
    from aiogram.types import Chat, Message

    class Session(BaseSession):
        async def close(self):
            pass

        async def make_request(self, bot, method, timeout=None):
            name = type(method).__name__
            calls.append(name)
            if name == "SendMessage":
                return Message(
                    message_id=len(calls), date=datetime.datetime.now(),
                    chat=Chat(id=method.chat_id, type="private"), text=method.text,
                ).as_(bot)
            return True

        async def stream_content(self, *args, **kwargs):
            yield b""

    return Bot("123:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA", session=Session())


def _text_update():
    import datetime

    from aiogram.types import Chat, Message, Update, User

    return Update(update_id=1, message=Message(
        message_id=1, date=datetime.datetime.now(),
        chat=Chat(id=42, type="private"),
        from_user=User(id=7, is_bot=False, first_name="Менеджер"),
        text="30 гостей, бюджет 200тр",
    ))


@pytest.mark.asyncio
async def test_a_waiting_manager_sees_a_notice_and_a_chat_action():
    """End to end through the real dispatcher: what does Telegram actually receive?"""
    from aiogram import Dispatcher

    from catering_bot.app.handlers import THINKING, TelegramAdapter
    from catering_bot.app.replies import Reply

    calls: list[str] = []
    texts: list[str] = []

    class SlowConversation:
        dialog_log = SimpleNamespace(
            message=lambda *a, **k: None, sent_file=lambda *a, **k: None
        )

        async def on_text(self, chat_id, text, **kwargs):
            await asyncio.sleep(0.05)  # stands in for the LLM round trip
            return Reply.message("Данные заказа: …")

    bot = _fake_bot(calls)
    original = type(bot.session).make_request

    async def recording(self, target, method, timeout=None):
        if type(method).__name__ == "SendMessage":
            texts.append(method.text)
        return await original(self, target, method, timeout)

    type(bot.session).make_request = recording

    adapter = TelegramAdapter(SlowConversation())
    dispatcher = Dispatcher()
    lock = ChatLockMiddleware()
    dispatcher.message.outer_middleware(lock)
    dispatcher.callback_query.outer_middleware(lock)
    dispatcher.include_router(adapter.router())
    dispatcher.errors.register(adapter.on_error)

    await dispatcher.feed_update(bot, _text_update())

    assert texts[0] == THINKING, "the notice must precede the work, not follow it"
    assert "SendChatAction" in calls
    assert "DeleteMessage" in calls, "the notice must be cleaned up"
    assert calls.index("DeleteMessage") > calls.index("SendChatAction")
    assert texts[-1] == "Данные заказа: …"


@pytest.mark.asyncio
async def test_a_notice_that_cannot_be_posted_never_swallows_the_answer():
    from catering_bot.app.handlers import TelegramAdapter

    adapter = TelegramAdapter(SimpleNamespace(dialog_log=None))
    message = SimpleNamespace(
        answer=AsyncMock(side_effect=RuntimeError("telegram is unhappy")),
        chat=SimpleNamespace(id=1),
        bot=None,
    )
    done = False
    async with adapter.progress(message, "Считаю…"):
        done = True
    assert done


@pytest.mark.asyncio
async def test_manager_notes_are_delivered_as_their_own_message():
    """The estimate and the notes about it are two messages; the keyboard rides last."""
    from catering_bot.app.handlers import TelegramAdapter
    from catering_bot.app.replies import Button, Reply

    adapter = TelegramAdapter(SimpleNamespace(dialog_log=None))
    sent = []

    async def answer(text, reply_markup=None):
        sent.append((text, reply_markup))
        return SimpleNamespace(message_id=len(sent))

    message = SimpleNamespace(answer=answer)
    reply = Reply(
        text="Предложение:\n• Канапе",
        extra_texts=["Проверить менеджеру:\n• Проверьте состав"],
        buttons=[[Button(text="Утвердить", data="approve_menu")]],
    )

    await adapter._deliver(message, reply)

    assert [text for text, _ in sent] == [reply.text, reply.extra_texts[0]]
    assert sent[0][1] is None
    assert sent[1][1] is not None
