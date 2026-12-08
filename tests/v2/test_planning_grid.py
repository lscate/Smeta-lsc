"""The reviewed axes of the stage-4 regression matrix."""

from decimal import Decimal

from v2.core.formats import EventFormat
from v2.core.planning.grid import (
    DEFAULT_BUDGETS_PER_GUEST,
    DEFAULT_GRAMS_PER_GUEST,
    DEFAULT_GUESTS,
    run_grid,
)


def test_default_matrix_is_format_by_budget_by_weight() -> None:
    assert DEFAULT_GUESTS == (50,)
    assert tuple(map(Decimal, ("2000", "3000", "5000", "8000", "12000"))) == DEFAULT_BUDGETS_PER_GUEST
    assert DEFAULT_GRAMS_PER_GUEST[EventFormat.BUFFET] == tuple(map(Decimal, ("500", "700", "900", "1100")))
    assert DEFAULT_GRAMS_PER_GUEST[EventFormat.BANQUET] == tuple(map(Decimal, ("800", "1000", "1200", "1400")))
    assert DEFAULT_GRAMS_PER_GUEST[EventFormat.COFFEE_BREAK] == tuple(map(Decimal, ("250", "300", "350", "400")))


def test_grid_distinguishes_the_target_centre_from_the_allowed_edge(catalog_with_rules) -> None:
    result = run_grid(
        catalog_with_rules,
        formats=(EventFormat.BUFFET,),
        guests=(50,),
        budgets_per_guest=(Decimal("5000"),),
        grams_per_guest={EventFormat.BUFFET: (Decimal("500"),)},
        seeds=(7,),
    )
    assert len(result.cells) == 1
    cell = result.cells[0]
    assert cell.status == "centered"
    assert abs(cell.budget_deviation) <= Decimal("0.03")
    assert abs(cell.weight_deviation) <= Decimal("0.03")


def test_the_whole_default_matrix_has_no_silent_invariant_break(catalog_with_rules) -> None:
    result = run_grid(catalog_with_rules)
    assert len(result.cells) == 4 * 5 * 4
    assert result.summary.get("broken", 0) == 0
    # A useful matrix contains both achievable briefs and honest boundary cases.
    assert result.summary.get("centered", 0) > 0
    assert result.summary.get("blocked", 0) + result.summary.get("outside", 0) > 0
