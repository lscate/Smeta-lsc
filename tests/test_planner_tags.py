"""Semantic tags inside the selection rules.

The order of the rules is the whole point and is asserted here dish by dish: hard
refusals, then format and category, then the price level the budget decided, and only
inside what is left the style tags and the variety of the category.
"""

import csv
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.menu_tags import MenuTagCatalog
from catering_bot.models import EventFormat, Order
from catering_bot.planner import MenuPlanner, Slot
from catering_bot.tag_profile import MenuTagIndex

ROOT = Path(__file__).parents[1]
REAL_MENU = ROOT / "data/configProject_Sheet1.csv"
TAGS = ROOT / "data/menu_tags.json"

COLUMNS = [
    "ID", "Descriptions", "Price", "Output in gr/ml", "In", "Events",
    "Submenu-1", "Submenu-2", "Submenu-3", "Sign",
]


def dish(item_id, name, price, *, section="Салат", submenu="", protein="", hit=False):
    return {
        "ID": item_id, "Descriptions": name, "Price": price, "Output in gr/ml": "150",
        "In": "гр", "Events": "Фуршет", "Submenu-1": submenu or section,
        "Submenu-2": protein, "Submenu-3": "Хит" if hit else "", "Sign": section,
    }


def build_planner(tmp_path, rows, tags):
    """A tiny catalog with exactly the rows one rule needs, plus the real taxonomy."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "menu.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    database = Database(tmp_path / "test.sqlite3")
    catalog = MenuCatalog(database)
    catalog.import_csv(path)
    MenuTagCatalog(database).seed(TAGS)
    with database.connect() as connection:
        ids = {
            row["code"]: row["id"]
            for row in connection.execute("SELECT id, code FROM menu_tags").fetchall()
        }
        connection.executemany(
            "INSERT INTO menu_item_tags(menu_item_id, tag_id, source) VALUES (?, ?, 'test')",
            [(item_id, ids[code]) for item_id, codes in tags.items() for code in codes],
        )
    return MenuPlanner(catalog, tags=MenuTagIndex(database, TAGS))


def order_for(preferences="", *, per_guest=8000, guests=60, **updates):
    data = dict(
        chat_id=1,
        client_name="Анна",
        client_phone="+7 900 000-00-00",
        guest_count=guests,
        event_date=date(2026, 10, 10),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Москва",
        budget_total=Decimal(per_guest) * guests,
        preferences=preferences or None,
        needs_service=True,
    )
    data.update(updates)
    return Order(**data)


def picked(planner, order, slots=1, *, section="Салат"):
    items, warnings = planner.select(
        order,
        event="Фуршет",
        slots=[Slot(sections=(section,)) for _ in range(slots)],
        used=set(),
        label="Салаты",
    )
    return [item.name for item in items], warnings


def test_a_style_wish_ranks_inside_the_price_tier(tmp_path):
    """Two salads of the same price: the one that answers the wish wins."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с оливками и фетой", "800"),
            dish(2, "Салат оливье", "800"),
        ],
        {1: ["mediterranean"], 2: ["russian"]},
    )

    names, _ = picked(planner, order_for("Средиземноморская кухня"))

    assert names == ["Салат с оливками и фетой"]


def test_a_wish_for_fish_and_cheese_prefers_the_dish_carrying_both(tmp_path):
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с лососем и моцареллой", "800"),
            dish(2, "Салат с лососем", "800"),
            dish(3, "Салат овощной", "800"),
        ],
        {1: ["salmon", "soft_cheese"], 2: ["salmon"], 3: ["vegetables"]},
    )

    names, _ = picked(planner, order_for("Хотим рыбу и сыр"))

    assert names == ["Салат с лососем и моцареллой"]


