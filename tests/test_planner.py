import random
import re
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

from catering_bot.business_rules import PriceSegment
from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.models import EventFormat, MenuConstraint, Order
from catering_bot.planner import MenuPlanner, MenuPlanningError, Slot

MENU = Path(__file__).parents[1] / "data/configProject_Sheet1.csv"


@pytest.fixture
def planner(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    return MenuPlanner(catalog, commission_percent=Decimal("10"))


def full_order(**updates):
    data = dict(
        chat_id=1,
        client_name="Анна",
        client_phone="+7 900 000-00-00",
        guest_count=60,
        event_date=date(2026, 10, 10),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Москва",
        budget_total=Decimal("300000"),
        needs_service=True,
    )
    data.update(updates)
    return Order(**data)


def test_rejects_incomplete_order(planner):
    with pytest.raises(MenuPlanningError):
        planner.build(Order(chat_id=1))


def test_buffet_has_no_duplicate_catalog_items_and_uses_rules(planner):
    estimate = planner.build(full_order())
    ids = [line.item_id for line in estimate.lines if line.item_id is not None]
    assert len(ids) == len(set(ids))
    assert all(line.name.casefold() != "комиссия" for line in estimate.lines)

    waiter = next(line for line in estimate.lines if line.name == "Официант (стандарт)")
    assert waiter.quantity == 2
    assert not any(line.name == "Повар (стандарт)" for line in estimate.lines)
    assert waiter.unit_price == Decimal("8250.00")
    assert not any(line.name == "Такси для персонала" for line in estimate.lines)


@pytest.mark.parametrize(("event_format", "budget", "expected_grams"), [
    (EventFormat.COFFEE_BREAK, Decimal("200000"), Decimal("200")),
    (EventFormat.BUFFET, Decimal("120000"), Decimal("600")),
    (EventFormat.BANQUET, Decimal("400000"), Decimal("1200")),
])
def test_menu_meets_minimum_food_output_per_guest(
    planner, event_format, budget, expected_grams,
):
    order = full_order(
        event_format=event_format,
        guest_count=50,
        budget_total=budget,
        needs_service=False,
        needs_tableware=False,
    )

    estimate = planner.build(order)

    assert planner.minimum_food_weight(order) == expected_grams * order.guest_count
    assert planner.food_weight(estimate.lines) >= planner.minimum_food_weight(order)
    assert estimate.total <= budget + planner.rules.budget_overrun_tolerance


def test_banquet_at_8000_per_guest_keeps_1200_grams_after_operations(planner):
    order = full_order(
        event_format=EventFormat.BANQUET,
        guest_count=50,
        budget_total=Decimal("400000"),
        needs_service=True,
        needs_tableware=True,
    )

    estimate = planner.build(order)

    assert planner.food_weight(estimate.lines) >= Decimal("60000")
    assert estimate.total <= Decimal("402000")


def test_no_garnish_is_planned_without_a_manager_request(planner):
    """A garnish is a manager's decision — no seed may produce one on its own."""
    for seed in range(25):
        estimate = planner.build(full_order(), variation_seed=seed)
        garnish = [
            line for line in estimate.lines
            if line.item_id and planner.catalog.get(line.item_id).submenu1 == "Гарниры"
        ]
        assert not garnish, f"seed {seed}: {[line.name for line in garnish]}"


def test_requested_garnish_is_one_curated_buffet_position(planner):
    estimate = planner.build(full_order(preferences="нужен гарнир"), variation_seed=1)
    selected = [line for line in estimate.lines if line.item_id in {1099, 1100, 1101, 1102, 1103}]
    assert len(selected) == 1
    assert selected[0].quantity >= 30
    assert selected[0].output == Decimal("150")


def test_a_refused_garnish_is_not_read_as_a_request(planner):
    estimate = planner.build(full_order(preferences="без гарниров"), variation_seed=1)
    assert not [
        line for line in estimate.lines
        if line.item_id and planner.catalog.get(line.item_id).submenu1 == "Гарниры"
    ]


def test_vegetarian_positions_are_not_planned_by_default(planner):
    """Only literal `(veg)` rows are opt-in, except for the banquet cold table."""
    for event_format in (EventFormat.BUFFET, EventFormat.BANQUET):
        estimate = planner.build(full_order(event_format=event_format), variation_seed=3)
        vegetarian = [
            line for line in estimate.lines
            if line.item_id
            and "(veg)" in planner.catalog.get(line.item_id).name.casefold()
            and line.section != "Блюда в стол"
        ]
        assert not vegetarian, f"{event_format}: {[line.name for line in vegetarian]}"


def test_vegetarian_request_brings_the_group_back(planner):
    order = full_order(preferences="нужно вегетарианское меню")
    vegan = planner.catalog.get(445)

    assert planner._auto_selectable(vegan, order)
    assert not planner._auto_selectable(vegan, full_order())


def test_shared_vegetable_plate_survives_the_vegetarian_exclusion(planner):
    """«Овощное ассорти» is the banquet cold table, not a vegetarian menu."""
    estimate = planner.build(full_order(event_format=EventFormat.BANQUET), variation_seed=1)
    assert any("ассорти" in line.name.casefold() for line in estimate.lines)


def test_sea_urchin_never_reaches_an_automatic_estimate(planner):
    order = full_order(preferences="побольше морепродуктов и деликатесов")
    for item_id in (240, 241, 242, 243, 244, 245, 246, 251, 965, 990):
        item = planner.catalog.get(item_id)
        assert item is not None
        assert not planner._auto_selectable(item, order)
    # Blocking one dish must not block its category: other cold seafood stays.
    assert planner._auto_selectable(planner.catalog.get(958), order)


def test_exclusion_groups_are_reported_to_the_manager(planner):
    warnings = planner.build(full_order(), variation_seed=1).warnings
    assert any("Не включены автоматически" in warning for warning in warnings)
    assert any("гарниры" in warning and "вегетарианские" in warning for warning in warnings)


def test_explicit_category_quantities_are_applied_and_force_garnish(planner):
    order = full_order(
        guest_count=50,
        section_quantities={
            "Холодные закуски": Decimal(25), "Салат": Decimal(25),
            "Горячие блюда": Decimal(25), "Гарниры": Decimal(25), "Брускетты": Decimal(25),
        },
    )
    estimate = planner.build(order, variation_seed=999)

    selected = [
        (line, planner.catalog.get(line.item_id)) for line in estimate.lines if line.item_id
    ]
    assert all(line.quantity == 25 for line, item in selected if item and (
        line.section in {"Холодные закуски", "Салат", "Горячие блюда"}
        or item.submenu1 in {"Гарниры", "Брускетты"}
    ))
    assert any(item and item.submenu1 == "Гарниры" for _, item in selected)
    assert planner.food_weight(estimate.lines) >= planner.minimum_food_weight(order)


def test_explicit_buffet_garnish_without_variation_rng_is_safe(planner):
    order = full_order(section_quantities={"Гарниры": Decimal(25)})

    lines, warnings = planner._buffet(order, set(), set(), None)

    assert warnings == ["Не удалось подобрать лёгкую фруктовую позицию."]
    assert any(line.item_id in {1099, 1100, 1101, 1102, 1103} for line in lines)


def test_manual_recalculation_keeps_requested_food_output_with_fixed_quantities(planner):
    order = full_order(
        guest_count=50, budget_total=Decimal("250000"),
        min_food_grams_per_person=Decimal("700"),
        section_quantities={"Горячие блюда": Decimal(25), "Гарниры": Decimal(25)},
    )
    initial = planner.build(order, variation_seed=1)
    without_one_garnish = [
        line for line in initial.lines
        if not (line.item_id and planner.catalog.get(line.item_id).submenu1 == "Гарниры")
    ]

    recalculated = planner.recalculate_draft(order, without_one_garnish)

    assert any("минимального выхода" in warning for warning in recalculated.warnings)


def test_buffet_garnish_matches_the_selected_hot_protein(planner):
    order = full_order(preferences="нужен гарнир")
    meat = planner.catalog.search("", event="Фуршет", submenu="Мясо", limit=1)[0]
    fish = planner.catalog.search("", event="Фуршет", submenu="Рыба/Морепродукты", limit=1)[0]

    meat_garnish = planner._buffet_garnish(
        order, set(), random.Random(1), hot_items=[meat]
    )
    fish_garnish = planner._buffet_garnish(
        order, set(), random.Random(1), hot_items=[fish]
    )

    assert meat_garnish[0].id in {1099, 1100}
    assert fish_garnish[0].id in {1101, 1102, 1103}


def test_garnish_never_leaks_to_non_buffet_formats(planner):
    estimate = planner.build(
        full_order(event_format=EventFormat.BANQUET, preferences="нужен гарнир"),
        variation_seed=1,
    )
    assert not {line.item_id for line in estimate.lines}.intersection(
        {1099, 1100, 1101, 1102, 1103}
    )


def test_animation_is_opt_in(planner):
    plain = planner.build(full_order(include_animation=False))
    animated = planner.build(full_order(include_animation=True))
    assert not any(line.section == "Анимация" for line in plain.lines)
    assert any(line.section == "Анимация" for line in animated.lines)
    assert not any(line.name == "Повар (стандарт)" for line in animated.lines)


def test_delivery_keeps_drinks_but_has_no_staff_or_equipment(planner):
    estimate = planner.build(
        full_order(
            event_format=EventFormat.DELIVERY, end_time=time(23), drink_requests=["лимонад"]
        )
    )
    assert any(line.kind == "drink" for line in estimate.lines)
    assert not any(line.kind in {"staff", "equipment"} for line in estimate.lines)
    assert sum(line.kind == "logistics" for line in estimate.lines) == 1


def test_declined_tableware_does_not_add_equipment(planner):
    estimate = planner.build(full_order(needs_tableware=False))
    assert not any(line.kind == "equipment" for line in estimate.lines)


def test_real_ivan_request_uses_preferences_and_budget_band(planner):
    estimate = planner.build(
        full_order(
            client_name="Иван",
            guest_count=20,
            event_date=date(2027, 8, 15),
            end_time=time(0),
            venue_address="ул. Академиков 20",
            budget_total=Decimal("100000"),
            preferences=(
                "Сырная нарезка, салатики, канапе с мясными деликатесами, рыбой, "
                "фруктами, горячее в стол. Акцент на закусках."
            ),
            needs_service=False,
            needs_tableware=True,
        )
    )

    assert Decimal("90000") <= estimate.total <= Decimal("102000")
    assert any("подтвердить менеджер" in warning for warning in estimate.warnings)
    names = " ".join(line.name.casefold() for line in estimate.lines)
    assert "ассорти из сыров" not in names
    assert "ананас" in names
    assert "лосос" in names

    canape_submenus = {
        planner.catalog.get(line.item_id).submenu2.casefold()
        for line in estimate.lines
        if line.item_id and "канапе" in planner.catalog.get(line.item_id).submenu1.casefold()
    }
    assert "мясо" in canape_submenus
    assert "рыба/морепродукты" in canape_submenus
    assert not any(line.kind == "staff" for line in estimate.lines)
    assert any(line.kind == "equipment" for line in estimate.lines)


def test_warns_when_menu_cannot_reach_minimum_budget_band(planner):
    estimate = planner.build(full_order(budget_total=Decimal("10000000")))
    assert estimate.total < Decimal("9000000")
    assert any("без искусственных услуг" in warning for warning in estimate.warnings)


def test_food_output_can_exceed_budget_when_the_minimum_requires_it(planner):
    estimate = planner.build(
        full_order(
            guest_count=20,
            budget_total=Decimal("45000"),
            shared_plates={
                "pickles": False, "meat": False, "vegetables": False,
                "fruit": False, "bread": False, "fish": False,
            },
            preferences=(
                "Сырная нарезка, канапе с мясом, рыбой и фруктами, горячее в стол. "
                "Акцент на закусках."
            ),
            needs_service=False,
            needs_tableware=True,
        )
    )

    assert estimate.total <= Decimal("47000")
    assert any("Количество порций уменьшено" in warning for warning in estimate.warnings)
    assert any("глобально оптимизировано" in warning for warning in estimate.warnings)


def test_structured_menu_exclusions_apply_to_selection_and_weight_fill(planner):
    order = full_order(
        guest_count=50,
        budget_total=Decimal("150000"),
        needs_service=False,
        needs_tableware=False,
        menu_exclusions=[
            MenuConstraint(
                text="без блинов",
                search_variants=["блины", "тонкие блины", "гречишные блины"],
            ),
            MenuConstraint(
                text="без гарниров",
                search_variants=["гарнир", "рис", "гречка", "картофель", "кукуруза"],
            ),
        ],
    )

    estimate = planner.build(order)
    names = " ".join(line.name.casefold() for line in estimate.lines if line.kind == "menu")
    assert not re.search(r"\b(?:блин|рис|гречк|картоф|кукуруз)\w*", names)


def test_structured_preference_controls_catalog_ranking_and_position_count(planner):
    order = full_order(
        menu_preferences=[
            MenuConstraint(
                text="больше канапе", search_variants=["Канапе"], priority="more",
                minimum_positions=4,
            )
        ]
    )

    assert planner._requested_position_count(order, "Канапе", 2) == 4
    assert planner._requested_position_count(order, "Брускет", 2) == 2


def test_global_budget_optimization_keeps_explicitly_preferred_buffet_groups(planner):
    order = full_order(
        event_format=EventFormat.BUFFET,
        guest_count=50,
        budget_total=Decimal("150000"),
        needs_service=False,
        needs_tableware=False,
        menu_preferences=[
            MenuConstraint(
                text="больше брускет и канапе",
                search_variants=["Брускет", "Канапе"],
                priority="more",
            )
        ],
    )

    estimate = planner.build(order)
    selected = [planner.catalog.get(line.item_id) for line in estimate.lines if line.item_id]

    assert sum(item is not None and item.submenu1 == "Канапе" for item in selected) >= 3
    assert sum(
        item is not None and "брускет" in item.submenu1.casefold() for item in selected
    ) >= 2


def test_automatic_menu_does_not_select_a_dish_requiring_cook_deployment(planner):
    order = full_order(
        event_format=EventFormat.BUFFET,
        guest_count=50,
        budget_total=Decimal("150000"),
        needs_cooks=False,
        needs_service=False,
        needs_tableware=False,
    )

    estimate = planner.build(order)

    assert not any("выездом повара" in line.name.casefold() for line in estimate.lines)


def test_banquet_uses_global_cheaper_composition_before_reporting_overrun(planner):
    order = full_order(
        event_format=EventFormat.BANQUET,
        guest_count=50,
        budget_total=Decimal("275000"),
        commission_percent=Decimal("23"),
        needs_service=True,
        needs_cooks=False,
        needs_tableware=True,
        preferences="выход блюд 1200 г на человека",
    )

    estimate = planner.build(order)

    regular = [
        line for line in estimate.lines
        if line.kind == "menu" and line.section not in {"Блюда в стол", "Хлеб", "Анимация"}
    ]
    assert regular
    assert min(line.quantity for line in regular) >= Decimal("15")
    assert planner.food_weight(estimate.lines) < Decimal("60000")
    assert estimate.total <= Decimal("275000")
    assert any("глобально оптимизировано" in warning for warning in estimate.warnings)
    assert any("Не удалось достичь минимального выхода еды" in warning
               for warning in estimate.warnings)


def test_non_moscow_city_uses_region_delivery_rate(planner):
    estimate = planner.build(
        full_order(
            venue_city="Екатеринбург",
            venue_address="ул. Академиков 20",
            needs_service=False,
            needs_tableware=False,
        )
    )
    delivery = next(line for line in estimate.lines if line.kind == "logistics")
    assert delivery.unit_price == Decimal("6600.00")


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_default_shared_plates_and_no_desserts(planner, event_format):
    estimate = planner.build(full_order(event_format=event_format))
    shared = [line for line in estimate.lines if line.section == "Блюда в стол"]
    expected = (
        {421, 415, 411, 413, 748, 848, 417}
        if event_format in {EventFormat.BANQUET, EventFormat.COFFEE_BREAK}
        else set()
    )
    assert {line.item_id for line in shared} == expected
    assert all(line.quantity >= 6 for line in shared)
    assert not any(line.section == "Десерт" for line in estimate.lines)
    assert not any("плов в казане" in line.name.casefold() for line in estimate.lines)


@pytest.mark.parametrize("event_format", [EventFormat.BUFFET, EventFormat.DELIVERY])
def test_buffet_and_delivery_composition_use_allowed_catalog_events(planner, event_format):
    estimate = planner.build(full_order(
        event_format=event_format,
        preferences="Сырная нарезка, рыбная тарелка и горячее в стол",
    ))
    catalog_items = [planner.catalog.get(line.item_id) for line in estimate.lines if line.item_id]
    assert catalog_items
    allowed = (
        {"фуршет", "банкет", "напитки", "анимация"}
        if event_format == EventFormat.BUFFET
        else {"фуршет", "напитки", "анимация"}
    )
    # A row may be labelled for several compatible events (for example,
    # «Кофе-пауза, Фуршет»). It is valid when at least one label matches this order.
    assert all(MenuPlanner.item_events(item) & allowed for item in catalog_items)


def test_shared_refusals_and_restoration(planner):
    from catering_bot.models import OrderUpdate

    order = full_order(event_format=EventFormat.BANQUET)
    OrderUpdate(shared_plates={"cheese": False, "fish": False}).apply_to(order)
    OrderUpdate(preferences="Больше закусок", shared_plates={"bread": False}).apply_to(order)
    estimate = planner.build(order)
    ids = {line.item_id for line in estimate.lines}
    assert not ids.intersection({411, 417, 848})
    OrderUpdate(shared_plates={"cheese": True}).apply_to(order)
    ids = {line.item_id for line in planner.build(order).lines}
    assert 411 in ids and 417 not in ids and 848 not in ids


@pytest.mark.parametrize("preferences", ["Без десертов", "Десерты не нужны", "Уберите сладкое"])
def test_dessert_refusals(planner, preferences):
    assert not any(line.section == "Десерт" for line in
                   planner.build(full_order(preferences=preferences)).lines)


@pytest.mark.parametrize("preferences", [
    "Без свинины и грибов, десерты нужны",
    "Без грибов, добавьте десерты",
    "Свадьба в средиземноморском стиле, без свинины, десерты обязательно",
])
def test_a_refusal_of_something_else_does_not_swallow_the_dessert_request(
    planner, preferences
):
    """The refusal window used to jump the comma and drop the very thing just asked for."""
    estimate = planner.build(full_order(preferences=preferences))

    assert sum(line.section == "Десерт" for line in estimate.lines) == 2


@pytest.mark.parametrize("event_format", [EventFormat.BUFFET, EventFormat.BANQUET])
def test_dessert_request_and_animation_station(planner, event_format):
    estimate = planner.build(full_order(
        event_format=event_format, include_desserts=True,
        include_animation=True, preferences="Плов в казане и десерты",
    ))
    assert sum(line.section == "Десерт" for line in estimate.lines) == 2
    pilaf = [line for line in estimate.lines if "плов в казане" in line.name.casefold()]
    assert len(pilaf) == 1
    assert pilaf[0].section == "Анимация" and pilaf[0].quantity == 1
    assert pilaf[0].item_id == 672


def test_legacy_preferences_refuse_shared_plate(planner):
    estimate = planner.build(full_order(
        event_format=EventFormat.BANQUET, preferences="Без сырной нарезки"
    ))
    assert 411 not in {line.item_id for line in estimate.lines}


def test_insufficient_budget_preserves_mandatory_plates(planner):
    # Operational costs are reserved before dishes. A beverage-only or service-only
    # estimate must never masquerade as a proposed menu.
    with pytest.raises(MenuPlanningError, match="полноценное меню"):
        planner.build(full_order(
            event_format=EventFormat.BANQUET, budget_total=Decimal("10000")
        ))


def test_low_budget_banquet_still_shows_the_required_food_output(planner):
    order = full_order(
        event_format=EventFormat.BANQUET,
        guest_count=30,
        budget_total=Decimal("120000"),
        needs_service=True,
        needs_tableware=True,
        venue_city="Красногорск",
        include_drinks=False,
        preferences=(
            "Уточнить по плову: готовится заранее или на месте. "
            "Сервировка нужна. Напитки не нужны."
        ),
    )

    estimate = planner.build(order)

    assert planner.food_weight(estimate.lines) >= Decimal("36000")
    assert any("заявленного бюджета недостаточно" in warning for warning in estimate.warnings)


def test_partial_build_keeps_only_positions_within_budget(planner):
    estimate = planner.build(full_order(
        event_format=EventFormat.BANQUET,
        guest_count=30,
        budget_total=Decimal("120000"),
        needs_service=True,
        needs_tableware=True,
        venue_city="Красногорск",
        include_drinks=False,
        preferences="Сервировка нужна. Напитки не нужны.",
    ), allow_partial=True)

    assert estimate.total <= Decimal("120000")
    assert any("Базовый автоподбор исключил из-за бюджета" in warning
               for warning in estimate.warnings)


# The batch of 2026-09-07. See BUGS.md, «Закрыто».


def test_estimate_lines_are_stored_in_the_canonical_order(planner):
    """Every document renders this order; the fixed-row XLSX derives its headings from it."""
    from catering_bot.business_rules import section_rank

    estimate = planner.build(full_order(guest_count=30, budget_total=Decimal("200000")))
    ranks = [section_rank(line.section, line.kind) for line in estimate.lines]
    assert ranks == sorted(ranks)
    assert estimate.lines[-1].kind in {"staff", "equipment", "logistics"}
    assert estimate.lines[0].kind in {"menu", "drink"}


def test_budget_is_topped_up_by_widening_when_every_portion_is_capped(planner):
    """The reported order stopped at 87.2% with all ten positions at one portion each."""
    order = full_order(
        guest_count=30,
        budget_total=Decimal("220000"),
        end_time=time(22),
        needs_service=True,
        preferences="средиземноморский стиль, с сыром, рыбой",
    )
    estimate = planner.build(order)

    assert estimate.total <= Decimal("222000")
    assert any("состав расширен" in warning for warning in estimate.warnings)
    assert not any("без искусственных услуг" in warning for warning in estimate.warnings)


def test_widening_stays_within_its_explicit_limits(planner):
    order = full_order(
        guest_count=30,
        budget_total=Decimal("220000"),
        end_time=time(22),
        needs_service=True,
        preferences="средиземноморский стиль, с сыром, рыбой",
    )
    # The baseline has to stay inside the same price segment: a cheaper budget would pick
    # a different composition altogether and every dish would read as «added».
    estimate = planner.build(order)
    added_warnings = [warning for warning in estimate.warnings if "состав расширен" in warning]

    assert len(added_warnings) <= 1
    assert len({line.item_id for line in estimate.lines if line.item_id}) == sum(
        1 for line in estimate.lines if line.item_id
    )


def test_a_generous_budget_still_reports_what_it_could_not_spend(planner):
    """Widening is capped, so an unreachable budget must keep warning instead of padding."""
    estimate = planner.build(full_order(budget_total=Decimal("10000000")))
    assert estimate.total < Decimal("9000000")
    assert any("без искусственных услуг" in warning for warning in estimate.warnings)


def test_an_item_offered_for_two_events_is_allowed_for_both(planner):
    """47 catalog rows read «Кофе-пауза, Фуршет» in a single column."""
    dual = next(
        item for item in planner.catalog.search(
            event="Фуршет", section="Горячие закуски", cheapest_first=True, limit=100
        )
        if "," in item.event
    )
    assert MenuPlanner.item_events(dual) == {"кофе-пауза", "фуршет"}
    assert planner._item_allowed_for_order(dual, full_order(event_format=EventFormat.BUFFET))
    assert planner._item_allowed_for_order(
        dual, full_order(event_format=EventFormat.COFFEE_BREAK)
    )
    assert planner._item_allowed_for_order(
        dual, full_order(event_format=EventFormat.BANQUET)
    )


def test_recalculate_draft_keeps_a_dual_event_dish(planner):
    """A manual edit reprices the whole draft; it used to drop these rows without a word."""
    order = full_order(guest_count=30, event_format=EventFormat.BUFFET)
    dual = next(
        item for item in planner.catalog.search(
            event="Фуршет", section="Горячие закуски", cheapest_first=True, limit=100
        )
        if "," in item.event
    )
    estimate = planner.recalculate_draft(order, [planner._line(dual, Decimal(15))])
    assert dual.id in {line.item_id for line in estimate.lines}


# The rules agreed on the 2026-09-07 call. See `data/070926.txt` and SPEC 12.5.1.


@pytest.mark.parametrize(("per_guest", "expected"), [
    ("5999", PriceSegment.BUDGET),
    ("6000", PriceSegment.BUDGET),
    ("6001", PriceSegment.STANDARD),
    ("12000", PriceSegment.STANDARD),
    ("12001", PriceSegment.PREMIUM),
])
def test_budget_per_guest_decides_the_segment(planner, per_guest, expected):
    order = full_order(
        guest_count=10,
        budget_total=Decimal(per_guest) * 10,
        event_format=EventFormat.BANQUET,
    )
    assert planner.segment(order) is expected


@pytest.mark.parametrize(("per_guest", "expected"), [
    ("9999", PriceSegment.STANDARD),
    ("10000", PriceSegment.PREMIUM),
])
def test_a_buffet_becomes_premium_at_ten_thousand_per_guest(
    planner, per_guest, expected
):
    order = full_order(guest_count=10, budget_total=Decimal(per_guest) * 10)
    assert planner.segment(order) is expected


def test_segment_moves_the_whole_composition_up_the_price_list(planner):
    """Same event, three budgets: the level has to change the dishes, not only the count."""
    prices = {}
    for budget in ("300000", "480000", "900000"):
        order = full_order(budget_total=Decimal(budget))
        lines, _ = planner._buffet(order, set(), set(), None)
        cold = [
            line.unit_price for line in lines
            if line.kind == "menu" and line.section == "Холодные закуски"
        ]
        prices[budget] = sum(cold) / len(cold)

    assert prices["300000"] < prices["480000"] < prices["900000"]


def test_hits_are_preferred_inside_every_category(planner):
    estimate = planner.build(full_order())
    items = [
        planner.catalog.get(line.item_id)
        for line in estimate.lines
        if line.kind == "menu" and line.section in {"Холодные закуски", "Салат"}
    ]
    assert sum(item.is_hit for item in items) >= len(items) - 2


def test_a_category_without_enough_hits_falls_back_to_the_nearest_prices(planner):
    """Buffet salads hold two hits only; the rest must come from the closest prices.

    Half of that section is marked «Веган», so the wish keeps the whole pool visible
    and the test measures the hit fallback rather than the exclusion list.
    """
    order = full_order(
        guest_count=10, budget_total=Decimal("60000"), preferences="вегетарианские тоже",
    )
    slots = [Slot(sections=("Салат",)) for _ in range(4)]
    picked, warnings = planner.select(
        order, event="Фуршет", slots=slots, used=set(), label="Салаты"
    )

    assert len(picked) == 4
    assert not warnings
    hits = [item for item in picked if item.is_hit]
    catalog_hits = [
        item for item in planner.catalog.candidates(event="Фуршет", section="Салат")
        if item.is_hit
    ]
    assert len(hits) == len(catalog_hits)


def test_the_default_composition_balances_meat_and_fish(planner):
    estimate = planner.build(full_order())
    families = [
        planner._protein_of(planner.catalog.get(line.item_id))
        for line in estimate.lines
        if line.kind == "menu" and line.item_id
    ]
    meat = families.count("meat")
    fish = families.count("fish")
    assert meat and fish
    # Budget filling may add up to three extra dishes after the balanced base set.
    assert abs(meat - fish) <= planner.rules.budget_fill_max_positions


@pytest.mark.parametrize(("section", "budget"), [
    ("Горячие блюда", "240000"),
    ("Салат", "900000"),
])
def test_a_banquet_keeps_one_category_inside_the_price_band(planner, section, budget):
    """Two banquet dishes of one category must not differ by more than 15%.

    Both budgets are cases where the price level alone picks a pair outside the band, so
    the constraint has to do real work rather than agree with what was chosen anyway.
    """
    order = full_order(event_format=EventFormat.BANQUET, budget_total=Decimal(budget))
    slots = [Slot(sections=(section,), protein=protein) for protein in ("meat", "fish")]
    limit = Decimal("1") + planner.rules.price_spread_ratio

    free, _ = planner.select(
        order, event="Банкет", slots=slots, used=set(), label=section, spread=False
    )
    banded, warnings = planner.select(
        order, event="Банкет", slots=slots, used=set(), label=section, spread=True
    )

    free_prices = [item.price for item in free]
    prices = [item.price for item in banded]
    assert max(free_prices) > min(free_prices) * limit
    assert max(prices) <= min(prices) * limit
    assert not warnings


def test_a_buffet_is_exempt_from_the_price_band(planner):
    """The owner limits the spread for a banquet only; a buffet mixes levels normally."""
    assert planner._spread_limit(full_order(event_format=EventFormat.BUFFET)) is None
    assert planner._spread_limit(full_order(event_format=EventFormat.BANQUET)) is not None
    assert planner._spread_limit(
        full_order(
            event_format=EventFormat.BUFFET, additional_formats=[EventFormat.BANQUET]
        )
    ) is not None


def test_an_unreachable_price_band_is_reported_instead_of_silently_broken(planner):
    order = full_order(event_format=EventFormat.BANQUET, budget_total=Decimal("600000"))
    _, warnings = planner.select(
        order,
        event="Банкет",
        slots=[Slot(sections=("Холодные закуски",)) for _ in range(3)],
        used=set(),
        label="Холодные закуски",
        spread=True,
    )
    assert any("разброс цен" in warning for warning in warnings)


def test_one_dish_may_not_eat_the_whole_per_guest_budget(planner):
    """The premium level aims at the expensive end; the budget still caps a single row."""
    order = full_order(budget_total=Decimal("900000"))
    ceiling = planner.dish_price_ceiling(order)
    estimate = planner.build(order)

    assert ceiling == Decimal("900000") / 60 * planner.rules.max_dish_price_share
    assert estimate.total <= Decimal("902000")
    assert all(
        line.unit_price <= ceiling * Decimal("1.1")
        for line in estimate.lines if line.kind == "menu"
    )


def test_over_ceiling_expensive_hit_is_not_restored_when_no_hit_fits(planner):
    low_budget = full_order(
        guest_count=30,
        event_format=EventFormat.BANQUET,
        budget_total=Decimal("120000"),
    )
    ceiling = planner.dish_price_ceiling(low_budget)

    selected, warnings = planner.select(
        low_budget,
        event="Банкет",
        slots=[Slot(sections=("Холодные закуски",), query="камчатский краб")],
        used=set(),
        label="Холодные закуски",
    )

    assert not selected
    assert any("дорогие варианты не добавлены" in warning for warning in warnings)
    assert ceiling is not None


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_drinks_are_never_added_without_a_request(planner, event_format):
    silent = planner.build(full_order(event_format=event_format))
    assert not any(line.kind == "drink" for line in silent.lines)
    assert any("Напитки не включены" in warning for warning in silent.warnings)

    asked = planner.build(full_order(event_format=event_format, drink_requests=["лимонад"]))
    assert any(line.kind == "drink" for line in asked.lines)


def test_a_mentioned_lemonade_counts_as_a_request(planner):
    estimate = planner.build(full_order(preferences="Нужен домашний лимонад"))
    assert any(line.kind == "drink" for line in estimate.lines)


@pytest.mark.parametrize("preferences", [
    "Высокая терраса с видом на воду залива",   # «высок» is not «сок», «вода» is a view
    "Случайно узнали о вас",                    # «случайн» is not «чай»
    "Площадка в Сокольниках",                   # «сокольник» is not «сок»
    "Высокий уровень сервиса",
    "Соки не нужны",
    "Лимонад не надо",
])
def test_an_ordinary_word_never_smuggles_drinks_into_the_estimate(planner, preferences):
    """The request is matched by stemmed word, never by substring.

    A substring test put lemonade into every estimate whose preferences merely contained
    «высокая», «случайно» or «Сокольниках» — against an explicit rule of the owner.
    """
    estimate = planner.build(full_order(preferences=preferences))
    assert not any(line.kind == "drink" for line in estimate.lines)


def test_the_explicit_flag_overrides_the_text(planner):
    silent = planner.build(
        full_order(preferences="Высокая терраса", drink_requests=["лимонад"])
    )
    refused = planner.build(
        full_order(preferences="Нужен домашний лимонад", include_drinks=False)
    )
    assert any(line.kind == "drink" for line in silent.lines)
    assert not any(line.kind == "drink" for line in refused.lines)


def test_named_drinks_add_the_requested_catalog_items_not_lemonade(planner):
    estimate = planner.build(full_order(
        guest_count=20,
        budget_total=Decimal("200000"),
        needs_service=False,
        needs_tableware=False,
        drink_requests=["кофе-станция", "чай"],
    ))
    drinks = [line for line in estimate.lines if line.kind == "drink"]

    assert {line.item_id for line in drinks} == {83, 22}
    assert not any("лимонад" in line.name.casefold() for line in drinks)


def test_requested_drinks_cannot_create_a_beverage_only_menu(planner):
    order = full_order(
        guest_count=450,
        budget_per_person=Decimal("1500"),
        budget_total=None,
        needs_service=True,
        needs_tableware=True,
        needs_cooks=False,
        drink_requests=["кофе-станция", "чай"],
    )

    with pytest.raises(MenuPlanningError, match="Еду не добавляли") as error:
        planner.build(order)

    assert "790,900 ₽" in str(error.value)


def test_vague_drink_request_never_turns_into_lemonade(planner):
    estimate = planner.build(full_order(include_drinks=True))

    assert not any(line.kind == "drink" for line in estimate.lines)
    assert any("без названий" in warning for warning in estimate.warnings)


def test_order_commission_can_be_removed_without_mutating_the_default(planner):
    plain = planner.build(full_order(commission_percent=Decimal("0")))
    regular = planner.build(full_order())
    plain_delivery = next(line for line in plain.lines if line.kind == "logistics")
    regular_delivery = next(line for line in regular.lines if line.kind == "logistics")

    assert plain.commission_percent == 0
    assert regular.commission_percent == Decimal("10")
    assert plain_delivery.unit_price == Decimal("4000")
    assert regular_delivery.unit_price == Decimal("4400")


def test_custom_logistics_replaces_the_tariff_and_keeps_the_commission(planner):
    estimate = planner.build(full_order(logistics_total=Decimal("10000")))
    logistics = next(line for line in estimate.lines if line.kind == "logistics")

    assert logistics.name == "Доставка и логистика (по согласованию)"
    assert logistics.quantity == 1
    assert logistics.unit_price == Decimal("11000")


def test_after_midnight_taxi_is_not_billed_and_is_explained_to_manager(planner):
    estimate = planner.build(full_order(end_time=time(0), needs_service=True))

    assert not any("такси" in line.name.casefold() for line in estimate.lines)
    assert any("оплачивается им лично" in warning for warning in estimate.warnings)


def test_explicit_menu_sections_replace_the_default_buffet_composition(planner):
    estimate = planner.build(full_order(
        preferences="только холодные закуски",
        menu_sections=["Холодные закуски"],
        budget_total=Decimal("150000"),
    ))

    assert {line.section for line in estimate.lines if line.kind == "menu"} == {
        "Холодные закуски"
    }


def test_shashlik_request_controls_the_hot_slots(planner):
    order = full_order(
        preferences="из горячего нужен шашлык и рыба",
        menu_sections=["Горячие закуски"],
    )
    lines, _ = planner._buffet(order, set(), set(), None)

    hot = [
        line for line in lines
        if line.section in {"Горячие блюда", "Горячие закуски"}
    ]
    assert len(hot) == planner.rules.buffet_hot_count
    assert any("шашлыч" in line.name.casefold() for line in hot)


def test_structured_buffet_preferences_keep_more_canapes_bruschettas_and_shashlik(planner):
    """The planner must not depend on the LLM also copying wishes into free text."""
    order = full_order(
        guest_count=50,
        preferences=None,
        menu_preferences=[
            MenuConstraint(text="Брускет", search_variants=["брускетта"], priority="more"),
            MenuConstraint(text="Канапе", search_variants=["канапе"], priority="more"),
            MenuConstraint(
                text="шашлычки на горячее", search_variants=["шашлычок"], priority="prefer",
            ),
        ],
    )

    lines, _ = planner._buffet(order, set(), set(), None)
    menu = [line.name.casefold() for line in lines]

    assert sum(planner.catalog.get(line.item_id).submenu1 == "Канапе" for line in lines) >= 4
    assert sum("брускет" in name for name in menu) >= 3
    assert any("шашлыч" in name for name in menu)


def test_combined_llm_preference_uses_several_shashliks_not_lasagna(planner):
    """A shared variant list must not promote unrelated ``мини`` dishes."""
    order = full_order(
        guest_count=50,
        budget_per_person=Decimal("10000"),
        budget_total=None,
        min_food_grams_per_person=Decimal("700"),
        menu_exclusions=[
            MenuConstraint(text="без блинов", search_variants=["блины"]),
            MenuConstraint(text="без гарниров", search_variants=["гарниры"]),
        ],
        menu_preferences=[
            MenuConstraint(
                text="больше брускет",
                search_variants=["брускетты", "брускетта", "хлеб с начинкой"],
                priority="more",
            ),
            MenuConstraint(
                text="канапе и шашлычки на горячие",
                search_variants=[
                    "канапе", "мини-закуски", "шашлычки",
                    "мясные шашлычки на шпажках", "мини-шашлычки",
                ],
            ),
        ],
    )

    estimate = planner.build(order, variation_seed=7)
    menu = [line for line in estimate.lines if line.kind == "menu"]
    hot = [line for line in menu if line.section in {"Горячие блюда", "Горячие закуски"}]
    names = [line.name.casefold() for line in menu]

    assert len([line for line in hot if "шашлыч" in line.name.casefold()]) >= 2
    assert not any("лазан" in name for name in names)
    assert not any("хасенская мини" in name for name in names)
    assert Decimal("35000") <= planner.food_weight(menu) <= Decimal("36750")
    assert estimate.total >= Decimal("450000")


def test_requested_output_fills_budget_with_requested_premium_positions(planner):
    """The 700 g corridor favours requested canapés, never token emergency dishes."""
    order = full_order(
        guest_count=50,
        budget_per_person=Decimal("10000"),
        budget_total=None,
        min_food_grams_per_person=Decimal("700"),
        menu_exclusions=[
            MenuConstraint(text="без блинов", search_variants=["блины"]),
            MenuConstraint(text="без гарниров", search_variants=["гарнир"]),
        ],
        menu_preferences=[
            MenuConstraint(text="Брускет", search_variants=["брускетта"], priority="more"),
            MenuConstraint(text="Канапе", search_variants=["канапе"], priority="more"),
            MenuConstraint(
                text="шашлычки на горячее", search_variants=["шашлычок"], priority="prefer",
            ),
        ],
    )

    estimate = planner.build(order, variation_seed=7)
    names = [line.name.casefold() for line in estimate.lines if line.kind == "menu"]

    assert Decimal("35000") <= planner.food_weight(estimate.lines) <= Decimal("36750")
    assert estimate.total >= Decimal("450000")
    assert any("шашлыч" in name for name in names)
    assert not any("пирож" in name or "дог" in name or "кукуруз" in name for name in names)
    assert not any("камчатский краб с черной икрой" in name for name in names)
    assert sum("брускет" in name for name in names) >= 5
    regular = [
        line for line in estimate.lines
        if line.kind == "menu" and not planner._is_shared_portion(line)
    ]
    assert all(
        line.quantity >= Decimal("15")
        for line in regular
    )


def test_inferred_menu_sections_do_not_narrow_standard_buffet(planner):
    order = full_order(menu_sections=["Холодные закуски", "Горячие блюда"])
    lines, _ = planner._buffet(order, set(), set(), None)

    assert any(line.section == "Салат" for line in lines)
    hot = [
        line for line in lines
        if line.section in {"Горячие блюда", "Горячие закуски"}
    ]
    assert len(hot) == planner.rules.buffet_hot_count
    assert planner._buffet_section_requested(order, "Горячие блюда")
    assert planner._buffet_section_requested(order, "Горячие закуски")


def test_hot_buffet_animation_uses_a_matching_hot_station(planner):
    order = full_order(
        guest_count=30,
        include_animation=True,
        preferences="из горячего шашлык",
    )
    lines, warnings = planner._animation_lines(order, set(), random.Random(7))

    assert not warnings
    assert len(lines) == 1
    assert lines[0].item_id == 1098
    assert "шашлыч" in lines[0].name.casefold()


def test_hot_is_not_included_when_explicitly_declined(planner):
    order = full_order(preferences="горячее не нужно")
    lines, _ = planner._buffet(order, set(), set(), None)

    assert not any(
        line.section in {"Горячие блюда", "Горячие закуски"}
        for line in lines
    )


def test_every_estimate_says_it_is_a_manager_draft(planner):
    estimate = planner.build(full_order())
    assert "черновик" in estimate.warnings[0]
    assert planner.segment(full_order()).value in estimate.warnings[0]


def test_staff_norms_follow_the_2026_09_07_call(planner):
    buffet = planner.build(full_order(guest_count=30))
    coffee = planner.build(full_order(
        guest_count=30, event_format=EventFormat.COFFEE_BREAK
    ))
    banquet = planner.build(full_order(guest_count=30, event_format=EventFormat.BANQUET))
    staffed_buffet = planner.build(full_order(guest_count=30, needs_cooks=True))

    def staff(estimate, name):
        return next(line.quantity for line in estimate.lines if line.name == name)

    assert not any(line.name == "Повар (стандарт)" for line in buffet.lines)
    assert not any(line.name == "Повар (стандарт)" for line in coffee.lines)
    assert staff(banquet, "Повар (стандарт)") == 2
    assert staff(staffed_buffet, "Повар (стандарт)") == 2
    assert staff(buffet, "Официант (стандарт)") == 1    # ceil(30 / 30), unchanged
    assert staff(banquet, "Официант (стандарт)") == 3   # ceil(30 / 10)


def test_rebuild_avoids_the_previous_candidates_when_alternatives_exist(planner):
    order = full_order(guest_count=20, budget_total=Decimal("200000"))
    slots = [Slot(submenu="Канапе", protein="meat")]
    first, _ = planner.select(
        order, event="Фуршет", slots=slots, used=set(), label="Канапе"
    )
    rebuilt, _ = planner.select(
        order,
        event="Фуршет",
        slots=slots,
        used=set(),
        label="Канапе",
        avoided={item.id for item in first},
    )

    assert first[0].id != rebuilt[0].id
    assert first[0].is_hit and rebuilt[0].is_hit
    assert max(first[0].price, rebuilt[0].price) <= min(
        first[0].price, rebuilt[0].price
    ) * (Decimal("1") + planner.rules.selection_variation_price_ratio)


def test_premium_buffet_variation_keeps_hits_and_rejects_the_cheap_potato_salad(planner):
    order = full_order(
        guest_count=30,
        budget_total=Decimal("300000"),
        preferences="средиземноморский стиль, с сыром, рыбой",
    )
    for seed in range(10):
        lines, _ = planner._buffet(order, set(), set(), random.Random(seed))
        items = [planner.catalog.get(line.item_id) for line in lines]
        assert len(items) in {9, 10}
        assert sum(item.id in {1099, 1100, 1101, 1102, 1103} for item in items) <= 1
        assert sum(item.is_hit for item in items) >= 8
        assert all(item.id != 498 for item in items)


def test_budget_widening_does_not_smuggle_in_unrequested_desserts(planner):
    estimate = planner.build(full_order(
        guest_count=30,
        budget_total=Decimal("300000"),
        preferences="средиземноморский стиль, с сыром, рыбой",
    ))
    items = [
        planner.catalog.get(line.item_id)
        for line in estimate.lines if line.kind == "menu" and line.item_id
    ]
    dessert_ids = {item.id for item in items if planner._is_dessert(item)}
    assert dessert_ids <= {746}  # the one intentional base slot: fruit skewers
    assert 755 not in {item.id for item in items}


# One order, two stages: a welcome buffet before the banquet.


def combined(**updates):
    return full_order(
        event_format=EventFormat.BANQUET,
        additional_formats=[EventFormat.BUFFET],
        **updates,
    )


def test_a_combined_event_gets_both_menus_from_one_order(planner):
    estimate = planner.build(combined(budget_total=Decimal("900000")))
    events = {
        planner.catalog.get(line.item_id).event
        for line in estimate.lines if line.item_id
    }
    assert any("Банкет" in event for event in events)
    assert any("Фуршет" in event for event in events)
    ids = [line.item_id for line in estimate.lines if line.item_id]
    assert len(ids) == len(set(ids))


def test_a_combined_event_charges_the_crew_once_at_the_heavier_rate(planner):
    combined_estimate = planner.build(combined(budget_total=Decimal("900000")))
    banquet_estimate = planner.build(
        full_order(event_format=EventFormat.BANQUET, budget_total=Decimal("900000"))
    )

    def operations(estimate):
        return [
            (line.name, line.quantity, line.unit_price)
            for line in estimate.lines if line.kind in {"staff", "equipment", "logistics"}
        ]

    assert operations(combined_estimate) == operations(banquet_estimate)


def test_a_combined_event_gets_the_table_plates_once(planner):
    estimate = planner.build(combined(budget_total=Decimal("900000")))
    plates = [line for line in estimate.lines if line.section == "Блюда в стол"]
    assert len(plates) == len(planner.rules.default_shared_plates)


def test_a_combined_event_accepts_dishes_of_either_stage(planner):
    order = combined()
    banquet_only = planner.catalog.candidates(event="Банкет", section="Горячие блюда")[0]
    buffet_only = planner.catalog.candidates(event="Фуршет", submenu="Канапе")[0]
    assert planner._item_allowed_for_order(banquet_only, order)
    assert planner._item_allowed_for_order(buffet_only, order)
    assert planner._item_allowed_for_order(
        banquet_only, full_order(event_format=EventFormat.BUFFET)
    )


def test_banquet_and_buffet_items_are_mutually_usable(planner):
    banquet_only = next(
        item for item in planner.catalog.candidates(event="Банкет", section="Салат")
        if MenuPlanner.item_events(item) == {"банкет"} and not planner._is_animation(item)
    )
    buffet_only = next(
        item for item in planner.catalog.candidates(event="Фуршет", submenu="Канапе")
        if MenuPlanner.item_events(item) == {"фуршет"}
    )

    assert "банкет" in MenuPlanner.item_events(banquet_only)
    assert "фуршет" in MenuPlanner.item_events(buffet_only)
    assert planner._item_allowed_for_order(
        banquet_only, full_order(event_format=EventFormat.BUFFET)
    )
    assert planner._item_allowed_for_order(
        buffet_only, full_order(event_format=EventFormat.BANQUET)
    )
    assert MenuPlanner.share_event(banquet_only, buffet_only)


def test_a_meat_refusal_unlocks_the_vegetarian_group_without_the_word(planner):
    """«Исключить мясные» is a vegetarian order even if nobody typed «вегетарианское»."""
    order = full_order(preferences="исключить мясные позиции")
    vegan = planner.catalog.get(445)

    assert "meat" in planner.tag_profile(order).excluded
    assert planner._auto_selectable(vegan, order)


def test_a_garnish_request_invalidates_the_current_draft(planner):
    """The signature reads named phrases, so an opt-in group has to be listed there."""
    plain = planner.planning_signature(full_order())

    assert planner.planning_signature(full_order(preferences="нужен гарнир")) != plain
    assert planner.planning_signature(full_order(preferences="вегетарианское меню")) != plain


def test_requested_food_output_is_reached_inside_the_budget(planner):
    """A named output norm outranks the number of positions.

    The 2026-09-16 dialog asked for 700 г per guest at 3 000 ₽ per guest and got 555 г
    with the budget fully spent: every earlier pass traded one portion for one portion,
    so the expensive low-yield slots kept the money that filling dishes needed.
    """
    order = full_order(
        guest_count=50,
        budget_total=None,
        budget_per_person=Decimal("3000"),
        min_food_grams_per_person=Decimal("700"),
        needs_service=True,
        needs_tableware=True,
        preferences=None,
    )

    estimate = planner.build(order)

    assert planner.food_weight(estimate.lines) >= Decimal("35000")
    assert estimate.total <= order.effective_budget
    assert not any("Не удалось достичь минимального выхода еды" in warning
                   for warning in estimate.warnings)
    regular = [
        line for line in estimate.lines
        if line.kind == "menu" and line.section not in {"Блюда в стол", "Хлеб", "Анимация"}
    ]
    assert min(line.quantity for line in regular) >= Decimal("15")


def test_budget_buffet_keeps_requested_groups_without_preserving_expensive_variants(planner):
    """A 3 000 ₽ buffet must buy affordable food, not every premium wish match."""
    order = full_order(
        guest_count=50,
        budget_total=None,
        budget_per_person=Decimal("3000"),
        min_food_grams_per_person=Decimal("700"),
        menu_exclusions=[
            MenuConstraint(text="без блинов", search_variants=["блины", "панкейки"]),
            MenuConstraint(text="без гарниров", search_variants=["гарнир"]),
        ],
        menu_preferences=[
            MenuConstraint(
                text="больше брускет",
                search_variants=["брускетта", "брускетты"],
                priority="more",
            ),
            MenuConstraint(
                text="больше канапе",
                search_variants=["канапе", "мини-закуска"],
                priority="more",
            ),
            MenuConstraint(
                text="шашлычки на горячие",
                search_variants=["шашлычок", "мини-шашлык"],
            ),
        ],
    )

    estimate = planner.build(order, variation_seed=4)
    menu = [planner.catalog.get(line.item_id) for line in estimate.lines if line.item_id]

    assert estimate.total <= order.effective_budget
    assert planner.food_weight(estimate.lines) >= Decimal("35000")
    assert not any(
        item and ("блин" in item.name.casefold() or "панкейк" in item.name.casefold())
        for item in menu
    )
    assert any(item and "брускет" in item.submenu1.casefold() for item in menu)
    assert any(item and "канап" in item.submenu1.casefold() for item in menu)
    assert sum(
        item is not None
        and "шашлыч" in item.name.casefold()
        and item.section == "Горячие закуски"
        for item in menu
    ) >= 1
    assert max(
        line.unit_price for line in estimate.lines if line.kind == "menu"
    ) < Decimal("600")
    assert not any(item and item.id in {240, 241, 242, 243, 244, 245, 246} for item in menu)


def test_the_weight_recovery_keeps_a_dish_the_client_named(planner):
    """Trading variety for grams may not erase what the client asked for.

    «брускет» does not match «Мини-брускетта» through the catalog matcher — one stem is
    a bare prefix of the other — so the protection here is deliberately looser.
    """
    order = full_order(
        guest_count=50,
        budget_total=Decimal("100000"),
        min_food_grams_per_person=Decimal("700"),
        menu_preferences=[
            MenuConstraint(text="больше брускет", search_variants=["брускет"],
                           priority="more"),
        ],
    )
    bruschetta = next(
        item for item in planner.catalog.candidates(event="Фуршет")
        if "брускетта" in item.name.casefold()
    )
    filler = next(
        item for item in planner.catalog.candidates(event="Фуршет", section="Холодные закуски")
        if item.name.startswith("Пирожок с капустой")
    )
    thin = next(
        item for item in planner.catalog.candidates(event="Фуршет", section="Холодные закуски")
        if item.output <= bruschetta.output and item.id not in {bruschetta.id, filler.id}
        and not planner._preference_score(item, order)
    )
    lines = [planner._line(item, 15) for item in (bruschetta, thin, filler)]
    candidates = [
        item for item in planner.catalog.candidates(event="Фуршет", section="Холодные закуски")
        if item.output > 0 and item.id not in {line.item_id for line in lines}
    ]
    prices = {item.id: item.price for item in candidates}

    reached, _ = planner._trade_variety_for_weight(
        list(lines), order, Decimal("100000"), Decimal("35000"), candidates, prices
    )
    assert planner.food_weight(reached) >= Decimal("35000")
    assert bruschetta.id in {line.item_id for line in reached}

    # A budget too small for the norm spends it on the most filling composition it can
    # buy: the thinnest position goes, the client's dish and the portion floor stay.
    tight, warnings = planner._trade_variety_for_weight(
        list(lines), order, Decimal("45000"), Decimal("35000"), candidates, prices
    )
    assert planner.food_weight(tight) > planner.food_weight(lines)
    assert sum((line.total for line in tight), Decimal(0)) <= Decimal("45000")
    assert bruschetta.id in {line.item_id for line in tight}
    assert thin.id not in {line.item_id for line in tight}
    assert any("наименее сытные" in warning for warning in warnings)
    assert min(line.quantity for line in tight) >= Decimal("15")


def test_the_budget_optimizer_never_prints_one_dish_twice(planner):
    """A kept line further down the draft was invisible to the slot picker.

    Dialog 2026-09-16: «ХАСЕНСКАЯ МИНИ» stood in the same estimate twice, at 50 and at
    15 портций. The line matched a client preference, so the optimizer kept it — but it
    reserved its ID only when the loop reached it, and an earlier slot had already
    chosen the same dish.
    """
    order = full_order(
        guest_count=50,
        budget_total=None,
        budget_per_person=Decimal("3000"),
        min_food_grams_per_person=Decimal("700"),
        needs_service=True,
        needs_tableware=True,
        preferences=None,
        menu_exclusions=[
            MenuConstraint(text="без блинов", search_variants=["блины"]),
            MenuConstraint(text="без гарниров", search_variants=["гарнир"]),
        ],
        menu_preferences=[
            MenuConstraint(text="больше брускет", priority="more",
                           search_variants=["брускетта"]),
            MenuConstraint(text="канапе и шашлычки на горячие",
                           search_variants=["канапе", "мини-закуска", "шашлычок"]),
        ],
    )

    for seed in range(4, 8):
        estimate = planner.build(order, variation_seed=seed)
        ids = [line.item_id for line in estimate.lines if line.item_id]
        duplicated = {item_id for item_id in ids if ids.count(item_id) > 1}
        assert not duplicated, f"seed {seed}: {duplicated}"
        names = [line.name for line in estimate.lines if line.kind == "menu"]
        assert len(names) == len(set(names)), f"seed {seed}: {names}"
