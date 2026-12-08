"""The planning pipeline against the real catalog and the initial rules (этап 3).

Every test here pins either a rule of 04-planning-pipeline.md or a defect found while
building it. The catalog is imported once per module: the pipeline never writes to it.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from sqlalchemy import Engine

from v2.core.catalog.exclusions import load_exclusions
from v2.core.catalog.importer import import_catalog
from v2.core.estimate.models import OPS_LOGISTICS
from v2.core.formats import EventFormat
from v2.core.planning.brief import Brief, BriefIncomplete, MenuConstraint, normalize_brief
from v2.core.planning.context import load_context
from v2.core.planning.pipeline import PlanResult, assess, plan
from v2.core.planning.trace import DiagnosticCode
from v2.core.rules import repository as rules_repo
from v2.core.rules.repository import seed as seed_rules
from v2.db.schema import create_db_engine

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def planning_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    engine = create_db_engine(tmp_path_factory.mktemp("plan") / "v2.sqlite3")
    import_catalog(
        engine,
        ROOT / "data" / "configProject_Sheet1.csv",
        exclusions=load_exclusions(ROOT / "data" / "menu_exclusions.json"),
    )
    seed_rules(engine)
    yield engine
    engine.dispose()


def run(engine: Engine, seed: int | None = 7, **fields) -> PlanResult:
    brief = Brief(city="Москва", **fields)
    return plan(brief, load_context(engine, brief.formats), seed=seed)


def statuses(result: PlanResult) -> dict[str, str]:
    return {check.code: check.status for check in result.invariants}


def codes(result: PlanResult) -> set[DiagnosticCode]:
    return {diagnostic.code for diagnostic in result.diagnostics}


def food(result: PlanResult):
    return [line for line in result.lines if line.counts_as_food_weight]


# ------------------------------------------------------------------------- DoD --------


def test_the_coffee_break_of_the_roadmap_meets_its_grams_and_its_budget(planning_db):
    """DoD этапа 3: 50 гостей, 3 000 ₽, 300 г → 300 г ±10% и бюджет в допуске.

    v1 gave 1 110 г/гость and +24 % on the same brief without a single warning.
    """
    result = run(
        planning_db,
        guests=50,
        formats=["coffee_break"],
        budget_per_guest=Decimal("3000"),
        grams_per_guest=Decimal("300"),
    )
    targets = result.targets
    assert targets.weight_band == (Decimal("13500.00"), Decimal("16500.00"))
    assert targets.weight_band[0] <= result.totals["weight"] <= targets.weight_band[1]
    assert targets.cost_band[0] <= result.totals["cost"] <= targets.cost_band[1]
    assert "violated" not in statuses(result).values()


def test_an_unreachable_brief_stops_with_numbers_instead_of_inventing_food(planning_db):
    result = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("1500"))
    assert result.stopped
    assert not food(result)
    diagnostic = next(d for d in result.diagnostics if d.code is DiagnosticCode.INFEASIBLE_BRIEF)
    assert diagnostic.severity == "blocker"
    # Both alternatives, in numbers: more money for these grams, or fewer grams for this money.
    assert diagnostic.payload["budget_per_guest_minimum"] > Decimal("1500")
    assert diagnostic.payload["grams_per_guest_minimum"] < Decimal("900")
    assert statuses(result)["I1"] == "diagnosed"


def test_operations_that_eat_the_whole_budget_are_a_blocker(planning_db):
    result = run(planning_db, guests=20, formats=["banquet"], budget_per_guest=Decimal("3000"))
    assert DiagnosticCode.FOOD_BUDGET_EXHAUSTED in codes(result)
    assert result.stopped and not food(result)


# ------------------------------------------------------------------ invariants --------


@pytest.mark.parametrize(
    ("formats", "guests", "budget"),
    [
        (["buffet"], 50, "5000"),
        (["banquet"], 40, "8000"),
        (["coffee_break"], 30, "4000"),
        (["delivery"], 30, "3000"),
        (["buffet", "banquet"], 80, "9000"),
        (["buffet"], 100, "12000"),
    ],
)
def test_no_invariant_is_silently_broken(planning_db, formats, guests, budget):
    """«Нарушение — не исключение, а диагноз»: `violated` means a bug in the planner."""
    result = run(planning_db, guests=guests, formats=formats, budget_per_guest=Decimal(budget))
    assert "violated" not in statuses(result).values(), statuses(result)


def test_the_same_brief_and_seed_give_the_same_estimate(planning_db):
    """I7. v1's result depended on the order its correctors ran in."""
    fields = dict(guests=60, formats=["buffet"], budget_per_guest=Decimal("6000"))
    first = run(planning_db, seed=11, **fields)
    second = run(planning_db, seed=11, **fields)
    assert first.fingerprint == second.fingerprint
    assert first.lines == second.lines


