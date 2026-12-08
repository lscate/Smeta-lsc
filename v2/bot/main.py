"""Separate v2 Telegram bot: one persistent estimate panel per private chat."""

from __future__ import annotations

import asyncio
import html
import logging
from collections import defaultdict
from contextlib import suppress
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO
from typing import Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    MenuButtonWebApp,
    Message,
    ReplyKeyboardMarkup,
    WebAppInfo,
)

from v2.bot.api import XLSX_MIME, V2Api
from v2.bot.store import BotStore
from v2.config import load_settings
from v2.core.formats import FORMAT_TITLES

logger = logging.getLogger(__name__)
PANEL_LIMIT = 3900
#: Text of the persistent reply-keyboard button; pressing it sends exactly this text.
NEW_MENU = "🆕 Новое меню"
XLSX_LIMIT = 5_000_000


class V2TelegramBot:
    def __init__(self, bot: Bot, api: V2Api, store: BotStore, web_url: str,
                 auto_apply: bool = True, allowed_ids: set[int] | None = None) -> None:
        self.bot = bot
        self.api = api
        self.store = store
        self.web_url = web_url.rstrip("/")
        self.auto_apply = auto_apply
        #: Empty — everyone (local development); on the server only the listed users.
        self.allowed_ids = allowed_ids or set()
        self.chat_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    @staticmethod
    def _private(message: Message) -> bool:
        return message.chat.type == "private"

    def _keyboard(self, state: dict[str, Any],
                  presets: list[dict[str, Any]] | None = None) -> InlineKeyboardMarkup:
        if state["pending"]:
            rows = [[InlineKeyboardButton(text="✅ Применить", callback_data="apply"),
                     InlineKeyboardButton(text="Отмена", callback_data="cancel")]]
            return InlineKeyboardMarkup(inline_keyboard=rows)
        if state["mode"] == "brief" and presets:
            return InlineKeyboardMarkup(inline_keyboard=[
                *self._preset_rows(presets),
                [InlineKeyboardButton(text="↩️ Назад", callback_data="cancel_mode")],
            ])
        if state["mode"] == "passport" and state["passport"]:
            return InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="✅ Данные верны — сформировать договор",
                                      callback_data="passport_ok")],
                [InlineKeyboardButton(text="✖️ Отмена", callback_data="passport_cancel")],
            ])
        if state["mode"] == "passport":
            return InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="✖️ Отмена", callback_data="passport_cancel")]])
        if state["mode"] == "brief" or state["mode"] == "mode:add":
            return InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="↩️ Назад", callback_data="cancel_mode")
            ]])
        if not state["estimate_id"]:
            return InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="➕ Новая смета", callback_data="new")
            ]])
        return InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📄 КП и смета", callback_data="docs"),
             InlineKeyboardButton(text="📝 Договор", callback_data="contract")],
            [InlineKeyboardButton(text="➕ Добавить блюдо вне каталога", callback_data="mode:add")],
            [InlineKeyboardButton(text="↩️ Отменить правку", callback_data="undo")],
            [self._web_button("🌐 Открыть в приложении", f"/estimates/{state['estimate_id']}")],
        ])

    @property
    def mini_app(self) -> bool:
        """Telegram opens Mini Apps only over HTTPS; a local http URL stays a plain link."""
        return self.web_url.startswith("https://")

    def _web_button(self, text: str, path: str) -> InlineKeyboardButton:
        url = f"{self.web_url}{path}"
        if self.mini_app:
            return InlineKeyboardButton(text=text, web_app=WebAppInfo(url=url))
        return InlineKeyboardButton(text=text, url=url)

    def _keyboard_for(self, state: dict[str, Any],
                      presets: list[dict[str, Any]] | None = None) -> InlineKeyboardMarkup:
        return self._keyboard(state, presets)

    @classmethod
    def _preset_rows(cls, presets: list[dict[str, Any]]) -> list[list[InlineKeyboardButton]]:
        """Matrix of typical estimates: a header row of levels, then a title and three
        prices per format. Header buttons are inert (`noop`)."""
        levels: dict[str, str] = {}
        formats: dict[str, list[dict[str, Any]]] = {}
        for preset in presets:
            if preset.get("estimate_id"):
                levels.setdefault(preset["level"], preset["level_title"])
                formats.setdefault(preset["format_title"], []).append(preset)
        if not formats:
            return []
        rows = [[InlineKeyboardButton(text=title, callback_data="noop") for title in levels.values()]]
        for format_title, items in formats.items():
            rows.append([InlineKeyboardButton(text=f"— {format_title} —", callback_data="noop")])
            rows.append([
                InlineKeyboardButton(
                    text=f"{cls._rounded(item.get('cost_per_guest') or item['default_budget_per_guest'])} ₽",
                    callback_data=f"preset:{item['key']}",
                )
                for item in items
            ])
        return rows

    @staticmethod
    def _rounded(value: Any) -> str:
        """Button price: to the nearest hundred rubles, «3 900»."""
        hundreds = (Decimal(str(value)) / 100).quantize(Decimal("1"), ROUND_HALF_UP) * 100
        return f"{int(hundreds):,}".replace(",", " ")

    async def _estimate_text(self, estimate_id: int) -> str:
        estimate = await self.api.estimate(estimate_id)
        result = estimate["result"]
        brief = estimate["brief"]
        formats = ", ".join(FORMAT_TITLES.get(value, value) for value in brief.get("formats", []))
        totals = result["totals"]
        slot_info = {slot["key"]: slot for slot in result.get("slots", [])}
        guests = result.get("guests") or brief.get("guests", "—")
        city = (result.get("brief") or brief).get("city")
        text = [
            f"<b>Смета #{estimate_id}</b> · {html.escape(formats)} · {guests} гостей",
            f"Итого: <b>{self._money(totals.get('cost'))} ₽</b> · "
            f"{self._money(totals.get('cost_per_guest'))} ₽/чел",
            f"Вес: {self._weight(totals.get('weight'))} г · "
            f"{self._weight(totals.get('grams_per_guest'))} г/чел",
        ]
        if result.get("address") or city:
            text.append("Адрес: " + html.escape(result.get("address") or city))
        deal = self._deal_line(result.get("deal") or {})
        if deal:
            text.append(html.escape(deal))
        exclusions = [item.get("raw", "") for item in brief.get("exclusions", [])]
        preferences = [item.get("raw", "") for item in brief.get("preferences", [])]
        if exclusions:
            text.append("Без: " + html.escape(", ".join(exclusions)))
        if preferences:
            text.append("Пожелания: " + html.escape(", ".join(preferences)))
        text.append("")
        food_groups: dict[str, list[dict[str, Any]]] = {}
        for line in result.get("lines", []):
            if line.get("is_reserve"):
                continue
            food_groups.setdefault(line.get("slot_key", "manual"), []).append(line)
        truncated = False
        for slot_key, lines in food_groups.items():
            slot = slot_info.get(slot_key, {})
            title = slot.get("title", lines[0].get("section", "Позиции"))
            kinds = slot.get("count", len(lines))
            heading = f"<b>{html.escape(title)} · видов: {kinds}</b>"
            if len(text) > 4:
                text.append("")
            if len("\n".join([*text, heading])) > PANEL_LIMIT - 1700:
                text.append("… часть категорий не показана в панели")
                break
            text.append(heading)
            for line in lines:
                output = f"{self._weight(line.get('output'))} {html.escape(line.get('unit') or '')}".strip()
                quantity = self._weight(line.get("quantity"))
                row = (
                    f"• {html.escape(line.get('name', 'Позиция'))} — {quantity} × {output}; "
                    f"{self._money(line.get('unit_price'))} ₽/ед."
                )
                if len("\n".join([*text, row])) > PANEL_LIMIT - 1700:
                    text.append("… часть строк не показана в панели")
                    truncated = True
                    break
                text.append(row)
            if truncated:
                break
        reserve = [line for line in result.get("lines", []) if line.get("is_reserve")]
        if reserve:
            text.extend(["", "<b>Операционные расходы</b>"])
            text.extend(f"• {html.escape(line.get('name', 'Расход'))} — "
                        f"{self._weight(line.get('quantity'))} × {self._money(line.get('unit_price'))} ₽"
                        f" = {self._money(line.get('total'))} ₽" for line in reserve)
        if result.get("diagnostics"):
            warnings = [d for d in result["diagnostics"] if d.get("severity") in {"warning", "error"}]
            if warnings:
                text.extend(["", f"⚠️ Предупреждений: {len(warnings)}"])
        text.extend(["", "<i>Напишите или скажите, что изменить: блюда и их количество, "
                         "гостей, официантов, поваров, адрес. Можно несколько правок сразу.</i>"])
        return "\n".join(text)

    @staticmethod
    def _money(value: Any) -> str:
        if value is None:
            return "—"
        # Telegram shows whole rubles; the kopecks stay in the API and the web page.
        rubles = Decimal(str(value)).quantize(Decimal("1"), ROUND_HALF_UP)
        return f"{rubles:,.0f}".replace(",", " ")

    @staticmethod
    def _weight(value: Any) -> str:
        if value is None:
            return "—"
        value = Decimal(str(value))
        return format(value.normalize(), "f")

    async def _render(self, chat_id: int, extra: str = "", *, force_new: bool = False) -> None:
        state = self.store.get(chat_id)
        try:
            if state["estimate_id"]:
                text = await self._estimate_text(state["estimate_id"])
            else:
                text = ("<b>AI Catering · v2</b>\n"
                        "Сметы здесь строятся планировщиком v2 и сохраняются отдельно от v1.\n\n"
                        "Нажмите «Новая смета» и напишите бриф обычным языком:\n"
                        "<code>Москва, 50 гостей, фуршет, 8000 ₽/гость, 900 г/гость; без блинов</code>\n\n"
                        "Или пришлите файл сметы XLSX, выгруженный ботом, — откроется его копия.")
        except Exception as error:  # noqa: BLE001 - render an actionable panel, not a dead callback
            logger.exception("Could not load estimate for Telegram panel")
            text = f"<b>Не удалось загрузить смету</b>\n{html.escape(str(error)[:700])}"
        if extra:
            text += f"\n\n{html.escape(extra[:1200])}"
        if state["pending"]:
            text += "\n\n<b>Правка пока не применена.</b> Проверьте её и нажмите «Применить» или «Отмена»."
            for edit in state["pending"][:5]:
                description = edit.get("name") or (
                    f"позиция каталога #{edit['item_id']}" if edit.get("item_id") else edit["action"]
                )
                text += f"\n• {html.escape(str(description)[:140])}"
        if state["mode"] == "brief":
            text += "\n\nОпишите гостей, формат, бюджет, выход, пожелания и запреты одним сообщением."
        elif state["mode"] == "mode:add":
            text += "\n\nНазовите блюдо, которого нет в каталоге, и при возможности укажите выход и цену."
        elif state["mode"] == "passport" and state["passport"]:
            text += "\n\n" + html.escape(self.passport_summary(state["passport"]))
        elif state["mode"] == "passport":
            text += ("\n\n<b>Договор.</b> Пришлите фото или скан паспорта (JPG, PNG, PDF) либо "
                     "реквизиты текстом или голосом. Перед договором я покажу данные на проверку.")
        presets: list[dict[str, Any]] = []
        if state["mode"] == "brief" and not state["pending"]:
            try:
                presets = await self.api.presets()
            except Exception:  # noqa: BLE001 - the free-text brief still works without them
                logger.exception("Could not load typical estimates for the Telegram panel")
            if any(preset.get("estimate_id") for preset in presets):
                text += ("\n\nИли выберите типовую смету на 50 гостей: формат × уровень бюджета, "
                         "цена на гостя. Она откроется копией, которую можно править.")
        panel_id = state["panel_message_id"]
        markup = self._keyboard_for(state, presets)
        if force_new and panel_id:
            try:
                await self.bot.delete_message(chat_id=chat_id, message_id=panel_id)
            except (TelegramBadRequest, TelegramForbiddenError) as error:
                logger.info("Could not remove the previous v2 panel: %s", type(error).__name__)
            panel_id = None
        if panel_id:
            try:
                await self.bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=panel_id,
                    reply_markup=markup,
                )
                logger.info("Updated v2 panel %s for chat %s (mode=%s)",
                            panel_id, chat_id, state["mode"])
                return
            except TelegramBadRequest as error:
                if "message is not modified" in str(error).casefold():
                    return
                logger.info("Replacing stale v2 bot panel: %s", type(error).__name__)
            except TelegramForbiddenError:
                return
        sent = await self.bot.send_message(chat_id, text, reply_markup=markup)
        self.store.save(chat_id, panel_message_id=sent.message_id)
        logger.info("Rendered v2 estimate panel for chat %s as message %s", chat_id, sent.message_id)

    async def _remove_input(self, message: Message) -> None:
        with suppress(TelegramBadRequest, TelegramForbiddenError):
            await message.delete()

    async def start(self, message: Message) -> None:
        if not self._private(message):
            return
        await self._reset(message.chat.id)
        await self._remove_input(message)

    async def _reset(self, chat_id: int) -> None:
        """«Новое меню»: forget the estimate, pending edit and dialog, then show the first
        panel with the matrix of typical estimates at the bottom of the chat."""
        async with self.chat_locks[chat_id]:
            self.store.save(chat_id, estimate_id=None, mode="brief", pending=[],
                            history=[], last_reply="", passport=None)
            await self._send_global_keyboard(chat_id)
            await self._render(chat_id, force_new=True)

    async def _send_global_keyboard(self, chat_id: int) -> None:
        """The reply keyboard is attached to a message of its own: the panel carries an
        inline keyboard, and Telegram allows one keyboard per message."""
        previous = self.store.get(chat_id)["keyboard_message_id"]
        if previous:
            with suppress(TelegramBadRequest, TelegramForbiddenError):
                await self.bot.delete_message(chat_id=chat_id, message_id=previous)
        sent = await self.bot.send_message(
            chat_id,
            f"Кнопка «{NEW_MENU}» внизу в любой момент начинает всё заново.",
            reply_markup=ReplyKeyboardMarkup(
                keyboard=[[KeyboardButton(text=NEW_MENU)]],
                resize_keyboard=True, is_persistent=True,
            ),
        )
        self.store.save(chat_id, keyboard_message_id=sent.message_id)

    async def new_menu(self, message: Message) -> None:
        if not self._private(message):
            return
        await self._remove_input(message)
        await self._reset(message.chat.id)

    async def callback(self, query: CallbackQuery) -> None:
        if not query.message or query.message.chat.type != "private":
            await query.answer("Бот работает в личном чате.", show_alert=True)
            return
        chat_id = query.message.chat.id
        state = self.store.get(chat_id)
        if query.message.message_id != state["panel_message_id"]:
            await query.answer("Панель устарела. Откройте актуальную командой /start.", show_alert=True)
            with suppress(TelegramBadRequest, TelegramForbiddenError):
                await query.message.delete()
            return
        data = query.data or ""
        logger.info("Received v2 bot callback %s from chat %s", data, chat_id)
        try:
            if data == "new":
                await query.answer("Начинаем новое меню.")
                await self._reset(chat_id)
            elif data == "noop":
                await query.answer()
            elif data.startswith("preset:"):
                await query.answer("Открываю типовую смету…")
                async with self.chat_locks[chat_id]:
                    created = await self.api.instantiate_preset(data.removeprefix("preset:"))
                self.store.save(chat_id, estimate_id=created["id"], mode="view",
                                pending=[], history=[], last_reply="")
                await self._render(chat_id, "Создана копия типовой сметы. Её можно править как обычную.")
            elif data == "mode:add":
                await query.answer("Укажите блюдо, которого нет в каталоге.")
                self.store.save(chat_id, mode=data, pending=[])
                await self._render(chat_id)
            elif data == "cancel_mode":
                await query.answer("Ввод отменён.")
                self.store.save(chat_id, mode="view")
                await self._render(chat_id)
            elif data == "cancel":
                await query.answer("Предложенная правка отменена.")
                self.store.save(chat_id, pending=[], mode="view")
                await self._render(chat_id, "Предложенная правка отменена.")
            elif data == "apply" and state["estimate_id"] and state["pending"]:
                await query.answer("Применяю правку…")
                async with self.chat_locks[chat_id]:
                    await self.api.apply(state["estimate_id"], state["pending"])
                self.store.save(chat_id, pending=[], mode="view")
                await self._render(chat_id, "Правка применена.")
            elif data == "docs" and state["estimate_id"]:
                await query.answer("Собираю КП и смету…")
                await self._send_documents(chat_id, state["estimate_id"])
            elif data == "contract" and state["estimate_id"]:
                await query.answer()
                await self._start_contract(chat_id, state["estimate_id"])
            elif data == "passport_ok" and state["estimate_id"] and state["passport"]:
                await query.answer("Формирую договор…")
                await self._send_contract(chat_id, state["estimate_id"], state["passport"])
            elif data == "passport_cancel":
                await query.answer("Договор отменён, паспортные данные удалены.")
                self.store.save(chat_id, mode="view", passport=None)
                await self._render(chat_id, "Оформление договора отменено, паспортные данные удалены.")
            elif data == "undo" and state["estimate_id"]:
                await query.answer("Отменяю последнюю правку…")
                async with self.chat_locks[chat_id]:
                    await self.api.undo(state["estimate_id"])
                self.store.save(chat_id, pending=[], mode="view")
                await self._render(chat_id, "Последняя правка отменена.")
            else:
                await query.answer("Это действие уже недоступно. Панель обновлена.", show_alert=True)
        except Exception as error:  # noqa: BLE001 - always make button failures visible
            logger.exception("v2 bot callback %s failed for chat %s", data, chat_id)
            with suppress(Exception):
                await self.bot.send_message(
                    chat_id,
                    f"Не удалось выполнить действие «{html.escape(data)}»: "
                    f"{html.escape(str(error)[:700])}",
                )

    async def text(self, message: Message) -> None:
        if not self._private(message) or not message.text:
            return
        chat_id = message.chat.id
        async with self.chat_locks[chat_id]:
            state = self.store.get(chat_id)
            mode = state["mode"]
            if state["pending"]:
                await self._render(chat_id, "Сначала подтвердите или отмените предложенную правку кнопками.")
                await self._remove_input(message)
                return
            if mode == "brief":
                await self._process_brief(chat_id, message.text)
                await self._remove_input(message)
                return
            if mode == "passport":
                await self._passport(chat_id, text=message.text)
                await self._remove_input(message)
                return
            if not state["estimate_id"]:
                await self._render(chat_id, "Сначала создайте смету кнопкой ниже.")
                await self._remove_input(message)
                return
            prompt = ("Добавь в смету блюдо, которого нет в файле каталога меню; "
                      "создай ручную позицию: " + message.text
                      if mode == "mode:add" else message.text)
            await self._process_text(chat_id, prompt)
            await self._remove_input(message)

    async def _process_brief(self, chat_id: int, message: str) -> None:
        self.store.save(chat_id, mode="processing")
        await self._render(chat_id, "Разбираю бриф и собираю меню…")
        try:
            brief = (await self.api.parse_brief(message))["brief"]
            created = await self.api.create_estimate(brief)
            self.store.save(chat_id, estimate_id=created["id"], mode="view",
                            pending=[], history=[], last_reply="")
            await self._render(chat_id, "Новая смета v2 создана. Проверьте учтённые пожелания выше.")
        except Exception as error:  # noqa: BLE001
            self.store.save(chat_id, mode="brief")
            await self._render(chat_id, f"Не удалось разобрать или собрать смету: {error}")

    async def voice(self, message: Message) -> None:
        if not self._private(message) or not message.voice:
            return
        chat_id = message.chat.id
        async with self.chat_locks[chat_id]:
            state = self.store.get(chat_id)
            if state["pending"]:
                await self._render(chat_id, "Сначала подтвердите или отмените предложенную правку кнопками.")
                await self._remove_input(message)
                return
            if message.voice.duration > 30 or (message.voice.file_size or 0) > 1_000_000:
                await self._render(chat_id, "Голосовое должно быть не длиннее 30 секунд и не больше 1 МБ.")
                await self._remove_input(message)
                return
            try:
                telegram_file = await self.bot.get_file(message.voice.file_id)
                buffer = BytesIO()
                await self.bot.download_file(telegram_file.file_path, destination=buffer)
                recognized = await self.api.transcribe(buffer.getvalue())
                if state["mode"] == "brief":
                    await self._process_brief(chat_id, recognized)
                elif state["mode"] == "passport":
                    await self._passport(chat_id, text=recognized)
                elif not state["estimate_id"]:
                    await self._render(chat_id, "Сначала создайте смету кнопкой ниже.")
                else:
                    prompt = ("Добавь в смету блюдо, которого нет в файле каталога меню; "
                              "создай ручную позицию: " + recognized
                              if state["mode"] == "mode:add" else recognized)
                    await self._process_text(chat_id, prompt)
            except Exception as error:  # noqa: BLE001
                await self._render(chat_id, f"Не удалось распознать голос: {error}")
        await self._remove_input(message)

    async def _process_text(self, chat_id: int, message: str) -> None:
        state = self.store.get(chat_id)
        history = state["history"]
        self.store.save(chat_id, mode="processing")
        await self._render(chat_id, "Обрабатываю запрос…")
        try:
            response = await self.api.chat(state["estimate_id"], message, history)
            reply = response.get("reply", "")
            edits = response.get("edits", [])
            if edits and self.auto_apply:
                before = (await self.api.estimate(state["estimate_id"]))["result"].get("lines", [])
                applied = await self.api.apply(state["estimate_id"], edits)
                done = self.describe(edits, before, applied["result"].get("lines", []))
                reply = "\n".join(["✅ Применено:", *(f"• {row}" for row in done),
                                   *response.get("problems", [])])
                edits = []
            history = [*history, {"role": "user", "content": message},
                       {"role": "assistant", "content": reply}][-20:]
            self.store.save(chat_id, history=history, pending=edits,
                            last_reply=reply, mode="view")
            await self._render(chat_id, reply)
        except Exception as error:  # noqa: BLE001
            self.store.save(chat_id, mode="view")
            await self._render(chat_id, f"Не удалось обработать запрос: {error}")

    @staticmethod
    def _deal_line(deal: dict[str, str]) -> str:
        parts = [deal.get("client_name"), deal.get("client_phone")]
        if deal.get("event_date"):
            day = ".".join(reversed(deal["event_date"].split("-")))
            hours = "–".join(value for value in (deal.get("start_time"), deal.get("end_time")) if value)
            parts.append(f"{day} {hours}".strip())
        if deal.get("manager_name"):
            parts.append(f"менеджер {deal['manager_name']}")
        shown = [part for part in parts if part]
        return "Клиент: " + " · ".join(shown) if shown else ""

    @staticmethod
    def passport_summary(passport: dict[str, Any]) -> str:
        def day(value: str | None) -> str:
            return ".".join(reversed(value.split("-"))) if value else "—"
        name = " ".join(filter(None, (passport.get("last_name"), passport.get("first_name"),
                                      passport.get("patronymic"))))
        return (
            "Проверьте распознанные данные:\n"
            f"ФИО: {name}\n"
            f"Паспорт: {passport.get('series')} {passport.get('number')}\n"
            f"Дата рождения: {day(passport.get('birth_date'))}\n"
            f"Место рождения: {passport.get('birth_place')}\n"
            f"Выдан: {passport.get('issued_by')}\n"
            f"Дата выдачи: {day(passport.get('issue_date'))}\n"
            f"Код подразделения: {passport.get('department_code')}\n"
            f"Регистрация: {passport.get('registration_address') or 'не распознана'}\n\n"
            "Если что-то неверно — пришлите правильные реквизиты текстом или голосом."
        )

    async def _send_documents(self, chat_id: int, estimate_id: int) -> None:
        """КП с фото и без, смета XLSX — генераторы v1 через API; панель остаётся последней."""
        async with self.chat_locks[chat_id]:
            for kind, caption in (("kp_photo", "Коммерческое предложение — с фотографиями"),
                                  ("kp_plain", "Коммерческое предложение — без фотографий"),
                                  ("xlsx", "Смета для правок: поправьте в Excel и пришлите файл "
                                           "обратно — откроется копия сметы с правками")):
                name, content = await self.api.export(estimate_id, kind)
                await self.bot.send_document(chat_id, BufferedInputFile(content, name), caption=caption)
            await self._render(chat_id, "Документы отправлены выше.", force_new=True)

    async def _start_contract(self, chat_id: int, estimate_id: int) -> None:
        deal = (await self.api.estimate(estimate_id))["result"].get("deal") or {}
        if not deal.get("event_date"):
            await self._render(chat_id, "Для договора нужна дата мероприятия. Скажите, например: "
                                        "«мероприятие 25 октября с 18 до 23, клиент Анна Иванова, "
                                        "телефон +7 900 000-00-00».")
            return
        self.store.save(chat_id, mode="passport", passport=None, pending=[])
        await self._render(chat_id)

    async def _passport(self, chat_id: int, *, text: str | None = None,
                        content: bytes | None = None, mime_type: str = "") -> None:
        await self._render(chat_id, "Распознаю паспорт…")
        try:
            passport = (await self.api.parse_passport(text) if text is not None
                        else await self.api.recognize_passport(content or b"", mime_type))
        except Exception as error:  # noqa: BLE001
            await self._render(chat_id, f"Не удалось распознать: {error}. Пришлите более чёткое "
                                        "фото без бликов или реквизиты текстом.")
            return
        self.store.save(chat_id, passport=passport)
        await self._render(chat_id)

    async def _send_contract(self, chat_id: int, estimate_id: int, passport: dict[str, Any]) -> None:
        async with self.chat_locks[chat_id]:
            try:
                name, content = await self.api.contract(estimate_id, passport)
            except Exception as error:  # noqa: BLE001
                await self._render(chat_id, f"Не удалось сформировать договор: {error}")
                return
            await self.bot.send_document(chat_id, BufferedInputFile(content, name), caption="Договор")
            # The passport is not kept once the contract exists (персональные данные).
            self.store.save(chat_id, mode="view", passport=None)
            await self._render(chat_id, "Договор отправлен выше, паспортные данные удалены из бота.",
                               force_new=True)

    @staticmethod
    def is_xlsx(message: Message) -> bool:
        document = message.document
        return document is not None and (
            (document.file_name or "").casefold().endswith(".xlsx") or document.mime_type == XLSX_MIME)

    async def _download(self, file_id: str) -> bytes:
        telegram_file = await self.bot.get_file(file_id)
        buffer = BytesIO()
        await self.bot.download_file(telegram_file.file_path, destination=buffer)
        return buffer.getvalue()

    async def _import_xlsx(self, message: Message) -> None:
        """Смета XLSX, выгруженная ботом и поправленная вручную: открывается её копия с
        правками из файла, исходная смета не меняется (`POST /api/estimates/import`)."""
        chat_id = message.chat.id
        async with self.chat_locks[chat_id]:
            if (message.document.file_size or 0) > XLSX_LIMIT:
                await self._render(chat_id, "Файл больше 5 МБ.")
                return
            await self._render(chat_id, "Читаю смету из файла…")
            try:
                imported = await self.api.import_xlsx(await self._download(message.document.file_id))
            except Exception as error:  # noqa: BLE001 - the reason is for the manager
                await self._render(chat_id, f"Не удалось открыть смету из файла: {error}")
                return
            self.store.save(chat_id, estimate_id=imported["id"], mode="view", pending=[],
                            history=[], last_reply="", passport=None)
            source = imported.get("source_estimate_id")
            report = "\n".join(f"• {note}" for note in imported.get("report", []))
            await self._render(
                chat_id,
                f"Открыта смета №{imported['id']} из файла"
                + (f" (копия №{source})" if source else "") + f".\n{report}\n"
                "Правьте её дальше текстом или голосом; «Отменить правку» вернёт смету к "
                "выгруженному виду.",
                force_new=True,
            )

    async def document(self, message: Message) -> None:
        """Смета XLSX — в любой момент; фото или скан паспорта — только при оформлении договора."""
        if not self._private(message):
            return
        if self.is_xlsx(message):
            await self._import_xlsx(message)
            return
        chat_id = message.chat.id
        async with self.chat_locks[chat_id]:
            state = self.store.get(chat_id)
            if state["mode"] != "passport":
                await self._render(chat_id, "Фото и сканы я принимаю только при оформлении договора "
                                            "(кнопка «📝 Договор»), а файлы — только сметы XLSX, "
                                            "выгруженные ботом.")
                await self._remove_input(message)
                return
            if message.photo:
                file_id, mime_type, size = message.photo[-1].file_id, "image/jpeg", message.photo[-1].file_size
            else:
                file_id, mime_type = message.document.file_id, message.document.mime_type or ""
                size = message.document.file_size
            if (size or 0) > 10_000_000:
                await self._render(chat_id, "Файл больше 10 МБ.")
            else:
                await self._passport(chat_id, content=await self._download(file_id), mime_type=mime_type)
        # The scan does not stay in the chat history either.
        await self._remove_input(message)

    @classmethod
    def describe(cls, edits: list[dict[str, Any]], before: list[dict[str, Any]],
                 after: list[dict[str, Any]]) -> list[str]:
        """One human line per applied command; line ids refer to `before`."""
        old = {line["id"]: line for line in before}
        names = {line.get("item_id"): line["name"] for line in after if line.get("item_id")}
        rows: list[str] = []
        for edit in edits:
            action = edit.get("action")
            line = old.get(edit.get("line_id"), {})
            name = line.get("name", "позиция")
            new = names.get(edit.get("item_id")) or edit.get("name") or (
                f"позиция каталога #{edit['item_id']}" if edit.get("item_id") else "")
            if action == "set_guests":
                rows.append(f"Гостей: {edit['guests']}")
            elif action == "set_staff":
                title = "Официантов" if edit.get("role") == "waiter" else "Поваров"
                rows.append(f"{title}: {cls._weight(edit.get('quantity'))}")
            elif action == "set_address":
                rows.append(f"Адрес: {edit.get('address') or edit.get('city')}")
            elif action == "delete":
                rows.append(f"Удалено: {name}")
            elif action == "replace" or (action == "add" and edit.get("line_id") is not None):
                rows.append(f"Замена: {name} → {new}")
            elif action == "add":
                quantity = f" × {cls._weight(edit['quantity'])}" if edit.get("quantity") else ""
                rows.append(f"Добавлено: {new}{quantity}")
            else:
                changes = [f"{label} {format_(edit[key])}" for key, label, format_ in (
                    ("quantity", "кол-во", cls._weight), ("output", "выход", cls._weight),
                    ("base_price", "цена", cls._money), ("unit_price", "цена клиенту", cls._money),
                ) if edit.get(key) is not None]
                rows.append(f"{name}: {', '.join(changes)}")
        return rows

    async def denied(self, event: Message | CallbackQuery) -> None:
        """Not on the allow list: say so and show the ID to hand to the admin."""
        user_id = event.from_user.id if event.from_user else 0
        if not self.allowed_ids or user_id in self.allowed_ids:
            return  # allowed, just nothing to do with this update (a sticker, a photo)
        logger.info("Rejected v2 bot user %s", user_id)
        text = f"Нет доступа. Передайте администратору ваш Telegram ID: {user_id}"
        if isinstance(event, CallbackQuery):
            await event.answer(text, show_alert=True)
        elif self._private(event):
            await event.answer(text)

    def dispatcher(self) -> Dispatcher:
        dispatcher = Dispatcher()
        main = Router(name="v2-panel")
        if self.allowed_ids:
            main.message.filter(F.from_user.id.in_(self.allowed_ids))
            main.callback_query.filter(F.from_user.id.in_(self.allowed_ids))
        main.message.register(self.start, CommandStart())
        main.message.register(self.new, Command("new"))
        main.message.register(self.status, Command("status"))
        main.message.register(self.new_menu, F.text == NEW_MENU)
        main.message.register(self.voice, F.voice)
        main.message.register(self.document, F.photo | F.document)
        main.message.register(self.text, F.text)
        main.callback_query.register(self.callback)
        # Checked only when the panel router did not take the update.
        rest = Router(name="v2-denied")
        rest.message.register(self.denied)
        rest.callback_query.register(self.denied)
        dispatcher.include_routers(main, rest)
        return dispatcher

    async def run(self) -> None:
        dispatcher = self.dispatcher()
        if self.mini_app:
            await self.bot.set_chat_menu_button(menu_button=MenuButtonWebApp(
                text="Сметы", web_app=WebAppInfo(url=f"{self.web_url}/presets")))
        await self.bot.delete_webhook(drop_pending_updates=True)
        await dispatcher.start_polling(self.bot, allowed_updates=dispatcher.resolve_used_update_types())

    async def new(self, message: Message) -> None:
        if self._private(message):
            await self._remove_input(message)
            await self._reset(message.chat.id)

    async def status(self, message: Message) -> None:
        if self._private(message):
            await self._render(message.chat.id)
            await self._remove_input(message)


def run() -> None:
    logging.basicConfig(level=logging.INFO)
    settings = load_settings()
    if not settings.bot_token:
        raise SystemExit("Задайте отдельный токен v2 в V2_BOT_TOKEN; токен v1 не используется.")
    store = BotStore(settings.absolute(settings.bot_state_path))
    proxy = settings.tg_proxy_url.strip()
    if proxy and "://" not in proxy:
        proxy = f"http://{proxy}"
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML),
              session=AiohttpSession(proxy=proxy) if proxy else None)
    asyncio.run(V2TelegramBot(bot, V2Api(settings.bot_api_url, settings.service_token), store,
                              settings.bot_web_url, settings.bot_auto_apply,
                              settings.allowed_ids).run())


if __name__ == "__main__":
    run()