def test_a_style_wish_never_empties_a_category(tmp_path):
    """Direction is a ranking. Nothing matching mediterranean still fills the slot."""
    planner = build_planner(
        tmp_path,
        [dish(1, "Салат оливье", "800"), dish(2, "Салат мимоза", "900")],
        {1: ["russian"], 2: ["russian"]},
    )

    names, warnings = picked(planner, order_for("Средиземноморская кухня"))

    # The standard level aims at the median price, and no tag pulls it away from there.
    assert names == ["Салат мимоза"]
    assert not warnings


def test_a_refusal_removes_the_dish_even_when_it_is_the_cheapest_hit(tmp_path):
    """«Без свинины» is the one tag rule that filters instead of ranking."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с ветчиной", "500", hit=True),
            dish(2, "Салат с курицей", "900"),
        ],
        {1: ["pork"], 2: ["chicken"]},
    )

    names, _ = picked(planner, order_for("Без свинины"))

    assert names == ["Салат с курицей"]


def test_a_refusal_reaches_the_children_of_the_refused_tag(tmp_path):
    """«Без мяса» has to drop the pork dish too, without naming pork."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с ветчиной", "800"),
            dish(2, "Салат с лососем", "800"),
        ],
        {1: ["pork"], 2: ["salmon"]},
    )

    names, _ = picked(planner, order_for("Без мяса"))

    assert names == ["Салат с лососем"]


def test_a_hit_still_wins_over_a_better_tag_match(tmp_path):
    """The owner's rule is unconditional: an available hit is never outranked."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат оливье", "800", hit=True),
            dish(2, "Салат с оливками и фетой", "800"),
        ],
        {1: ["russian"], 2: ["mediterranean"]},
    )

    names, _ = picked(planner, order_for("Средиземноморская кухня"))

    assert names == ["Салат оливье"]


def test_the_price_level_is_decided_before_the_style(tmp_path):
    """A premium buffet does not fall back to a cheap salad because it matches the wish."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с оливками и фетой", "400"),
            dish(2, "Салат с лобстером", "3000"),
        ],
        {1: ["mediterranean"], 2: ["french"]},
    )

    names, _ = picked(planner, order_for("Средиземноморская кухня", per_guest=20000))

    assert names == ["Салат с лобстером"]


def test_one_category_does_not_repeat_the_same_tag_twice(tmp_path):
    """Variety is the last word: among equals, the dish repeating the least wins."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с грибами", "800"),
            dish(2, "Салат с шампиньонами", "800"),
            dish(3, "Салат с томатами", "800"),
        ],
        {1: ["mushroom"], 2: ["mushroom"], 3: ["tomato"]},
    )

    names, _ = picked(planner, order_for(), slots=2)

    assert names == ["Салат с грибами", "Салат с томатами"]


def test_an_unmarked_catalog_plans_exactly_as_it_did_before_the_tags(tmp_path):
    """Tagging is an optional layer: a failed or missing run changes no selection."""
    rows = [
        dish(1, "Салат оливье", "800", hit=True),
        dish(2, "Салат с лососем", "900"),
    ]
    untagged = build_planner(tmp_path, rows, {})
    tagged = build_planner(tmp_path / "second", rows, {1: ["russian"], 2: ["salmon"]})

    wish = order_for("Средиземноморская кухня")

    assert picked(untagged, wish)[0] == picked(tagged, wish)[0] == ["Салат оливье"]


def test_a_wish_without_an_exact_dish_is_answered_by_its_parent(tmp_path):
    """Nothing here is Japanese, and an Asian dish answers that better than nothing."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с тайской заправкой", "800"),
            dish(2, "Салат оливье", "800"),
        ],
        {1: ["pan_asian"], 2: ["russian"]},
    )

    names, _ = picked(planner, order_for("Японская кухня"))

    assert names == ["Салат с тайской заправкой"]


def test_an_exact_match_still_beats_the_broader_reading(tmp_path):
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с тайской заправкой", "800"),
            dish(2, "Салат с лососем и васаби", "800"),
        ],
        {1: ["pan_asian"], 2: ["japanese"]},
    )

    names, _ = picked(planner, order_for("Японская кухня"))

    assert names == ["Салат с лососем и васаби"]


