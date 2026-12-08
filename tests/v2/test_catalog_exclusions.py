"""The auto-selection stop list, ported from v1 and now stored on the row.

The counts are the ones in 01-knowledge-base.md, section 6.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine

from v2.core.catalog import repository as repo
from v2.core.catalog.exclusions import (
    MANUAL_BLOCK_CODE,
    CatalogExclusionState,
    MenuExclusions,
    load_exclusions,
    resolve_auto_state,
)
from v2.core.catalog.importer import read_csv
from v2.core.catalog.repository import CatalogFilter

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def exclusions() -> MenuExclusions:
    return load_exclusions(ROOT / "data" / "menu_exclusions.json")


@pytest.fixture(scope="module")
def items() -> list:
    return read_csv(ROOT / "data" / "configProject_Sheet1.csv")


def test_never_groups_block_exactly_the_documented_rows(
    exclusions: MenuExclusions, items: list
) -> None:
    blocked: dict[str, list[int]] = {}
    for item in items:
        state = exclusions.catalog_state(item)
        if state.blocked_by:
            blocked.setdefault(state.blocked_by, []).append(item.id)
    assert blocked["sea_urchin"] == [251, 965, 990]
    # Сорта под брендами добавлены 2026-09-20 по ответу заказчика 1.6: слова «устрица»
    # в их названиях нет, поэтому они перечислены строками.
    assert blocked["oysters"] == [240, 241, 242, 243, 244, 245, 246, *range(980, 990), 1001]
    assert blocked["corn"] == [623]
    assert blocked["butter"] == [385, 851]


def test_on_request_groups_are_not_a_block(exclusions: MenuExclusions, items: list) -> None:
    garnishes = [item for item in items if "garnish" in exclusions.catalog_state(item).on_request_groups]
    assert len(garnishes) == 16
    # A garnish stays available: it waits for a request, it is not switched off.
    assert all(exclusions.catalog_state(item).blocked_by is None for item in garnishes)


def test_the_sea_restaurant_waits_for_a_request(exclusions: MenuExclusions, items: list) -> None:
    """Ответы 1.4 и 1.6: блок #955–1010 не заблокирован, а ждёт слова клиента."""
    by_id = {item.id: item for item in items}
    waiting = [
        item.id
        for item in items
        if "sea_restaurant" in exclusions.catalog_state(item).on_request_groups
    ]
    # Клешня краба, ассорти креветок и ассорти морепродуктов на гриле — по имени.
    assert 966 in waiting and 971 in waiting and 546 in waiting
    assert all(exclusions.catalog_state(by_id[item_id]).blocked_by is None for item_id in waiting)


def test_vegetarian_marker_spares_the_cold_table(exclusions: MenuExclusions, items: list) -> None:
    veg = [item for item in items if "(veg)" in item.name.casefold()]
    assert len(veg) == 53
    on_request = [item for item in veg if "vegetarian" in exclusions.catalog_state(item).on_request_groups]
    # 12 sit under «Закуски в стол» / «Блюда в стол» and the standard fruit skewer
    # is also exempt: the source labels it `(veg)`, but it is not a vegetarian request.
    assert len(on_request) == 40
    spared = [item for item in veg if item not in on_request]
    assert all(
        item.id == 746 or item.submenu1 == "Закуски в стол" or item.section == "Блюда в стол"
        for item in spared
    )


def test_a_requested_group_wins_over_an_active_one(exclusions: MenuExclusions, items: list) -> None:
    # A garnish can also carry «(veg)»; asking for a garnish must deliver one.
    garnish = exclusions.by_code("garnish")
    vegetarian = exclusions.by_code("vegetarian")
    dual = next(
        item
        for item in items
        if garnish.blocks(item) and vegetarian.blocks(item)
    )
    assert exclusions.blocking(dual, active=(vegetarian,)) is vegetarian
    assert exclusions.blocking(dual, active=(vegetarian,), requested=(garnish,)) is None


def test_resolve_auto_state_is_the_only_rule() -> None:
    blocked = CatalogExclusionState(blocked_by="oysters", block_reason="Только вручную")
    free = CatalogExclusionState()

    assert resolve_auto_state(blocked, None).auto_selectable is False
    assert resolve_auto_state(blocked, None).auto_block_code == "oysters"
    # An explicit «yes» overrides the data, and leaves no stale reason behind.
    assert resolve_auto_state(blocked, True).auto_selectable is True
    assert resolve_auto_state(blocked, True).auto_block_reason is None
    # An explicit «no» keeps the manager's own words.
    manual = resolve_auto_state(free, False, "Не сезон")
    assert manual.auto_block_code == MANUAL_BLOCK_CODE and manual.auto_block_reason == "Не сезон"
    assert resolve_auto_state(free, None).auto_selectable is True


def test_stored_catalog_carries_the_reason(catalog: Engine) -> None:
    item = repo.get_item(catalog, 240)
    assert item.auto_selectable is False
    assert item.auto_block_code == "oysters"
    assert "вручную" in item.auto_block_reason
    assert repo.list_items(catalog, CatalogFilter(auto_selectable=False)).total == 24


def test_group_without_a_criterion_is_rejected() -> None:
    with pytest.raises(ValueError, match="ничего не отбирает"):
        MenuExclusions.model_validate(
            {"version": 1, "groups": [{"code": "empty", "label": "Пусто", "mode": "never"}]}
        )


def test_on_request_group_without_a_way_back_is_rejected() -> None:
    with pytest.raises(ValueError, match="нечем запросить"):
        MenuExclusions.model_validate(
            {"version": 1, "groups": [{"code": "x", "label": "X", "submenus": ["Гарниры"]}]}
        )
