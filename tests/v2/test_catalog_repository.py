"""Filters, sorting, pagination and the ₽/г distribution.

The percentile table is the reference one from 04-planning-pipeline.md, section 3.
Feasibility reads exactly these numbers, so a change in the pool definition — a LIKE
instead of list membership, a service row leaking into `food` — breaks this test first.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
from sqlalchemy import Engine

from v2.core.catalog import repository as repo
from v2.core.catalog.models import ItemKind, Protein
from v2.core.catalog.repository import CatalogFilter


def test_pagination_and_total(catalog: Engine) -> None:
    first = repo.list_items(catalog, per_page=25, page=1)
    assert first.total == 1100 and len(first.items) == 25 and first.pages == 44
    second = repo.list_items(catalog, per_page=25, page=2)
    assert {item.id for item in first.items} & {item.id for item in second.items} == set()


def test_per_page_is_restricted_to_the_offered_values(catalog: Engine) -> None:
    assert repo.list_items(catalog, per_page=1000).per_page == repo.DEFAULT_PER_PAGE


def test_sort_by_specific_price_puts_rows_without_one_last(catalog: Engine) -> None:
    page = repo.list_items(catalog, sort="specific_price", order="asc", per_page=100)
    values = [item.specific_price for item in page.items]
    assert all(value is not None for value in values)
    assert values == sorted(values)
    last = repo.list_items(
        catalog, sort="specific_price", order="asc", per_page=100, page=11
    )
    assert last.items[-1].specific_price is None


def test_sort_desc_starts_at_the_most_expensive_gram(catalog: Engine) -> None:
    page = repo.list_items(catalog, sort="specific_price", order="desc", per_page=25)
    assert page.items[0].id == 182  # «трюфель1г», 285 ₽/г
    assert page.items[0].specific_price == Decimal("285")


def test_search_matches_a_declined_russian_word(catalog: Engine) -> None:
    # «рыбу» has to find «Рыбное ассорти»: this is why `text_match` was ported.
    page = repo.list_items(catalog, CatalogFilter(q="рыбу"), per_page=100)
    assert page.total > 0
    assert any("рыб" in item.name.casefold() for item in page.items)


def test_search_is_case_insensitive_in_cyrillic(catalog: Engine) -> None:
    # SQLite `lower()` does not touch Cyrillic; every filter uses `casefold()`.
    lower = repo.list_items(catalog, CatalogFilter(q="салат"))
    upper = repo.list_items(catalog, CatalogFilter(q="САЛАТ"))
    assert lower.total == upper.total > 0


def test_event_filter_matches_the_list_not_a_substring(catalog: Engine) -> None:
    coffee = repo.list_items(catalog, CatalogFilter(event="Кофе-пауза"), per_page=100)
    assert coffee.total == 87
    assert all("Кофе-пауза" in item.events for item in coffee.items)
    # 47 of those also belong to the buffet; both pools must see them.
    both = [item for item in coffee.items if "Фуршет" in item.events]
    assert len(both) == 47


def test_kind_and_protein_filters(catalog: Engine) -> None:
    assert repo.list_items(catalog, CatalogFilter(kind=ItemKind.STAFF)).total == 13
    assert repo.list_items(catalog, CatalogFilter(protein=Protein.VEGAN)).total == 136


def test_specific_price_range_filter(catalog: Engine) -> None:
    page = repo.list_items(
        catalog,
        CatalogFilter(specific_min=Decimal("5"), specific_max=Decimal("6")),
        per_page=100,
    )
    assert page.total > 0
    for item in page.items:
        assert Decimal("5") <= item.specific_price <= Decimal("6")


def test_price_range_filter_is_numeric_not_lexical(catalog: Engine) -> None:
    # Prices are stored as text; a lexical comparison would place «1000» below «200».
    page = repo.list_items(catalog, CatalogFilter(price_min=Decimal("900")), per_page=100)
    assert all(item.price >= 900 for item in page.items)
    assert page.total > 0


def test_auto_selectable_filter_finds_the_blocked_rows(catalog: Engine) -> None:
    blocked = repo.list_items(catalog, CatalogFilter(auto_selectable=False), per_page=100)
    assert blocked.total == 24  # 18 устриц + 3 морских ежа + кукуруза + 2 масла
    assert {item.auto_block_code for item in blocked.items} == {"oysters", "sea_urchin", "corn", "butter"}


def test_food_pools_reproduce_the_reference_table(catalog: Engine) -> None:
    """Exact ₽/г, cell for cell with the table of 04-planning-pipeline.md, section 3.

    That table used to print the coffee pause p05 as 2,17: a float artifact, since the
    value is exactly 2,175 and `round(2.175, 2)` in binary lands below it. Percentiles
    are kept at the same four decimals as `specific_price` so that a feasibility
    threshold never depends on a rounding rule; the doc was recomputed to match.
    """
    pools = {pool.pool: pool for pool in repo.food_pools(catalog)}
    expected = {
        # pool: (n, p05, p25, p50, p75, p95, max)
        "Фуршет": (514, "2.4000", "3.8571", "6.0000", "8.7000", "18.7500", "33.0000"),
        "Банкет": (218, "2.3400", "4.2667", "5.9250", "7.7143", "14.9000", "44.8636"),
        "Кофе-пауза": (87, "2.1750", "3.1250", "4.5000", "6.0000", "7.6667", "12.0000"),
    }
    for name, (count, *values) in expected.items():
        pool = pools[name]
        assert pool.count == count, name
        actual = [pool.percentiles[share] for share in repo.PERCENTILES] + [pool.maximum]
        assert [format(value, "f") for value in actual] == values, name


def test_pools_contain_only_food_with_a_real_gram(catalog: Engine) -> None:
    everything = next(pool for pool in repo.food_pools(catalog) if pool.pool == "Вся еда")
    # 904 food rows, one of which has a zero output and therefore no ₽/г.
    assert everything.count == 903


def test_pool_can_be_narrowed_to_what_the_selection_may_take(catalog: Engine) -> None:
    full = {pool.pool: pool.count for pool in repo.food_pools(catalog)}
    auto = {pool.pool: pool.count for pool in repo.food_pools(catalog, auto_selectable_only=True)}
    assert auto["Вся еда"] == full["Вся еда"] - 24


def test_percentile_is_nearest_rank() -> None:
    values = [float(value) for value in range(1, 101)]
    assert repo.percentile(values, 0.05) == 5
    assert repo.percentile(values, 0.5) == 50
    assert repo.percentile(values, 0.95) == 95


def test_histogram_covers_every_row_including_the_tail(catalog: Engine) -> None:
    distribution = repo.filtered_distribution(catalog, CatalogFilter(kind=ItemKind.FOOD))
    assert sum(int(bucket["count"]) for bucket in distribution.histogram) == distribution.count
    assert distribution.histogram[-1]["overflow"] == 1  # the 44,86 ₽/г tail is separated


def test_facets_come_from_the_data(catalog: Engine) -> None:
    values = repo.facets(catalog)
    assert "Кофе-пауза" in values["events"] and "Фуршет" in values["events"]
    assert "Кофе-пауза, Фуршет" not in values["events"]  # the raw column is never a facet
    assert "Холодные закуски" in values["sections"]


def test_bulk_toggle_applies_to_the_current_filter(catalog: Engine) -> None:
    filters = CatalogFilter(submenu="Гарниры")
    affected = repo.bulk_set_auto_selectable(catalog, filters, False, reason="Только менеджер")
    assert affected == 16
    page = repo.list_items(catalog, filters, per_page=25)
    assert all(item.auto_selectable is False for item in page.items)
    assert all(item.auto_block_reason == "Только менеджер" for item in page.items)


@pytest.mark.parametrize("value", [True, False, None])
def test_toggle_round_trip(catalog: Engine, value: bool | None) -> None:
    item = repo.set_auto_selectable(catalog, 251, value)  # a sea urchin: blocked by data
    assert item.manual_auto_selectable is value
    if value is None:
        assert item.auto_selectable is False and item.auto_block_code == "sea_urchin"
    else:
        assert item.auto_selectable is value