def test_style_reaches_past_the_nearest_price_but_not_past_the_band(tmp_path):
    """The style band is wider than the variation tier and narrower than the category."""
    rows = [
        dish(1, "Салат с фетой и оливками", "700"),
        dish(2, "Салат оливье", "1000"),
        dish(3, "Салат с лобстером", "1400"),
    ]
    near = build_planner(tmp_path, rows, {1: ["mediterranean"], 2: ["russian"], 3: ["french"]})
    far = build_planner(
        tmp_path / "far", rows, {1: ["russian"], 2: ["russian"], 3: ["mediterranean"]}
    )

    wish = order_for("Средиземноморская кухня")

    # 700 ₽ is 30% away from the 1000 ₽ anchor — inside the band, outside the tier.
    assert picked(near, wish)[0] == ["Салат с фетой и оливками"]
    # 1400 ₽ is 40% away: too far to drag the category off its price level.
    assert picked(far, wish)[0] == ["Салат оливье"]


def test_a_named_cuisine_outranks_the_meat_fish_alternation(tmp_path):
    """«Half meat, half fish» composes a menu nobody asked anything about."""
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с ростбифом", "800", protein="Мясо"),
            dish(2, "Капрезе с томатами", "800"),
        ],
        {1: ["international"], 2: ["italian"]},
    )
    items, warnings = planner.select(
        order_for("Итальянская кухня"),
        event="Фуршет",
        slots=[Slot(sections=("Салат",), protein="meat")],
        used=set(),
        label="Салаты",
    )

    assert [item.name for item in items] == ["Капрезе с томатами"]
    assert any("уступило тематическому" in warning for warning in warnings)


def test_without_a_wish_the_alternation_still_decides(tmp_path):
    planner = build_planner(
        tmp_path,
        [
            dish(1, "Салат с ростбифом", "800", protein="Мясо"),
            dish(2, "Капрезе с томатами", "800"),
        ],
        {1: ["international"], 2: ["italian"]},
    )
    items, warnings = planner.select(
        order_for(),
        event="Фуршет",
        slots=[Slot(sections=("Салат",), protein="meat")],
        used=set(),
        label="Салаты",
    )

    assert [item.name for item in items] == ["Салат с ростбифом"]
    assert not warnings


@pytest.fixture
def real_planner(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    catalog = MenuCatalog(database)
    catalog.import_csv(REAL_MENU)
    MenuTagCatalog(database).seed(TAGS)
    return MenuPlanner(catalog, tags=MenuTagIndex(database, TAGS), commission_percent=Decimal("10"))


def test_a_refusal_survives_a_whole_buffet_and_says_so(real_planner):
    """End to end on the real catalog: no refused dish, and an honest warning."""
    database = real_planner.catalog.database
    with database.connect() as connection:
        tag_id = connection.execute(
            "SELECT id FROM menu_tags WHERE code = 'pork'"
        ).fetchone()[0]
        pork_ids = [
            row["id"] for row in connection.execute(
                "SELECT id FROM menu_items WHERE casefold(name) LIKE '%сало%'"
                " OR casefold(name) LIKE '%ветчин%' OR casefold(name) LIKE '%бекон%'"
            ).fetchall()
        ]
        connection.executemany(
            "INSERT INTO menu_item_tags(menu_item_id, tag_id, source) VALUES (?, ?, 'test')",
            [(item_id, tag_id) for item_id in pork_ids],
        )

    estimate = real_planner.build(order_for("Без свинины"))

    chosen = {line.item_id for line in estimate.lines if line.item_id}
    assert pork_ids and not chosen & set(pork_ids)
    assert any("Свинина" in warning for warning in estimate.warnings)
    assert any("проверить менеджер" in warning for warning in estimate.warnings)


def test_an_unmarked_catalog_says_the_wish_was_only_read_as_text(real_planner):
    estimate = real_planner.build(order_for("Средиземноморская кухня"))

    assert any("ещё не размечено тегами" in warning for warning in estimate.warnings)
