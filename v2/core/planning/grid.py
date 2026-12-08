"""The default planning matrix used before rules reach a manager.

This is a diagnostic surface, not a second set of business rules.  Formats still read
their templates and every cell goes through the public `plan()` pipeline.  The axes are
only the representative briefs we continuously run against the live catalogue.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Engine

from v2.core.formats import EventFormat
from v2.core.planning.brief import Brief
from v2.core.planning.context import load_context
from v2.core.planning.pipeline import plan

DEFAULT_GUESTS = (50,)
DEFAULT_BUDGETS_PER_GUEST = (Decimal("2000"), Decimal("3000"), Decimal("5000"), Decimal("8000"), Decimal("12000"))
DEFAULT_GRAMS_PER_GUEST: dict[EventFormat, tuple[Decimal, ...]] = {
    EventFormat.BUFFET: tuple(map(Decimal, ("500", "700", "900", "1100"))),
    EventFormat.BANQUET: tuple(map(Decimal, ("800", "1000", "1200", "1400"))),
    EventFormat.COFFEE_BREAK: tuple(map(Decimal, ("250", "300", "350", "400"))),
    EventFormat.DELIVERY: tuple(map(Decimal, ("500", "700", "900", "1100"))),
}
# Acceptance bands remain configurable rules.  This smaller threshold only tells the
# debug matrix whether a valid result is genuinely near the requested centre.
CENTER_TOLERANCE = Decimal("0.03")


@dataclass(frozen=True, slots=True)
class GridCell:
    format: EventFormat
    guests: int
    budget_per_guest: Decimal
    grams_per_guest: Decimal
    seed: int
    actual_budget_per_guest: Decimal
    actual_grams_per_guest: Decimal
    budget_deviation: Decimal
    weight_deviation: Decimal
    status: str
    feasibility: str
    diagnostics: tuple[str, ...]
    fingerprint: str


@dataclass(frozen=True, slots=True)
class GridResult:
    cells: tuple[GridCell, ...]
    catalog_version: str
    rules_version: str

    @property
    def summary(self) -> dict[str, int]:
        result: dict[str, int] = {}
        for cell in self.cells:
            result[cell.status] = result.get(cell.status, 0) + 1
        return result


def _relative(actual: Decimal, target: Decimal) -> Decimal:
    return ((actual - target) / target).quantize(Decimal("0.0001")) if target else Decimal("0")


def _status(result, budget_deviation: Decimal, weight_deviation: Decimal) -> str:
    if result.stopped:
        return "blocked"
    checks = {check.code: check.status for check in result.invariants}
    if any(status == "violated" for status in checks.values()):
        return "broken"
    if checks.get("I1") != "ok" or checks.get("I2") != "ok":
        return "outside"
    if max(abs(budget_deviation), abs(weight_deviation)) > CENTER_TOLERANCE:
        return "edge"
    return "centered"


def run_grid(
    engine: Engine,
    *,
    formats: tuple[EventFormat, ...] = tuple(EventFormat),
    guests: tuple[int, ...] = DEFAULT_GUESTS,
    budgets_per_guest: tuple[Decimal, ...] = DEFAULT_BUDGETS_PER_GUEST,
    grams_per_guest: dict[EventFormat, tuple[Decimal, ...]] | None = None,
    city: str = "Москва",
    seeds: tuple[int, ...] = (7,),
    rules_version: str | None = None,
) -> GridResult:
    """Run the Cartesian product and return compact cells without estimates or traces."""
    grams_axis = grams_per_guest or DEFAULT_GRAMS_PER_GUEST
    cells: list[GridCell] = []
    catalog_version = ""
    actual_rules_version = ""
    for event_format in formats:
        context = load_context(engine, [event_format], rules_version=rules_version)
        catalog_version = context.catalog_version
        actual_rules_version = context.rules_version
        for guest_count in guests:
            for budget in budgets_per_guest:
                for grams in grams_axis.get(event_format, DEFAULT_GRAMS_PER_GUEST[event_format]):
                    for seed in seeds:
                        result = plan(
                            Brief(
                                guests=guest_count,
                                formats=[event_format],
                                budget_per_guest=budget,
                                grams_per_guest=grams,
                                city=city,
                            ),
                            context,
                            seed=seed,
                        )
                        actual_budget = Decimal(result.totals["cost_per_guest"])
                        actual_grams = Decimal(result.totals["grams_per_guest"])
                        budget_deviation = _relative(actual_budget, budget)
                        weight_deviation = _relative(actual_grams, grams)
                        cells.append(
                            GridCell(
                                format=event_format,
                                guests=guest_count,
                                budget_per_guest=budget,
                                grams_per_guest=grams,
                                seed=seed,
                                actual_budget_per_guest=actual_budget,
                                actual_grams_per_guest=actual_grams,
                                budget_deviation=budget_deviation,
                                weight_deviation=weight_deviation,
                                status=_status(result, budget_deviation, weight_deviation),
                                feasibility=result.feasibility.verdict,
                                diagnostics=tuple(d.code.value for d in result.diagnostics),
                                fingerprint=result.fingerprint,
                            )
                        )
    return GridResult(tuple(cells), catalog_version, actual_rules_version)
