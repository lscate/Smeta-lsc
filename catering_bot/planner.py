from __future__ import annotations

import math
import random
import re
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from catering_bot import text_match
from catering_bot.business_rules import (
    DEFAULT_RULES,
    FISH_PROTEINS,
    MEAT_PROTEINS,
    BusinessRules,
    PriceSegment,
    section_rank,
    segment_for,
)
from catering_bot.catalog import MenuCatalog
from catering_bot.menu_exclusions import ExclusionGroup, MenuExclusions, load_exclusions
from catering_bot.models import (
    Estimate,
    EstimateLine,
    EventFormat,
    MenuConstraint,
    MenuItem,
    Order,
)
from catering_bot.tag_profile import MenuTagIndex, TagProfile

MEAT = "meat"
FISH = "fish"

PROTEIN_FAMILIES: dict[str, frozenset[str]] = {MEAT: MEAT_PROTEINS, FISH: FISH_PROTEINS}

# Which format wins when one event has several stages. A welcome buffet before a banquet
# is still staffed, served and delivered as a banquet; charging both would double every
# operational line of a single crew arriving once.
FORMAT_WEIGHT: dict[EventFormat, int] = {
    EventFormat.DELIVERY: 0,
    EventFormat.COFFEE_BREAK: 1,
    EventFormat.BUFFET: 2,
    EventFormat.BANQUET: 3,
}


@dataclass(frozen=True)
class Slot:
    """One position of a category the planner has to fill.

    A category is expressed as a list of slots rather than a count, because the owner's
    rules constrain the positions individually — «half meat, half fish» — while the
    price level and the spread limit constrain them jointly.
    """

    sections: tuple[str, ...] = ()
    submenu: str | None = None
    query: str = ""
    protein: str | None = None


# Tag groups that make one category monotonous when repeated. Protein is deliberately
# absent: the meat/fish alternation is already decided slot by slot.
DIVERSITY_CATEGORIES = frozenset({"cuisine", "ingredient", "character", "cooking"})

# Search variants are supplied by an LLM and may contain broad descriptions such as
# «мини-закуски».  Those words are useful as a human hint, but must not make every
# «мини» item in a section a preferred dish.  A variant containing only these generic
# terms is ignored for preference ranking; concrete category variants remain active.
GENERIC_PREFERENCE_TERMS = frozenset({
    "мин", "закуск", "горяч", "блюд", "позиц", "штук", "порц",
})


# The model returns human-readable category names; these aliases keep the planner's
# choices deterministic and prevent a phrase such as «только холодное» from being
# treated as a vague preference.
MENU_SECTION_ALIASES: dict[str, frozenset[str]] = {
    "холодные закуски": frozenset({"Холодные закуски"}),
    "холодное": frozenset({"Холодные закуски"}),
    "салат": frozenset({"Салат"}),
    "салаты": frozenset({"Салат"}),
    "горячие закуски": frozenset({"Горячие закуски"}),
    "горячие блюда": frozenset({"Горячие блюда"}),
    "горячее": frozenset({"Горячие закуски", "Горячие блюда"}),
    "десерт": frozenset({"Десерт"}),
    "десерты": frozenset({"Десерт"}),
    "блюда в стол": frozenset({"Блюда в стол"}),
}

SECTION_QUANTITY_ALIASES: dict[str, frozenset[str]] = {
    "Холодные закуски": frozenset({"Холодные закуски"}),
    "Салат": frozenset({"Салат"}),
    "Горячие блюда": frozenset({"Горячие блюда"}),
    "Гарниры": frozenset({"Гарниры"}),
    "Брускетты": frozenset({"Брускетты", "Брускет"}),
}


SHARED_PLATE_GROUPS: dict[str, tuple[str, str, str, str]] = {
    "pickles": ("солений", "Банкет", "Блюда в стол", r"солен\w*|солень\w*"),
    "meat": ("мясное ассорти", "Банкет", "Блюда в стол", r"мясн\w*|колбас\w*"),
    "cheese": ("ассорти сыров", "Банкет", "Блюда в стол", r"сыр\w*"),
    "vegetables": ("овощное ассорти", "Банкет", "Блюда в стол", r"овощн\w*"),
    "fruit": ("фруктовая тарелка", "Фуршет", "Блюда в стол", r"фрукт\w*"),
    "bread": ("хлебная корзина", "Банкет", "Хлеб", r"хлеб\w*"),
    "fish": ("рыбное ассорти", "Банкет", "Блюда в стол", r"рыбн\w*"),
}


class MenuPlanningError(RuntimeError):
    pass


