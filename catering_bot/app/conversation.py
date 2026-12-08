"""The whole dialog, expressed as async functions returning `Reply` objects.

Nothing here imports aiogram. Every entry point loads the session, resolves the state
once through `states.resolve`, refuses anything the state does not allow, and saves the
session before returning. Slow, blocking work (SQLite planning, XLSX/PDF rendering,
wkhtmltopdf) is pushed to a worker thread so one manager's document cannot freeze the
bot for everyone else.
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from catering_bot.app import replies
from catering_bot.app.replies import Reply
from catering_bot.app.states import Action, allows, refusal, resolve
from catering_bot.catalog import MenuCatalog
from catering_bot.config import Settings
from catering_bot.contract import ContractError, ContractRenderer
from catering_bot.db import Database
from catering_bot.dialog_log import DialogLog
from catering_bot.exporters import EstimateExporter
from catering_bot.llm import LLMError, OpenAICompatibleLLM
from catering_bot.menu_editor import MenuEditor, MenuEditResult
from catering_bot.menu_exclusions import load_exclusions
from catering_bot.menu_tags import MenuTagCatalog
from catering_bot.mirror import DialogMirror, build_mirror
from catering_bot.models import (
    MenuConstraint,
    MenuEditRequest,
    OrderStatus,
    PendingMenuEdit,
    StoredSession,
)
from catering_bot.passport import PassportService
from catering_bot.planner import MenuPlanner, MenuPlanningError
from catering_bot.prompt_loader import PromptLoader
from catering_bot.tag_profile import MenuTagIndex

logger = logging.getLogger(__name__)

# Ways out of the contract flow that cannot be confused with passport data.
ESCAPE_PATTERN = re.compile(
    r"\b(?:отмена|отмени|отменить|назад|стоп|погоди|подожди|не надо|не нужно|"
    r"верни(?:сь)?\s+к?\s*меню|к\s+меню|измени(?:ть)?\s+заказ)\b"
)

GREETING = (
    "Здравствуйте! Я помогу подготовить меню и коммерческое предложение. "
    "Для первой сметы укажите формат, количество гостей и бюджет. Остальные реквизиты "
    "понадобятся после выбора сметы."
)

PASSPORT_PROMPT = (
    "Пришлите фото/скан паспорта в JPG, PNG, WEBP или PDF — либо введите реквизиты "
    "текстом. После распознавания я обязательно покажу данные для проверки."
)

MENU_EXCLUSION_PATTERN = re.compile(
    r"(?:\bбез\b|\bисключ(?:и|ить)\b|\bубер(?:и|ите|ем)\b)\s+(.+?)"
    r"(?=\s*,\s*(?:без|исключ(?:и|ить)|убер(?:и|ите|ем))\b|"
    r"\s+\b(?:больше|побольше|нужн\w*|хочу|добав\w*)\b|[.!?;\n]|$)",
    re.IGNORECASE,
)
MORE_MENU_CATEGORY_MARKERS: tuple[tuple[str, str], ...] = (
    ("канап", "Канапе"),
    ("брускет", "Брускет"),
)

# These are the small, stable category aliases needed to make a malformed or
# over-compressed LLM constraint safe before it reaches the planner.  They are not a
# menu: the catalog still decides which concrete rows exist and which are eligible.
# Keeping the aliases here also gives raw-text fallback constraints useful catalog
# variants when the provider omits them.
MENU_CONSTRAINT_GROUPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("брускет", "брускет", ("брускетта", "мини-брускетта", "брускеты")),
    ("канап", "канапе", ("канапе", "мини-закуска", "закуска на шпажке")),
    ("шашлыч", "шашлычки", ("шашлычок", "шашлык", "мини-шашлычок")),
    ("блин", "блины", (
        "блины", "мини-блины", "блины с начинкой", "тонкие блины", "панкейки",
    )),
    ("гарнир", "гарниры", ("гарниры", "картофельное пюре", "рис", "гречка")),
)

SECTION_QUANTITY_PATTERN = re.compile(
    r"(?:^|[\n,;])\s*(холодн\w*\s+закуск\w*|салат\w*|горяч\w*\s+блюд\w*|"
    r"гарнир\w*|брускет\w*)\s*(?:по\s*)?(\d+(?:[,.]\d+)?)\s*"
    r"(?:шт\.?|штук\w*|порц\w*)\b",
    re.IGNORECASE,
)
MINIMUM_OUTPUT_PATTERN = re.compile(
    r"(?:выход|грамм\w*)[^\d\n]{0,24}(\d+(?:[,.]\d+)?)\s*г(?:р(?:амм)?\.?|\.)?"
    r"[^\n]{0,32}(?:на\s*(?:человека|гост\w*)|/\s*(?:человека|гост\w*))",
    re.IGNORECASE,
)


@dataclass
class Services:
    settings: Settings
    db: Database
    dialog_log: DialogLog
    catalog: MenuCatalog
    llm: OpenAICompatibleLLM
    prompt_loader: PromptLoader
    planner: MenuPlanner
    menu_editor: MenuEditor
    exporter: EstimateExporter
    passports: PassportService
    contracts: ContractRenderer
    mirror: DialogMirror

    @classmethod
    def build(cls, settings: Settings) -> Services:
        db = Database(settings.database_path)
        catalog = MenuCatalog(db)
        # The CSV is the menu source of truth.  A startup sync must also remove rows a
        # manager deleted there; otherwise obsolete dishes stay selectable in SQLite.
        catalog.import_csv(settings.menu_csv_path, force=True)
        tag_catalog = MenuTagCatalog(db)
        tag_catalog.seed(settings.menu_tags_path)
        if settings.menu_tag_overrides_path.is_file():
            tag_catalog.apply_overrides(settings.menu_tag_overrides_path)
        llm = OpenAICompatibleLLM(settings)
        planner = MenuPlanner(
            catalog,
            commission_percent=Decimal(str(settings.commission_percent)),
            tags=MenuTagIndex(db, settings.menu_tags_path),
            exclusions=load_exclusions(settings.menu_exclusions_path),
        )
        mirror = build_mirror(settings)
        return cls(
            settings=settings,
            db=db,
            mirror=mirror,
            dialog_log=DialogLog(
                settings.dialog_log_dir, db, mirror.schedule if mirror.enabled else None
            ),
            catalog=catalog,
            llm=llm,
            prompt_loader=PromptLoader(
                settings.fallback_prompt_path,
                settings.system_prompt_google_doc_url,
                drive_service=mirror.service,
            ),
            planner=planner,
            menu_editor=MenuEditor(catalog, planner),
            exporter=EstimateExporter(settings.output_dir, settings.menu_image_dir),
            passports=PassportService(llm),
            contracts=ContractRenderer(
                settings.contract_template_path, settings.output_dir,
                signature_path=settings.contract_signature_path,
                stamp_path=settings.contract_stamp_path,
            ),
        )


class Conversation:
    def __init__(self, services: Services):
        self.services = services

    @staticmethod
    def _raw_menu_exclusions(text: str) -> list[MenuConstraint]:
        """Keep explicit refusals even if extraction missed a structured field.

        This deliberately recognizes only grammatical instruction words, not dish or
        category names. The model supplies catalog variants for semantic categories;
        this fallback still protects literal dish names and makes the original wording
        auditable in the saved order.
        """
        constraints: list[MenuConstraint] = []
        for match in MENU_EXCLUSION_PATTERN.finditer(text):
            for part in re.split(r"\s*(?:,|/|\bи\b)\s*", match.group(1), flags=re.IGNORECASE):
                normalized = " ".join(part.split())
                if normalized:
                    constraints.append(MenuConstraint(text=normalized))
        return constraints

    @staticmethod
    def _raw_section_quantities(text: str) -> dict[str, Decimal]:
        """Read explicit «category — N pcs» lines even if the LLM omitted them."""
        aliases = (
            ("холод", "Холодные закуски"), ("салат", "Салат"),
            ("горяч", "Горячие блюда"), ("гарнир", "Гарниры"),
            ("брускет", "Брускетты"),
        )
        result: dict[str, Decimal] = {}
        for match in SECTION_QUANTITY_PATTERN.finditer(text):
            label = match.group(1).casefold().replace("ё", "е")
            canonical = next(value for prefix, value in aliases if label.startswith(prefix))
            result[canonical] = Decimal(match.group(2).replace(",", "."))
        return result

    @staticmethod
    def _raw_minimum_output(text: str) -> Decimal | None:
        match = MINIMUM_OUTPUT_PATTERN.search(text)
        return Decimal(match.group(1).replace(",", ".")) if match else None

    @staticmethod
    def _raw_more_preferences(text: str) -> list[MenuConstraint]:
        """Backward-compatible view of raw positive wishes with priority ``more``."""
        return [constraint for constraint in Conversation._raw_menu_preferences(text)
                if constraint.priority == "more"]

    @staticmethod
    def _raw_menu_preferences(text: str) -> list[MenuConstraint]:
        """Recover separate positive menu groups when extraction joined or lost them.

        This is deliberately a narrow safety net for the categories the planner already
        understands.  Refusal spans are excluded, so ``без шашлычков`` can never become
        a positive wish merely because the same word is present in the message.
        """
        refused = [match.span(1) for match in MENU_EXCLUSION_PATTERN.finditer(text)]
        result: list[MenuConstraint] = []
        normalized = text.casefold().replace("ё", "е")
        for marker, _label, variants in MENU_CONSTRAINT_GROUPS:
            match = re.search(rf"{re.escape(marker)}\w*", normalized)
            if not match or any(start <= match.start() < end for start, end in refused):
                continue
            before = normalized[max(0, match.start() - 32):match.start()]
            priority = "more" if re.search(r"\b(?:больше|побольше)\b", before) else "prefer"
            result.append(MenuConstraint(
                text=match.group(0), search_variants=list(variants), priority=priority,
            ))
        return result

    @staticmethod
    def _constraint_groups(constraint: MenuConstraint) -> list[tuple[str, str, tuple[str, ...]]]:
        haystack = " ".join((constraint.text, *constraint.search_variants)).casefold()
        return [group for group in MENU_CONSTRAINT_GROUPS if group[0] in haystack]

    @staticmethod
    def _normalize_menu_constraints(
        constraints: list[MenuConstraint],
    ) -> list[MenuConstraint]:
        """Split multi-group model output and merge duplicate group objects.

        ``search_variants`` are alternatives for one group, never a shared bag for
        several groups.  A provider response such as ``канапе и шашлычки`` therefore
        becomes two independent constraints before any planner code sees it.
        """
        normalized: list[MenuConstraint] = []
        positions: dict[str, int] = {}
        for constraint in constraints:
            groups = Conversation._constraint_groups(constraint)
            parts = groups or [("", constraint.text, tuple())]
            for marker, label, defaults in parts:
                if marker:
                    text = next(
                        (match.group(0) for match in re.finditer(
                            rf"{re.escape(marker)}\w*", constraint.text, re.I
                        )),
                        label,
                    )
                    variants = [
                        *defaults,
                        *[
                            variant for variant in constraint.search_variants
                            if marker in variant.casefold()
                        ],
                    ]
                    key = marker
                else:
                    text = constraint.text
                    variants = list(constraint.search_variants)
                    key = f"text:{text.casefold()}"
                merged = MenuConstraint(
                    text=text,
                    search_variants=list(dict.fromkeys(variants)),
                    priority=constraint.priority,
                    minimum_positions=constraint.minimum_positions,
                )
                if key not in positions:
                    positions[key] = len(normalized)
                    normalized.append(merged)
                    continue
                index = positions[key]
                previous = normalized[index]
                normalized[index] = previous.model_copy(update={
                    "search_variants": list(dict.fromkeys(
                        [*previous.search_variants, *merged.search_variants]
                    )),
                    "priority": (
                        "more" if "more" in {previous.priority, merged.priority} else "prefer"
                    ),
                    "minimum_positions": max(
                        previous.minimum_positions or 0,
                        merged.minimum_positions or 0,
                    ) or None,
                })
        return normalized

    @staticmethod
    def _merge_constraints(
        existing: list[MenuConstraint], incoming: list[MenuConstraint],
    ) -> list[MenuConstraint]:
        merged = list(existing)
        known = {constraint.text.casefold() for constraint in existing}
        for constraint in incoming:
            key = constraint.text.casefold()
            if key not in known:
                merged.append(constraint)
                known.add(key)
        return merged

    # ------------------------------------------------------------------ plumbing

    @property
    def db(self) -> Database:
        return self.services.db

    @property
    def dialog_log(self) -> DialogLog:
        return self.services.dialog_log

    def _ensure_dialog(self, session: StoredSession, *, source: str = "telegram") -> str:
        if not session.dialog_id:
            session.dialog_id = self.dialog_log.start(session.order.chat_id, source=source)
            self.db.save_session(session)
        return session.dialog_id

    def _log_in(
        self, session: StoredSession, text: str, *,
        kind: str = "text", message_id: int | None = None, user_id: int | None = None,
    ) -> str:
        dialog_id = self._ensure_dialog(session)
        self.dialog_log.message(
            dialog_id,
            direction="received",
            kind=kind,
            text=text,
            telegram_message_id=message_id,
            metadata={"user_id": user_id} if user_id else {},
        )
        return dialog_id

    def _finish(self, session: StoredSession, reply: Reply) -> Reply:
        """Persist the session and stamp the reply with the dialog it belongs to."""
        session.order.status = resolve(session)
        self.db.save_session(session)
        reply.dialog_id = session.dialog_id
        return reply

    def _refuse(self, session: StoredSession, action: Action) -> Reply:
        return Reply.refuse(refusal(session, action))

    # ------------------------------------------------------------------ commands

    async def start(self, chat_id: int, *, message_id: int | None = None) -> Reply:
        session = self.db.reset_session(chat_id)
        session.dialog_id = self.dialog_log.start(chat_id)
        self.dialog_log.message(
            session.dialog_id, direction="received", kind="command",
            text="/start", telegram_message_id=message_id,
        )
        self.db.save_session(session)
        await self.services.prompt_loader.load(force_refresh=True)
        return self._finish(session, Reply.message(GREETING))

    async def status(self, chat_id: int, *, message_id: int | None = None) -> Reply:
        session = self.db.get_session(chat_id)
        self._log_in(session, "/status", kind="command", message_id=message_id)
        state = resolve(session)
        text = replies.order_summary(session.order)
        if state == OrderStatus.EDIT_PENDING:
            text += "\n\nСейчас жду уточнения по правке меню."
        reply = Reply(text=text, buttons=self._default_keyboard(session))
        return self._finish(session, reply)

    async def chat_info(self, chat_id: int, *, message_id: int | None = None) -> Reply:
        session = self.db.get_session(chat_id)
        self._log_in(session, "/id", kind="command", message_id=message_id)
        return self._finish(session, Reply.message(f"Ваш chat_id: {chat_id}"))

    async def reissue_contract(
        self, chat_id: int, *, message_id: int | None = None
    ) -> Reply:
        session = self.db.get_session(chat_id)
        self._log_in(session, "/contract", kind="command", message_id=message_id)
        if not allows(session, Action.REISSUE_CONTRACT) or not session.passport:
            return self._finish(
                session, Reply.message(refusal(session, Action.REISSUE_CONTRACT))
            )
        return self._finish(session, await self._render_contract(session, reissue=True))

    def _default_keyboard(self, session: StoredSession) -> list[list[replies.Button]]:
        state = resolve(session)
        if state == OrderStatus.READY_FOR_MENU:
            return replies.menu_keyboard()
        if state in {OrderStatus.MENU_PROPOSED, OrderStatus.MENU_APPROVED}:
            return replies.approval_keyboard()
        if state == OrderStatus.CONTRACT_READY:
            return replies.contract_keyboard()
        return []

    # ---------------------------------------------------------------------- text

    async def on_text(
        self, chat_id: int, text: str, *,
        message_id: int | None = None, author_name: str | None = None,
        user_id: int | None = None,
    ) -> Reply:
        session = self.db.get_session(chat_id)
        self._log_in(session, text, message_id=message_id, user_id=user_id)
        state = resolve(session)

        if state in {OrderStatus.AWAITING_PASSPORT, OrderStatus.PASSPORT_REVIEW}:
            if ESCAPE_PATTERN.search(text.casefold().replace("ё", "е")):
                return self._finish(session, self._leave_passport_flow(session))
            return self._finish(session, await self._passport_from_text(session, text))

        if state == OrderStatus.EDIT_PENDING:
            result = await asyncio.to_thread(
                self.services.menu_editor.answer_pending_text, session, text
            )
            if result.changed:
                session.order.status = OrderStatus.MENU_PROPOSED
            return self._finish(session, self._edit_reply(session, result))

        return self._finish(session, await self._order_text(session, text, author_name))

    async def _order_text(
        self, session: StoredSession, text: str, author_name: str | None
    ) -> Reply:
        planner = self.services.planner
        try:
            prompt = await self.services.prompt_loader.load()
            update = await self.services.llm.extract_order_update(
                text, session.order, prompt, session.estimate,
                trace=self._llm_trace(session),
            )
            # A syntactically valid `{}` is still a failed extraction. Retrying once
            # prevents the bot from pretending every field is absent after a provider
            # returned an empty structured answer.
            if not update.model_fields_set:
                logger.warning("Order extraction returned an empty update; retrying once")
                update = await self.services.llm.extract_order_update(
                    text, session.order, prompt, session.estimate,
                    trace=self._llm_trace(session),
                )
            if not update.model_fields_set:
                raise LLMError("empty structured order update")
        except LLMError as error:
            logger.warning("Order extraction failed: %s", type(error).__name__)
            return Reply.message(
                "Не удалось надёжно разобрать сообщение. Попробуйте написать данные "
                "короткими строками или повторите позже."
            )

        # The model has confused tableware/serving with waitstaff. These are separate
        # order fields; keep staffing unspecified unless the message actually asks for
        # staff or service. Banquet defaults remain the planner's explicit policy.
        text_folded = text.casefold().replace("ё", "е")
        asks_for_service = re.search(
            r"\b(?:обслужив\w*|официант\w*|бармен\w*|персонал\w*|подач\w*)\b",
            text_folded,
        )
        mentions_tableware = re.search(r"\b(?:сервиров\w*|посуд\w*)\b", text_folded)
        if update.needs_service is True and mentions_tableware and not asks_for_service:
            update.needs_service = None

        # A structured result has catalog variants. The textual fallback is only for a
        # missed field: appending it after a successful extraction turned the next
        # clause («больше канапе») into a refusal after «без …, больше …».
        raw_exclusions = [] if update.menu_exclusions is not None else self._raw_menu_exclusions(text)
        if update.menu_exclusions is not None or raw_exclusions:
            update.menu_exclusions = self._normalize_menu_constraints([
                *session.order.menu_exclusions,
                *(update.menu_exclusions or []),
                *raw_exclusions,
            ])
        raw_preferences = self._raw_menu_preferences(text)
        if update.menu_preferences is not None or raw_preferences:
            update.menu_preferences = self._normalize_menu_constraints([
                *session.order.menu_preferences,
                *(update.menu_preferences or []),
                *raw_preferences,
            ])
        raw_section_quantities = self._raw_section_quantities(text)
        if raw_section_quantities:
            update.section_quantities = {
                **(update.section_quantities or {}), **raw_section_quantities,
            }
        if raw_output := self._raw_minimum_output(text):
            update.min_food_grams_per_person = raw_output

        # Only a change to something the planner actually reads may drop the estimate.
        # Comparing whole orders discarded hand-made edits whenever the model merely
        # reworded `preferences`.
        before = planner.planning_signature(session.order)
        update.apply_to(session.order)
        actions = [*session.pending_menu_actions, *(update.menu_actions or [])]
        station_action = MenuEditor.parse_buffet_animation_request(text, session.order)
        if station_action:
            # A station mentioned in the customer's own wording is more specific than
            # the model's broad include_animation flag or generic add action. Preserve
            # the alternatives in the text and route them through the station chooser.
            actions = [
                action for action in actions
                if not (
                    action.action == "add"
                    and (
                        action.section_hint == "Анимация"
                        or self.services.menu_editor.is_buffet_animation_request(
                            action.target or action.source or "", session.order,
                            item_id=action.target_item_id,
                        )
                    )
                )
            ]
            actions.insert(0, station_action)
        elif not actions:
            actions = MenuEditor.parse_text(text)
        explicitly_shared_table = re.search(
            r"\b(?:в|на)\s+(?:общий\s+)?стол(?:е|а)?\b", text_folded
        )
        if not explicitly_shared_table:
            actions = [
                action.model_copy(update={"section_hint": None})
                if action.section_hint == "Блюда в стол" else action
                for action in actions
            ]
        actions = list({action.model_dump_json(): action for action in actions}.values())
        station_requested = any(
            action.action == "add"
            and (
                action.section_hint == "Анимация"
                or self.services.menu_editor.is_buffet_animation_request(
                    action.target or action.source or "", session.order,
                    item_id=action.target_item_id,
                )
            )
            for action in actions
        )
        if station_requested:
            # A specific station request is fulfilled through the editor's candidate
            # choices; don't also inject an unrelated default station during the first
            # build (e.g. a donut wall because it is the cheapest animation row).
            session.order.include_animation = False
            session.order.animation_item_id = None
        if actions:
            # Do not discard explicit dish requests just because they were given in an
            # earlier message while the manager was still filling required fields.
            session.pending_menu_actions = actions
        for action in actions:
            if action.action not in {"add", "replace"}:
                continue
            requested = action.target if action.action == "replace" else action.target or action.source
            if not requested or not requested.strip():
                continue
            key = " ".join(requested.casefold().replace("ё", "е").split())
            existing = next(
                (wish for wish in session.dish_wishes
                 if " ".join(wish.text.casefold().replace("ё", "е").split()) == key),
                None,
            )
            wish = self.services.menu_editor.match_dish_wish(
                requested, session, action.search_variants
            )
            wish.source_message = text[-2000:]
            if existing:
                session.dish_wishes[session.dish_wishes.index(existing)] = wish
            else:
                session.dish_wishes.append(wish)
        # Re-evaluate unresolved wishes when the format becomes known later in the
        # conversation; old serialized sessions simply start with an empty list.
        for index, wish in enumerate(session.dish_wishes):
            if not wish.candidate_item_ids and session.order.all_formats:
                session.dish_wishes[index] = self.services.menu_editor.match_dish_wish(
                    wish.text, session, wish.search_variants
                )
        after = planner.planning_signature(session.order)
        invalidated = session.estimate is not None and before != after
        if invalidated:
            session.estimate = None
            session.estimate_history.clear()
            session.pending_menu_edit = None
            session.order.status = OrderStatus.COLLECTING
            session.order.refresh_status()
        budget_station_before_menu = station_requested and session.estimate is None

        if not session.order.manager_name and author_name:
            session.order.manager_name = author_name
        session.history.append({"role": "user", "text": text[-2000:]})
        session.history = session.history[-20:]

        edit_result: MenuEditResult | None = None
        if actions and not session.order.missing_estimate_fields:
            initial_menu_build = session.estimate is None
            try:
                if not session.estimate:
                    preferred_item_ids = {
                        item_id for wish in session.dish_wishes
                        for item_id in wish.candidate_item_ids
                    }
                    session.estimate = await asyncio.to_thread(
                        planner.build, session.order,
                        allow_partial=True,
                        preferred_item_ids=preferred_item_ids,
                        # A few named *categories* ("брускет", "канапе", "шашлычки")
                        # are preferences for a normal menu, not an exhaustive list of
                        # three dishes. Narrow the first draft only when every stated
                        # wish resolved to an exact catalog dish.
                        explicit_menu_only=(
                            len(session.dish_wishes) >= 2
                            and all(
                                wish.match_status == "exact"
                                for wish in session.dish_wishes
                            )
                        ),
                    )
                edit_result = await asyncio.to_thread(
                    self.services.menu_editor.handle_many, session, actions,
                    fulfill_explicit_wishes=initial_menu_build,
                )
                session.pending_menu_actions.clear()
                if budget_station_before_menu and session.pending_menu_edit:
                    session.pending_menu_edit.budget_station_before_menu = True
            except MenuPlanningError as error:
                return Reply.message(str(error))
            session.order.status = OrderStatus.MENU_PROPOSED

        if edit_result:
            reply = self._edit_reply(session, edit_result)
            if invalidated:
                reply.text = (
                    "Заказ изменился, поэтому меню пересобрано заново.\n" + reply.text
                )
            return reply

        wish_summary = []
        for wish in session.dish_wishes:
            labels = [
                item.name for item in
                (self.services.catalog.get(item_id) for item_id in wish.candidate_item_ids)
                if item
            ]
            state = {
                "exact": "точное совпадение",
                "substitute": "возможная замена, согласовать",
                "not_found": "в меню не найдено",
            }[wish.match_status]
            if wish.match_status != "not_found" and not wish.format_eligible:
                state += ", позиция другого формата"
            wish_summary.append(
                f"{wish.text} — {state}"
                + (f": {'; '.join(labels)}" if labels else "")
            )
        summary = replies.order_summary(
            session.order,
            wish_summary or [
                action.target or action.source or ""
                for action in session.pending_menu_actions
                if action.action == "add" and (action.target or action.source)
            ],
        )
        missing = session.order.missing_estimate_fields
        if missing:
            return Reply.message(
                summary + "\n\nПожалуйста, уточните: " + ", ".join(missing) + "."
            )
        if invalidated:
            return Reply(
                text=summary + "\n\nЗаказ изменился — прежняя смета сброшена, "
                               "нужен новый расчёт.",
                buttons=replies.menu_keyboard(),
            )
        return Reply(text=summary, buttons=self._default_keyboard(session))

    def _edit_reply(self, session: StoredSession, result: MenuEditResult) -> Reply:
        if result.choices:
            if not session.estimate:
                return Reply.message(result.text, result.choices)
            preview, notes = replies.estimate_messages(session.estimate)
            return Reply(
                text=result.text + "\n\n" + preview,
                extra_texts=notes,
                buttons=replies.column(result.choices),
            )
        if result.changed and session.estimate:
            preview, notes = replies.estimate_messages(session.estimate)
            return Reply(
                text=result.text + "\n\n" + preview,
                extra_texts=notes,
                buttons=replies.approval_keyboard(),
            )
        return Reply(
            text=result.text,
            buttons=(
                replies.approval_keyboard() if session.estimate
                else replies.menu_keyboard()
            ),
        )

    # ------------------------------------------------------------------ callbacks

    async def on_callback(self, chat_id: int, data: str) -> Reply:
        session = self.db.get_session(chat_id)
        self._log_in(session, data, kind="callback")
        try:
            reply = await self._dispatch_callback(session, data)
        except (ValueError, IndexError):
            logger.warning("Malformed callback data: %r", data)
            reply = Reply.refuse("Кнопка устарела. Откройте меню заново.")
        return self._finish(session, reply)

    async def _dispatch_callback(self, session: StoredSession, data: str) -> Reply:
        if data == "make_menu":
            return await self._make_menu(session)
        if data == "rebuild_menu":
            return await self._make_menu(session, rebuild=True)
        if data == "approve_menu":
            return await self._approve_menu(session)
        if data == "start_contract":
            return self._start_contract(session)
        if data == "confirm_passport":
            return await self._confirm_passport(session)
        if data == "cancel_passport":
            return self._leave_passport_flow(session)
        if data.startswith("edit:"):
            return await self._edit_callback(session, data)
        return Reply.refuse("Неизвестное действие.")

    async def _make_menu(self, session: StoredSession, *, rebuild: bool = False) -> Reply:
        if not allows(session, Action.MAKE_MENU):
            return self._refuse(session, Action.MAKE_MENU)
        avoided = {
            line.item_id
            for line in session.estimate.lines
            if rebuild and line.item_id and line.kind == "menu"
        } if session.estimate else set()
        try:
            session.estimate = await asyncio.to_thread(
                self.services.planner.build,
                session.order,
                variation_seed=secrets.randbits(64),
                avoid_item_ids=avoided,
            )
        except MenuPlanningError as error:
            return Reply.message(str(error))
        session.pending_menu_edit = None
        session.estimate_history.clear()
        session.order.status = OrderStatus.MENU_PROPOSED
        preview, notes = replies.estimate_messages(session.estimate)
        return Reply(
            text=preview,
            extra_texts=notes,
            buttons=replies.approval_keyboard(),
        )

    async def _approve_menu(self, session: StoredSession) -> Reply:
        if not allows(session, Action.APPROVE_MENU):
            return self._refuse(session, Action.APPROVE_MENU)
        dialog_id = self._ensure_dialog(session)
        try:
            xlsx, photo_pdf, plain_pdf = await asyncio.to_thread(
                self.services.exporter.export_variants,
                session.estimate,
                directory=dialog_id,
            )
        except (ValueError, FileNotFoundError) as error:
            logger.exception("Estimate export failed")
            return Reply.message(f"Не удалось собрать документы: {error}")
        session.order.status = OrderStatus.MENU_APPROVED
        return Reply(
            documents=[
                replies.Document(xlsx, "Смета для правок"),
                replies.Document(
                    photo_pdf, "Коммерческое предложение — версия с фотографиями"
                ),
                replies.Document(
                    plain_pdf, "Коммерческое предложение — версия без фотографий"
                ),
            ],
            buttons=replies.contract_keyboard(),
        )

    def _start_contract(self, session: StoredSession) -> Reply:
        if not allows(session, Action.START_CONTRACT):
            return self._refuse(session, Action.START_CONTRACT)
        missing = session.order.missing_required_fields
        if missing:
            return Reply.message(
                "Смета выбрана. Для следующего этапа уточните: " + ", ".join(missing) + "."
            )
        session.order.status = OrderStatus.AWAITING_PASSPORT
        return Reply(
            text=PASSPORT_PROMPT, buttons=replies.passport_prompt_keyboard()
        )

    async def _edit_callback(self, session: StoredSession, data: str) -> Reply:
        if not allows(session, Action.EDIT_MENU):
            return self._refuse(session, Action.EDIT_MENU)
        editor = self.services.menu_editor
        parts = data.split(":")
        command = parts[1]

        if command == "open":
            return Reply.message("Выберите раздел меню:", self._section_choices(session))
        if command == "sec" and len(parts) == 3:
            return self._section_items(session, parts[2])
        if command == "item" and len(parts) == 3:
            return self._item_actions(session, int(parts[2]))
        if command == "add" and len(parts) == 3:
            if parts[2] == "manual":
                session.pending_menu_edit = PendingMenuEdit(
                    request=MenuEditRequest(action="add"), stage="manual"
                )
                return Reply.message(
                    "Введите позицию одной строкой: название; цена; вес в граммах; количество.\n"
                    "Раздел будет определён по названию блюда. Например: Домашний пирог; 850; 1200; 2",
                    [("Отменить", "edit:cancel")],
                )
            request = MenuEditRequest(
                action="add",
                section_hint="Блюда в стол" if parts[2] == "table" else None,
            )
            session.pending_menu_edit = PendingMenuEdit(request=request, stage="target")
            return Reply.message(
                "Напишите название блюда или основной продукт, который хотите добавить.",
                [("Отменить", "edit:cancel")],
            )

        if command == "source" and len(parts) == 3:
            result = await asyncio.to_thread(editor.select_source, session, int(parts[2]))
        elif command == "target" and len(parts) == 3:
            result = await asyncio.to_thread(editor.select_target, session, int(parts[2]))
        elif command == "action" and len(parts) == 4:
            result = await asyncio.to_thread(
                editor.edit_item, session, int(parts[3]), parts[2]
            )
        elif command == "cancel":
            result = editor.handle(session, MenuEditRequest(action="cancel"))
        elif command == "undo":
            result = editor.handle(session, MenuEditRequest(action="undo"))
        else:
            return Reply.refuse("Неизвестное действие.")

        if result.changed:
            session.order.status = OrderStatus.MENU_PROPOSED
        return self._edit_reply(session, result)

    def _menu_sections(self, session: StoredSession) -> list[str]:
        return sorted({
            line.section for line in session.estimate.lines
            if line.item_id and line.kind in {"menu", "drink"}
        })

    def _section_choices(self, session: StoredSession) -> list[tuple[str, str]]:
        choices = [
            (section, f"edit:sec:{replies.section_token(section)}")
            for section in self._menu_sections(session)
        ]
        choices.extend([
            ("Добавить блюдо", "edit:add:all"),
            ("Добавить блюдо в стол", "edit:add:table"),
            ("Добавить позицию вручную", "edit:add:manual"),
            ("Отменить последнюю правку", "edit:undo"),
        ])
        return choices

    def _section_items(self, session: StoredSession, token: str) -> Reply:
        section = next(
            (name for name in self._menu_sections(session)
             if replies.section_token(name) == token),
            None,
        )
        if section is None:
            return Reply.refuse("Этого раздела больше нет в меню.")
        choices = [
            (f"{line.name} — {line.quantity:g} шт.", f"edit:item:{line.item_id}")
            for line in session.estimate.lines
            if line.item_id and line.kind in {"menu", "drink"} and line.section == section
        ]
        choices.append(("Назад", "edit:open"))
        return Reply.message(f"Раздел «{section}». Выберите позицию:", choices)

    def _item_actions(self, session: StoredSession, item_id: int) -> Reply:
        line = next(
            (line for line in session.estimate.lines if line.item_id == item_id), None
        )
        if not line:
            return Reply.refuse("Эта позиция уже изменилась.")
        return Reply.message(
            f"{line.name}\nКоличество: {line.quantity:g}",
            [
                ("− 1", f"edit:action:decrease:{item_id}"),
                ("+ 1", f"edit:action:increase:{item_id}"),
                ("Изменить на число", f"edit:action:quantity:{item_id}"),
                ("Заменить", f"edit:action:replace:{item_id}"),
                ("Убрать", f"edit:action:remove:{item_id}"),
                ("Назад", "edit:open"),
            ],
        )

    # ------------------------------------------------------------------- passport

    def expects_document(self, chat_id: int) -> bool:
        """Checked before downloading, so unrelated files never touch the dialog log."""
        return allows(self.db.get_session(chat_id), Action.SEND_PASSPORT)

    async def on_file(
        self, chat_id: int, content: bytes, mime_type: str, filename: str, *,
        message_id: int | None = None,
    ) -> Reply:
        session = self.db.get_session(chat_id)
        if not allows(session, Action.SEND_PASSPORT):
            self._ensure_dialog(session)
            return self._finish(
                session, Reply.message(refusal(session, Action.SEND_PASSPORT))
            )
        dialog_id = self._ensure_dialog(session)
        self.dialog_log.received_file(
            dialog_id, filename, content,
            metadata={"mime_type": mime_type, "telegram_message_id": message_id},
        )
        try:
            session.passport = await self.services.passports.recognize(
                content, mime_type, trace=self._llm_trace(session)
            )
        except (LLMError, ValueError) as error:
            logger.warning("Passport recognition failed: %s", type(error).__name__)
            return self._finish(session, Reply.message(
                "Не удалось уверенно распознать документ. Пришлите более чёткое фото "
                "без бликов или введите реквизиты текстом."
            ))
        session.order.status = OrderStatus.PASSPORT_REVIEW
        return self._finish(session, Reply(
            text=replies.passport_summary(session.passport),
            buttons=replies.passport_keyboard(),
        ))

    async def _passport_from_text(self, session: StoredSession, text: str) -> Reply:
        try:
            session.passport = await self.services.llm.extract_passport_text(
                text, trace=self._llm_trace(session)
            )
        except LLMError as error:
            return Reply.message(self._passport_error_text(error))
        session.order.status = OrderStatus.PASSPORT_REVIEW
        return Reply(
            text=replies.passport_summary(session.passport),
            buttons=replies.passport_keyboard(),
        )

    def _llm_trace(self, session: StoredSession):
        """Keep full model I/O in the restricted dialog archive, never application logs."""
        dialog_id = self._ensure_dialog(session)

        def write(value: dict) -> None:
            self.dialog_log.message(
                dialog_id, direction="system", kind="llm_trace",
                text=f"LLM: {value['operation']}", metadata=value,
            )

        return write

    @staticmethod
    def _passport_error_text(error: LLMError) -> str:
        prefix = "Паспортные реквизиты указаны не полностью: "
        if str(error).startswith(prefix):
            return (
                "Не хватает или не удалось проверить: " + str(error).removeprefix(prefix)
                + ". Укажите ФИО, серию и номер, кем и когда выдан паспорт, код "
                "подразделения, дату и место рождения. Адрес регистрации можно не "
                "указывать. Чтобы вернуться к меню, напишите «отмена»."
            )
        return (
            "Не удалось обработать реквизиты. Проверьте формат и попробуйте ещё раз; "
            "адрес регистрации можно не указывать. Чтобы вернуться к меню, "
            "напишите «отмена»."
        )

    def _leave_passport_flow(self, session: StoredSession) -> Reply:
        session.passport = None
        session.order.status = (
            OrderStatus.MENU_APPROVED if session.estimate else OrderStatus.COLLECTING
        )
        session.order.refresh_status()
        return Reply(
            text="Оформление договора отменено, паспортные данные удалены из заказа. "
                 "Можно вернуться к меню или начать договор заново.",
            buttons=self._default_keyboard(session),
        )

    async def _confirm_passport(self, session: StoredSession) -> Reply:
        if not allows(session, Action.CONFIRM_PASSPORT) or not session.passport:
            return self._refuse(session, Action.CONFIRM_PASSPORT)
        return await self._render_contract(session)

    async def _render_contract(
        self, session: StoredSession, *, reissue: bool = False
    ) -> Reply:
        dialog_id = self._ensure_dialog(session)
        try:
            path = await asyncio.to_thread(
                self.services.contracts.render,
                session.estimate, session.passport, directory=dialog_id,
            )
        except ContractError as error:
            return Reply.message(f"Не удалось сформировать договор: {error}")
        session.order.status = OrderStatus.CONTRACT_READY
        return Reply(documents=[replies.Document(
            Path(path), "Договор (перевыпущен)" if reissue else "Договор"
        )])