def test_the_seed_defaults_to_the_brief_itself(planning_db):
    fields = dict(guests=60, formats=["buffet"], budget_per_guest=Decimal("6000"))
    assert run(planning_db, seed=None, **fields).fingerprint == run(planning_db, seed=None, **fields).fingerprint


def test_tea_and_coffee_never_count_as_food_weight(planning_db):
    """I6. In v1 tea and coffee gave 20 kg out of 55,5 on a coffee break."""
    result = run(planning_db, guests=50, formats=["coffee_break"], budget_per_guest=Decimal("3000"))
    drinks = [line for line in result.lines if line.slot_key == "coffee_break.coffee_station"]
    assert drinks and all(line.weight == 0 for line in drinks)
    assert result.totals["weight"] == sum(line.weight for line in food(result))


def test_quantities_never_drop_below_the_minimum_portion(planning_db):
    """«Позиция в 1–2 порции на 50 гостей — не еда»: минимум порций одного вида."""
    for formats, guests, budget in ((["delivery"], 30, "3000"), (["buffet"], 50, "4000")):
        result = run(planning_db, guests=guests, formats=formats, budget_per_guest=Decimal(budget))
        floor = math.ceil(guests * Decimal("0.15"))
        ordinary = [line for line in food(result) if "shared" not in line.locks]
        assert all(line.quantity >= floor for line in ordinary)


def test_category_portions_are_half_or_whole_guest_servings(planning_db):
    """50 guests: 25 + 25 and 50 + 50 are valid; totals 75 and 125 are not."""
    for formats, guests, budget in (
        (["buffet"], 50, "5000"),
        (["banquet"], 40, "8000"),
        (["coffee_break"], 30, "4000"),
        (["delivery"], 30, "3000"),
    ):
        result = run(planning_db, guests=guests, formats=formats, budget_per_guest=Decimal(budget))
        food_slots = {
            slot.key for slot in result.slots if slot.kind == "food"
        }
        per_slot: dict[str, list[Decimal]] = {}
        for line in result.lines:
            if line.slot_key in food_slots:
                per_slot.setdefault(line.slot_key, []).append(line.quantity)
        assert per_slot, formats
        half = guests // 2
        allowed = {half, guests - half, guests}
        assert all(sum(split) % guests == 0 for split in per_slot.values()), (formats, per_slot)
        assert all(all(quantity in allowed for quantity in split) for split in per_slot.values()), (formats, per_slot)
        assert {check.code: check.status for check in result.invariants}["I10"] == "ok"


def test_a_category_uses_valid_half_or_whole_serving_patterns() -> None:
    """Three kinds can be 50 + 25 + 25, rather than an invalid 17 + 17 + 16."""
    from v2.core.planning.skeleton import split_bounds, split_portions

    assert split_bounds(100, 3) == (25, 50)
    assert split_bounds(50, 1) == (50, 50)
    assert split_bounds(51, 2) == (25, 26)
    assert split_portions(50, 2) == [25, 25]
    assert split_portions(100, 3) == [50, 25, 25]


def test_category_kinds_follow_the_template_not_an_artificial_two_kind_cap(planning_db):
    """Canapés may expand, while buffet hot stays a two-kind mini-pair."""
    result = run(
        planning_db, guests=60, formats=["buffet"], budget_per_guest=Decimal("6000"),
        preferences=[MenuConstraint(raw="канапе", priority="more")],
    )
    counts: dict[str, int] = {}
    for line in food(result):
        if "shared" not in line.locks:
            counts[line.slot_key] = counts.get(line.slot_key, 0) + 1
    assert counts and counts["buffet.canape"] >= 3, counts
    assert max(counts.values()) <= 5, counts


