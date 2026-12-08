"""Derived catalog values: kind, ₽/г, protein, hit, events.

The counts come from 01-knowledge-base.md, 2.1 and are checked against the real CSV:
a change in the derivation rules that silently reclassifies 200 rows must fail here.
"""

from __future__ import annotations

import collections
from decimal import Decimal
from pathlib import Path

import pytest

from v2.core.catalog.importer import inspect, read_csv
from v2.core.catalog.models import (
    ItemKind,
    Protein,
    derive_kind,
    derive_specific_price,
    parse_events,
)


@pytest.fixture(scope="module")
def items(request: pytest.FixtureRequest) -> list:
    root = Path(__file__).resolve().parents[2]
    return read_csv(root / "data" / "configProject_Sheet1.csv")


def test_catalog_has_1100_rows_with_unique_ids(items: list) -> None:
    assert len(items) == 1100
    assert len({item.id for item in items}) == 1100


def test_kind_distribution_matches_the_knowledge_base(items: list) -> None:
    counts = collections.Counter(item.kind for item in items)
    assert counts[ItemKind.FOOD] == 904
    assert counts[ItemKind.DRINK] == 94
    assert counts[ItemKind.ANIMATION] == 58
    assert counts[ItemKind.STAFF] == 13
    assert counts[ItemKind.EQUIPMENT] == 14
    assert counts[ItemKind.LOGISTICS] == 8
    assert counts[ItemKind.SERVICE] == 9
    assert sum(counts.values()) == 1100


def test_animation_wins_over_the_section() -> None:
    # A row is animation when either column says so; the section is checked first.
    assert derive_kind("Анимация", ["Фуршет"]) is ItemKind.ANIMATION
    assert derive_kind("Горячие блюда", ["Анимация"]) is ItemKind.ANIMATION
    assert derive_kind("Горячие блюда", ["Фуршет"]) is ItemKind.FOOD


def test_ice_section_is_matched_despite_the_yo() -> None:
    assert derive_kind("Лёд", []) is ItemKind.SERVICE
    assert derive_kind("Лед", []) is ItemKind.SERVICE


def test_events_is_parsed_as_a_list() -> None:
    assert parse_events("Кофе-пауза, Фуршет") == ["Кофе-пауза", "Фуршет"]
    assert parse_events("Фуршет") == ["Фуршет"]
    assert parse_events("") == []


def test_47_rows_belong_to_two_events(items: list) -> None:
    assert sum(1 for item in items if len(item.events) > 1) == 47


def test_specific_price_only_for_weight_with_output() -> None:
    assert derive_specific_price(Decimal("675"), Decimal("330"), "мл") is None
    assert derive_specific_price(Decimal("2325"), Decimal("0"), "гр") is None
    assert derive_specific_price(Decimal("1185"), Decimal("1000"), "") is None
    assert derive_specific_price(Decimal("300"), Decimal("40"), "гр") == Decimal("7.5")


def test_specific_price_is_exact_not_float(items: list) -> None:
    for item in items:
        if item.specific_price is None:
            continue
        assert item.specific_price == (item.price / item.output).quantize(Decimal("0.0001"))


def test_only_food_in_grams_counts_as_weight(items: list) -> None:
    weighed = [item for item in items if item.counts_as_food_weight]
    assert len(weighed) == 903  # 904 food rows minus the one with a zero output
    assert all(item.kind is ItemKind.FOOD for item in weighed)


def test_hit_marker(items: list) -> None:
    assert sum(1 for item in items if item.is_hit) == 643


def test_protein_families(items: list) -> None:
    counts = collections.Counter(item.protein for item in items)
    assert counts[Protein.VEGAN] == 136
    assert counts[Protein.MEAT] == 143  # мясо 83 (incl. «Мясо\\») + птица 57 + bbq 3
    assert counts[Protein.FISH] == 231


def test_dirty_protein_column_is_normalized(items: list) -> None:
    # «Мясо\» and «мясо» must land in the same family as «Мясо».
    meat = {item.submenu2 for item in items if item.protein is Protein.MEAT}
    assert len(meat) > 1
    assert all(value.casefold().replace("\\", "").strip() for value in meat)


def test_inspect_reports_rows_the_selection_cannot_use(items: list) -> None:
    codes = {(warning["code"], warning["item_id"]) for warning in inspect(items)}
    assert ("FOOD_WITHOUT_OUTPUT", 1079) in codes
    assert ("INGREDIENT_LIKE_ROW", 182) in codes