class MenuPlanner:
    def __init__(
        self,
        catalog: MenuCatalog,
        *,
        rules: BusinessRules = DEFAULT_RULES,
        commission_percent: Decimal = Decimal("10"),
        tags: MenuTagIndex | None = None,
        exclusions: MenuExclusions | None = None,
    ):
        self.catalog = catalog
        self.rules = rules
        self.commission_percent = commission_percent
        # Semantic tags are an optional layer: an unmarked catalog simply produces empty
        # tag sets, and every rule below then behaves exactly as it did before them.
        self.tags = tags or MenuTagIndex(catalog.database)
        # Catalog groups the planner may never propose on its own. Unlike the tags this
        # is not optional: missing it would silently return the garnish and the sea
        # urchin to every automatic draft.
        self.exclusions = exclusions if exclusions is not None else load_exclusions()
        self._profile_cache: tuple[str, TagProfile] | None = None
        self._exclusion_cache: tuple[tuple, tuple[ExclusionGroup, ...]] | None = None

    STAGE_BUILDERS = {
        EventFormat.BUFFET: "_buffet",
        EventFormat.BANQUET: "_banquet",
        EventFormat.COFFEE_BREAK: "_coffee_break",
        EventFormat.DELIVERY: "_delivery",
    }

    def build(
        self,
        order: Order,
        *,
        variation_seed: int | None = None,
        avoid_item_ids: Iterable[int] = (),
        allow_partial: bool = False,
        preferred_item_ids: Iterable[int] = (),
        explicit_menu_only: bool = False,
    ) -> Estimate:
        if order.missing_estimate_fields:
            raise MenuPlanningError(
                "Для расчёта не хватает: " + ", ".join(order.missing_estimate_fields)
            )
        # One event can consist of several stages — a welcome buffet before a banquet is
        # the usual wedding. Each stage picks its own food with its own catalog event and
        # its own rules; everything shared by the whole evening — table plates, drinks,
        # animation, staff, serving and delivery — is added once, below.
        # A tagging run or a manual review must reach the running bot without a restart;
        # this is one cheap query per estimate, not per dish.
        self.tags.refresh()
        used: set[int] = set()
        avoided = set(avoid_item_ids)
        rng = random.Random(variation_seed) if variation_seed is not None else None
        commission_percent = self.commission_for(order)
        lines: list[EstimateLine] = []
        warnings: list[str] = []
        # Operational costs are known before any dish is picked.  Reserve them first so
        # the food level and its price ceiling reflect the money actually left for food.
        operations = self._operational_lines(order)
        drinks, drink_warnings = self._drink_lines(order, used)
        animation, animation_warnings = self._animation_lines(order, used, rng)
        reserved = self._spread_commission(
            [*operations, *drinks, *animation], commission_percent=commission_percent
        )
        reserved_total = sum((line.total for line in reserved), Decimal(0))
        budget = order.effective_budget
        food_budget = max((budget or Decimal(0)) - reserved_total, Decimal(0))
        planning_order = order.model_copy(update={
            "budget_total": food_budget,
            "budget_min_total": None,
            "budget_per_person": None,
        })
        if budget is not None and food_budget == 0 and not allow_partial:
            raise MenuPlanningError(
                "Невозможно составить полноценное меню: персонал, сервировка, "
                "логистика, напитки и анимация уже стоят "
                f"{reserved_total:,.0f} ₽ при бюджете {budget:,.0f} ₽. "
                "Еду не добавляли, чтобы не выдавать дополнительные позиции за меню. "
                "Уменьшите эти позиции или увеличьте бюджет."
            )
        if budget is not None and food_budget == 0:
            warnings.append(
                "На блюда не осталось бюджета после обязательных расходов; "
                "показываю только то, что уже помещается в лимит."
            )
        warnings.extend(drink_warnings)
        warnings.extend(animation_warnings)
        if taxi_notice := self._taxi_notice(order):
            warnings.append(taxi_notice)
        if order.menu_sections and not self.requested_sections(order):
            warnings.append(
                "Не распознаны запрошенные категории: "
                f"{', '.join(order.menu_sections)}. Меню не дополнено другими категориями."
            )
        # The mandatory table plates are reserved first: they are named dishes the client
        # can only switch off explicitly, so a stage must not consume one of them by
        # accident and leave the group unfilled.
        if (food_budget > 0 or budget is None) and not explicit_menu_only:
            shared, shared_warnings = self._shared_lines(planning_order, used)
            for stage in planning_order.all_formats:
                builder = getattr(self, self.STAGE_BUILDERS[stage])
                stage_lines, stage_warnings = builder(planning_order, used, avoided, rng)
                lines.extend(stage_lines)
                warnings.extend(stage_warnings)

            lines.extend(shared)
            warnings.extend(shared_warnings)
            lines.extend(animation)
        lines.extend(drinks)
        lines.extend(operations)
        lines = self._spread_commission(lines, commission_percent=commission_percent)
        # This mode is an empty canvas for the editor while it applies the client's
        # named wishes one by one.  Do not let the minimum-weight corrector invent
        # food here: only the selected wishes may form that draft.
        if explicit_menu_only:
            budget_warnings = []
        else:
            lines, budget_warnings = self._fit_to_budget(
                lines, order, avoid_item_ids=avoided
            )
        over_limit = next(
            (
                warning for warning in budget_warnings
                if warning.startswith("Расчёт превышает допустимый лимит на ")
            ),
            None,
        )
        if allow_partial:
            lines, omitted = self._partial_fit_to_budget(
                lines, order, preferred_item_ids=set(preferred_item_ids)
            )
            budget_warnings = [
                warning for warning in budget_warnings
                if not warning.startswith("Расчёт превышает допустимый лимит на ")
            ]
            if omitted:
                warnings.append(
                    "Базовый автоподбор исключил из-за бюджета: "
                    + "; ".join(omitted) + "."
                )
            remaining_total = sum((line.total for line in lines), Decimal(0))
            if remaining_total > (
                order.effective_budget + self.rules.manual_budget_overrun_tolerance
            ):
                raise MenuPlanningError(
                    "Даже обязательные расходы превышают бюджет; сначала уменьшите "
                    "обслуживание, сервировку или логистику."
                )
            over_limit = None
        has_regular_food = any(
            line.kind == "menu"
            and line.section not in {"Блюда в стол", "Хлеб", "Анимация"}
            for line in lines
        )
        if over_limit and not has_regular_food:
            raise MenuPlanningError(
                "Обязательные расходы и блюда в стол уже превышают бюджет, а "
                f"доступных по цене блюд основного меню нет. {over_limit} "
                "Уточните необходимость обслуживания и других расходов или увеличьте бюджет."
            )
        lines, quantity_warnings = self._apply_section_quantities(lines, order)
        warnings.extend(quantity_warnings)
        lines, fixed_quantity_warnings = self._fill_fixed_quantities_to_minimum_weight(
            lines, order
        )
        warnings.extend(fixed_quantity_warnings)
        if order.effective_budget and self.food_weight(lines) >= self.minimum_food_weight(order):
            target = (order.target_budget or order.effective_budget) * self.rules.budget_target_ratio
            current_total = sum((line.total for line in lines), Decimal(0))
            if current_total < target:
                lines, _, added = self._widen_to_budget(
                    lines, order, order.effective_budget, target
                )
                if added:
                    warnings.append(
                        "Состав расширен до бюджета с сохранением заданных количеств: "
                        + "; ".join(added) + "."
                    )
                    lines, repeat_quantity_warnings = self._apply_section_quantities(lines, order)
                    lines, repeat_fill_warnings = self._fill_fixed_quantities_to_minimum_weight(
                        lines, order
                    )
                    warnings.extend(repeat_quantity_warnings)
                    warnings.extend(repeat_fill_warnings)
            current_total = sum((line.total for line in lines), Decimal(0))
            if current_total < target:
                lines, current_total, grown = self._top_up_existing_food(
                    lines, order, order.effective_budget, target
                )
                if grown:
                    warnings.append(
                        "Бюджет дополнительно заполнен порциями уже выбранных пожеланных "
                        "блюд: " + ", ".join(grown) + "."
                    )
        if order.section_quantities:
            # `_fit_to_budget` ran before exact quantities were restored. Its transient
            # over-budget message is no longer meaningful after that restoration.
            budget_warnings = [
                warning for warning in budget_warnings
                if not warning.startswith("Расчёт превышает заявленный бюджет")
            ]
        warnings.extend(budget_warnings)
        estimate = Estimate(
            order=order,
            lines=self.ordered(lines),
            warnings=warnings,
            commission_percent=commission_percent,
        )
        # The automatic calculation is a draft by agreement with the owner: a manager
        # checks the composition and the total before anything reaches the client.
        estimate.warnings.insert(
            0,
            "Автоматический расчёт — черновик уровня «"
            f"{self.segment(order).value}». Состав и итог должен проверить менеджер "
            "перед отправкой клиенту.",
        )
        if not self._drinks_requested(order):
            estimate.warnings.append(
                "Напитки не включены: домашний лимонад и другие напитки добавляются "
                "только по запросу."
            )
        estimate.warnings.extend(self._exclusion_warnings(order))
        estimate.warnings.extend(self._tag_warnings(order))
        if order.preferences and any(
            word in order.preferences.casefold()
            for word in ("аллер", "без глют", "лактоз", "веган", "вегетари")
        ):
            estimate.warnings.append(
                "В каталоге нет состава и аллергенов: диетические ограничения должен проверить менеджер."
            )
        return estimate

    def _partial_fit_to_budget(
        self, lines: list[EstimateLine], order: Order, *,
        preferred_item_ids: set[int] | None = None,
    ) -> tuple[list[EstimateLine], list[str]]:
        """Drop whole menu positions from a provisional draft until it fits.

        This path is used only while resolving an explicit list of client wishes. It
        never removes staff, equipment or logistics and never returns an over-budget
        estimate; the editor can then add requested dishes one at a time if they fit.
        """
        if order.effective_budget is None:
            return lines, []
        limit = order.effective_budget + self.rules.manual_budget_overrun_tolerance
        result = list(lines)
        omitted: list[str] = []
        total = sum((line.total for line in result), Decimal(0))
        preferred_item_ids = preferred_item_ids or set()
        removable = sorted(
            (line for line in result if line.kind in {"menu", "drink"}),
            key=lambda line: (
                line.item_id not in preferred_item_ids,
                line.total,
                line.name.casefold(),
            ),
            reverse=True,
        )
        for line in removable:
            if total <= limit:
                break
            total -= line.total
            omitted.append(line.name)
            result.remove(line)
        return result, omitted

    def commission_for(self, order: Order) -> Decimal:
        """Per-order override, falling back to the process-wide configured percentage."""
        return order.commission_percent if order.commission_percent is not None else self.commission_percent

    def _tag_warnings(self, order: Order) -> list[str]:
        """Say out loud which wishes became tags and how far that goes.

        The manager has to be able to tell «the planner ranked by this» from «the
        planner filtered by this», and neither from a checked recipe: the markup is
        produced by an LLM from a dish name and is not a technological card.
        """
        profile = self.tag_profile(order)
        if not profile:
            return []
        parser = self.tags.parser
        warnings: list[str] = []
        if self.tags.is_empty:
            return [
                "Пожелания по стилю распознаны, но меню ещё не размечено тегами: "
                "подбор выполнен только по текстовым правилам."
            ]
        if profile.preferred:
            warnings.append(
                f"Учтены пожелания по стилю: {parser.labels(profile.preferred)}. "
                "Теги ранжируют выбор внутри ценового уровня и не меняют нормы и бюджет."
            )
        if profile.excluded:
            warnings.append(
                f"Исключены позиции с признаками: {parser.labels(profile.excluded)}. "
                "Разметка тегов автоматическая: состав каждого блюда обязан проверить менеджер."
            )
        return warnings

    # ------------------------------------------------------------------ selection

    def segment(self, order: Order) -> PriceSegment:
        """Proposal level of this order, from the budget per guest."""
        budget = order.effective_budget
        guests = order.guest_count or 0
        per_guest = budget / guests if budget and guests else None
        if (
            order.all_formats == [EventFormat.BUFFET]
            and per_guest is not None
            and per_guest >= self.rules.buffet_premium_min_per_guest
        ):
            return PriceSegment.PREMIUM
        return segment_for(per_guest, self.rules)

    def _spread_limit(self, order: Order) -> Decimal | None:
        """Maximum price ratio inside one category, or None when it does not apply.

        The owner limits the spread for a banquet only: two banquet salads served side by
        side must not differ by more than 15%. On a buffet a 200 ₽ canapé next to a 900 ₽
        one is normal, so the limit is deliberately absent there.
        """
        formats = {fmt.value for fmt in order.all_formats}
        if formats & set(self.rules.price_spread_formats):
            return Decimal("1") + self.rules.price_spread_ratio
        return None

    def tag_profile(self, order: Order) -> TagProfile:
        """Tags the client's own words ask for, parsed once per wording.

        The parse is deterministic and cheap, but it runs for every category of every
        stage, so the last result is kept: an order is planned many times per dialog and
        its `preferences` rarely change between two of them.

        One `MenuPlanner` is shared by every chat and `build()` runs in a worker thread
        (`asyncio.to_thread`), so the cache is read into a local first. Reading the
        attribute three times let another chat swap the entry between the check and the
        return, and that returns one client's wishes for another client's menu.
        """
        text = order.preferences or ""
        cached = self._profile_cache
        if cached and cached[0] == text:
            return cached[1]
        profile = self.tags.profile(text)
        self._profile_cache = (text, profile)
        return profile

    def _excluded_by_tags(self, item: MenuItem, profile: TagProfile) -> bool:
        """A hard refusal — «без свинины» — is the one tag rule that removes a dish.

        Only a dish actually carrying the tag is dropped; an unmarked dish is unknown,
        not safe, which is why the estimate always carries the «проверьте состав»
        warning alongside this filter.
        """
        return bool(profile.excluded) and bool(
            self.tags.tags_for(item.id) & set(profile.excluded)
        )

    def _excluded_from_order(self, item: MenuItem, order: Order, profile: TagProfile) -> bool:
        if self._excluded_by_tags(item, profile):
            return True
        if not self.rules.menu_exclusions_are_hard:
            return False
        haystack = f"{item.name} {item.section} {item.submenu1} {item.submenu2}"
        for constraint in order.menu_exclusions:
            if self._constraint_matches(constraint, haystack):
                return True
        return False

    @staticmethod
    def _constraint_matches(constraint: MenuConstraint, haystack: str) -> bool:
        return any(
            (terms := text_match.terms(query)) and text_match.matches(haystack, terms)
            for query in (constraint.text, *constraint.search_variants)
        )

    def _preference_score(self, item: MenuItem, order: Order) -> int:
        """Explicit manager wishes rank catalog rows independently of tag taxonomy."""
        # Do not include the broad section label in the normal match.  For example,
        # «мини-закуски» must not match a lasagna whose submenu happens to be
        # «Горячие закуски» merely because its name contains «мин.».
        haystack = f"{item.name} {item.submenu1} {item.submenu2}"
        name = text_match.normalize(item.name)
        score = 0
        for constraint in order.menu_preferences:
            score += self._preference_matches_constraint(
                item, constraint, haystack=haystack, normalized_name=name
            )
        return score

    @staticmethod
    def _preference_matches_constraint(
        item: MenuItem,
        constraint: MenuConstraint,
        *,
        haystack: str | None = None,
        normalized_name: str | None = None,
    ) -> int:
        """Return 1 when an item answers one structured wish.

        The same predicate is used for ranking and for the low-budget fallback. Keeping
        them identical prevents the fallback from protecting a different set of rows
        than the selector considered a match.
        """
        haystack = haystack or f"{item.name} {item.submenu1} {item.submenu2}"
        normalized_name = normalized_name or text_match.normalize(item.name)
        for query in (constraint.text, *constraint.search_variants):
            normalized_query = text_match.normalize(query)
            query_terms = text_match.terms(query)
            if not query_terms or set(query_terms) <= GENERIC_PREFERENCE_TERMS:
                continue
            if text_match.matches(haystack, query_terms):
                return 1
            # Category names in the catalog carry productive endings such as
            # «брускетты»/«брускетта» and «канапе». The lightweight stemmer cannot safely
            # infer those endings, but these three controlled roots are unambiguous.
            if any(
                marker in normalized_query
                and marker in text_match.normalize(f"{item.name} {item.submenu1}")
                for marker in ("брускет", "канап", "шашлыч")
            ):
                return 1
            # «шашлычки» and «шашлычок» have different Russian endings which
            # the lightweight generic stemmer intentionally does not conflate.
            # This is a safe category identity check, not fuzzy selection.
            if "шашлыч" in text_match.normalize(query) and "шашлыч" in normalized_name:
                return 1
        return 0

    def _budget_protected_preference_ids(
        self, lines: Iterable[EstimateLine], order: Order
    ) -> set[int]:
        """Keep a small affordable representation of each wish in a tight budget.

        A request for «больше брускет» is a priority, not a promise to buy every
        expensive bruschetta selected by the premium-oriented first pass. When the full
        preferred draft cannot fit, two rows per ``more`` group (or the explicit
        ``minimum_positions``) preserve the requested character while leaving the global
        optimizer enough money for filling, inexpensive food.
        """
        result: set[int] = set()
        materialized = [
            (line, self.catalog.get(line.item_id))
            for line in lines
            if line.kind == "menu" and line.item_id
        ]
        for constraint in order.menu_preferences:
            matching = [
                (line, item) for line, item in materialized
                if item is not None
                and self._preference_matches_constraint(item, constraint)
            ]
            if not matching:
                continue
            # A malformed/legacy constraint may still contain several groups. Split its
            # already selected rows by catalog submenu so «брускетты и канапе» cannot
            # protect three rows of one group and none of the other.
            buckets: dict[str, list[tuple[EstimateLine, MenuItem]]] = {}
            for line, item in matching:
                bucket = item.submenu1 or item.section
                buckets.setdefault(bucket, []).append((line, item))
            for bucket, bucket_items in buckets.items():
                minimum = constraint.minimum_positions
                if minimum is None:
                    constraint_text = text_match.normalize(
                        " ".join((constraint.text, *constraint.search_variants))
                    )
                    minimum = (
                        self.rules.preferred_budget_canape_min_positions
                        if "канап" in bucket.casefold()
                        else (
                            self.rules.preferred_budget_shashlik_min_positions
                            if "шашлыч" in constraint_text
                            else self.rules.preferred_budget_min_positions
                        )
                    )
                    if constraint.priority != "more" and "шашлыч" not in constraint_text:
                        minimum = 1
                bucket_items.sort(
                    key=lambda pair: (
                        pair[0].unit_price,
                        -pair[0].output,
                        pair[0].item_id or 0,
                    )
                )
                result.update(
                    line.item_id
                    for line, _ in bucket_items[:minimum]
                    if line.item_id is not None
                )
        return result

    @staticmethod
    def preference_text(order: Order) -> str:
        """All positive menu wishes, including structured LLM extraction."""
        return " ".join(
            part for part in (
                order.preferences or "",
                *(constraint.text for constraint in order.menu_preferences),
                *(variant for constraint in order.menu_preferences
                  for variant in constraint.search_variants),
            ) if part
        )

    # ------------------------------------------------------------------ exclusions

    def _split_exclusions(
        self, order: Order
    ) -> tuple[tuple[ExclusionGroup, ...], tuple[ExclusionGroup, ...]]:
        """Groups this order did not ask for, and the ones it did.

        A group is read once per wording rather than once per candidate: one estimate
        runs the automatic selection over several thousand catalog rows.
        """
        profile = self.tag_profile(order)
        signature = (
            order.preferences or "",
            tuple(constraint.text for constraint in order.menu_preferences),
            tuple(order.menu_sections),
            tuple(sorted(order.section_quantities)),
            profile.excluded,
        )
        cached = self._exclusion_cache
        if cached and cached[0] == signature:
            return cached[1]
        requested = tuple(
            group for group in self.exclusions.groups
            if self._exclusion_requested(group, order)
        )
        active = tuple(
            group for group in self.exclusions.groups if group not in requested
        )
        self._exclusion_cache = (signature, (active, requested))
        return active, requested

    def active_exclusions(self, order: Order) -> tuple[ExclusionGroup, ...]:
        """Exclusion groups this order never asked for, so the planner must skip them."""
        return self._split_exclusions(order)[0]

    def _exclusion_requested(self, group: ExclusionGroup, order: Order) -> bool:
        """Did a manager ask for this group back?

        Only positive statements count. The refusals live in `menu_exclusions` and are
        deliberately not read here: «без гарниров» must not be mistaken for a request
        merely because it contains the word.
        """
        if group.mode == "never":
            return False
        if set(group.request_when_tags_excluded) & set(self.tag_profile(order).excluded):
            return True
        preferences = order.preferences or ""
        haystack = " ".join([
            preferences,
            *(constraint.text for constraint in order.menu_preferences),
            *(variant for constraint in order.menu_preferences
              for variant in constraint.search_variants),
            *order.menu_sections,
            *order.section_quantities,
        ])
        return self._mentions(haystack, *group.request_markers) and not self._declined(
            preferences, group.request_pattern
        )

    def _auto_excluded(self, item: MenuItem, order: Order) -> ExclusionGroup | None:
        """The exclusion group that keeps this row out of an automatic draft, if any."""
        return self.exclusions.blocking(item, *self._split_exclusions(order))

    def _auto_selectable(self, item: MenuItem, order: Order) -> bool:
        """The one gate every automatic pick goes through.

        Three independent rules used to be repeated — and occasionally forgotten — at
        each of the six places that add a dish on their own: the catalog event of the
        order, the client's own refusals, and the exclusion list. A manual addition by
        a manager deliberately passes none of them.
        """
        return (
            self._automatic_item_allowed(item, order)
            and not self._excluded_from_order(item, order, self.tag_profile(order))
            and self._auto_excluded(item, order) is None
        )

    def _exclusion_warnings(self, order: Order) -> list[str]:
        """Say which groups were left out, the way the drinks rule already does."""
        skipped = [
            group.label for group in self.active_exclusions(order)
            if group.mode == "on_request"
        ]
        if not skipped:
            return []
        return [
            f"Не включены автоматически: {', '.join(skipped).lower()}. "
            "Эти позиции добавляет менеджер — в пожеланиях или при модерации сметы."
        ]

    def _apply_section_quantities(
        self, lines: list[EstimateLine], order: Order
    ) -> tuple[list[EstimateLine], list[str]]:
        """Honor exact category portions after automatic budget fitting.

        These are manager instructions, not a heuristic: a requested 25 portions must
        not be silently grown or reduced by the automatic fitter. A missing subgroup is
        reported explicitly rather than being lost in free-text preferences.
        """
        if not order.section_quantities:
            return lines, []
        found: set[str] = set()
        result: list[EstimateLine] = []
        for line in lines:
            item = self.catalog.get(line.item_id) if line.item_id else None
            matches: list[tuple[bool, str, Decimal]] = []
            for label, quantity in order.section_quantities.items():
                aliases = SECTION_QUANTITY_ALIASES.get(label, frozenset({label}))
                matches_section = line.section in aliases
                matches_submenu = item is not None and item.submenu1 in aliases
                if matches_section or matches_submenu:
                    found.add(label)
                    matches.append((matches_submenu, label, quantity))
            if matches:
                # A subgroup (bruschettas/garnish) overrides its broad section when
                # the manager supplied different quantities for both.
                _, _, quantity = max(matches, key=lambda match: match[0])
                line = line.model_copy(update={"quantity": quantity})
            result.append(line)
        warnings = [
            f"Запрошено {quantity:g} шт. в группе «{label}», но подходящая позиция не выбрана."
            for label, quantity in order.section_quantities.items() if label not in found
        ]
        budget = order.effective_budget
        total = sum((line.total for line in result), Decimal(0))
        if budget and total > budget:
            warnings.append(
                f"Точные количества по категориям превышают бюджет на {total - budget:,.0f} ₽."
            )
        return result, warnings

    def _fixed_quantity_for_item(self, order: Order, item: MenuItem) -> Decimal | None:
        matches: list[tuple[bool, Decimal]] = []
        for label, quantity in order.section_quantities.items():
            aliases = SECTION_QUANTITY_ALIASES.get(label, frozenset({label}))
            matches_section = item.section in aliases
            matches_submenu = item.submenu1 in aliases
            if matches_section or matches_submenu:
                matches.append((matches_submenu, quantity))
        return max(matches, key=lambda match: match[0])[1] if matches else None

    def _fill_fixed_quantities_to_minimum_weight(
        self, lines: list[EstimateLine], order: Order
    ) -> tuple[list[EstimateLine], list[str]]:
        """Add filling catalog rows without breaking exact manager-set portions."""
        required = self.minimum_food_weight(order)
        current = self.food_weight(lines)
        if not order.section_quantities or current >= required:
            return lines, []
        used = {line.item_id for line in lines if line.item_id}
        multiplier = Decimal("1") + self.commission_for(order) / Decimal(100)
        candidates: list[MenuItem] = []
        for event in dict.fromkeys(self._event_name(fmt) for fmt in order.all_formats):
            candidates.extend(
                item for item in self.catalog.candidates(event=event)
                if item.id not in used
                and self._fixed_quantity_for_item(order, item) is not None
                and item.output > 0
                and not self._is_animation(item)
                and self._auto_selectable(item, order)
            )
        candidates = sorted(
            {item.id: item for item in candidates}.values(),
            # With an explicit 700 g target, prefer premium/low-output rows so the
            # budget is spent without overshooting the requested amount.
            key=lambda item: (
                item.output / item.price if item.price else Decimal("999999"),
                -item.price,
                item.id,
            ),
        )
        result = list(lines)
        added: list[str] = []
        budget = order.effective_budget
        total = sum((line.total for line in result), Decimal(0))
        remaining = list(candidates)
        max_new = self.rules.weight_fill_max_positions
        while current < required and remaining and len(added) < max_new:
            affordable: list[MenuItem] = []
            for item in remaining:
                quantity = self._fixed_quantity_for_item(order, item)
                assert quantity is not None
                price = (item.price * multiplier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                if budget is None or total + quantity * price <= budget:
                    affordable.append(item)
            if budget is not None and not affordable:
                # Never manufacture a large overrun merely to satisfy a fixed portion
                # request. The warning below asks the manager to approve more budget or
                # relax one of the exact category quantities.
                break
            pool = affordable or remaining
            remaining_weight = required - current
            # Prefer a filling item close to the remaining gap. This avoids adding a
            # 1 kg fruit plate when only 10 kg remain and overshooting 700 g/guest.
            item = min(
                pool,
                key=lambda candidate: (
                    abs(candidate.output * self._fixed_quantity_for_item(order, candidate) - remaining_weight),
                    -candidate.price,
                    candidate.id,
                ),
            )
            remaining.remove(item)
            quantity = self._fixed_quantity_for_item(order, item)
            assert quantity is not None
            price = (item.price * multiplier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            candidate = self._line(item, quantity).model_copy(update={"unit_price": price})
            # Exact portions are authoritative: a manager can reconcile a resulting
            # overrun, but the bot never hides an insufficient food output.
            result.append(candidate)
            used.add(item.id)
            current += item.output * quantity
            total += candidate.total
            added.append(item.name)
        warnings: list[str] = []
        if added:
            warnings.append(
                "Для минимального выхода добавлены позиции с заданным количеством: "
                + "; ".join(added) + "."
            )
        if current < required:
            warnings.append(
                f"Не удалось достичь минимального выхода еды: {current:,.0f} г из "
                f"{required:,.0f} г. Нужен выбор дополнительных позиций менеджером."
            )
        if budget and total > budget:
            warnings.append(
                f"Точные количества и минимальный выход превышают бюджет на {total - budget:,.0f} ₽."
            )
        return result, warnings

    def _requested_position_count(self, order: Order, target: str, default: int) -> int:
        """Turn a structured «more / N kinds» wish into a modest, generic slot count."""
        matching = [
            constraint for constraint in order.menu_preferences
            if self._constraint_matches(constraint, target)
        ]
        requested_minimum = max(
            (constraint.minimum_positions or 0 for constraint in matching), default=0
        )
        extra = sum(constraint.priority == "more" for constraint in matching)
        return max(default + extra, requested_minimum)

    def _tag_score(
        self, item: MenuItem, preferred: set[str], related: frozenset[str] = frozenset()
    ) -> int:
        """How well this dish answers the style, exact tags first.

        A broader reading of the wish still counts, at half the weight: «японская» has
        no dish of its own in this catalog, and an Asian one answers it far better than
        an arbitrary row of the right price does.
        """
        if not preferred:
            return 0
        tags = self.tags.tags_for(item.id)
        return 2 * len(tags & preferred) + len(tags & related)

    @staticmethod
    def _ranked(items: list[MenuItem]) -> list[MenuItem]:
        """The rows a slot really chooses from: its hits, or everything when it has none.

        A hit is not merely weighted — it always wins while a suitable hit remains, so
        every question about «can this slot answer the wish» has to be asked of the hits
        alone. Asking it of the whole pool once made a themed relaxation fire on a dish
        the hit rule then discarded anyway, and the category simply lost its balance.
        """
        return [item for item in items if item.is_hit] or items

    def _has_style(
        self, items: list[MenuItem], preferred: set[str], related: frozenset[str]
    ) -> bool:
        return any(
            self._tag_score(item, preferred, related) for item in self._ranked(items)
        )

    def _diversity_tags(self, item: MenuItem) -> frozenset[str]:
        category_of = self.tags.parser.category_of
        return frozenset(
            code for code in self.tags.tags_for(item.id)
            if category_of.get(code) in DIVERSITY_CATEGORIES
        )

    @staticmethod
    def _protein_of(item: MenuItem) -> str | None:
        for family, values in PROTEIN_FAMILIES.items():
            if item.protein in values:
                return family
        return None

    @staticmethod
    def balanced_proteins(count: int) -> list[str | None]:
        """Meat/fish pattern for a category of `count` positions.

        «Half fish, half meat» is the default composition whenever the client asked for
        no theme and no diet. An odd position goes to meat, which is what the reference
        proposals in `docs/kp_aggregation.md` do as well.
        """
        return [MEAT if index % 2 == 0 else FISH for index in range(count)]

    def _slot_pool(
        self,
        slot: Slot,
        *,
        event: str,
        order: Order,
        used: set[int],
    ) -> list[MenuItem]:
        items: list[MenuItem] = []
        seen: set[int] = set()
        for section in slot.sections or (None,):
            for item in self.catalog.candidates(
                slot.query, event=event, section=section, submenu=slot.submenu
            ):
                if item.id in used or item.id in seen or self._is_animation(item):
                    continue
                # A refusal and an exclusion are applied before anything else and have
                # no fallback: an incomplete category the manager fills in beats a dish
                # the client refused or a group only a manager may add.
                if not self._auto_selectable(item, order):
                    continue
                seen.add(item.id)
                items.append(item)
        items.sort(key=lambda item: (item.price, item.id))
        return items

    def dish_price_ceiling(self, order: Order) -> Decimal | None:
        """Most one menu position may cost, derived from the budget per guest.

        The segment decides where inside a category the planner aims, and for the premium
        level that is the expensive end. Without a ceiling that rule reads the single
        priciest row of the catalog, so a 900 000 ₽ wedding got a 64 350 ₽ seafood platter
        and finished 1,2 млн over budget. The budget is a hard limit, not a hint.
        """
        budget = order.effective_budget
        guests = order.guest_count or 0
        if not budget or not guests:
            return None
        return budget / guests * self.rules.max_dish_price_share

    @staticmethod
    def _anchor(pool: list[MenuItem], segment: PriceSegment) -> Decimal:
        """Price the category should gravitate to, given the proposal level."""
        prices = sorted(item.price for item in pool)
        if segment is PriceSegment.BUDGET:
            return prices[0]
        if segment is PriceSegment.PREMIUM:
            return prices[-1]
        return prices[len(prices) // 2]

    def select(
        self,
        order: Order,
        *,
        event: str,
        slots: list[Slot],
        used: set[int],
        label: str,
        spread: bool = False,
        avoided: set[int] | None = None,
        rng: random.Random | None = None,
    ) -> tuple[list[MenuItem], list[str]]:
        """Fill one category of the menu.

        The owner's rules meet here and are applied in this order, which is also the
        order they are described in `SPEC.md` 12.0:

        1. The price ceiling drops rows one dish of this budget can never justify.
        2. The anchor sets where inside the category to aim: the cheap end for the budget
           level, the expensive end for the premium one, the median for the standard one.
        3. Inside every slot the rows marked `Хит` are considered first, and ordinary rows
           only when the hits run out — «closest to the anchor» then means closest in
           price, which is exactly the fallback the owner asked for.
        4. Meat and fish alternate when the client asked for no theme and no diet.
        5. For a banquet the whole category has to stay inside one price band.
        6. Only inside the price band that is left do the semantic tags speak: the dishes
           carrying most of the requested style win, and among equals the one repeating
           the least of what this category already holds. Style is a ranking, never a
           filter — a wish for «средиземноморская» must not empty a category.

        The old planner simply took the cheapest match of every category, which is how a
        200 000 ₽ wedding ended up with the same canapés as a 60 000 ₽ delivery.
        """
        segment = self.segment(order)
        limit = self._spread_limit(order) if spread else None
        avoided = avoided or set()
        profile = self.tag_profile(order)
        preferred = set(profile.preferred)
        related = self.tags.ancestors_of(preferred) if preferred else frozenset()
        pools = [
            self._slot_pool(slot, event=event, order=order, used=used)
            for slot in slots
        ]

        ceiling = self.dish_price_ceiling(order)
        unaffordable_slots = 0
        if ceiling is not None:
            # The previous `or pool` fallback silently restored every over-ceiling row
            # when no candidate fit. That made an expensive hit win even when its price
            # consumed most of the order budget. Keep the ceiling hard and report slots
            # for which the catalog has no affordable candidate.
            unaffordable_slots = sum(
                bool(pool) and not any(item.price <= ceiling for item in pool)
                for pool in pools
            )
            pools = [[item for item in pool if item.price <= ceiling] for pool in pools]

        unbalanced: list[int] = []
        themed: list[int] = []
        for index, slot in enumerate(slots):
            if not slot.protein:
                continue
            matching = [item for item in pools[index] if self._protein_of(item) == slot.protein]
            if not matching:
                # The balance is a preference, not a hard rule: an empty family means the
                # catalog has nothing of that protein here, not that the category fails.
                unbalanced.append(index)
                continue
            # «Half meat, half fish» is the composition of a menu nobody asked anything
            # about. A client who named a cuisine asked for something, and the catalog's
            # Georgian and Italian dishes are largely vegetable ones: keeping the protein
            # filter here is what made three different cuisines produce one menu.
            if preferred and not self._has_style(matching, preferred, related) and (
                self._has_style(pools[index], preferred, related)
            ):
                themed.append(index)
                continue
            pools[index] = matching

        universe = [item for pool in pools for item in pool]
        if not universe:
            warnings = [f"В каталоге не нашлось позиций для группы «{label}»."]
            if unaffordable_slots:
                warnings.append(
                    f"В группе «{label}» нет блюд дешевле {ceiling:,.0f} ₽ за позицию; "
                    "дорогие варианты не добавлены, чтобы не нарушать бюджет."
                )
            return [], warnings
        # The anchor is the price level of the whole category, hits included or not: it
        # answers «how expensive is a salad at this level», and each slot then takes the
        # hit closest to it. Anchoring on the hits alone made a slot without any hit of
        # its own chase another slot's price and pick the dearer of two budget salads.
        anchor = self._anchor(universe, segment)

        chosen: dict[int, MenuItem] = {}
        picked_ids: set[int] = set()
        picked_names: set[str] = set()
        picked_tags: set[str] = set()
        spread_broken = False
        # Most constrained slot first: a slot with three candidates must not lose its
        # only affordable row to a slot that had two hundred to choose from.
        for index in sorted(range(len(slots)), key=lambda i: (len(pools[i]), i)):
            available = [
                item for item in pools[index]
                if item.id not in picked_ids
                and " ".join(item.name.casefold().split()) not in picked_names
            ]
            if not available:
                continue
            # A hit is not merely weighted: it always wins while a suitable hit remains.
            # Ordinary rows are the fallback after hits in this exact slot are exhausted.
            ranked = self._ranked(available)
            # A named catalog-facing wish is stronger than the commercial «Хит» flag:
            # a requested bruschetta cannot disappear merely because another cold
            # appetizer is marked as a bestseller.
            explicitly_preferred = [
                item for item in available if self._preference_score(item, order)
            ]
            candidates = explicitly_preferred or ranked
            if limit and chosen:
                prices = [item.price for item in chosen.values()]
                inside = [
                    item for item in candidates
                    if max([item.price, *prices]) <= min([item.price, *prices]) * limit
                ]
                # Preserve the category-wide price band when a newly widened
                # cross-format pool has hits in only one price tier: prefer an
                # in-band ordinary option before breaking the band's invariant.
                if not inside:
                    inside = [
                        item for item in available
                        if max([item.price, *prices]) <= min([item.price, *prices]) * limit
                    ]
                if inside:
                    candidates = inside
                else:
                    spread_broken = True
            if preferred:
                # Style speaks inside the price band the segment set, not inside the
                # narrow variation tier: on the real catalog the tier almost always
                # holds one row, and three different styles produced one menu.
                band = [
                    item for item in candidates
                    if abs(item.price - anchor)
                    <= anchor * self.rules.selection_style_band_ratio
                ] or candidates
                best_match = max(self._tag_score(item, preferred, related) for item in band)
                if best_match:
                    candidates = [
                        item for item in band
                        if self._tag_score(item, preferred, related) == best_match
                    ]
            explicit_preference = max(
                (self._preference_score(item, order) for item in candidates), default=0
            )
            if explicit_preference:
                candidates = [
                    item for item in candidates
                    if self._preference_score(item, order) == explicit_preference
                ]
            ordered_candidates = sorted(
                candidates, key=lambda row: (abs(row.price - anchor), row.price, row.id)
            )
            closest = ordered_candidates[0]
            same_tier = [
                item for item in ordered_candidates
                if max(item.price, closest.price)
                <= min(item.price, closest.price)
                * (Decimal("1") + self.rules.selection_variation_price_ratio)
            ]
            same_tier.sort(key=lambda row: (
                len(self._diversity_tags(row) & picked_tags),
                abs(row.price - anchor),
                row.price,
                row.id,
            ))
            shortlist = same_tier[: self.rules.selection_variation_pool_size]
            fresh = [item for item in shortlist if item.id not in avoided]
            shortlist = fresh or shortlist
            pick = rng.choice(shortlist) if rng and len(shortlist) > 1 else shortlist[0]
            chosen[index] = pick
            picked_ids.add(pick.id)
            picked_names.add(" ".join(pick.name.casefold().split()))
            picked_tags.update(self._diversity_tags(pick))

        warnings: list[str] = []
        if unaffordable_slots:
            warnings.append(
                f"В группе «{label}» {unaffordable_slots} из {len(slots)} позиций "
                f"не подобраны: нет блюд дешевле {ceiling:,.0f} ₽ за позицию."
            )
        if len(chosen) < len(slots):
            warnings.append(
                f"В каталоге найдено только {len(chosen)} из {len(slots)} позиций "
                f"для группы «{label}»."
            )
        if spread_broken:
            warnings.append(
                f"В группе «{label}» не удалось удержать разброс цен в "
                f"{self.rules.price_spread_ratio * 100:.0f}%: подходящих позиций "
                "одного уровня в каталоге нет."
            )
        if themed:
            warnings.append(
                f"В группе «{label}» чередование мясо/рыба уступило тематическому "
                "пожеланию: блюда выбранного направления в нужной белковой группе нет."
            )
        if unbalanced:
            warnings.append(
                f"В группе «{label}» не удалось соблюсти баланс мясных и рыбных позиций: "
                "в каталоге нет подходящих блюд одной из групп."
            )
        result = [chosen[index] for index in sorted(chosen)]
        used.update(item.id for item in result)
        return result, warnings

    @staticmethod
    def _mentions(text: str, *needles: str) -> bool:
        normalized = text.casefold().replace("ё", "е")
        return any(needle.casefold().replace("ё", "е") in normalized for needle in needles)

    @staticmethod
    def requested_sections(order: Order) -> frozenset[str]:
        """Canonical catalog sections explicitly requested by the manager."""
        selected: set[str] = set()
        for requested in order.menu_sections:
            normalized = " ".join(requested.casefold().replace("ё", "е").split())
            selected.update(MENU_SECTION_ALIASES.get(normalized, ()))
        return frozenset(selected)

    def _section_requested(self, order: Order, *sections: str) -> bool:
        """Whether a category is allowed by an explicit composition request."""
        if not order.menu_sections:
            return True
        return bool(self.requested_sections(order) & set(sections))

    def _buffet_section_requested(self, order: Order, *sections: str) -> bool:
        """Keep the standard buffet unless the manager explicitly narrowed its scope."""
        preferences = self.preference_text(order)
        hot_sections = {"Горячие блюда", "Горячие закуски"}
        if hot_sections.intersection(sections):
            if self._buffet_hot_declined(preferences):
                return False
            if self._buffet_hot_requested(order):
                return True
        declined_groups = {
            "Холодные закуски": r"холодн\w*|закуск\w*",
            "Салат": r"салат\w*",
        }
        if any(
            section in declined_groups
            and self._declined(preferences, declined_groups[section])
            for section in sections
        ):
            return False
        normalized = preferences.casefold().replace("ё", "е")
        exclusive = bool(re.search(r"\b(?:только|исключительно|лишь)\b", normalized))
        if re.search(r"\bне\s+(?:только|лишь)\b", normalized):
            exclusive = False
        if not order.menu_sections or not exclusive:
            return True
        return self._section_requested(order, *sections)

    def _buffet_hot_declined(self, preferences: str) -> bool:
        normalized = preferences.casefold().replace("ё", "е")
        return self._declined(
            preferences, r"горяч\w*|шашлык\w*"
        ) or bool(re.search(r"\bне\s+горяч\w*", normalized))

    def _buffet_hot_requested(self, order: Order) -> bool:
        """A positive hot-food or shashlik request, not a category inferred by the LLM."""
        preferences = self.preference_text(order)
        asked = self._mentions(
            preferences, "горяч", "шашлык", "шашлыч", "горячее в стол",
        )
        return asked and not self._buffet_hot_declined(preferences)

    def planning_signature(self, order: Order) -> tuple:
        """Everything in the order that changes what build() produces.

        The dialog uses this to decide whether an order edit invalidates the current
        estimate. Comparing whole orders instead threw away hand-made menu edits every
        time the model merely reworded `preferences`.
        """
        preferences = self.preference_text(order)
        return (
            order.guest_count,
            tuple(order.all_formats),
            order.effective_budget,
            order.target_budget,
            order.min_food_grams_per_person,
            order.commission_percent,
            order.logistics_total,
            order.venue_city,
            order.venue_address,
            order.end_time,
            order.needs_service,
            order.needs_cooks,
            order.needs_tableware,
            order.include_animation,
            order.animation_item_id,
            self._desserts_requested(order),
            self._drinks_requested(order),
            tuple(order.drink_requests),
            tuple(order.menu_sections),
            tuple(sorted(order.section_quantities.items())),
            tuple(constraint.model_dump_json() for constraint in order.menu_exclusions),
            tuple(constraint.model_dump_json() for constraint in order.menu_preferences),
            self.segment(order),
            tuple(sorted(order.shared_plates.items())),
            self._mentions(preferences, "акцент на закуск", "больше закус"),
            self._mentions(preferences, "мяс", "ветчин", "парма", "деликатес"),
            self._mentions(preferences, "рыб", "лосос", "семг", "морепродукт"),
            self._mentions(preferences, "фрукт"),
            self._mentions(preferences, "плов"),
            self.tag_profile(order),
            # Which exclusion groups this wording unlocks. The signature reads named
            # phrases rather than the whole text, so «нужен гарнир» would otherwise
            # leave the draft untouched and the garnish would never arrive.
            tuple(group.code for group in self.active_exclusions(order)),
            self._mentions(
                preferences, "горячее в стол", "горячее на стол", "горячие блюда в стол"
            ),
            tuple(
                self._declined(preferences, aliases)
                for _, _, _, aliases in SHARED_PLATE_GROUPS.values()
            ),
        )

    def recalculate_draft(
        self, order: Order, menu_lines: list[EstimateLine], *,
        fit_station_to_budget: bool = False,
    ) -> Estimate:
        """Reprice an edited draft; a newly added station may trigger portion reduction."""
        raw_lines: list[EstimateLine] = []
        seen: set[int] = set()
        for line in menu_lines:
            if line.item_id is None:
                # Manager-created rows have no catalog ID but are part of the draft.
                raw_lines.append(line.model_copy(deep=True))
                continue
            if line.item_id in seen:
                continue
            item = self.catalog.get(line.item_id)
            if (
                not item
                or "анимация" in self.item_events(item) and line.section != "Анимация"
                or not self._item_allowed_for_order(item, order)
            ):
                continue
            seen.add(item.id)
            raw_lines.append(self._line(item, line.quantity, kind=line.kind).model_copy(
                update={"section": line.section}
            ))
        raw_lines.extend(self._operational_lines(order))
        lines = self._spread_commission(
            raw_lines, commission_percent=self.commission_for(order)
        )
        lines, quantity_warnings = self._apply_section_quantities(lines, order)
        lines, fixed_quantity_warnings = self._fill_fixed_quantities_to_minimum_weight(
            lines, order
        )
        total = sum((line.total for line in lines), Decimal(0))
        warnings: list[str] = [*quantity_warnings, *fixed_quantity_warnings]
        budget = order.effective_budget
        if (
            fit_station_to_budget
            and budget
            and total > budget + self.rules.budget_overrun_tolerance
        ):
            lines, total, reduced = self._reduce_to_budget(
                lines, order, budget + self.rules.budget_overrun_tolerance
            )
            if reduced:
                warnings.append(
                    "Количество порций уменьшено до безопасного минимального уровня, "
                    "чтобы учесть стоимость анимационной станции в бюджете. "
                    "Состав должен подтвердить менеджер."
                )
        if budget and total > budget:
            warnings.append(
                f"После ручных изменений расчёт превышает бюджет на {total - budget:,.0f} ₽."
            )
        elif budget and total < budget * self.rules.budget_min_ratio:
            warnings.append(
                "После ручных изменений использовано только "
                f"{total / budget * 100:.0f}% бюджета."
            )
        return Estimate(
            order=order,
            lines=self.ordered(lines),
            warnings=warnings,
            commission_percent=self.commission_for(order),
        )

    @staticmethod
    def ordered(lines: list[EstimateLine]) -> list[EstimateLine]:
        """Estimate lines in the canonical order every document renders them in.

        Sorting here rather than in each exporter is what keeps a hand-added dish in the
        same block of the XLSX, of both PDFs and of the contract. The sort is stable, so
        the selection order inside one section is preserved.
        """
        return sorted(lines, key=lambda line: section_rank(line.section, line.kind))

    @staticmethod
    def _event_name(event_format: EventFormat) -> str:
        return {
            EventFormat.BUFFET: "Фуршет",
            EventFormat.BANQUET: "Банкет",
            EventFormat.COFFEE_BREAK: "Кофе-пауза",
            EventFormat.DELIVERY: "Фуршет",
        }[event_format]

    def _items(
        self,
        *,
        event: str,
        count: int,
        query: str = "",
        section: str | None = None,
        submenu: str | None = None,
        used: set[int],
        avoided: set[int] | None = None,
        order: Order | None = None,
    ) -> list[MenuItem]:
        candidates = self.catalog.search(
            query,
            event=event,
            section=section,
            submenu=submenu,
            cheapest_first=True,
            limit=100,
        )
        profile = self.tag_profile(order) if order is not None else TagProfile()
        available = [
            item for item in candidates
            if item.id not in used and (
                order is None
                or (
                    not self._excluded_from_order(item, order, profile)
                    and self._auto_excluded(item, order) is None
                )
            )
        ]
        fresh = [item for item in available if item.id not in (avoided or set())]
        candidates = fresh or available
        selected: list[MenuItem] = []
        normalized_names: set[str] = set()
        for item in candidates:
            animation = self._is_animation(item)
            if section != "Анимация" and animation:
                continue
            name = " ".join(item.name.casefold().split())
            if item.id in used or name in normalized_names:
                continue
            selected.append(item)
            used.add(item.id)
            normalized_names.add(name)
            if len(selected) == count:
                break
        return selected

    def _is_animation(self, item: MenuItem) -> bool:
        return self._mentions(
            f"{item.event} {item.section} {item.submenu1} {item.submenu2}", "анимаци"
        ) or self._mentions(item.name, *self.rules.animation_name_markers)

    ORDER_EVENTS: dict[EventFormat, frozenset[str]] = {
        EventFormat.BUFFET: frozenset({"фуршет", "банкет", "напитки", "анимация"}),
        EventFormat.DELIVERY: frozenset({"фуршет", "напитки", "анимация"}),
        EventFormat.BANQUET: frozenset({"банкет", "фуршет", "напитки", "анимация"}),
        EventFormat.COFFEE_BREAK: frozenset({"кофе-пауза", "напитки", "анимация"}),
    }

    @staticmethod
    def item_events(item: MenuItem) -> set[str]:
        """The events one catalog row belongs to.

        The column is a comma-separated list: 47 rows carry «Кофе-пауза, Фуршет».
        `catalog.search` has always matched them with a LIKE, so the planner could pick
        one for a buffet — while an exact string comparison here declared the very same
        row foreign, and `recalculate_draft` silently dropped it on the first manual edit.
        """
        return {part.strip().casefold() for part in item.event.split(",") if part.strip()}

    @classmethod
    def order_events(cls, order: Order) -> frozenset[str]:
        """Catalog events an order may draw from — the union of all of its stages."""
        stages = order.all_formats
        if not stages:
            return frozenset()
        return frozenset().union(*(cls.ORDER_EVENTS[fmt] for fmt in stages))

    @classmethod
    def _item_allowed_for_order(cls, item: MenuItem, order: Order) -> bool:
        return bool(cls.item_events(item) & cls.order_events(order))

    @staticmethod
    def _item_requires_cook(item: MenuItem) -> bool:
        return "выездом повара" in item.name.casefold().replace("ё", "е")

    def _automatic_item_allowed(self, item: MenuItem, order: Order) -> bool:
        """Automatic food must not silently create an unrequested cook deployment."""
        return self._item_allowed_for_order(item, order) and (
            order.needs_cooks is True or not self._item_requires_cook(item)
        )

    @classmethod
    def share_event(cls, left: MenuItem, right: MenuItem) -> bool:
        """True when rows can be combined, including buffet/banquet cross-use."""
        left_events = cls.item_events(left)
        right_events = cls.item_events(right)
        cross_compatible = {"фуршет", "банкет"}
        return bool(left_events & right_events) or bool(
            left_events & cross_compatible and right_events & cross_compatible
        )

    def _desserts_requested(self, order: Order) -> bool:
        if order.menu_sections:
            # Naming the dessert category is itself an explicit request; any other
            # category list is an equally explicit instruction not to add it.
            return self._section_requested(order, "Десерт")
        if order.include_desserts is not None:
            return order.include_desserts
        text = order.preferences or ""
        return self._mentions(text, "десерт", "сладк", "торт") and not self._declined(
            text, r"десерт\w*|сладк\w*|торт\w*"
        )

    # Words that turn a mention into a request. A refusal may not reach across one of
    # them: «без свинины и грибов, десерты нужны» refuses the pork and the mushrooms and
    # asks for the desserts, while the plain 65-character window read it as refusing the
    # desserts too and dropped them without a word.
    REQUEST_MARKERS = r"нужн|хочу|хотим|добав|оставь|обязательн|давайте|побольше"

    @classmethod
    def _declined(cls, text: str, group: str) -> bool:
        text = text.casefold().replace("ё", "е")
        return bool(re.search(
            rf"(?:без|убрать|уберите|исключить|исключите|не нужно|не надо)\s+"
            rf"(?:(?![.!;])(?:(?!{cls.REQUEST_MARKERS}).)){{0,65}}?\b(?:{group})"
            rf"(?![^.!;,]{{0,20}}(?:{cls.REQUEST_MARKERS}))"
            rf"|(?:{group})[^.!;,]{{0,35}}(?:не нужно|не нужны|не надо|убрать|уберите)",
            text,
        ))

    def _is_shared_portion(self, item_or_line) -> bool:
        """Large plates are counted per table, not per guest."""
        return (
            item_or_line.section in {"Блюда в стол", "Хлеб"}
            or item_or_line.output >= Decimal("400")
        )

    def portions_for(
        self, order: Order, item: MenuItem, current: Iterable[EstimateLine] = ()
    ) -> Decimal:
        """How many portions a dish entering an existing draft should get.

        There used to be three answers to this question: `build()` set a ratio and then
        `_fit_to_budget` grew it, `recalculate_draft` kept whatever was there, and the
        editor applied a fourth rule of its own — which is how a salad added by hand
        arrived at 15 portions while every other dish in the same estimate sat at 30.
        The draft itself is the authority: a new dish is served to as many guests as the
        comparable dishes already in it.
        """
        guests = order.guest_count or 1
        shared = self._is_shared_portion(item)
        comparable = [
            line.quantity for line in current
            if line.kind == "menu"
            and line.section != "Анимация"
            and self._is_shared_portion(line) == shared
        ]
        if comparable:
            # The prevailing quantity, not the average: the estimate is a list of equal
            # portions with the odd hand-edited outlier, and an average invents a number
            # that appears nowhere in it.
            return max(comparable, key=lambda value: (comparable.count(value), value))
        if shared:
            return Decimal(math.ceil(guests / self.rules.shared_plate_guests))
        return Decimal(
            math.ceil(guests * float(self.rules.manually_added_portion_ratio))
        )

    def _shared_lines(self, order: Order, used: set[int]):
        formats = {fmt.value for fmt in order.all_formats}
        if not formats & set(self.rules.shared_plate_formats):
            return [], []
        groups = SHARED_PLATE_GROUPS
        lines, warnings = [], []
        quantity = math.ceil((order.guest_count or 1) / self.rules.shared_plate_guests)
        for key in self.rules.default_shared_plates:
            query, event, section, aliases = groups[key]
            enabled = order.shared_plates.get(key)
            if enabled is False or (enabled is None and self._declined(
                order.preferences or "", aliases
            )):
                continue
            found = self._items(
                event=event, count=1, query=query, section=section, used=used,
                order=order,
            )
            if not found:
                # A refusal reaches the mandatory plates too: a client who said «без
                # свинины» must not be served the pork assortment because the group is
                # switched on by default.
                excluded = self.tag_profile(order).excluded
                warnings.append(
                    f"Блюдо в стол «{query}» не подобрано: все варианты каталога несут "
                    f"исключённые признаки ({self.tags.parser.labels(excluded)}). "
                    "Согласуйте замену с клиентом."
                    if excluded
                    else f"Не удалось подобрать обязательное блюдо в стол: {query}."
                )
            lines.extend(
                self._line(item, quantity).model_copy(update={"section": "Блюда в стол"})
                for item in found
            )
        return lines, warnings

    def _animation_lines(
        self, order: Order, used: set[int], rng: random.Random | None = None
    ):
        if not order.include_animation:
            return [], []
        if order.animation_item_id is not None:
            item = self.catalog.get(order.animation_item_id)
            if (
                item
                and self._is_animation(item)
                and self._item_allowed_for_order(item, order)
                and item.id not in used
            ):
                used.add(item.id)
                return [self._line(item, 1)], []
            return [], ["Выбранная анимационная станция больше не доступна для заказа."]
        if (
            EventFormat.BUFFET in order.all_formats
            and self._buffet_hot_requested(order)
        ):
            candidates = [
                item for item_id in self.rules.buffet_hot_animation_item_ids
                if (item := self.catalog.get(item_id)) is not None
                and item_id not in used
                and self._item_allowed_for_order(item, order)
            ]
            preferences = order.preferences or ""
            if self._mentions(preferences, "шашлык", "шашлыч"):
                skewers = [item for item in candidates if item.id == 1098]
                candidates = skewers or candidates
            elif self._mentions(preferences, "кревет", "рыб", "морепродукт"):
                seafood = [item for item in candidates if item.id in {669, 670, 1098}]
                candidates = seafood or candidates
            if candidates:
                candidates.sort(key=lambda item: (item.price, item.id))
                closest_price = candidates[0].price
                variation_pool = [
                    item for item in candidates
                    if item.price <= closest_price * (
                        Decimal(1) + self.rules.selection_variation_price_ratio
                    )
                ][:self.rules.selection_variation_pool_size]
                selected = rng.choice(variation_pool) if rng else variation_pool[0]
                used.add(selected.id)
                return [self._line(selected, 1)], []
            return [], ["Не удалось подобрать горячую анимационную станцию."]
        query = "плов в казане" if self._mentions(order.preferences or "", "плов") else ""
        found = self._items(
            event="Анимация", count=1, query=query, section="Анимация", used=used,
        )
        return [self._line(item, 1) for item in found], (
            [] if found else ["Не удалось подобрать запрошенную анимационную станцию."]
        )

    @staticmethod
    def _line(item: MenuItem, quantity: int | Decimal, *, kind: str = "menu") -> EstimateLine:
        return EstimateLine(
            item_id=item.id,
            section=item.section or item.submenu1 or "Меню",
            name=item.name,
            output=item.output,
            quantity=Decimal(quantity),
            unit_price=item.price,
            unit=item.unit,
            kind=kind,
        )

    def _buffet(
        self,
        order: Order,
        used: set[int],
        avoided: set[int],
        rng: random.Random | None,
    ) -> tuple[list[EstimateLine], list[str]]:
        guests = order.guest_count or 1
        portions = math.ceil(guests * float(self.rules.buffet_portion_ratio))
        event = "Фуршет"
        selected: list[MenuItem] = []
        warnings: list[str] = []
        preferences = self.preference_text(order)
        appetizer_focus = self._mentions(preferences, "акцент на закуск", "больше закус")

        if self._buffet_section_requested(order, "Холодные закуски"):
            # An explicit request beats the default balance: when the client names meat,
            # fish or fruit canapés, those positions are reserved before anything is filled.
            canape_requirements: list[tuple[str, str]] = []
            if self._mentions(preferences, "мяс", "ветчин", "парма", "деликатес"):
                canape_requirements.append(("", "Канапе Мясо"))
            if self._mentions(preferences, "рыб", "лосос", "семг", "морепродукт"):
                canape_requirements.append(("", "Канапе Рыба/Морепродукты"))
            if self._mentions(preferences, "фрукт"):
                canape_requirements.append(("ананас", "Канапе"))
            for query, submenu in canape_requirements[:3]:
                found, group_warnings = self.select(
                    order, event=event, slots=[Slot(submenu=submenu, query=query)],
                    used=used, label=submenu, avoided=avoided, rng=rng,
                )
                selected.extend(found)
                warnings.extend(group_warnings)

            canapes = (
                self._requested_position_count(
                    order, "Канапе", self.rules.buffet_canape_count
                ) - len(selected)
            )
        else:
            canapes = 0
        if canapes > 0:
            found, group_warnings = self.select(
                order,
                event=event,
                slots=[
                    Slot(submenu="Канапе", protein=protein)
                    for protein in self.balanced_proteins(canapes)
                ],
                used=used,
                label="Канапе",
                avoided=avoided,
                rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)

        if self._buffet_section_requested(order, "Холодные закуски"):
            bruschetta = self._requested_position_count(
                order,
                "Брускет",
                self.rules.buffet_bruschetta_count + int(appetizer_focus),
            )
            found, group_warnings = self.select(
                order, event=event,
                slots=[Slot(submenu="Брускет", protein=protein)
                       for protein in self.balanced_proteins(bruschetta)],
                used=used, label="Брускетты", avoided=avoided, rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)

            found = self._items(
                event=event, count=1, query="Фрукты на шпажке", used=used,
                avoided=avoided, order=order,
            )
            selected.extend(found)
            if not found:
                warnings.append("Не удалось подобрать лёгкую фруктовую позицию.")

        if self._buffet_section_requested(order, "Салат"):
            found, group_warnings = self.select(
                order, event=event,
                slots=[Slot(sections=("Салат",), protein=protein)
                    for protein in self.balanced_proteins(
                        self._requested_position_count(
                            order, "Салат", self.rules.buffet_salad_count
                        )
                    )],
                used=used, label="Салаты", avoided=avoided, rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)

        # Keep the buffet inside its own catalog event even when the client asks to put
        # hot food on the shared table. Banquet dishes require a manager-approved format
        # change and must never leak into an automatic buffet proposal.
        hot_sections = tuple(
            section for section in ("Горячие блюда", "Горячие закуски")
            if self._buffet_section_requested(order, section)
        )
        if hot_sections:
            # A shashlik request is a request for the hot category to contain several
            # shashlik variants. Reserving only the first slot left the second slot free
            # to become an unrelated dish, after which weight recovery could add another
            # unrelated hot row instead of using the same requested group.
            wants_shashlik = self._mentions(preferences, "шашлык", "шашлыч")
            hot_count = self._requested_position_count(
                order, "Горяч", self.rules.buffet_hot_count
            )
            if wants_shashlik:
                hot_count = max(
                    hot_count,
                    *(
                        self._requested_position_count(order, label, hot_count)
                        for label in ("Шашлычки", "Шашлычок", "Шашлык")
                    ),
                )
            found, group_warnings = self.select(
                order, event=event,
                slots=[
                    Slot(
                        sections=hot_sections,
                        protein=protein,
                        query="шашлыч" if wants_shashlik else "",
                    )
                    for protein in self.balanced_proteins(hot_count)
                ],
                used=used, label="Горячее", avoided=avoided, rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)
            if self._mentions(
                preferences, "горячее в стол", "горячее на стол", "горячие блюда в стол"
            ):
                warnings.append(
                    "Для фуршета подобрано горячее только из фуршетного раздела; "
                    "подачу блюда в стол должен подтвердить менеджер."
                )

            garnish = self._buffet_garnish(order, used, rng, hot_items=found)
            selected.extend(garnish)

        selected.extend(self._dessert_items(
            order, event, used, warnings, avoided=avoided, rng=rng
        ))
        return [self._line(item, portions) for item in selected], warnings

    def _buffet_garnish(
        self,
        order: Order,
        used: set[int],
        rng: random.Random | None,
        *,
        hot_items: list[MenuItem] | None = None,
    ) -> list[MenuItem]:
        """Add one curated 150 g garnish to a pure buffet — only if it was asked for.

        A garnish used to appear on a coin flip, which made the same order arrive with
        and without buckwheat depending on the rebuild seed. It is now an opt-in group
        of `menu_exclusions`: without an explicit wish or an exact category quantity
        `_auto_selectable` empties the curated list and this returns nothing. What
        stays here is the pairing rule — potato to meat, vegetables to fish — and the
        guarantee that neither the dish nor its price ever comes from the LLM.
        """
        if EventFormat.BUFFET not in order.all_formats:
            return []
        candidate_ids = self.rules.buffet_garnish_item_ids
        hot_families = {
            self._protein_of(item) for item in (hot_items or [])
        } - {None}
        if hot_families:
            # The standard buffet has one meat and one fish hot dish. Pick which
            # protein to complement, then keep the actual garnish choice random
            # within that explicitly curated group.
            # Some callers (including legacy integrations and direct planner use) do
            # not provide a variation RNG. Explicit garnish quantities must still be
            # honored in that case, so use a stable choice instead of dereferencing
            # None. Normal bot builds retain the seeded random behavior.
            target_family = (
                rng.choice(sorted(hot_families))
                if rng is not None
                else sorted(hot_families)[0]
            )
            candidate_ids = (
                self.rules.buffet_garnish_meat_item_ids
                if target_family == MEAT
                else self.rules.buffet_garnish_fish_item_ids
            )
        candidates = [
            self.catalog.get(item_id)
            for item_id in candidate_ids
            if item_id not in used
        ]
        candidates = [
            item for item in candidates
            if item is not None
            and self._auto_selectable(item, order)
        ]
        if not candidates:
            return []
        item = rng.choice(candidates) if rng is not None else candidates[0]
        used.add(item.id)
        return [item]

    def _banquet(
        self,
        order: Order,
        used: set[int],
        avoided: set[int],
        rng: random.Random | None,
    ) -> tuple[list[EstimateLine], list[str]]:
        guests = order.guest_count or 1
        portions = math.ceil(guests / 2)
        event = "Банкет"
        selected: list[MenuItem] = []
        warnings: list[str] = []
        groups = (
            ("Холодные закуски", ("Холодные закуски",), self.rules.banquet_cold_count),
            ("Салаты", ("Салат",), self.rules.banquet_salad_count),
            ("Горячие блюда", ("Горячие блюда",), self.rules.banquet_hot_count),
        )
        for label, sections, count in groups:
            if not any(self._section_requested(order, section) for section in sections):
                continue
            found, group_warnings = self.select(
                order,
                event=event,
                slots=[
                    Slot(sections=sections, protein=protein)
                    for protein in self.balanced_proteins(count)
                ],
                used=used,
                label=label,
                spread=sections[0] in self.rules.price_spread_sections,
                avoided=avoided,
                rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)
        selected.extend(self._dessert_items(
            order, event, used, warnings, avoided=avoided, rng=rng
        ))
        return [self._line(item, portions) for item in selected], warnings

    def _coffee_break(
        self,
        order: Order,
        used: set[int],
        avoided: set[int],
        rng: random.Random | None,
    ) -> tuple[list[EstimateLine], list[str]]:
        guests = order.guest_count or 1
        event = "Кофе-пауза"
        selected: list[MenuItem] = []
        warnings: list[str] = []
        for label, count in (("Выпечка", 3), ("Сендвич", 2)):
            found, group_warnings = self.select(
                order,
                event=event,
                slots=[Slot(submenu=label) for _ in range(count)],
                used=used,
                label=label,
                avoided=avoided,
                rng=rng,
            )
            selected.extend(found)
            warnings.extend(group_warnings)
        selected.extend(
            self._items(event="Напитки", count=2, submenu="Чай/Кофе", used=used)
        )
        selected.extend(self._dessert_items(
            order, event, used, warnings, avoided=avoided, rng=rng
        ))
        return [self._line(item, guests) for item in selected], warnings

    def _delivery(
        self,
        order: Order,
        used: set[int],
        avoided: set[int],
        rng: random.Random | None,
    ) -> tuple[list[EstimateLine], list[str]]:
        """Delivery is the buffet food without the crew; `_operational_lines` drops the rest."""
        return self._buffet(order, used, avoided, rng)

    def _dessert_items(
        self,
        order: Order,
        event: str,
        used: set[int],
        warnings: list[str],
        *,
        avoided: set[int],
        rng: random.Random | None,
    ) -> list[MenuItem]:
        """Desserts stay opt-in: they are added only when explicitly asked for."""
        if not self._desserts_requested(order):
            return []
        count = self.rules.requested_dessert_count
        found, group_warnings = self.select(
            order,
            event=event,
            slots=[Slot(sections=("Десерт",)) for _ in range(count)],
            used=used,
            label="Десерты",
            avoided=avoided,
            rng=rng,
        )
        warnings.extend(group_warnings)
        return found

    def _is_dessert(self, item: MenuItem) -> bool:
        return item.section == "Десерт" or self._mentions(
            f"{item.submenu1} {item.submenu2} {item.submenu3}", "десерт"
        )

    # These words are safe legacy fallbacks when the model did not populate
    # `drink_requests`.  Coffee and tea deliberately stay out: they are too common in
    # unrelated words and must be carried as explicit named requests by the model.
    DRINK_TERMS: tuple[str, ...] = ("лимонад", "морс", "сок")

    def _explicit_drink_requests(self, order: Order) -> list[str]:
        if order.include_drinks is False:
            return []
        if order.drink_requests:
            return list(dict.fromkeys(request.strip() for request in order.drink_requests if request.strip()))
        text = order.preferences or ""
        stems = [text_match.stem(word) for word in text_match.words(text)]
        requests = [
            term for term in self.DRINK_TERMS
            if any(text_match.term_matches(term, candidate) for candidate in stems)
        ]
        return [] if self._declined(
            text, r"лимонад\w*|напитк\w*|морс\w*|сок\w*|напитков"
        ) else requests

    def _drinks_requested(self, order: Order) -> bool:
        """Drinks are opt-in, and a generic request is not a license to guess lemonade."""
        return bool(self._explicit_drink_requests(order)) or order.include_drinks is True

    def _drink_candidates(self, request: str) -> list[MenuItem]:
        normalized = text_match.normalize(request).replace("-", " ")
        if any(marker in normalized for marker in ("кофе станц", "кофейная станц", "кофейня")):
            return self.catalog.candidates("мобильная кофейня", event="Напитки")
        return self.catalog.candidates(request, event="Напитки")

    def _drink_servings(self, item: MenuItem) -> int:
        name = item.name.casefold()
        if "лимонад" in name:
            return max(1, int(item.output / Decimal("1000")) * self.rules.lemonade_guests_per_liter)
        portion_ml = Decimal("250") if "кофейн" in name else Decimal("200")
        return max(1, int(item.output / portion_ml))

    def _drink_lines(
        self, order: Order, used: set[int]
    ) -> tuple[list[EstimateLine], list[str]]:
        requests = self._explicit_drink_requests(order)
        if not requests:
            if order.include_drinks is True:
                return [], [
                    "Напитки запрошены без названий, поэтому ничего не добавлено: "
                    "укажите, например, чай, кофе-станцию, лимонад или морс."
                ]
            return [], []
        guests = order.guest_count or 1
        lines: list[EstimateLine] = []
        warnings: list[str] = []
        for request in requests:
            candidates = [item for item in self._drink_candidates(request) if item.id not in used]
            if not candidates:
                warnings.append(f"Не удалось найти напиток «{request}» в каталоге.")
                continue
            item = min(
                candidates,
                key=lambda row: (row.price / self._drink_servings(row), row.price, row.id),
            )
            used.add(item.id)
            lines.append(self._line(
                item, math.ceil(guests / self._drink_servings(item)), kind="drink"
            ))
        return lines, warnings

    def operational_format(self, order: Order) -> EventFormat | None:
        """The format the crew, the serving and the delivery are charged by.

        A welcome buffet followed by a banquet is one crew arriving once at one venue.
        Adding the operational lines of both stages would bill the client twice for the same
        waiters, the same serving and the same van, so the heaviest stage decides.
        """
        formats = order.all_formats
        return max(formats, key=lambda fmt: FORMAT_WEIGHT[fmt]) if formats else None

    def _operational_lines(self, order: Order) -> list[EstimateLine]:
        event_format = self.operational_format(order)
        if event_format == EventFormat.DELIVERY:
            return [self._delivery_line(order)]

        guests = order.guest_count or 1
        lines: list[EstimateLine] = []
        staff_count = 0
        if order.needs_service is not False:
            ratio = (
                self.rules.banquet_waiter_guests
                if event_format == EventFormat.BANQUET
                else self.rules.buffet_waiter_guests
            )
            waiters = math.ceil(guests / ratio)
            waiter_price = self._catalog_price("Официант (стандарт)", Decimal("7500"))
            lines.append(
                self._manual(
                    "Персонал", "Официант (стандарт)", waiters, waiter_price, "staff"
                )
            )
            staff_count = waiters
            if event_format == EventFormat.BANQUET:
                lines.append(
                    self._manual(
                        "Персонал",
                        "Менеджер банкетной службы",
                        1,
                        self.rules.banquet_manager_price,
                        "staff",
                    )
                )
                staff_count += 1

        cooks_by_default = (
            event_format.value in self.rules.automatic_cook_formats
            and order.needs_service is not False
            and order.needs_cooks is not False
        )
        cooks_requested = order.needs_cooks is True
        if cooks_by_default or cooks_requested:
            cooks = math.ceil(guests / self.rules.cook_guests) + int(order.include_animation)
            cook_price = self._catalog_price("Повар (стандарт)", Decimal("7500"))
            lines.append(
                self._manual(
                    "Персонал", "Повар (стандарт)", cooks, cook_price, "staff"
                )
            )
            staff_count += cooks

        serving_price = (
            self.rules.banquet_serving_per_guest
            if event_format == EventFormat.BANQUET
            else self.rules.buffet_serving_per_guest
        )
        if order.needs_tableware is not False:
            lines.append(
                self._manual(
                    "Аренда оборудования",
                    "Сервировка и оборудование",
                    guests,
                    serving_price,
                    "equipment",
                )
            )
        lines.append(self._delivery_line(order))
        return lines

    @staticmethod
    def _taxi_notice(order: Order) -> str | None:
        """Taxi is never billed in the estimate; after midnight it is paid directly."""
        if order.end_time and order.end_time.hour < 6 and order.needs_service is not False:
            return (
                "Мероприятие заканчивается после полуночи: такси официантам не включено "
                "в смету и оплачивается им лично по факту вызова."
            )
        return None

    def _delivery_line(self, order: Order) -> EstimateLine:
        if order.logistics_total is not None:
            return self._manual(
                "Логистика", "Доставка и логистика (по согласованию)", 1,
                order.logistics_total, "logistics",
            )
        address = f"{order.venue_city or ''} {order.venue_address or ''}".casefold()
        region = bool(order.venue_city and order.venue_city.casefold().strip() != "москва") or any(
            marker in address for marker in ("область", "обл.", "мо,")
        )
        banquet = self.operational_format(order) == EventFormat.BANQUET
        if banquet:
            one_way = (
                self.rules.banquet_delivery_region_one_way
                if region
                else self.rules.banquet_delivery_moscow_one_way
            )
        else:
            one_way = (
                self.rules.buffet_delivery_region_one_way
                if region
                else self.rules.buffet_delivery_moscow_one_way
            )
        return self._manual(
            "Логистика", "Доставка туда и обратно", 2, one_way, "logistics"
        )

    def _catalog_price(self, name: str, fallback: Decimal) -> Decimal:
        result = self.catalog.search(name, event="Дополнительные расходы", limit=10)
        exact = next((item for item in result if item.name.strip() == name), None)
        return exact.price if exact else fallback

    @staticmethod
    def _manual(
        section: str, name: str, quantity: int, price: Decimal, kind: str
    ) -> EstimateLine:
        return EstimateLine(
            section=section,
            name=name,
            quantity=Decimal(quantity),
            unit_price=price,
            kind=kind,
        )

    def _spread_commission(
        self, lines: Iterable[EstimateLine], *, commission_percent: Decimal | None = None
    ) -> list[EstimateLine]:
        percent = self.commission_percent if commission_percent is None else commission_percent
        multiplier = Decimal("1") + percent / Decimal("100")
        result: list[EstimateLine] = []
        for line in lines:
            result.append(
                line.model_copy(
                    update={
                        "unit_price": (line.unit_price * multiplier).quantize(
                            Decimal("0.01"), rounding=ROUND_CEILING
                        )
                    }
                )
            )
        return result

    def _fit_to_budget(
        self,
        lines: list[EstimateLine],
        order: Order,
        *,
        avoid_item_ids: set[int] | None = None,
    ) -> tuple[list[EstimateLine], list[str]]:
        """Increase food quantities evenly until the estimate reaches the target band.

        The budget remains a hard upper bound. Operational quantities and drinks are never
        padded; only already selected food positions can grow, with one portion per guest as
        the ceiling. Large shared plates use a stricter ceiling.
        """
        budget = order.effective_budget
        if not budget:
            return lines, []
        allowed_budget = budget + self.rules.budget_overrun_tolerance
        result = list(lines)
        total = sum((line.total for line in result), Decimal(0))
        warnings: list[str] = []
        if total > allowed_budget:
            result, total, reduced = self._reduce_to_budget(result, order, allowed_budget)
            if reduced:
                warnings.append(
                    "Количество порций уменьшено до безопасного минимального уровня, "
                    "чтобы уложиться в бюджет. Состав должен подтвердить менеджер."
                )
            if total > allowed_budget:
                return self._enforce_minimum_food_weight(
                    result, order, allowed_budget, warnings
                )

        target = (order.target_budget or budget) * self.rules.budget_target_ratio
        minimum = budget * self.rules.budget_min_ratio
        requested_weight_cap = self.requested_food_weight_cap(order)
        if total >= target:
            if total > budget:
                warnings.append(
                    "Расчёт превышает заявленный бюджет в пределах разрешённых "
                    f"{self.rules.budget_overrun_tolerance:,.0f} ₽."
                )
            return self._enforce_minimum_food_weight(
                result, order, allowed_budget, warnings
            )

        guests = order.guest_count or 1
        appetizer_focus = self._mentions(
            order.preferences or "", "акцент на закуск", "больше закус"
        )
        growable: list[tuple[int, Decimal]] = []
        for index, line in enumerate(result):
            if line.kind != "menu":
                continue
            if line.section == "Анимация":
                continue
            if appetizer_focus and line.section == "Десерт":
                continue
            if line.section == "Блюда в стол" or line.output >= Decimal("400"):
                maximum = Decimal(math.ceil(guests / self.rules.shared_plate_max_guests))
            else:
                maximum = Decimal(guests)
            if line.quantity < maximum:
                growable.append((index, maximum))

        if appetizer_focus:
            growable.sort(
                key=lambda pair: (
                    0
                    if result[pair[0]].section in {"Холодные закуски", "Салат"}
                    else 1,
                    pair[0],
                )
            )

        while total < target:
            progressed = False
            for index, maximum in growable:
                line = result[index]
                if line.quantity >= maximum or total + line.unit_price > allowed_budget:
                    continue
                if (
                    requested_weight_cap is not None
                    and self.food_weight(result) + line.output > requested_weight_cap
                ):
                    continue
                result[index] = line.model_copy(
                    update={"quantity": line.quantity + Decimal(1)}
                )
                total += line.unit_price
                progressed = True
                if total >= target:
                    break
            if not progressed:
                break

        if total < target:
            result, total, added = self._widen_to_budget(
                result,
                order,
                allowed_budget,
                target,
                avoid_item_ids=avoid_item_ids,
            )
            if added:
                warnings.append(
                    "Каждая позиция уже подана по порции на гостя, поэтому состав "
                    f"расширен, чтобы использовать бюджет: {', '.join(added)}. "
                    "Сочетаемость должен подтвердить менеджер."
                )

        if total < minimum:
            warnings.append(
                "Не удалось собрать содержательное меню минимум на "
                f"{self.rules.budget_min_ratio * 100:.0f}% бюджета без искусственных услуг: "
                f"использовано {total / budget * 100:.0f}%."
            )
        elif total > budget:
            warnings.append(
                "Расчёт превышает заявленный бюджет в пределах разрешённых "
                f"{self.rules.budget_overrun_tolerance:,.0f} ₽."
            )
        return self._enforce_minimum_food_weight(result, order, allowed_budget, warnings)

    def minimum_food_weight(self, order: Order) -> Decimal:
        """Required food output for the event; beverages and operations are excluded."""
        per_guest = Decimal(0)
        for event_format in order.all_formats:
            per_guest = max(per_guest, {
                EventFormat.COFFEE_BREAK: self.rules.coffee_break_min_food_grams_per_guest,
                EventFormat.BUFFET: self.rules.buffet_min_food_grams_per_guest,
                EventFormat.BANQUET: self.rules.banquet_min_food_grams_per_guest,
                EventFormat.DELIVERY: self.rules.buffet_min_food_grams_per_guest,
            }[event_format])
        requested = order.min_food_grams_per_person or Decimal(0)
        return max(per_guest, requested) * Decimal(order.guest_count or 0)

    def requested_food_weight_cap(self, order: Order) -> Decimal | None:
        """Upper end of a manager-stated output corridor for budget filling."""
        if not (
            order.min_food_grams_per_person
            and self.rules.requested_food_output_limits_budget_fill
        ):
            return None
        return self.minimum_food_weight(order) * (
            Decimal("1") + self.rules.requested_food_output_tolerance_ratio
        )


    @staticmethod
    def food_weight(lines: Iterable[EstimateLine]) -> Decimal:
        return sum(
            (line.output * line.quantity for line in lines if line.kind == "menu"),
            Decimal(0),
        )

    def _enforce_minimum_food_weight(
        self, lines: list[EstimateLine], order: Order, budget: Decimal,
        warnings: list[str],
    ) -> tuple[list[EstimateLine], list[str]]:
        """Trade low-output portions for filling dishes without raising the total.

        Price level alone does not imply an adequate food yield: premium canapés can
        consume the whole food budget while leaving a banquet short by kilograms.  The
        exchange keeps the calculation deterministic and within its existing limit.
        """
        if order.section_quantities:
            return lines, warnings
        required = self.minimum_food_weight(order)
        result = list(lines)
        current = self.food_weight(result)
        total = sum((line.total for line in result), Decimal(0))
        if not required:
            return result, warnings
        if current >= required:
            target = (order.target_budget or order.effective_budget) * self.rules.budget_target_ratio
            if total < target:
                result, _, grown = self._top_up_existing_food(
                    result, order, order.effective_budget, target
                )
                if grown:
                    warnings.append(
                        "Бюджет дополнительно заполнен порциями уже выбранных пожеланных "
                        "блюд: " + ", ".join(grown) + "."
                    )
            return result, warnings

        multiplier = Decimal("1") + self.commission_for(order) / Decimal("100")
        used = {line.item_id for line in result if line.item_id}
        sections = {
            line.section for line in result
            if line.kind == "menu" and line.section != "Анимация"
            and not self._is_shared_portion(line)
        }
        # The initial composition can be entirely canapé/salad based.  A minimum food
        # output needs access to a substantial hot dish as well, otherwise there is no
        # legal trade that can recover the missing kilograms. An explicit section list
        # remains a hard client constraint.
        if not order.menu_sections:
            sections.update({"Холодные закуски", "Салат", "Горячие закуски", "Горячие блюда"})
        candidates: list[MenuItem] = []
        for event in dict.fromkeys(self._event_name(fmt) for fmt in order.all_formats):
            candidates.extend(
                item for section in sections
                for item in self.catalog.candidates(event=event, section=section)
                if item.id not in used
                and item.output > 0
                and not self._is_animation(item)
                and not self._is_shared_portion(item)
                and (self._desserts_requested(order) or not self._is_dessert(item))
                and self._auto_selectable(item, order)
            )
        unique_candidates = {item.id: item for item in candidates}.values()
        candidate_prices = {
            item.id: (item.price * multiplier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            for item in unique_candidates
        }
        candidate_pool = list(unique_candidates)
        ranked_candidates = sorted(
            candidate_pool,
            key=lambda item: (
                not bool(self._preference_score(item, order)),
                -item.output / candidate_prices[item.id],
                -item.output,
                item.id,
            ),
        )
        # Requested groups get first refusal, but once their affordable variants are
        # exhausted the weight recovery must still see cheap unrequested food. Restricting
        # this list to preferred rows made a tight budget either overrun or stop below the
        # declared output even though the catalog had inexpensive filling dishes.
        candidates = ranked_candidates
        guests = Decimal(order.guest_count or 1)
        # The normal budget reducer preserves 30% of every selected dish.  When the
        # whole menu is under its nutritional minimum, preserving variety cannot take
        # priority over feeding the guests: keep one tasting portion of each original
        # dish and transfer the rest into filling alternatives.
        minimum_portions = Decimal(math.ceil(
            guests * self.rules.minimum_menu_portion_ratio
        ))
        added_ids: set[int] = set()
        changed: list[str] = []
        while current < required:
            removable = [
                (index, line) for index, line in enumerate(result)
                if line.kind == "menu" and line.section != "Анимация"
                and not self._is_shared_portion(line)
                and line.quantity > minimum_portions
            ]
            if not removable:
                break
            removable.sort(key=lambda pair: (
                pair[1].output / pair[1].unit_price if pair[1].unit_price else Decimal(0),
                pair[1].output,
                pair[0],
            ))
            chosen: tuple[int, EstimateLine, MenuItem] | None = None
            for index, removed in removable:
                compatible = [
                    item for item in candidates
                    if (item.id in added_ids or len(added_ids) < self.rules.weight_fill_max_positions)
                    and item.output > removed.output
                    and (
                        total > budget
                        or (
                            removed.quantity >= minimum_portions
                            and total - removed.unit_price * minimum_portions
                            + candidate_prices[item.id] * minimum_portions <= budget
                        )
                    )
                    and next(
                        (line.quantity for line in result if line.item_id == item.id),
                        Decimal(0),
                    ) < guests
                ]
                if compatible:
                    chosen = index, removed, compatible[0]
                    break
            if not chosen:
                break
            index, removed, item = chosen
            added_index = next(
                (i for i, line in enumerate(result) if line.item_id == item.id), None
            )
            quantity = minimum_portions if added_index is None else Decimal(1)
            result[index] = removed.model_copy(update={"quantity": removed.quantity - quantity})
            total += (candidate_prices[item.id] - removed.unit_price) * quantity
            if added_index is None:
                result.append(self._line(item, quantity).model_copy(
                    update={"unit_price": candidate_prices[item.id]}
                ))
                added_ids.add(item.id)
                changed.append(item.name)
            else:
                line = result[added_index]
                result[added_index] = line.model_copy(update={"quantity": line.quantity + Decimal(1)})
            current += (item.output - removed.output) * quantity

        shared_maximum = Decimal(math.ceil(
            float(guests / self.rules.shared_plate_max_guests)
        ))
        while current < required:
            growable_shared = [
                (index, line) for index, line in enumerate(result)
                if line.kind == "menu" and self._is_shared_portion(line)
                and line.quantity < shared_maximum
                and total + line.unit_price <= budget
            ]
            if not growable_shared:
                break
            index, line = max(
                growable_shared,
                key=lambda pair: (
                    pair[1].output / pair[1].unit_price if pair[1].unit_price else Decimal(0),
                    pair[1].output,
                ),
            )
            result[index] = line.model_copy(update={"quantity": line.quantity + Decimal(1)})
            total += line.unit_price
            current += line.output
            changed.append(line.name)

        # Once all low-yield portions have been traded away, a strict food-output
        # request still has to be fulfilled. Add the most filling remaining dishes even
        # when that takes the draft over budget; the warning below gives the manager the
        # exact amount to reconcile instead of silently serving too little food.
        while current < required and len(added_ids) < self.rules.weight_fill_max_positions:
            item = next(
                (
                    candidate for candidate in candidates
                    if candidate.id not in added_ids
                    and not any(line.item_id == candidate.id for line in result)
                ),
                None,
            )
            if item is None:
                break
            quantity = max(minimum_portions, min(
                guests,
                Decimal(math.ceil(float((required - current) / item.output))),
            ))
            if quantity <= 0:
                break
            result.append(self._line(item, quantity).model_copy(
                update={"unit_price": candidate_prices[item.id]}
            ))
            total += candidate_prices[item.id] * quantity
            current += item.output * quantity
            added_ids.add(item.id)
            changed.append(item.name)

        optimized, optimized_weight, optimized_total = self._global_budget_optimize(
            result, order, budget, required
        )
        if optimized is not None:
            result = optimized
            current = optimized_weight
            total = optimized_total
            warnings.append(
                "Меню глобально оптимизировано по бюджету: выбраны более дешёвые "
                "допустимые позиции с сохранением минимального выхода еды."
            )
        if current < required:
            result, traded = self._trade_variety_for_weight(
                result, order, budget, required, candidates, candidate_prices
            )
            if traded:
                warnings.extend(traded)
                current = self.food_weight(result)
                total = sum((line.total for line in result), Decimal(0))
        if current >= required and total < order.effective_budget:
            result, total, grown = self._top_up_existing_food(
                result, order, order.effective_budget,
                (order.target_budget or order.effective_budget) * self.rules.budget_target_ratio,
            )
            if grown:
                warnings.append(
                    "Бюджет дополнительно заполнен порциями уже выбранных пожеланных "
                    "блюд: " + ", ".join(grown) + "."
                )
                current = self.food_weight(result)
        # The later passes may drop a dish an earlier one had traded in, so the list of
        # redistributed positions is assembled from the composition that actually ships.
        survived = {line.name for line in result}
        if kept := [name for name in dict.fromkeys(changed) if name in survived]:
            warnings.append(
                "Состав перераспределён по выходу блюд до минимальной нормы: "
                + ", ".join(kept) + "."
            )
        # A transient overrun from an intermediate pass is not what the manager sees in
        # the final total; keep the message only while it is still true.
        if order.effective_budget and total <= order.effective_budget:
            warnings[:] = [
                warning for warning in warnings
                if not warning.startswith("Расчёт превышает заявленный бюджет")
            ]
        if current < required:
            warnings.append(
                "Не удалось достичь минимального выхода еды "
                f"{required:,.0f} г: в черновике {current:,.0f} г. "
                "Нужна ручная корректировка состава или бюджета."
            )
        elif total > budget:
            warnings.append(
                "Для минимального выхода еды "
                f"{required:,.0f} г заявленного бюджета недостаточно: "
                f"смета превышает его на {total - budget:,.0f} ₽."
            )
        return result, warnings

    def _top_up_existing_food(
        self,
        lines: list[EstimateLine],
        order: Order,
        budget: Decimal,
        target: Decimal,
    ) -> tuple[list[EstimateLine], Decimal, list[str]]:
        """Spend a remaining budget on selected dishes after weight recovery.

        Weight recovery may remove a low-yield row or replace quantities after the normal
        budget fitter has already run.  Without this final pass the estimate could finish
        at the requested weight but below 90% of the budget.  Only existing regular food
        rows grow here; no new semantic choice is invented at this late stage.
        """
        result = list(lines)
        total = sum((line.total for line in result), Decimal(0))
        if order.section_quantities:
            return result, total, []
        guests = Decimal(order.guest_count or 1)
        cap = self.requested_food_weight_cap(order)
        grown: list[str] = []
        while total < target:
            options: list[tuple[int, EstimateLine, bool]] = []
            for index, line in enumerate(result):
                if (
                    line.kind != "menu"
                    or line.section == "Анимация"
                    or self._is_shared_portion(line)
                    or line.output <= 0
                    or line.quantity >= guests
                    or total + line.unit_price > min(budget, order.effective_budget)
                    or cap is not None and self.food_weight(result) + line.output > cap
                ):
                    continue
                source = self.catalog.get(line.item_id) if line.item_id else None
                options.append((index, line, bool(source and self._preference_score(source, order))))
            if not options:
                break
            index, line, preferred = max(
                options,
                key=lambda option: (
                    option[2], option[1].unit_price, -option[1].output, -option[0]
                ),
            )
            result[index] = line.model_copy(update={"quantity": line.quantity + Decimal(1)})
            total += line.unit_price
            if preferred:
                grown.append(line.name)
        return result, total, list(dict.fromkeys(grown))

    def _trade_variety_for_weight(
        self,
        lines: list[EstimateLine],
        order: Order,
        budget: Decimal,
        required: Decimal,
        candidates: Iterable[MenuItem],
        candidate_prices: dict[int, Decimal],
    ) -> tuple[list[EstimateLine], list[str]]:
        """Buy the missing food output with the money the thinnest positions hold.

        Every earlier pass trades one portion for one portion, so a 640 ₽ salad slot
        keeps money that four 132 ₽ pies would have turned into a kilogram of food: a
        50-guest buffet stops at 550 г per guest with the budget fully spent.  When the
        norm is still unmet, the number of positions loses to the norm — the least
        filling automatic slot is dropped and its money goes into the best
        output-per-ruble dishes.  Each used section keeps at least one position, and
        dishes named by the client are never touched.
        """
        guests = Decimal(order.guest_count or 1)
        # A position nobody can taste is not food: a new dish joins the draft only when
        # the same floor the budget reducer keeps — 30% of the guests — fits too.
        minimum_portions = Decimal(math.ceil(
            guests * self.rules.minimum_menu_portion_ratio
        ))
        # Spending the rounding tolerance here would buy grams at the price of a visible
        # overrun; the weight recovery stays inside the budget the client stated.
        limit = min(budget, order.effective_budget) if order.effective_budget else budget
        result = list(lines)
        removed: list[str] = []
        prices = dict(candidate_prices)
        budget_preference_ids = (
            self._budget_protected_preference_ids(result, order)
            if self.segment(order) is PriceSegment.BUDGET
            else set()
        )
        ladder = sorted(
            (
                item for item in {item.id: item for item in candidates}.values()
                if item.output > 0 and item.id in prices
            ),
            key=lambda item: (prices[item.id] / item.output, prices[item.id], item.id),
        )

        def named_by_client(line: EstimateLine) -> bool:
            """Looser than `_preference_score`, and deliberately so.

            The catalog matcher rejects «брускет» for «Мини-брускетта» because one
            stem is a bare prefix of the other. That is right when the phrase has to
            pick a dish, and wrong here, where the only consequence is keeping a dish
            the client asked for: this check may protect a position, never select one.
            """
            if self.segment(order) is PriceSegment.BUDGET:
                return line.item_id in budget_preference_ids
            stems = {text_match.stem(word) for word in text_match.words(line.name)}
            return any(
                len(term) >= 4
                and any(
                    stem.startswith(term) or term.startswith(stem) for stem in stems
                )
                for constraint in order.menu_preferences
                for query in (constraint.text, *constraint.search_variants)
                for term in text_match.terms(query)
            )

        def tradable(line: EstimateLine) -> bool:
            if line.kind != "menu" or line.section == "Анимация" or line.output <= 0:
                return False
            if not line.item_id or self._is_shared_portion(line):
                return False
            if named_by_client(line):
                return False
            source = self.catalog.get(line.item_id)
            return bool(source) and (
                self.segment(order) is PriceSegment.BUDGET
                or not self._preference_score(source, order)
            )

        def per_gram(line: EstimateLine) -> Decimal:
            return line.unit_price / line.output

        def total() -> Decimal:
            return sum((line.total for line in result), Decimal(0))

        def grow() -> None:
            while self.food_weight(result) < required:
                spent = total()
                growable = [
                    (index, line) for index, line in enumerate(result)
                    if tradable(line) and line.quantity < guests
                    and spent + line.unit_price <= limit
                ]
                cheapest = min(
                    growable,
                    key=lambda pair: (per_gram(pair[1]), pair[1].unit_price, pair[0]),
                    default=None,
                )
                present = {line.item_id for line in result if line.item_id}
                addition = next(
                    (
                        item for item in ladder
                        if item.id not in present
                        and spent + prices[item.id] * minimum_portions <= limit
                    ),
                    None,
                )
                if addition is not None and (
                    cheapest is None
                    or prices[addition.id] / addition.output < per_gram(cheapest[1])
                ):
                    result.append(self._line(addition, minimum_portions).model_copy(
                        update={"unit_price": prices[addition.id]}
                    ))
                    continue
                if cheapest is None:
                    return
                index, line = cheapest
                result[index] = line.model_copy(
                    update={"quantity": line.quantity + Decimal(1)}
                )

        while True:
            grow()
            if self.food_weight(result) >= required:
                break
            spent = total()
            present = {line.item_id for line in result if line.item_id}
            best_rate = min(
                [
                    per_gram(line) for line in result
                    if tradable(line) and line.quantity < guests
                ]
                + [
                    prices[item.id] / item.output for item in ladder[:1]
                    if item.id not in present
                ],
                default=None,
            )
            if best_rate is None:
                break
            counts: dict[str, int] = {}
            protected_sections = {
                line.section for line in result if line.item_id in budget_preference_ids
            }
            for line in result:
                if (
                    line.kind == "menu"
                    and line.section != "Анимация"
                    and not self._is_shared_portion(line)
                ):
                    counts[line.section] = counts.get(line.section, 0) + 1
            donor = max(
                (
                    line for line in result
                    if tradable(line)
                    and (
                        counts[line.section] > 1
                        or line.section not in protected_sections
                    )
                    and per_gram(line) > best_rate
                ),
                key=lambda line: (per_gram(line), line.unit_price, line.item_id or 0),
                default=None,
            )
            if donor is None:
                break
            result.remove(donor)
            removed.append(donor.name)
            if total() >= spent:  # defensive: removal must always free money
                break

        if not removed and self.food_weight(result) == self.food_weight(lines):
            return lines, []
        warnings = [
            "Состав пересобран под заявленный выход еды: бюджет перераспределён "
            "в пользу более сытных позиций."
        ]
        if removed:
            warnings.append(
                "Ради нормы выхода из автоматического состава убраны наименее сытные "
                "позиции: " + ", ".join(dict.fromkeys(removed)) + "."
            )
        return result, warnings

    def _global_budget_optimize(
        self,
        lines: list[EstimateLine],
        order: Order,
        budget: Decimal,
        required_weight: Decimal,
        *,
        relax_preferences: bool = False,
    ) -> tuple[list[EstimateLine] | None, Decimal, Decimal]:
        """Find a cheaper whole-menu composition when local weight fitting overruns.

        The regular fitter changes one line at a time.  Here we rebuild all regular food
        slots from the catalog, keep mandatory shared plates and operations untouched,
        then spend the remaining food budget on the best output-per-ruble portions.  It
        is a bounded deterministic search, not an LLM decision or an unbounded knapsack.
        """
        # The automatic +2 000 ₽ tolerance is for rounding a portion quantity, not a
        # target for the global budget rebuild.  Prefer the actual client budget here;
        # otherwise the optimizer deliberately fills the tolerance and reports a 100.7%
        # menu as if it were budget-compliant.
        budget = min(budget, order.effective_budget) if order.effective_budget else budget
        original_total = sum((line.total for line in lines), Decimal(0))
        if not self.rules.global_budget_optimization_enabled or original_total <= budget:
            return None, self.food_weight(lines), original_total

        multiplier = Decimal("1") + self.commission_for(order) / Decimal("100")
        events = tuple(dict.fromkeys(self._event_name(fmt) for fmt in order.all_formats))
        guests = Decimal(order.guest_count or 1)
        used_ids: set[int] = set()
        replacements: list[EstimateLine] = []
        fixed_lines: list[EstimateLine] = []
        replaceable: list[EstimateLine] = []
        protected_preference_ids = (
            self._budget_protected_preference_ids(lines, order)
            if relax_preferences
            else set()
        )
        # Two passes on purpose. While classification and selection ran together,
        # `used_ids` only knew the lines already visited, so an early slot could pick a
        # dish that a kept line further down the draft still held — and the manager saw
        # «ХАСЕНСКАЯ МИНИ» twice, at 50 и 15 порций, in one estimate.
        for line in lines:
            source = self.catalog.get(line.item_id) if line.item_id else None
            if (
                line.kind != "menu"
                or line.section in {"Блюда в стол", "Хлеб", "Анимация"}
                or self._is_shared_portion(line)
                or not source
                # A client/manager preference is a composition constraint, not a styling
                # hint that the global output-per-ruble pass may erase.
                or (
                    self._preference_score(source, order)
                    and (
                        not relax_preferences
                        or line.item_id in protected_preference_ids
                    )
                )
            ):
                fixed_lines.append(line)
                if line.item_id:
                    used_ids.add(line.item_id)
                continue
            replaceable.append(line)

        for line in replaceable:
            source = self.catalog.get(line.item_id)
            candidates: list[MenuItem] = []
            for event in events:
                candidates.extend(
                    item for item in self.catalog.candidates(event=event, section=source.section)
                    if item.id not in used_ids
                    and item.output > 0
                    and not self._is_animation(item)
                    and not self._is_shared_portion(item)
                    and (self._desserts_requested(order) or not self._is_dessert(item))
                    and self._auto_selectable(item, order)
                )
            unique = {item.id: item for item in candidates}.values()
            # During a budget recovery for an unmet output norm, protein variety is a
            # preference, not a reason to retain an expensive low-output fish slot.
            # The initial composition already establishes the requested mix; this pass
            # may trade an unrequested duplicate for food that actually feeds guests.
            best = min(
                unique,
                key=lambda item: (
                    item.price * multiplier / item.output,
                    item.price,
                    item.id,
                ),
                default=None,
            )
            if best is None:
                # The section has nothing else to offer. Keep the dish — unless another
                # slot has already taken it, because then keeping it prints it twice.
                if line.item_id in used_ids:
                    continue
                fixed_lines.append(line)
                if line.item_id:
                    used_ids.add(line.item_id)
                continue
            price = (best.price * multiplier).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
            replacements.append(self._line(best, 1).model_copy(
                update={"section": line.section, "unit_price": price}
            ))
            used_ids.add(best.id)

        minimum_quantity = Decimal(math.ceil(
            guests * self.rules.minimum_menu_portion_ratio
        ))
        replacements = [line.model_copy(update={"quantity": minimum_quantity})
                        for line in replacements]
        candidate_lines = [*fixed_lines, *replacements]
        total = sum((line.total for line in candidate_lines), Decimal(0))
        # Keep at least one regular position per used category, but remove the least
        # efficient duplicate slots when even the 30% floor cannot fit.  This is the
        # budget fallback; lowering every dish to one or two portions is not acceptable
        # for a 50-person banquet.
        while total > budget:
            counts: dict[str, int] = {}
            for line in replacements:
                counts[line.section] = counts.get(line.section, 0) + 1
            removable = [
                line for line in replacements
                if counts[line.section] > 1
            ]
            if not removable:
                break
            line = min(
                removable,
                key=lambda item: (
                    item.output / item.unit_price if item.unit_price else Decimal(0),
                    item.unit_price,
                    item.item_id or 0,
                ),
            )
            replacements.remove(line)
            candidate_lines.remove(line)
            total -= line.total
        if total > budget:
            if (
                not relax_preferences
                and self.segment(order) is PriceSegment.BUDGET
                and any(
                    line.kind == "menu"
                    and line.item_id
                    and self._preference_score(self.catalog.get(line.item_id), order)
                    for line in lines
                    if self.catalog.get(line.item_id) is not None
                )
            ):
                # On the budget level a «more» wish is still honored, but it cannot make
                # every selected premium variant untouchable. Retry once with a small
                # representative set protected per wish group.
                return self._global_budget_optimize(
                    lines, order, budget, required_weight, relax_preferences=True
                )
            return None, self.food_weight(lines), original_total

        replacement_ids = {line.item_id for line in replacements}
        while True:
            increments = [
                line for line in candidate_lines
                if line.item_id in replacement_ids
                and line.quantity < guests
                and line.output > 0
                and total + line.unit_price <= budget
            ]
            if not increments:
                break
            line = min(
                increments,
                key=lambda item: (
                    item.unit_price / item.output,
                    item.unit_price,
                    item.item_id or 0,
                ),
            )
            index = candidate_lines.index(line)
            candidate_lines[index] = line.model_copy(
                update={"quantity": line.quantity + Decimal(1)}
            )
            total += line.unit_price

        weight = self.food_weight(candidate_lines)
        # A hard client budget wins when the catalog cannot provide the requested
        # minimum output at that price. Returning the best affordable composition lets
        # the manager see a real budget menu and a precise shortfall instead of silently
        # keeping the original expensive draft.
        if total >= original_total:
            return None, self.food_weight(lines), original_total
        return candidate_lines, weight, total

    def _widen_to_budget(
        self,
        lines: list[EstimateLine],
        order: Order,
        budget: Decimal,
        target: Decimal,
        *,
        avoid_item_ids: set[int] | None = None,
    ) -> tuple[list[EstimateLine], Decimal, list[str]]:
        """Add whole dishes once growing the selected ones has hit its ceiling.

        Growing quantities alone tops out at one portion per guest, which is why a
        30-guest buffet stopped at 87% of a 200 000 ₽ budget with every position already
        capped. Widening stays deterministic and conservative:

        * only sections the estimate already uses, so the composition keeps its character;
        * regular per-guest dishes only — a shared platter is governed by `shared_plates`
          and the planner must not invent one to spend money;
        * served in the same quantity as the comparable dishes already in the draft;
        * the budget stays a hard ceiling and at most `budget_fill_max_positions` are added;
        * the most expensive dish that still fits goes first, so the gap closes in one or
          two real additions instead of a pile of cheap canapés.
        """
        result = list(lines)
        total = sum((line.total for line in result), Decimal(0))
        sections = [
            line.section for line in result
            if line.kind == "menu" and line.section != "Анимация"
            and not self._is_shared_portion(line)
        ]
        if not sections:
            return result, total, []
        used = {line.item_id for line in result if line.item_id}
        avoided = avoid_item_ids or set()
        names = {line.name.casefold() for line in result}
        events = [self._event_name(fmt) for fmt in order.all_formats]
        candidates: list[MenuItem] = []
        for section in dict.fromkeys(sections):
            # Cheapest first is the right window: everything that can still fit into the
            # remaining budget is at the cheap end.
            candidates.extend(
                item
                for event in dict.fromkeys(events)
                for item in self.catalog.candidates(event=event, section=section)
                if item.id not in used
                and item.id not in avoided
                and item.name.casefold() not in names
                and not self._is_animation(item)
                and not self._is_shared_portion(item)
                and (self._desserts_requested(order) or not self._is_dessert(item))
                and self._auto_selectable(item, order)
            )
        candidates.sort(key=lambda item: (item.price, item.id))
        preferred_candidates = [
            item for item in candidates if self._preference_score(item, order)
        ]
        if preferred_candidates:
            candidates = preferred_candidates
        max_positions = (
            self.rules.preferred_budget_fill_max_positions
            if preferred_candidates else self.rules.budget_fill_max_positions
        )

        multiplier = Decimal("1") + self.commission_for(order) / Decimal("100")
        requested_weight_cap = self.requested_food_weight_cap(order)
        added: list[str] = []
        while total < target and len(added) < max_positions:
            priced: list[tuple[Decimal, Decimal, MenuItem]] = []
            for item in candidates:
                if item.name.casefold() in names:
                    continue
                quantity = self.portions_for(order, item, result)
                price = (item.price * multiplier).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                )
                cost = (quantity * price).quantize(Decimal("0.01"))
                if (
                    total + cost <= budget
                    and (
                        requested_weight_cap is None
                        or self.food_weight(result) + item.output * quantity
                        <= requested_weight_cap
                    )
                ):
                    priced.append((cost, price, item))
            if not priced:
                break
            hit_priced = [entry for entry in priced if entry[2].is_hit]
            if hit_priced:
                priced = hit_priced
            # The target is 95%, not 100%: take the cheapest dish that actually reaches
            # it and leave the manager the reserve. Only when nothing reaches the target
            # does the biggest affordable dish win, to close as much of the gap as it can.
            if requested_weight_cap is not None:
                # With a stated output, spend the remaining budget on the least
                # weight-intensive eligible dish, not on the cheapest grams.
                cost, price, item = max(
                    priced,
                    key=lambda entry: (
                        entry[1] / entry[2].output if entry[2].output else Decimal(0),
                        entry[0], -entry[2].id,
                    ),
                )
            else:
                reaching = [entry for entry in priced if total + entry[0] >= target]
                cost, price, item = (
                    min(reaching, key=lambda entry: (entry[0], entry[2].id))
                    if reaching
                    else max(priced, key=lambda entry: (entry[0], -entry[2].id))
                )
            result.append(
                self._line(item, self.portions_for(order, item, result)).model_copy(
                    update={"unit_price": price}
                )
            )
            total += cost
            names.add(item.name.casefold())
            added.append(item.name)

        # A stated output corridor can leave the draft at its upper edge before the
        # budget target is met.  Do not respond by adding a tiny, unrelated salad or
        # pie: exchange part of the least valuable *unrequested* full-guest dish for
        # a real (at least 30% of guests) portion of the requested category.  This is
        # how a request for more canapés/bruschettas is allowed to buy caviar or other
        # premium variants without silently exceeding the agreed food output.
        minimum_portions = Decimal(math.ceil(
            Decimal(order.guest_count or 1) * self.rules.minimum_menu_portion_ratio
        ))
        required_weight = self.minimum_food_weight(order)
        while (
            preferred_candidates
            and total < target
            and len(added) < max_positions
        ):
            current_weight = self.food_weight(result)
            upgrades: list[tuple[Decimal, Decimal, int, EstimateLine, MenuItem, Decimal, Decimal]] = []
            for item in candidates:
                if item.name.casefold() in names:
                    continue
                price = (item.price * multiplier).quantize(
                    Decimal("0.01"), rounding=ROUND_CEILING
                )
                for index, donor in enumerate(result):
                    source = self.catalog.get(donor.item_id) if donor.item_id else None
                    if (
                        donor.kind != "menu"
                        or donor.section == "Анимация"
                        or self._is_shared_portion(donor)
                        or donor.quantity <= minimum_portions
                        or (source and self._preference_score(source, order))
                        or price <= donor.unit_price
                    ):
                        continue
                    maximum = min(Decimal(order.guest_count or 1), donor.quantity - minimum_portions)
                    price_gain = price - donor.unit_price
                    maximum = min(maximum, Decimal((budget - total) // price_gain))
                    weight_delta = item.output - donor.output
                    if weight_delta > 0 and requested_weight_cap is not None:
                        maximum = min(
                            maximum,
                            Decimal((requested_weight_cap - current_weight) // weight_delta),
                        )
                    elif weight_delta < 0:
                        maximum = min(
                            maximum,
                            Decimal((current_weight - required_weight) // -weight_delta),
                        )
                    if maximum < minimum_portions:
                        continue
                    needed = Decimal(math.ceil(float((target - total) / price_gain)))
                    quantity = min(maximum, max(minimum_portions, needed))
                    upgrades.append((
                        price / item.output if item.output else Decimal(0),
                        price_gain * quantity,
                        index,
                        donor,
                        item,
                        price,
                        quantity,
                    ))
            if not upgrades:
                break
            _, gain, index, donor, item, price, quantity = max(
                upgrades,
                key=lambda entry: (entry[0], entry[1], -entry[4].id),
            )
            result[index] = donor.model_copy(
                update={"quantity": donor.quantity - quantity}
            )
            result.append(self._line(item, quantity).model_copy(
                update={"unit_price": price}
            ))
            total += gain
            names.add(item.name.casefold())
            added.append(item.name)
        return result, total, added

    def _reduce_to_budget(
        self, lines: list[EstimateLine], order: Order, budget: Decimal
    ) -> tuple[list[EstimateLine], Decimal, bool]:
        """Reduce regular food portions before admitting an over-budget proposal."""
        if order.all_formats == [EventFormat.COFFEE_BREAK]:
            total = sum((line.total for line in lines), Decimal(0))
            return lines, total, False

        result = list(lines)
        guests = order.guest_count or 1
        minimum = Decimal(
            math.ceil(guests * float(self.rules.minimum_menu_portion_ratio))
        )
        reducible = [
            index
            for index, line in enumerate(result)
            if line.kind == "menu"
            and line.section not in {"Анимация", "Блюда в стол"}
            and line.output < Decimal("400")
            and line.quantity > minimum
        ]
        total = sum((line.total for line in result), Decimal(0))
        reduced = False
        while total > budget:
            progressed = False
            for index in reversed(reducible):
                line = result[index]
                if line.quantity <= minimum:
                    continue
                result[index] = line.model_copy(
                    update={"quantity": line.quantity - Decimal(1)}
                )
                total -= line.unit_price
                reduced = True
                progressed = True
                if total <= budget:
                    break
            if not progressed:
                break
        return result, total, reduced