def test_buffet_hot_uses_mini_bites_not_full_main_courses(planning_db):
    template = load_context(planning_db, [EventFormat.BUFFET]).templates[EventFormat.BUFFET]
    hot = template.slot("hot")
    assert (hot.count.target, hot.count.min, hot.count.max) == (2, 2, 4)
    assert hot.filters.sections == ["Горячие закуски"]

    result = run(
        planning_db, seed=3833883565, guests=50, formats=["buffet"],
        budget_per_guest=Decimal("12000"), grams_per_guest=Decimal("900"),
    )
    hot_lines = [line for line in food(result) if line.slot_key == "buffet.hot"]
    assert 2 <= len(hot_lines) <= 4
    assert all(line.output < Decimal("200") for line in hot_lines)


@pytest.mark.parametrize("seed", [526981469, 3833883565])
def test_premium_buffet_reaches_both_declared_bands(seed, planning_db):
    result = run(
        planning_db, seed=seed, guests=50, formats=["buffet"],
        budget_per_guest=Decimal("12000"), grams_per_guest=Decimal("900"),
    )
    assert statuses(result)["I1"] == statuses(result)["I2"] == "ok"
    assert statuses(result)["I10"] == "ok"
    assert result.feasibility.weight_reachable[0] <= result.totals["weight"] <= result.feasibility.weight_reachable[1]
    assert result.feasibility.cost_reachable[0] <= result.totals["cost"] <= result.feasibility.cost_reachable[1]


def test_the_coffee_break_gets_a_coffee_station_covering_every_guest(planning_db):
    """Ответы 1.1 и 1.16: кофейная станция на всех гостей, других напитков нет."""
    result = run(planning_db, guests=50, formats=["coffee_break"], budget_per_guest=Decimal("3000"))
    station = [line for line in result.lines if line.slot_key == "coffee_break.coffee_station"]
    assert len(station) == 1
    assert "мобильная кофейня" in station[0].name.casefold()
    assert "60 порций" in station[0].name and station[0].quantity == 1
    assert not any("какао" in line.name.casefold() for line in result.lines)


def test_standard_fruit_has_its_confirmed_format_routes(planning_db):
    """Fruit skewers are standard on a buffet; a fruit plate is shared on a banquet."""
    buffet = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"))
    assert any(line.slot_key == "buffet.fruit_skewer" for line in food(buffet))
    assert not any(d.code is DiagnosticCode.SLOT_EMPTY and d.slot == "buffet.fruit_skewer" for d in buffet.diagnostics)

    banquet = run(planning_db, guests=50, formats=["banquet"], budget_per_guest=Decimal("6000"))
    fruit = [line for line in banquet.lines if line.slot_key == "banquet.shared" and line.group == "Фруктовая тарелка"]
    assert fruit and "фруктов" in fruit[0].name.casefold()
    assert not any(d.code is DiagnosticCode.SHARED_PLATE_MISSING and d.payload.get("group") == "Фруктовая тарелка" for d in banquet.diagnostics)


def test_hot_defaults_are_meat_and_fish_not_vegan(planning_db):
    """Banquet and buffet hot slots alternate meat/fish; a vegan fallback is forbidden."""
    from v2.core.planning.pipeline import item_index

    for event_format, grams in ((EventFormat.BUFFET, "700"), (EventFormat.BANQUET, "1200")):
        brief = Brief(guests=50, formats=[event_format], budget_per_guest=Decimal("6000"), grams_per_guest=Decimal(grams), city="Москва")
        context = load_context(planning_db, [event_format])
        result = plan(brief, context, seed=7)
        items = item_index(context)
        hot = [line for line in food(result) if line.slot_key.endswith(".hot")]
        assert hot
        proteins = {items[line.item_id].protein for line in hot if line.item_id is not None}
        assert proteins == {"meat", "fish"}


def _garnish_lines(result: PlanResult):
    return [line for line in food(result) if line.slot_key == "buffet.garnish"]


def test_garnish_is_never_added_by_default_even_on_a_lean_or_heavy_buffet(planning_db):
    """Гарнир — только по запросу: ни бюджет на грани, ни высокая граммовка его не включают.

    Раньше слот включался сам, и в смету 50 × 12 000 ₽ попадали два вегетарианских
    «гарнира» (овощные шашлычки), которых никто не просил.
    """
    lean = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("3000"),
               grams_per_guest=Decimal("700"))
    heavy = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("12000"),
                grams_per_guest=Decimal("900"), seed=3833883565)
    default_weight = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("12000"),
                         seed=1695457268)
    for result in (lean, heavy, default_weight):
        assert not _garnish_lines(result)


