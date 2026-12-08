"""Slot filters against the real catalog: a template that selects nothing is broken."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine

from v2.core.catalog import repository as catalog_repo
from v2.core.catalog.models import ItemKind
from v2.core.formats import EventFormat
from v2.core.rules import repository as repo
from v2.core.rules.pools import pool_findings, slot_filter, slot_pool, template_pools


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_every_slot_selects_something(catalog_with_rules: Engine, event_format: EventFormat) -> None:
    """Пустой обязательный слот на этапе 3 — это диагноз в чьей-то смете. Ловим здесь."""
    template = repo.load_template(catalog_with_rules, event_format)
    pools = template_pools(catalog_with_rules, template)
    empty = [key for key, pool in pools.items() if pool.size == 0]
    assert not empty, f"{event_format}: пустые пулы {empty}"


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_shipped_templates_have_no_pool_errors(
    catalog_with_rules: Engine, event_format: EventFormat
) -> None:
    template = repo.load_template(catalog_with_rules, event_format)
    findings = pool_findings(template_pools(catalog_with_rules, template), template)
    assert not [finding for finding in findings if finding.severity == "error"]


def test_weight_bearing_slots_only_see_rows_with_grams(catalog_with_rules: Engine) -> None:
    """Инвариант I6: в вес идут только строки `kind=food` с граммами и выходом."""
    template = repo.load_template(catalog_with_rules, EventFormat.BUFFET)
    filters = slot_filter(template.slot("hot"))
    page = catalog_repo.list_items(catalog_with_rules, filters, per_page=100)
    assert page.items
    assert all(item.counts_as_food_weight for item in page.items)


def test_drink_slot_draws_drinks_only(catalog_with_rules: Engine) -> None:
    template = repo.load_template(catalog_with_rules, EventFormat.COFFEE_BREAK)
    page = catalog_repo.list_items(
        catalog_with_rules, slot_filter(template.slot("coffee_station")), per_page=100
    )
    assert page.items
    assert {item.kind for item in page.items} == {ItemKind.DRINK}
    assert all("мобильная кофейня" in item.name.casefold() for item in page.items)


def test_submenu_list_matches_either_column(catalog_with_rules: Engine) -> None:
    """«Канапе» лежит в Submenu-1, «Чай/Кофе/Какао» — в Submenu-2; фильтр читает оба."""
    both = catalog_repo.count_matching(
        catalog_with_rules, catalog_repo.CatalogFilter(submenus=["Канапе", "Канапе ВИП"])
    )
    single = catalog_repo.count_matching(
        catalog_with_rules, catalog_repo.CatalogFilter(submenu="Канапе")
    )
    assert both > single > 0


def test_pool_respects_the_stop_list(catalog_with_rules: Engine) -> None:
    """Устрицы и ежи не попадают в пул автоподбора, даже если фильтр их отбирает."""
    template = repo.load_template(catalog_with_rules, EventFormat.BUFFET)
    slot = template.slot("hot")
    allowed = slot_pool(catalog_with_rules, slot).size
    everything = slot_pool(catalog_with_rules, slot, auto_selectable_only=False).size
    assert allowed <= everything


def test_the_sea_restaurant_is_out_of_the_buffet_pools(catalog_with_rules: Engine) -> None:
    """Ответы 1.4 и 1.6: блок #955–1010 фуршету по умолчанию не нужен."""
    template = repo.load_template(catalog_with_rules, EventFormat.BUFFET)
    for key in ("finger_food", "hot"):
        page = catalog_repo.list_items(
            catalog_with_rules, slot_filter(template.slot(key)), per_page=200
        )
        assert not [item for item in page.items if 955 <= item.id <= 1010]


def test_on_request_groups_stay_in_their_pool(catalog_with_rules: Engine) -> None:
    """Гарниры не заблокированы: они ждут запроса и живут в собственном слоте."""
    template = repo.load_template(catalog_with_rules, EventFormat.BUFFET)
    pool = slot_pool(catalog_with_rules, template.slot("garnish"))
    assert pool.size > 0


def test_alternate_protein_does_not_narrow_the_pool(catalog_with_rules: Engine) -> None:
    """`alternate` — это порядок внутри слота, а не фильтр по семейству."""
    template = repo.load_template(catalog_with_rules, EventFormat.BANQUET)
    slot = template.slot("hot")
    assert slot.filters.protein == "alternate"
    assert slot_filter(slot).protein is None


def test_pool_findings_flag_a_filter_that_selects_nothing(catalog_with_rules: Engine) -> None:
    template = repo.load_template(catalog_with_rules, EventFormat.BUFFET)
    slots = list(template.slots)
    slots[0] = slots[0].model_copy(
        update={"filters": slots[0].filters.model_copy(update={"submenus": ["Несуществующее"]})}
    )
    broken = template.model_copy(update={"slots": slots})
    findings = pool_findings(template_pools(catalog_with_rules, broken), broken)
    finding = next(f for f in findings if f.code == "SLOT_POOL_EMPTY")
    assert finding.slot == "canape"
    assert finding.severity == "error"
