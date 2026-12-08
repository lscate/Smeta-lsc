from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum


class PriceSegment(StrEnum):
    """Level of the proposal, derived from the budget per guest.

    The general boundaries are: up to 6 000 ₽ per guest is the budget level,
    6 000–12 000 ₽ the standard one and everything above premium. A pure buffet has
    a format-specific premium boundary at 10 000 ₽. The segment only decides *which*
    dishes of a category are picked; the budget itself stays a hard ceiling in
    `MenuPlanner._fit_to_budget`.
    """

    BUDGET = "бюджетный"
    STANDARD = "стандартный"
    PREMIUM = "премиальный"


# Protein families of the catalog's second submenu column, normalized by
# `MenuItem.protein`. Poultry counts as meat: the owner asks for «half fish, half
# meat», and a chicken canapé is the meat half of that pair.
MEAT_PROTEINS: frozenset[str] = frozenset({"мясо", "птица", "сало"})
FISH_PROTEINS: frozenset[str] = frozenset({"рыба/морепродукты", "моллюски", "ежи"})

# Canonical order of an estimate. Every consumer has to agree on it: the Telegram
# preview, the fixed-row XLSX template, both client PDFs and the contract. When only
# the exporters knew this order, a dish added by hand landed in the right block of the
# PDF and at the bottom of the XLSX, merged into the «Доп. расходы» heading.
ESTIMATE_SECTION_ORDER: tuple[str, ...] = (
    "Холодные закуски",
    "Салат",
    "Блюда в стол",
    "Хлеб",
    "Горячие закуски",
    "Горячие блюда",
    "Карвинг",
    "Суп",
    "Анимация",
    "Десерт",
    "Безалкогольные напитки",
    "Алкогольные напитки",
    "Персонал",
    "Аренда оборудования",
    "Логистика",
)


def section_rank(section: str, kind: str) -> tuple[int, int]:
    """Sort key of an estimate line: food in menu order, services always last.

    `kind` decides the block rather than the section name, so a section the catalog
    invents later still lands among the dishes instead of after the delivery line.
    """
    operational = kind not in {"menu", "drink"}
    known = (
        ESTIMATE_SECTION_ORDER.index(section)
        if section in ESTIMATE_SECTION_ORDER
        else len(ESTIMATE_SECTION_ORDER)
    )
    return (1 if operational else 0, known)