def test_garnish_appears_on_request_and_an_explicit_refusal_wins(planning_db):
    fields = dict(guests=50, formats=["buffet"], budget_per_guest=Decimal("12000"),
                  grams_per_guest=Decimal("900"), seed=3833883565)
    asked = run(planning_db, preferences=[MenuConstraint(raw="гарнир")], **fields)
    assert _garnish_lines(asked)
    refused = run(planning_db, exclusions=[MenuConstraint(raw="гарнир")], **fields)
    assert not _garnish_lines(refused)


def test_staff_meals_are_five_hundred_roubles_a_head(planning_db):
    """Ответ 2.8: питание персонала — 500 ₽ на каждого человека в смете."""
    result = run(planning_db, guests=40, formats=["banquet"], budget_per_guest=Decimal("8000"))
    staff = [line for line in result.lines if line.slot_key == "@staff"]
    heads = sum(line.quantity for line in staff if line.name != "Питание персонала")
    meals = next(line for line in staff if line.name == "Питание персонала")
    assert meals.base_price == Decimal("500")
    assert meals.quantity == heads


def test_a_buffet_pays_one_waiter_for_twenty_guests(planning_db):
    """Ответ 2.3: на фуршете 1 официант на 20 гостей, на банкете — 1 на 10."""
    buffet = run(planning_db, guests=60, formats=["buffet"], budget_per_guest=Decimal("6000"))
    waiters = next(line for line in buffet.lines if "официант" in line.name.casefold())
    assert waiters.quantity == 3


def test_the_commission_is_zero_until_the_brief_says_otherwise(planning_db):
    """Ответ 2.1: дефолтная ставка — ноль, любая другая приходит в брифе."""
    plain = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"))
    assert all(line.unit_price == line.base_price for line in plain.lines)
    with_commission = run(
        planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"),
        commission_percent=Decimal("10"),
    )
    assert any(line.unit_price > line.base_price for line in with_commission.lines)


def test_pancakes_are_blini_for_a_refusal(planning_db):
    """Ответ 1.5: «панкейки тоже считаем блинами» — одно слово убирает оба."""
    refusal = MenuConstraint(raw="без блинов", search_variants=["блины"], scope="group")
    result = run(
        planning_db, guests=50, formats=["coffee_break"], budget_per_guest=Decimal("3000"),
        exclusions=[refusal],
    )
    names = [line.name.casefold() for line in result.lines]
    assert not any("блин" in name or "панкейк" in name for name in names)


def test_the_sea_restaurant_stays_out_of_a_buffet(planning_db):
    """Ответы 1.4 и 1.6: крабы, гребешки и устрицы — не состав фуршета по умолчанию."""
    result = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("9000"))
    assert not [line for line in result.lines if line.item_id and 955 <= line.item_id <= 1010]


def test_the_top_ingredients_of_the_owner_reach_the_menu(planning_db):
    """Ответ 1.11: говяжья вырезка, креветки и лосось — топ сметы, а не случайность."""
    result = run(planning_db, guests=50, formats=["banquet"], budget_per_guest=Decimal("9000"))
    names = " ".join(line.name.casefold() for line in food(result))
    assert sum(word in names for word in ("креветк", "лосос", "вырезк")) >= 2


def test_every_line_points_at_the_slot_that_produced_it(planning_db):
    result = run(planning_db, guests=40, formats=["banquet"], budget_per_guest=Decimal("8000"))
    slots = {slot.key for slot in result.slots}
    assert all(line.slot_key in slots or line.slot_key.startswith("@") for line in result.lines)


# ------------------------------------------------------------------ the brief ---------


def test_a_refused_ingredient_is_out_of_every_slot(planning_db):
    refusal = MenuConstraint(raw="без лосося", search_variants=["лосось", "семга"])
    result = run(
        planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("6000"), exclusions=[refusal]
    )
    assert not any("лосос" in line.name.casefold() for line in result.lines)
    assert statuses(result)["I3"] == "ok"


def test_without_hot_dishes_the_share_goes_to_the_other_slots(planning_db):
    refusal = MenuConstraint(raw="без горячего", search_variants=["горячее"], scope="group")
    result = run(
        planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"), exclusions=[refusal]
    )
    assert not any(line.slot_key == "buffet.hot" for line in result.lines)
    assert "buffet.hot" not in {slot.key for slot in result.slots}
    assert statuses(result)["I8"] == "ok"
    assert sum(slot.weight_share for slot in result.slots if slot.kind in ("food", "shared")) == 1


