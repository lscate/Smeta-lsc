from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal

from catering_bot import text_match
from catering_bot.business_rules import section_rank
from catering_bot.catalog import MenuCatalog
from catering_bot.models import (
    DishWish,
    EstimateLine,
    EventFormat,
    MenuEditRequest,
    MenuItem,
    Order,
    PendingMenuEdit,
    StoredSession,
)
from catering_bot.planner import MenuPlanner, MenuPlanningError


@dataclass
class MenuEditResult:
    text: str
    choices: list[tuple[str, str]] = field(default_factory=list)
    changed: bool = False


class MenuEditor:
    """Resolve conversational edits against the current draft, then mutate it by item ID."""

    VAGUE_TARGETS = (
        "что-нибудь", "что то", "что-то", "другое", "другим", "на ваше усмотрение",
        "любой вариант", "любое блюдо",
    )

    def __init__(self, catalog: MenuCatalog, planner: MenuPlanner):
        self.catalog = catalog
        self.planner = planner

    @staticmethod
    def _is_animation_station(item: MenuItem) -> bool:
        return "анимация" in MenuPlanner.item_events(item)

    def match_dish_wish(
        self, text: str, session: StoredSession, variants: list[str] | None = None,
    ) -> DishWish:
        """Resolve an explicit dish wish to a few catalog options without the LLM.

        Synonym groups are intentionally narrow: they allow obvious forms such as
        lula kebab → shashlik, while preserving explicit protein as a ranking signal.
        A substitute is surfaced as a proposal and never inserted silently.
        """
        queries = [text, *(variants or []), *self._wish_aliases(text)]
        query = text_match.terms(text)
        normalized = text_match.normalize(text)
        family = None
        if any(word in normalized for word in ("люля", "кебаб", "шашлык", "шашлыч")):
            family = ("люля", "кебаб", "шашлык", "шашлыч", "шампур")
        proteins = {
            "beef": ("говядин", "beef"),
            "veal": ("теля", "veal"),
            "lamb": ("баран", "ягнен"),
            "pork": ("свин",),
            "chicken": ("куриц", "цыплен", "курин"),
        }
        requested_protein = next(
            (key for key, words in proteins.items()
             if any(word in normalized for word in words)), None
        )
        # Matching inspects the full local catalog so an exact dish in another event
        # format can be reported honestly as unavailable for this order.
        items = self.catalog.candidates()
        unique = {item.id: item for item in items}
        ranked: list[tuple[float, int, MenuItem, bool]] = []
        for item in unique.values():
            name = text_match.normalize(item.name)
            lexical_scores = [
                text_match.score(item.name, text_match.terms(variant)) for variant in queries
            ]
            lexical = max(lexical_scores, default=0)
            family_match = bool(family and any(word in name for word in family))
            if lexical <= 0 and not family_match:
                continue
            candidate_protein = next(
                (key for key, words in proteins.items()
                 if any(word in name for word in words)), None
            )
            exact_protein = requested_protein is None or candidate_protein == requested_protein
            score = lexical + (0.7 if family_match else 0)
            if requested_protein:
                score += 1.0 if exact_protein else -0.35
            is_exact = text_match.score(item.name, query) > 0 and exact_protein
            ranked.append((score, item.id, item, is_exact))
        ranked.sort(key=lambda row: (-row[0], row[2].price, row[1]))
        # A wish is only actionable through an item the current order can use.  Keep
        # foreign rows as a fallback for an honest "not available" message, but never
        # let three ineligible fuzzy hits hide a suitable banquet/buffet item.
        eligible = [
            row for row in ranked
            if self._target_allowed(session, row[2])
            and not self._is_animation_station(row[2])
        ]
        platter = [row for row in eligible if row[2].section == "Блюда в стол"]
        candidate_pool = (
            platter if self._is_platter_wish(normalized) and platter
            else eligible or ranked
        )
        selected = candidate_pool[:3]
        status = "not_found"
        if selected:
            status = "exact" if selected[0][3] else "substitute"
        return DishWish(
            text=text.strip(), search_variants=list(variants or []),
            candidate_item_ids=[row[1] for row in selected],
            match_status=status,
            format_eligible=bool(eligible),
        )

    @staticmethod
    def _wish_aliases(text: str) -> list[str]:
        """Catalog-oriented variants for the common names in a client menu list."""
        normalized = text_match.normalize(text)
        aliases: list[str] = []
        if "мясн" in normalized and any(word in normalized for word in ("тарел", "нарез")):
            aliases.append("мясное ассорти")
        if "сыр" in normalized and any(word in normalized for word in ("тарел", "нарез")):
            aliases.append("ассорти сыров")
        if "овощ" in normalized and any(word in normalized for word in ("тарел", "нарез")):
            aliases.append("овощное ассорти")
        if "фрукт" in normalized and any(word in normalized for word in ("тарел", "нарез")):
            aliases.append("фруктовая тарелка")
        if "пирог" in normalized:
            if "капут" in normalized or "капуст" in normalized:
                aliases.append("пирожок капуста")
            elif "яблок" in normalized:
                aliases.append("пирожок яблоко")
            else:
                aliases.append("пирожок")
        if "плов" in normalized:
            aliases.append("плов")
        if "люля" in normalized or "кебаб" in normalized:
            aliases.append("шашлычок телятина")
        return aliases

    @staticmethod
    def _is_platter_wish(normalized: str) -> bool:
        return any(word in normalized for word in ("тарел", "нарез", "ассорт"))

    @staticmethod
    def from_replacements(replacements: dict[str, str]) -> list[MenuEditRequest]:
        return [
            MenuEditRequest(action="replace", source=source, target=target)
            for source, target in replacements.items()
        ]

    REPLACE_PATTERN = (
        r"(?<!не )\b(?:заменить|замени|замените|поменять|поменяй|поменяйте)\s+"
        r"([^.!;\n]+?)\s+на\s+([^.!;\n]+)"
    )

    @classmethod
    def parse_replacements(cls, text: str) -> dict[str, str]:
        """Explicit «замени X на Y» pairs written in plain text."""
        return {
            source.strip(' «»"'): target.strip(' «»"')
            for source, target in re.findall(cls.REPLACE_PATTERN, text, flags=re.I)
        }

    @classmethod
    def parse_text(cls, text: str) -> list[MenuEditRequest]:
        """Fallback for when the model returns no menu_actions of its own.

        This is the only place that reads edit intent out of raw text; the planner no
        longer has a competing copy of it.
        """
        normalized = text_match.normalize(text)
        replacements = cls.parse_replacements(text)
        if replacements:
            return cls.from_replacements(replacements)
        match = re.search(
            r"\b(?:убери|убрать|удали|удалить|исключи|исключить)\s+([^.!;\n]+)",
            normalized,
        )
        if match:
            return [MenuEditRequest(action="remove", source=match.group(1).strip())]
        match = re.search(r"\b(?:добавь|добавить)\s+([^.!;\n]+)", normalized)
        if match:
            raw = match.group(1)
            section_hint = "Блюда в стол" if re.search(r"\b(?:в|на) стол\b", raw) else None
            return [MenuEditRequest(
                action="add", target=raw.strip(), section_hint=section_hint
            )]
        if re.search(r"\b(?:отмени|отменить)\b", normalized):
            return [MenuEditRequest(action="cancel")]
        return []

    def answer_pending_text(self, session: StoredSession, text: str) -> MenuEditResult:
        pending = session.pending_menu_edit
        if not pending:
            return MenuEditResult("Нет незавершённого изменения меню.")
        if re.search(r"\b(?:отмена|отмени|отменить|не надо)\b", text.casefold()):
            return self.handle(session, MenuEditRequest(action="cancel"))
        if pending.stage == "manual":
            return self._apply_manual_line(session, text)
        if pending.stage == "quantity":
            return self._apply_quantity_delta(session, pending.selected_source_id, text)
        candidate_ids = (
            pending.source_candidates if pending.stage == "source" else pending.target_candidates
        )
        terms = self._terms(self._query(text))
        matches = []
        for item_id in candidate_ids:
            item = self.catalog.get(item_id)
            if item and terms and self._matches(item.name, terms):
                matches.append(item_id)
        if len(matches) == 1:
            return self.select_source(session, matches[0]) if pending.stage == "source" else (
                self.select_target(session, matches[0])
            )
        if pending.stage == "target" and pending.selected_source_id:
            request = pending.request.model_copy(update={"target": text, "target_item_id": None})
            queued = pending.queued
            session.pending_menu_edit = None
            result = self._with_source(session, request, pending.selected_source_id)
            if session.pending_menu_edit:
                session.pending_menu_edit.queued = queued
            return result
        if pending.stage == "target" and pending.request.action == "add":
            request = pending.request.model_copy(update={"target": text})
            session.pending_menu_edit = None
            return self._resolve_add(session, request)
        return MenuEditResult(
            "Не смог однозначно сопоставить ответ. Выберите один из вариантов кнопкой.",
            self._pending_choices(session),
        )

    def handle_many(
        self, session: StoredSession, requests: list[MenuEditRequest], *,
        fulfill_explicit_wishes: bool = False,
    ) -> MenuEditResult:
        texts: list[str] = []
        changed = False
        for index, request in enumerate(requests):
            result = (
                self._resolve_add(session, request, explicit_wish=True)
                if fulfill_explicit_wishes and request.action == "add"
                else self.handle(session, request)
            )
            texts.append(result.text)
            changed = changed or result.changed
            if session.pending_menu_edit:
                session.pending_menu_edit.queued = requests[index + 1:]
                return MenuEditResult("\n".join(texts), result.choices, changed)
        return MenuEditResult("\n".join(texts) or "Нет изменений меню.", changed=changed)

    def is_buffet_animation_request(
        self, text: str, order: Order, *, item_id: int | None = None
    ) -> bool:
        """Whether an add request targets an animation entry on a buffet."""
        if EventFormat.BUFFET not in order.all_formats:
            return False
        if item_id is not None:
            item = self.catalog.get(item_id)
            return bool(item and self._is_animation_station(item))
        normalized = text_match.normalize(text)
        animation_terms = any(
            marker in normalized for marker in ("анимаци", "станц")
        ) and not any(marker in normalized for marker in ("кофе", "чай", "лимонад"))
        # «Шашлычки на горячее» are ordinary food, not an animation station. Only
        # station vocabulary routes a request to the animation chooser.
        return animation_terms

    @staticmethod
    def parse_buffet_animation_request(
        text: str, order: Order
    ) -> MenuEditRequest | None:
        """Turn an explicit buffet-station mention into an add action.

        A permission such as «станцию с шашлыком можно» is still a request to choose
        that station, not permission for the planner to add any unrelated animation.
        This deterministic fallback is intentionally limited to explicit station,
        grill, or animation wording; a plain hot-dish request remains a menu request.
        """
        if EventFormat.BUFFET not in order.all_formats:
            return None
        normalized = text_match.normalize(text)
        station_mentioned = any(
            marker in normalized for marker in ("станц", "анимац", "жаровн", "офир")
        )
        if not station_mentioned:
            return None
        if re.search(
            r"(?:без|не\s+(?:нужн|надо|хоч))\s+(?:этой\s+)?"
            r"(?:станц\w*|анимац\w*|жаровн\w*)|"
            r"(?:станц\w*|анимац\w*|жаровн\w*)(?:\s+\w+){0,3}"
            r"\s+не\s+(?:нужн|надо|став)",
            normalized,
        ):
            return None

        requested: list[str] = []
        if any(marker in normalized for marker in ("шашлык", "шашлыч")):
            requested.append("шашлык")
        if any(marker in normalized for marker in (
            "морепродукт", "кревет", "гребеш", "кальмар", "мид",
        )):
            requested.append(
                "жаровня морепродукты" if "жаровн" in normalized else "морепродукты"
            )
        if not requested and any(
            marker in normalized for marker in ("гриль", "барбекю", "мангал")
        ):
            requested.append("гриль")
        target = " или ".join(requested) if requested else "анимационная станция"
        return MenuEditRequest(action="add", target=target, section_hint="Анимация")

    def handle(self, session: StoredSession, request: MenuEditRequest) -> MenuEditResult:
        if request.action == "cancel":
            session.pending_menu_edit = None
            return MenuEditResult("Незавершённое изменение меню отменено.")
        if request.action == "undo":
            if not session.estimate_history:
                return MenuEditResult("Нет изменений меню, которые можно отменить.")
            session.estimate = session.estimate_history.pop()
            # The snapshot carries a deep copy of the order. Re-point it at the live one,
            # otherwise every later export would render the order as it was back then.
            session.estimate.order = session.order
            session.pending_menu_edit = None
            return MenuEditResult("Последнее изменение меню отменено.", changed=True)
        if not session.estimate:
            raise MenuPlanningError("Сначала составьте меню, затем его можно редактировать.")

        if request.action == "add":
            if request.target_item_id:
                return self._apply_add(session, request.target_item_id)
            return self._resolve_add(session, request)

        candidates = self._source_candidates(session, request)
        if not candidates:
            return MenuEditResult(
                f"Не нашёл «{request.source or 'эту позицию'}» в текущем меню. "
                "Откройте «Редактировать меню» и выберите блюдо из списка."
            )
        if len(candidates) > 1:
            session.pending_menu_edit = PendingMenuEdit(
                request=request,
                stage="source",
                source_candidates=[line.item_id for line in candidates if line.item_id],
            )
            return MenuEditResult(
                "Нашлось несколько подходящих позиций. Какую вы имеете в виду?",
                [(line.name, f"edit:source:{line.item_id}") for line in candidates if line.item_id]
                + [("Отменить", "edit:cancel")],
            )
        return self._with_source(session, request, candidates[0].item_id)

    def select_source(self, session: StoredSession, item_id: int) -> MenuEditResult:
        pending = session.pending_menu_edit
        if not pending or pending.stage != "source" or item_id not in pending.source_candidates:
            return MenuEditResult("Это уточнение уже неактуально. Откройте редактор меню заново.")
        queued = pending.queued
        session.pending_menu_edit = None
        result = self._with_source(session, pending.request, item_id)
        if session.pending_menu_edit:
            session.pending_menu_edit.queued = queued
        elif queued:
            followup = self.handle_many(session, queued)
            if followup.choices:
                return MenuEditResult(
                    result.text + "\n" + followup.text,
                    followup.choices,
                    result.changed or followup.changed,
                )
            result.text += "\n" + followup.text
            result.changed = result.changed or followup.changed
        return result

    def select_target(self, session: StoredSession, item_id: int) -> MenuEditResult:
        pending = session.pending_menu_edit
        if not pending or pending.stage != "target" or item_id not in pending.target_candidates:
            return MenuEditResult("Этот вариант уже неактуален. Запросите замену заново.")
        source_id = pending.selected_source_id
        budget_station_before_menu = pending.budget_station_before_menu
        queued = pending.queued
        session.pending_menu_edit = None
        result = self._apply_replace(session, source_id, item_id) if source_id else (
            self._apply_add(
                session, item_id,
                budget_station_before_menu=budget_station_before_menu,
            )
        )
        if budget_station_before_menu and not result.changed:
            session.pending_menu_edit = pending
            return MenuEditResult(result.text, self._pending_choices(session))
        if queued:
            followup = self.handle_many(session, queued)
            if followup.choices:
                return MenuEditResult(
                    result.text + "\n" + followup.text,
                    followup.choices,
                    result.changed or followup.changed,
                )
            result.text += "\n" + followup.text
            result.changed = result.changed or followup.changed
        return result

    def edit_item(self, session: StoredSession, item_id: int, action: str) -> MenuEditResult:
        if action == "quantity":
            session.pending_menu_edit = PendingMenuEdit(
                request=MenuEditRequest(action="set_quantity"), stage="quantity",
                selected_source_id=item_id,
            )
            return MenuEditResult(
                "Введите новое количество или изменение: 25, +25 либо -25.",
                [("Отменить", "edit:cancel")],
            )
        request = MenuEditRequest(action=action, source_item_id=item_id)
        if action == "replace":
            request.target = "что-нибудь другое"
        return self.handle(session, request)

    def _source_candidates(
        self, session: StoredSession, request: MenuEditRequest
    ) -> list[EstimateLine]:
        lines = [
            line for line in session.estimate.lines
            if line.item_id and line.kind in {"menu", "drink"}
        ]
        if request.source_item_id:
            return [line for line in lines if line.item_id == request.source_item_id]
        terms = self._terms(request.source or "")
        return [line for line in lines if terms and self._matches(line.name, terms)]

    def _with_source(
        self, session: StoredSession, request: MenuEditRequest, source_id: int | None
    ) -> MenuEditResult:
        if not source_id:
            return MenuEditResult("Не удалось определить строку меню.")
        if request.action == "remove":
            return self._apply_remove(session, source_id)
        if request.action in {"increase", "decrease", "set_quantity"}:
            return self._apply_quantity(session, source_id, request.action, request.quantity)
        if request.action != "replace":
            return MenuEditResult("Эта операция меню пока не поддерживается.")
        if request.target_item_id:
            return self._apply_replace(session, source_id, request.target_item_id)
        candidates = self._target_candidates(session, source_id, request)
        if not candidates:
            return MenuEditResult(
                f"Не нашёл подходящих вариантов для «{request.target or 'другое блюдо'}». "
                "Попробуйте назвать продукт или блюдо точнее."
            )
        if len(candidates) == 1 and not self._is_vague(request.target):
            return self._apply_replace(session, source_id, candidates[0].id)
        session.pending_menu_edit = PendingMenuEdit(
            request=request,
            stage="target",
            selected_source_id=source_id,
            target_candidates=[item.id for item in candidates[:5]],
        )
        source_line = next(
            line for line in session.estimate.lines if line.item_id == source_id
        )
        return MenuEditResult(
            f"Чем заменить «{source_line.name}»?",
            [(self._choice_label(item, session), f"edit:target:{item.id}") for item in candidates[:5]]
            + [("Отменить", "edit:cancel")],
        )

    def _resolve_add(
        self, session: StoredSession, request: MenuEditRequest, *,
        explicit_wish: bool = False,
    ) -> MenuEditResult:
        banquet_stages = {EventFormat.BANQUET, EventFormat.COFFEE_BREAK}
        if (
            request.section_hint == "Блюда в стол"
            and not banquet_stages.intersection(session.order.all_formats)
        ):
            return MenuEditResult(
                "Банкетные блюда в стол нельзя добавлять в фуршет. "
                "Назовите фуршетную закуску или передайте запрос менеджеру."
            )
        reference = request.target or request.source or ""
        candidates = self._catalog_candidates(
            reference, session, request.section_hint, request.search_variants,
            include_used=explicit_wish,
        )
        if explicit_wish:
            # Buffet animation has a dedicated picker so a generic food wish for
            # «шашлык» cannot turn into an unrelated skewer canapé.
            if (
                request.section_hint == "Анимация"
                or self.is_buffet_animation_request(reference, session.order)
            ):
                return self._resolve_add(session, request)
            wish = next((wish for wish in session.dish_wishes if
                         self._normalize(wish.text) == self._normalize(reference)), None)
            wish_items = [self.catalog.get(item_id) for item_id in
                          (wish.candidate_item_ids if wish else [])]
            wish_items = [item for item in wish_items if item and
                          self._target_allowed(session, item)]
            if wish_items:
                candidates = wish_items
            if not candidates:
                return MenuEditResult(
                    f"Не нашёл позицию в каталоге для пожелания «{reference}». "
                    "Передал его менеджеру для подбора."
                )
            # `DishWish` is ordered by semantic closeness and then price.  A cheaper
            # unrelated row (vegetarian skewer for a beef lula) is not a substitute.
            selected = candidates[0]
            return self._apply_explicit_wish(session, selected)
        had_catalog_candidates = bool(candidates)
        # A manager explicitly adding a catalog position is authoritative.  Keep all
        # suitable candidates available even when their calculated portion would exceed
        # the remaining budget; recalculate_draft() will expose the overrun as a warning.
        add_candidates = candidates if self.planner.rules.manual_edit_ignores_budget else [
            item for item in candidates if self._add_fits_budget(session, item)
        ]
        existing = [
            line for line in session.estimate.lines
            if line.item_id and line.kind in {"menu", "drink"}
            and self._matches(line.name, self._terms(self._query(reference)))
            and self._existing_increase_fits_budget(session, line)
        ]
        if not add_candidates and not existing and had_catalog_candidates:
            remaining = max(
                (session.order.effective_budget or Decimal(0)) - session.estimate.total,
                Decimal(0),
            )
            return MenuEditResult(
                f"Нашёл подходящие позиции для «{reference}», но они не помещаются "
                f"в оставшийся бюджет {remaining:,.0f} ₽. Не добавлял их в меню."
            )
        if not add_candidates and not existing:
            return MenuEditResult("Не нашёл подходящих позиций для добавления. Уточните блюдо.")
        session.pending_menu_edit = PendingMenuEdit(
            request=request, stage="target",
            target_candidates=[item.id for item in add_candidates[:5]]
        )
        choices = [
            (f"Увеличить: {line.name}", f"edit:action:increase:{line.item_id}")
            for line in existing[:3]
        ]
        choices.extend((
            self._choice_label(item, session), f"edit:target:{item.id}"
        ) for item in add_candidates[:5])
        choices.append(("Отменить", "edit:cancel"))
        return MenuEditResult(
            (
                "Похожая позиция уже есть в меню. Можно увеличить её количество или "
                "добавить новую:"
                if existing else "Выберите позицию для добавления:"
            ),
            choices,
        )

    def _add_fits_budget(self, session: StoredSession, item: MenuItem) -> bool:
        budget = session.order.effective_budget
        if budget is None or session.estimate is None:
            return True
        menu = self._menu_lines(session)
        quantity = Decimal(1) if self._is_animation_station(item) else (
            self.planner.portions_for(session.order, item, menu)
        )
        line = self.planner._spread_commission(
            [self.planner._line(item, quantity)],
            commission_percent=self.planner.commission_for(session.order),
        )[0]
        limit = budget + self.planner.rules.manual_budget_overrun_tolerance
        return session.estimate.total + line.total <= limit

    def _existing_increase_fits_budget(
        self, session: StoredSession, line: EstimateLine
    ) -> bool:
        budget = session.order.effective_budget
        if (
            self.planner.rules.manual_edit_ignores_budget
            or budget is None
            or session.estimate is None
        ):
            return True
        return session.estimate.total + line.unit_price <= (
            budget + self.planner.rules.manual_budget_overrun_tolerance
        )

    def _target_candidates(
        self, session: StoredSession, source_id: int, request: MenuEditRequest
    ) -> list[MenuItem]:
        source = self.catalog.get(source_id)
        if not source:
            return []
        query = "" if self._is_vague(request.target) else self._query(request.target or "")
        # A replacement can deliberately move to another menu section.
        items = self._catalog_candidates(query, session, include_used=False)
        return self._rank(items, session, source, query)

    def _catalog_candidates(
        self, text: str, session: StoredSession, section_hint: str | None = None,
        search_variants: list[str] | None = None, *, include_used: bool = False,
    ) -> list[MenuItem]:
        if section_hint == "Анимация" or self.is_buffet_animation_request(text, session.order):
            stations = self.catalog.candidates(event="Анимация", section="Анимация")
            requested_groups = self._animation_request_groups(text)
            if requested_groups:
                stations = [
                    item for item in stations
                    if any(self._matches_animation_group(item.name, group)
                           for group in requested_groups)
                ]
            candidates = self._rank(
                stations, session, None, allow_buffet_animation=True
            )
            if requested_groups:
                candidates.sort(key=lambda item: (
                    -sum(self._matches_animation_group(item.name, group)
                         for group in requested_groups),
                    item.price,
                    item.id,
                ))
            return candidates
        queries = [text, *(search_variants or [])]
        items: list[MenuItem] = []
        for event in self._catalog_events(session.order):
            for candidate_query in queries:
                items.extend(self.catalog.search(
                    self._query(candidate_query),
                    event=event,
                    section=section_hint,
                    cheapest_first=True,
                    limit=100,
                ))
        deduped = list({item.id: item for item in items}.values())
        # Rank against the original wish first so an LLM synonym cannot outrank an
        # exact catalog match. Variants only broaden recall.
        return self._rank(
            deduped, session, None, self._query(text), include_used=include_used
        )

    def _apply_explicit_wish(
        self, session: StoredSession, item: MenuItem
    ) -> MenuEditResult:
        """Put a named wish into the manager's draft, independent of budget."""
        menu = self._menu_lines(session)
        existing = next((line for line in menu if line.item_id == item.id), None)
        if self._is_animation_station(item):
            quantity = Decimal(1)
            section = "Анимация"
        elif self.planner._is_shared_portion(item):
            quantity = self.planner.portions_for(session.order, item, menu)
            section = "Блюда в стол"
        else:
            quantity = Decimal(math.ceil(
                (session.order.guest_count or 1)
                * float(self.planner.rules.explicit_wish_portion_ratio)
            ))
            section = item.section
        if existing and existing.quantity >= quantity:
            return MenuEditResult(
                f"Пожелание «{item.name}» уже учтено в меню ({existing.quantity:g} шт.)."
            )
        if existing:
            menu = [
                line.model_copy(update={"quantity": quantity})
                if line.item_id == item.id else line
                for line in menu
            ]
            verb = "Увеличил"
        else:
            menu.append(self.planner._line(item, quantity).model_copy(
                update={"section": section}
            ))
            verb = "Добавил"
        if not self._commit(session, menu, allow_over_budget=True):
            return MenuEditResult(
                f"Не удалось добавить пожелание «{item.name}» в черновик."
            )
        return MenuEditResult(f"{verb} «{item.name}» — {quantity:g} шт.", changed=True)

    @staticmethod
    def _animation_request_groups(
        text: str,
    ) -> list[tuple[tuple[str, ...], ...]]:
        """Alternative semantic branches in a station request (e.g. skewers OR seafood)."""
        normalized = text_match.normalize(text)
        groups: list[tuple[tuple[str, ...], ...]] = []
        if any(marker in normalized for marker in ("шашлык", "шашлыч")):
            groups.append((("шашлык", "шашлыч"),))
        if any(marker in normalized for marker in (
            "морепродукт", "кревет", "гребеш", "кальмар", "мид",
        )):
            seafood = ("морепродукт", "кревет", "гребеш", "кальмар", "мид")
            if "жаровн" in normalized:
                groups.append((seafood, ("жаровн",)))
            else:
                groups.append((seafood,))
        if not groups and any(
            marker in normalized for marker in ("гриль", "барбекю", "мангал")
        ):
            groups.append((("гриль", "барбекю", "мангал", "жаровн"),))
        return groups

    @staticmethod
    def _matches_animation_group(
        name: str, group: tuple[tuple[str, ...], ...]
    ) -> bool:
        normalized = text_match.normalize(name)
        return all(any(marker in normalized for marker in alternatives)
                   for alternatives in group)

    FORMAT_EVENTS: dict[EventFormat, tuple[str, ...]] = {
        EventFormat.BUFFET: ("Фуршет",),
        EventFormat.DELIVERY: ("Фуршет",),
        EventFormat.BANQUET: ("Банкет",),
        EventFormat.COFFEE_BREAK: ("Кофе-пауза",),
    }

    @classmethod
    def _catalog_events(cls, order: Order) -> tuple[str, ...]:
        """Catalog events for every stage plus banquet/buffet cross-use and drinks.

        A combined «welcome buffet + banquet» order is a single menu to the manager, so a
        replacement offered for a banquet dish must not be limited to the primary format.
        """
        formats = order.all_formats
        events = [event for fmt in formats for event in cls.FORMAT_EVENTS[fmt]]
        # Banquet and buffet items are mutually usable. Delivery continues to use the
        # buffet catalog section, but does not gain banquet items unless the order also
        # explicitly includes a banquet stage.
        if EventFormat.BANQUET in formats:
            events.append("Фуршет")
        if EventFormat.BUFFET in formats:
            events.append("Банкет")
        return tuple(dict.fromkeys([*events, "Напитки"]))

    def _target_allowed(
        self, session: StoredSession, target: MenuItem, source: MenuItem | None = None
    ) -> bool:
        if self._is_animation_station(target):
            return bool(
                source is None
                and session.order.all_formats
                and self.planner._item_allowed_for_order(target, session.order)
            )
        if source:
            return self.planner._item_allowed_for_order(target, session.order)
        allowed = {name.casefold() for name in self._catalog_events(session.order)}
        return bool(MenuPlanner.item_events(target) & allowed)

    def _rank(
        self, items: list[MenuItem], session: StoredSession, source: MenuItem | None,
        query: str = "", *, allow_buffet_animation: bool = False,
        include_used: bool = False,
    ) -> list[MenuItem]:
        """Allowed candidates, most relevant first.

        With an explicit query, textual relevance decides; a vague request falls back to
        the same submenu as the replaced dish and the closest price.
        """
        used = {line.item_id for line in session.estimate.lines if line.item_id}
        result = [
            item for item in items
            if (include_used or item.id not in used)
            and (
                not self._is_animation_station(item)
                or allow_buffet_animation
                and EventFormat.BUFFET in session.order.all_formats
            )
            and self.planner._item_allowed_for_order(item, session.order)
        ]
        query_terms = text_match.terms(query)
        return sorted(result, key=lambda item: (
            -round(text_match.score(item.name, query_terms), 3) if query_terms else 0,
            0 if source and item.submenu1 == source.submenu1 else 1,
            abs(item.price - source.price) if source else item.price,
            item.id,
        ))

    def _apply_replace(self, session: StoredSession, source_id: int, target_id: int) -> MenuEditResult:
        target = self.catalog.get(target_id)
        if not target:
            return MenuEditResult("Выбранное блюдо больше не найдено в каталоге.")
        menu = self._menu_lines(session)
        index = next((i for i, line in enumerate(menu) if line.item_id == source_id), None)
        if index is None:
            return MenuEditResult("Исходная строка уже изменилась. Выберите её заново.")
        previous = menu[index]
        source = self.catalog.get(source_id)
        if not self._target_allowed(session, target, source):
            return MenuEditResult("Для замены можно выбрать только блюдо того же формата.")
        if self._is_animation_station(target) and previous.section != "Анимация":
            return MenuEditResult("Анимационную станцию нельзя использовать как обычное блюдо.")
        if any(line.item_id == target_id for line in menu if line.item_id != source_id):
            return MenuEditResult(f"«{target.name}» уже есть в меню.")
        menu[index] = self.planner._line(target, previous.quantity, kind=previous.kind).model_copy(
            update={"section": previous.section}
        )
        if not self._commit(
            session, menu,
            allow_over_budget=self.planner.rules.manual_edit_ignores_budget,
        ):
            return self._budget_rejection(session, target.name)
        return MenuEditResult(f"Заменил «{previous.name}» на «{target.name}».", changed=True)

    def _apply_add(
        self, session: StoredSession, item_id: int, *,
        budget_station_before_menu: bool = False,
    ) -> MenuEditResult:
        item = self.catalog.get(item_id)
        if not item:
            return MenuEditResult("Выбранное блюдо больше не найдено в каталоге.")
        if not self._target_allowed(session, item):
            return MenuEditResult("Это блюдо относится к другому формату мероприятия.")
        menu = self._menu_lines(session)
        existing = next((line for line in menu if line.item_id == item_id), None)
        if existing:
            return self._apply_quantity(session, item_id, "increase", Decimal(1))
        if self._is_animation_station(item):
            previous_animation = session.order.animation_item_id
            previous_include_animation = session.order.include_animation
            station_line = self.planner._line(item, 1).model_copy(
                update={"section": "Анимация"}
            )
            previous_station_index = next(
                (index for index, line in enumerate(menu) if line.section == "Анимация"),
                None,
            )
            if previous_station_index is None:
                menu.append(station_line)
                verb = "Добавил"
            else:
                menu[previous_station_index] = station_line
                verb = "Заменил анимационную станцию на"
            session.order.include_animation = True
            session.order.animation_item_id = item.id
            if budget_station_before_menu:
                try:
                    session.estimate = self.planner.build(
                        session.order, allow_partial=True
                    )
                except MenuPlanningError as error:
                    session.order.include_animation = previous_include_animation
                    session.order.animation_item_id = previous_animation
                    return MenuEditResult(
                        f"Не удалось составить меню с выбранной станцией в рамках бюджета. {error}"
                    )
                session.estimate_history.clear()
                session.pending_menu_edit = None
                return MenuEditResult(
                    f"Добавил «{item.name}» и пересобрал меню с учётом стоимости станции.",
                    changed=True,
                )
            if not self._commit(
                session, menu,
                fit_station_to_budget=not self.planner.rules.manual_edit_ignores_budget,
                allow_over_budget=self.planner.rules.manual_edit_ignores_budget,
            ):
                session.order.include_animation = previous_include_animation
                session.order.animation_item_id = previous_animation
                return self._budget_rejection(session, item.name)
            return MenuEditResult(
                f"{verb} «{item.name}».", changed=True
            )
        # The planner owns the portion policy. The editor used to keep a rule of its own,
        # which is how a salad added by hand arrived at 15 portions in an estimate whose
        # every other dish was already served to all 30 guests.
        quantity = self.planner.portions_for(session.estimate.order, item, menu)
        section = "Блюда в стол" if item.section in {"Блюда в стол", "Хлеб"} else item.section
        menu.append(self.planner._line(item, quantity).model_copy(update={"section": section}))
        if not self._commit(
            session, menu,
            allow_over_budget=self.planner.rules.manual_edit_ignores_budget,
        ):
            return self._budget_rejection(session, item.name)
        return MenuEditResult(f"Добавил «{item.name}» — {quantity:g} шт.", changed=True)

    def _apply_remove(self, session: StoredSession, item_id: int) -> MenuEditResult:
        menu = self._menu_lines(session)
        removed = next((line for line in menu if line.item_id == item_id), None)
        if not removed:
            return MenuEditResult("Эта строка уже отсутствует в меню.")
        self._commit(session, [line for line in menu if line.item_id != item_id])
        return MenuEditResult(f"Убрал «{removed.name}» из меню.", changed=True)

    def _apply_quantity(
        self, session: StoredSession, item_id: int, action: str, quantity: Decimal | None
    ) -> MenuEditResult:
        menu = self._menu_lines(session)
        line = next((line for line in menu if line.item_id == item_id), None)
        if not line:
            return MenuEditResult("Эта строка уже отсутствует в меню.")
        new_quantity = quantity if action == "set_quantity" else line.quantity + (
            Decimal(1) if action == "increase" else Decimal(-1)
        )
        if new_quantity <= 0:
            return self._apply_remove(session, item_id)
        updated = [
            candidate.model_copy(update={"quantity": new_quantity})
            if candidate.item_id == item_id else candidate for candidate in menu
        ]
        if not self._commit(
            session, updated,
            allow_over_budget=self.planner.rules.manual_edit_ignores_budget,
        ):
            return self._budget_rejection(session, line.name)
        return MenuEditResult(f"«{line.name}»: количество {new_quantity:g}.", changed=True)

    def _apply_quantity_delta(
        self, session: StoredSession, item_id: int | None, text: str
    ) -> MenuEditResult:
        if not item_id:
            return MenuEditResult("Эта строка уже неактуальна.")
        raw = text.strip().replace(",", ".")
        try:
            value = Decimal(raw)
        except Exception:
            return MenuEditResult("Введите число: 25, +25 либо -25.")
        if raw.startswith(("+", "-")):
            line = next((line for line in self._menu_lines(session) if line.item_id == item_id), None)
            if not line:
                return MenuEditResult("Эта строка уже отсутствует в меню.")
            return self._apply_quantity(session, item_id, "set_quantity", line.quantity + value)
        if value <= 0:
            return MenuEditResult("Количество должно быть больше нуля.")
        return self._apply_quantity(session, item_id, "set_quantity", value)

    def _apply_manual_line(self, session: StoredSession, text: str) -> MenuEditResult:
        parts = [part.strip() for part in re.split(r"[;\n]", text) if part.strip()]
        if len(parts) != 4:
            return MenuEditResult("Нужны четыре значения: название; цена; вес в граммах; количество.")
        name, raw_price, raw_output, raw_quantity = parts
        try:
            price = Decimal(raw_price.replace(" ", "").replace(",", "."))
            output = Decimal(raw_output.replace(" ", "").replace(",", "."))
            quantity = Decimal(raw_quantity.replace(" ", "").replace(",", "."))
        except Exception:
            return MenuEditResult("Цена, вес и количество должны быть числами.")
        if not name or price < 0 or output < 0 or quantity <= 0:
            return MenuEditResult("Название заполните, цену и вес укажите неотрицательными, количество — больше нуля.")
        section = self._manual_line_section(name, self._menu_lines(session))
        line = EstimateLine(
            section=section, name=name, output=output, quantity=quantity,
            unit_price=price, unit="гр", kind="menu",
        )
        if not self._commit(session, [*self._menu_lines(session), line], allow_over_budget=True):
            return MenuEditResult("Не удалось добавить ручную позицию.")
        return MenuEditResult(
            f"Добавил вручную «{name}» в раздел «{section}» — {quantity:g} шт.",
            changed=True,
        )

    def _manual_line_section(
        self, name: str, current: list[EstimateLine],
    ) -> str:
        """Choose a normal estimate section for a manager-created menu row."""
        terms = text_match.terms(name)
        scored = [
            (text_match.score(item.name, terms), item.section)
            for item in self.catalog.candidates()
        ] if terms else []
        best_score = max((score for score, _ in scored), default=0.0)
        if best_score > 0:
            sections = {section for score, section in scored if score == best_score}
            present = {
                line.section for line in current
                if line.kind in {"menu", "drink"}
            }
            return min(
                sections,
                key=lambda section: (
                    section not in present,
                    section_rank(section, "menu"),
                    section,
                ),
            )

        normalized = text_match.normalize(name)
        for section, markers in self.planner.rules.manual_line_section_keywords:
            if any(marker in normalized for marker in markers):
                return section
        return self.planner.rules.manual_line_default_section

    def _commit(
        self, session: StoredSession, menu_lines: list[EstimateLine], *,
        fit_station_to_budget: bool = False,
        allow_over_budget: bool = False,
    ) -> bool:
        estimate = self.planner.recalculate_draft(
            session.order, menu_lines,
            fit_station_to_budget=fit_station_to_budget,
        )
        budget = session.order.effective_budget
        previous_total = session.estimate.total if session.estimate else Decimal(0)
        if not allow_over_budget and budget is not None and estimate.total > (
            budget + self.planner.rules.manual_budget_overrun_tolerance
        ) and estimate.total > previous_total:
            return False
        if session.estimate:
            session.estimate_history.append(session.estimate.model_copy(deep=True))
            session.estimate_history = session.estimate_history[-10:]
        session.estimate = estimate
        session.pending_menu_edit = None
        return True

    @staticmethod
    def _budget_rejection(session: StoredSession, item_name: str) -> MenuEditResult:
        budget = session.order.effective_budget
        total = session.estimate.total if session.estimate else Decimal(0)
        remaining = max((budget or total) - total, Decimal(0))
        return MenuEditResult(
            f"Не добавил «{item_name}»: позиция не помещается в бюджет. "
            f"Остаток сейчас — {remaining:,.0f} ₽."
        )

    @staticmethod
    def _menu_lines(session: StoredSession) -> list[EstimateLine]:
        return [
            line.model_copy(deep=True) for line in session.estimate.lines
            if line.kind in {"menu", "drink"}
        ]

    @classmethod
    def _is_vague(cls, text: str | None) -> bool:
        normalized = (text or "").casefold().replace("ё", "е")
        return not normalized or any(marker in normalized for marker in cls.VAGUE_TARGETS)

    @staticmethod
    def _mentions(text: str, needle: str) -> bool:
        return needle in text_match.normalize(text)

    @staticmethod
    def _terms(text: str) -> list[str]:
        return text_match.terms(text)

    @staticmethod
    def _matches(name: str, terms: list[str]) -> bool:
        return text_match.matches(name, terms)

    @staticmethod
    def _query(text: str) -> str:
        return " ".join(text_match.terms(text))

    @staticmethod
    def _normalize(text: str) -> str:
        return " ".join(text_match.normalize(text).split())

    def _choice_label(self, item: MenuItem, session: StoredSession | None = None) -> str:
        name = item.name if len(item.name) <= 42 else item.name[:39] + "…"
        percent = self.planner.commission_for(session.order) if session else self.planner.commission_percent
        multiplier = Decimal(1) + percent / Decimal(100)
        price = (item.price * multiplier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        return f"{name} — {price:g} ₽"

    def _pending_choices(self, session: StoredSession) -> list[tuple[str, str]]:
        pending = session.pending_menu_edit
        if not pending:
            return []
        ids = pending.source_candidates if pending.stage == "source" else pending.target_candidates
        kind = "source" if pending.stage == "source" else "target"
        choices = []
        for item_id in ids:
            item = self.catalog.get(item_id)
            if item:
                choices.append((self._choice_label(item, session), f"edit:{kind}:{item_id}"))
        choices.append(("Отменить", "edit:cancel"))
        return choices