@dataclass(frozen=True)
class BusinessRules:
    # A client refusal always wins over composition, output and budget fitting.
    menu_exclusions_are_hard: bool = True
    buffet_portion_ratio: Decimal = Decimal("0.5")
    minimum_menu_portion_ratio: Decimal = Decimal("0.30")
    # A stated budget is a target, not an invitation to leave five percent unused.
    # The planner may cross the hard upper bound by this small, manager-approved amount
    # when the next real portion is the only way to finish the proposal.
    budget_target_ratio: Decimal = Decimal("1.00")
    budget_overrun_tolerance: Decimal = Decimal("2000")
    # A client-stated food output is a target for automatic budget filling: do not
    # silently turn «700 g per guest» into a much heavier menu just to spend the rest.
    requested_food_output_limits_budget_fill: bool = True
    # The stated output is a practical corridor rather than an exact laboratory value:
    # portions may use up to this much extra food while filling the agreed budget.
    requested_food_output_tolerance_ratio: Decimal = Decimal("0.05")
    # If the first composition needs more than the budget to meet the food-weight norm,
    # search the whole regular menu for a cheaper affordable composition first.
    global_budget_optimization_enabled: bool = True
    # Every manual edit of the draft — adding, replacing or changing a quantity — is a
    # manager's explicit decision and must never be blocked by the budget.  The estimate
    # keeps the resulting overrun visible as a warning instead.
    manual_edit_ignores_budget: bool = True
    # The tolerance applies only when the flag above is off and the editor enforces the
    # budget on its own.
    manual_budget_overrun_tolerance: Decimal = Decimal("0")
    budget_min_ratio: Decimal = Decimal("0.90")
    shared_plate_guests: int = 10
    shared_plate_max_guests: int = 5
    manually_added_portion_ratio: Decimal = Decimal("0.5")
    # A fully manual menu row still has to appear in a normal estimate section.
    # The editor first matches its name to the local catalog, then uses these
    # deterministic fallbacks when the dish itself is absent from the catalog.
    manual_line_default_section: str = "Холодные закуски"
    manual_line_section_keywords: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("Салат", ("салат",)),
        ("Десерт", ("десерт", "торт", "пирог", "пирожн", "сладк", "печенье", "морожен")),
        ("Горячие блюда", ("стейк", "медальон", "котлет", "рыба", "плов", "паста")),
        ("Горячие закуски", ("шашлык", "жюльен", "крылыш", "наггет", "фритюр")),
        ("Хлеб", ("хлеб", "булоч", "багет", "чиабат")),
    )
    # A dish the client explicitly names is planned for every guest; the budget
    # remains visible as a warning for the manager to reconcile manually.
    explicit_wish_portion_ratio: Decimal = Decimal("1.0")
    # Minimum edible food output per guest. Drinks, service and equipment do not count.
    coffee_break_min_food_grams_per_guest: Decimal = Decimal("200")
    buffet_min_food_grams_per_guest: Decimal = Decimal("600")
    banquet_min_food_grams_per_guest: Decimal = Decimal("1200")
    # A weight correction may add this many new regular dishes while trading low-yield
    # portions for higher-output equivalents inside the same food budget.
    weight_fill_max_positions: int = 12
    # How many extra dishes the planner may add on its own to reach the budget
    # target once every selected position already sits at one portion per guest.
    budget_fill_max_positions: int = 3
    # A direct request for "more" of a category permits a slightly wider premium
    # assortment: this lets the planner use the budget with requested canapés,
    # bruschettas or shashlik variants instead of unrelated emergency dishes. Six
    # positions are enough to close the target without forcing a semantic fallback.
    preferred_budget_fill_max_positions: int = 6
    # A tight budget still keeps a real sample of each explicitly requested buffet group.
    # Canapés use the normal three-slot buffet composition; other «more» groups keep two.
    preferred_budget_min_positions: int = 2
    preferred_budget_canape_min_positions: int = 3
    preferred_budget_shashlik_min_positions: int = 2
    default_shared_plates: tuple[str, ...] = (
        "pickles", "meat", "cheese", "vegetables", "fruit", "bread", "fish",
    )
    shared_plate_formats: tuple[str, ...] = ("банкет", "кофе-брейк")
    requested_dessert_count: int = 2
    animation_name_markers: tuple[str, ...] = ("плов в казане", "станция")
    buffet_waiter_guests: int = 30
    banquet_waiter_guests: int = 10
    # Cooks are automatic only for a banquet. A buffet or coffee break gets one only
    # after the manager explicitly requests it via `Order.needs_cooks`.
    automatic_cook_formats: tuple[str, ...] = ("банкет",)
    # One cook per 15 guests when cooks are included.
    cook_guests: int = 15
    # Random choice is restricted to the nearest few rows of the required price level;
    # this creates variety without turning the segment and budget rules into a lottery.
    selection_variation_pool_size: int = 3
    # Random alternatives must remain in the same price tier as the closest candidate.
    selection_variation_price_ratio: Decimal = Decimal("0.20")
    # How far from the price anchor a dish may sit and still be chosen for answering the
    # client's style. Wider than the variation tier on purpose: inside 20% of the closest
    # row a wish for «средиземноморская» changed nothing at all on the real catalog —
    # three styles produced the same menu. Narrow enough that a premium buffet still
    # cannot fall back to a cheap salad because that salad matches the theme.
    selection_style_band_ratio: Decimal = Decimal("0.35")
    banquet_manager_price: Decimal = Decimal("15000")
    buffet_serving_per_guest: Decimal = Decimal("400")
    banquet_serving_per_guest: Decimal = Decimal("600")
    buffet_delivery_moscow_one_way: Decimal = Decimal("4000")
    buffet_delivery_region_one_way: Decimal = Decimal("6000")
    banquet_delivery_moscow_one_way: Decimal = Decimal("6000")
    banquet_delivery_region_one_way: Decimal = Decimal("8000")
    lemonade_guests_per_liter: int = 5
    # Budget per guest that separates the three proposal levels.
    segment_budget_max_per_guest: Decimal = Decimal("6000")
    segment_standard_max_per_guest: Decimal = Decimal("12000")
    # A pure buffet at 10 000 ₽ per guest is already premium by the owner's assessment;
    # the global 12 000 ₽ boundary remains for banquet and combined events.
    buffet_premium_min_per_guest: Decimal = Decimal("10000")
    # Two dishes of one banquet category must not differ in price by more than this
    # share: the owner does not want a 3 000 ₽ salad next to a 900 ₽ one. A buffet is
    # deliberately exempt — there the spread is normal.
    price_spread_ratio: Decimal = Decimal("0.15")
    price_spread_sections: tuple[str, ...] = (
        "Салат", "Холодные закуски", "Горячие блюда", "Горячие закуски",
    )
    price_spread_formats: tuple[str, ...] = ("банкет",)
    # A single menu position may not cost more than this share of the budget per guest.
    # Without it the premium level anchors on the most expensive row of a category — the
    # 64 350 ₽ seafood platter — and blows a 900 000 ₽ budget on one dish.
    max_dish_price_share: Decimal = Decimal("0.5")
    # Composition of one automatic buffet, balanced between meat and fish.
    buffet_canape_count: int = 3
    buffet_bruschetta_count: int = 2
    buffet_salad_count: int = 2
    buffet_hot_count: int = 2
    # Curated 150 g buffet garnishes. They are never added on their own: «Гарниры» is
    # an opt-in group of `menu_exclusions`, so a manager has to ask for one in the
    # wishes or during moderation. The IDs stay here because the pairing with the hot
    # dish — potato to meat, vegetables to fish — is Python's decision, not the LLM's.
    buffet_garnish_item_ids: tuple[int, ...] = (1099, 1100, 1101, 1102, 1103)
    buffet_garnish_meat_item_ids: tuple[int, ...] = (1099, 1100)
    buffet_garnish_fish_item_ids: tuple[int, ...] = (1101, 1102, 1103)
    # Hot buffet animation options; cold seafood displays and pilaf are excluded.
    # They are considered only when animation is explicitly requested.
    buffet_hot_animation_item_ids: tuple[int, ...] = (
        642, 654, 655, 656, 657, 658, 659, 660, 661, 663, 664, 665,
        666, 667, 668, 669, 670, 671, 1098,
    )
    # The catalog holds only five banquet rows under «Холодные закуски»; the reference
    # proposals cover the rest of the cold table with the seven shared assortments that
    # `default_shared_plates` already adds.
    banquet_cold_count: int = 3
    banquet_salad_count: int = 2
    banquet_hot_count: int = 2


DEFAULT_RULES = BusinessRules()


def segment_for(
    budget_per_guest: Decimal | None, rules: BusinessRules | None = None
) -> PriceSegment:
    """Proposal level of an order. Without a budget the standard level is the safe guess."""
    rules = rules or DEFAULT_RULES
    if budget_per_guest is None:
        return PriceSegment.STANDARD
    if budget_per_guest <= rules.segment_budget_max_per_guest:
        return PriceSegment.BUDGET
    if budget_per_guest <= rules.segment_standard_max_per_guest:
        return PriceSegment.STANDARD
    return PriceSegment.PREMIUM