def test_desserts_appear_only_on_request(planning_db):
    fields = dict(guests=50, formats=["buffet"], budget_per_guest=Decimal("6000"))
    assert not any(line.slot_key == "buffet.dessert" for line in run(planning_db, **fields).lines)
    with_desserts = run(planning_db, include_desserts=True, **fields)
    assert any(line.slot_key == "buffet.dessert" for line in with_desserts.lines)
    assert statuses(with_desserts)["I8"] == "ok"


def test_a_refused_shared_plate_stays_off(planning_db):
    result = run(
        planning_db,
        guests=40,
        formats=["banquet"],
        budget_per_guest=Decimal("8000"),
        shared_plates={"Рыбное ассорти": False},
    )
    groups = {line.group for line in result.lines if line.slot_key == "banquet.shared"}
    assert "Рыбное ассорти" not in groups and "Мясное ассорти" in groups


def test_a_fixed_quantity_is_kept_by_reconcile(planning_db):
    result = run(
        planning_db,
        guests=50,
        formats=["buffet"],
        budget_per_guest=Decimal("5000"),
        fixed_quantities={"Салаты": Decimal("25")},
    )
    # «Салаты по 25 шт» — это 25 порций на категорию, как бы они ни делились по видам.
    salads = [line for line in result.lines if line.slot_key == "buffet.salad"]
    assert salads and sum(line.quantity for line in salads) == 25


def test_kazan_pilaf_is_an_animation_station_unless_asked_for(planning_db):
    """01-knowledge-base.md, 10.5 — the rule lives in the stop list, not in the code."""
    fields = dict(guests=80, formats=["banquet"], budget_per_guest=Decimal("6000"))
    plain = run(planning_db, **fields)
    assert not any("плов в казане" in line.name.casefold() for line in plain.lines)
    wished = run(planning_db, preferences=[MenuConstraint(raw="плов", search_variants=["плов"])], **fields)
    assert any("плов в казане" in line.name.casefold() for line in wished.lines)


def test_a_region_pays_the_regional_delivery_tariff(planning_db):
    def logistics(city: str) -> Decimal:
        brief = Brief(guests=30, formats=["buffet"], budget_per_guest=Decimal("5000"), city=city)
        result = assess(brief, load_context(planning_db, brief.formats), seed=1)
        return next(line.base_price for line in result.reserve if line.slot_key == OPS_LOGISTICS)

    assert logistics("Москва") == Decimal("4000")
    assert logistics("Тверь") == Decimal("6000")
    assert logistics("Москва, МО, Одинцово") == Decimal("6000")


def test_an_unfinished_brief_names_what_is_missing():
    with pytest.raises(BriefIncomplete) as error:
        normalize_brief(Brief(formats=["buffet"]))
    assert error.value.missing == ["guests", "budget", "city"]
    # With the norm `logistics.default_city` an unnamed city is Moscow, not a gap.
    with pytest.raises(BriefIncomplete) as error:
        normalize_brief(Brief(formats=["buffet"]), default_city="Москва")
    assert error.value.missing == ["guests", "budget"]
    assert normalize_brief(Brief(formats=["buffet"], guests=10, budget_per_guest=1000),
                           default_city="Москва").city == "Москва"


# ------------------------------------------------------------------ reconcile ---------


def test_reconcile_does_not_walk_in_circles(planning_db):
    """Found while building it: A → B → A swaps and 9 → 30 → 9 quantities ate all 24 steps."""
    result = run(planning_db, guests=30, formats=["delivery"], budget_per_guest=Decimal("3000"))
    steps = [step for step in result.trace if step.stage == "reconcile"]
    assert DiagnosticCode.RECONCILE_EXHAUSTED not in codes(result)
    moves = [(step.action, step.math) for step in steps]
    assert len(moves) == len(set(moves))


def test_every_reconcile_step_is_in_the_trace_with_its_numbers(planning_db):
    result = run(planning_db, guests=30, formats=["delivery"], budget_per_guest=Decimal("3000"))
    steps = [step for step in result.trace if step.stage == "reconcile"]
    assert steps
    for step in steps:
        assert {"weight", "cost", "delta_weight", "delta_cost"} <= set(step.outputs)
        assert step.inputs["axis"] in ("weight", "cost")


def test_reconcile_aims_at_the_targets_not_merely_at_the_tolerance_edges(planning_db):
    """A band is acceptance, not the objective: both axes should approach their centre."""
    result = run(
        planning_db,
        guests=50,
        formats=["buffet"],
        budget_per_guest=Decimal("5000"),
        grams_per_guest=Decimal("500"),
    )
    assert abs(result.totals["cost_per_guest"] - Decimal("5000")) / Decimal("5000") <= Decimal("0.03")
    # Buffet hot is mini-only and capped at two kinds, so the old full-course
    # pool's exact centre is no longer reachable.
    assert abs(result.totals["grams_per_guest"] - Decimal("500")) / Decimal("500") <= Decimal("0.06")
    assert statuses(result)["I1"] == statuses(result)["I2"] == "ok"


def test_a_weight_out_of_the_reach_of_the_portion_rule_is_named_in_numbers(planning_db):
    """An extreme weight target exceeds even the safe full-serving upper bound."""
    result = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("6000"),
                 grams_per_guest=Decimal("3000"))
    assert not result.stopped and food(result)
    limit = next(
        d for d in result.diagnostics if d.code is DiagnosticCode.PORTION_RULE_WEIGHT_LIMIT
    )
    low, high = limit.payload["reachable_grams_per_guest"]
    assert low < high < Decimal("3000")
    assert limit.payload["categories"] >= 5
    # Приёмка остаётся при заявленной граммовке — но с диагнозом, а не «violated».
    assert statuses(result)["I1"] == "diagnosed"
    assert DiagnosticCode.WEIGHT_UNDER in codes(result)


def test_reconcile_can_jump_to_a_distant_price(planning_db):
    """Nearest-neighbour swaps used to strand an expensive brief on cheap heavy food.

    Количество больше не помогает (ответ 1.12), поэтому дорогой бриф держится только
    заменой блюда — и держаться обязан.
    """
    result = run(
        planning_db,
        guests=40,
        formats=["banquet"],
        budget_per_guest=Decimal("12000"),
        grams_per_guest=Decimal("1200"),
    )
    assert abs(result.totals["cost_per_guest"] - Decimal("12000")) / Decimal("12000") <= Decimal("0.03")
    assert abs(result.totals["grams_per_guest"] - Decimal("1200")) / Decimal("1200") <= Decimal("0.03")
    assert any(step.action == "swap" for step in result.trace if step.stage == "reconcile")


def test_a_budget_out_of_the_reach_of_the_portion_rule_is_named_in_numbers(planning_db):
    """An extreme budget exceeds even the safe full-serving upper bound."""
    result = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("30000"))
    limit = next(
        d for d in result.diagnostics if d.code is DiagnosticCode.PORTION_RULE_BUDGET_LIMIT
    )
    low, high = limit.payload["reachable_per_guest"]
    assert low < high < Decimal("30000")
    assert statuses(result)["I2"] == "diagnosed"


# ------------------------------------------------------------------ rules → plan ------


def test_a_template_edit_reaches_the_estimate_without_code(planning_db, tmp_path):
    """The DoD of stage 2 seen from the estimate: no hot slot in the template, none in the plan."""
    template = rules_repo.load_template(planning_db, EventFormat.BUFFET)
    without_hot = [slot for slot in template.slots if slot.key != "hot"]
    canape = next(slot for slot in without_hot if slot.key == "canape")
    rest = [slot for slot in without_hot if slot.key != "canape"]
    moved = canape.model_copy(update={"weight_share": canape.weight_share + template.slot("hot").weight_share})
    edited = template.model_copy(update={"slots": [moved, *rest]})
    before = rules_repo.current_version(planning_db)
    saved = rules_repo.save_template(planning_db, edited, author="тест", note="без горячего")
    try:
        result = run(planning_db, guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"))
        assert result.rules_version == saved.version
        assert not any(line.slot_key == "buffet.hot" for line in result.lines)
        old = plan(
            Brief(guests=50, formats=["buffet"], budget_per_guest=Decimal("5000"), city="Москва"),
            load_context(planning_db, [EventFormat.BUFFET], rules_version=before),
            seed=7,
        )
        assert any(line.slot_key == "buffet.hot" for line in old.lines)
    finally:
        rules_repo.save_template(planning_db, template, author="тест", note="вернуть")


# --------------------------------------------- the Telegram buffet (2026-09-18) -------


@pytest.fixture(scope="module")
def telegram_buffet(planning_db) -> PlanResult:
    data = yaml.safe_load((ROOT / "tests/v2/goldens/briefs/buffet_700g_wishes.yaml").read_text())
    brief = Brief(**data)
    return plan(brief, load_context(planning_db, brief.formats))


def test_the_telegram_buffet_keeps_its_client_wishes(telegram_buffet):
    """v1 built it on pies; v2 stopped it as «infeasible» by the pool percentile alone.

    It stays an estimate rather than being stopped by the feasibility precheck. Budget
    and weight are independently diagnosed when operational defaults make them miss.
    """
    assert not telegram_buffet.stopped
    assert statuses(telegram_buffet)["I10"] == "ok"
    assert any(step.action == "slot_added" and step.slot == "buffet.pastry" for step in telegram_buffet.trace)


def test_more_of_a_wish_gives_three_kinds(telegram_buffet):
    """A «more» wish may expand canapés, bruschettas and mini hot dishes."""
    lines = food(telegram_buffet)
    for stem, slot in (("брускетт", "buffet.bruschetta"), ("канапе", "buffet.canape")):
        own = [line for line in lines if line.slot_key == slot]
        assert len(own) == 3, (stem, [line.name for line in own])
    assert len([line for line in lines if line.slot_key == "buffet.hot"]) >= 3
    routed = [s for s in telegram_buffet.trace if s.action == "count_changed" and s.inputs.get("routed_by") == "pool"]
    assert [s.slot for s in routed] == ["buffet.hot"]


def test_no_breakfast_pastry_and_no_cook_dish_on_the_hot_slot(telegram_buffet):
    hot = [line.name.casefold() for line in food(telegram_buffet) if line.slot_key == "buffet.hot"]
    assert not any("панкейк" in name or "блин" in name for name in hot)
    assert not any("выездом повара" in line.name.casefold() for line in telegram_buffet.lines)


def test_one_dish_with_two_sauces_is_not_two_kinds(telegram_buffet):
    """Two «Овощи крудите с соусом …» — the same vegetables, 9 name stems of 12 in common."""
    crudites = [line for line in food(telegram_buffet) if "крудите" in line.name.casefold()]
    assert len(crudites) <= 1


def test_a_cook_dish_comes_only_when_the_client_asks_for_it(planning_db):
    """Ответ заказчика 1.7 от 2026-09-19: по умолчанию таких блюд нет ни в одном формате.

    Повар в смете права на блюдо больше не даёт — его даёт только слово клиента. Если
    клиент попросил, а поваров нет, это не отказ, а предупреждение менеджеру.
    """
    fields = dict(guests=50, formats=["buffet"], budget_per_guest=Decimal("6000"))
    plain = run(planning_db, **fields)
    assert not any("выездом повара" in line.name.casefold() for line in plain.lines)
    with_cooks = run(planning_db, needs_cooks=True, **fields)
    assert not any("выездом повара" in line.name.casefold() for line in with_cooks.lines)

    asked = run(planning_db, preferences=[MenuConstraint(raw="пита", scope="dish")], **fields)
    assert not any("выездом повара" in line.name.casefold() for line in asked.lines)


def test_a_small_coffee_break_cannot_carry_a_coffee_station(planning_db):
    """Следствие ответов 1.1 и 1.16, которое видит менеджер: станция стоит 45 000 ₽.

    На тридцати гостях по 2 500 ₽ она забирает почти весь бюджет, и еды не остаётся.
    Это не молчание, а диагноз с числами: столько-то ушло в операционные расходы.
    """
    result = run(planning_db, guests=30, formats=["coffee_break"], budget_per_guest=Decimal("2500"))
    assert result.stopped and not food(result)
    diagnostic = next(
        d for d in result.diagnostics
        if d.code in (DiagnosticCode.FOOD_BUDGET_EXHAUSTED, DiagnosticCode.INFEASIBLE_BRIEF)
    )
    assert diagnostic.severity == "blocker"


def test_toppings_are_not_a_cold_snack_of_a_coffee_break(planning_db):
    """Butter, honey and condensed milk took the place of a snack (manager, 2026-09-18)."""
    for seed in range(5):
        result = run(planning_db, seed=seed, guests=50, formats=["coffee_break"], budget_per_guest=Decimal("3000"))
        names = [line.name.casefold() for line in food(result)]
        assert not any(word in name for name in names for word in ("мёд", "масло", "джем", "сгущ"))
