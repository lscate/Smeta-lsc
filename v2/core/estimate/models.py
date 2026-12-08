"""The estimate: lines, commission and totals (05-data-model.md, 4).

Commission is not a line. Every base price is multiplied by `1 + percent/100` and rounded
**up** to the kopeck, and the totals are sums of those prices (01-knowledge-base.md, 5).
The function doing it lives here once; the planner, the constructor and the exports
all call it.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import ROUND_CEILING, Decimal

from v2.core.catalog.models import ItemKind, normalize

KOPECK = Decimal("0.01")
HUNDRED = Decimal("100")

#: Slot keys of lines that are not produced by a slot template: the operational reserve.
#: They start with «@» so that they can never collide with a template key, which the
#: validation restricts to `[a-z][a-z0-9_]*` (инвариант I9).
OPS_STAFF = "@staff"
OPS_SERVICE = "@service"
OPS_LOGISTICS = "@logistics"
OPS_DRINKS = "@drinks"
OPS_ANIMATION = "@animation"


def commission_multiplier(percent: Decimal) -> Decimal:
    return Decimal("1") + Decimal(percent) / HUNDRED


def with_commission(price: Decimal, percent: Decimal) -> Decimal:
    """Base price → client price, rounded up to the kopeck."""
    return (Decimal(price) * commission_multiplier(percent)).quantize(KOPECK, ROUND_CEILING)


@dataclass(frozen=True, slots=True)
class EstimateLine:
    item_id: int | None
    #: Which slot produced the line: «buffet.canape», or «@staff» for the reserve (I9).
    slot_key: str
    section: str
    name: str
    output: Decimal
    unit: str
    quantity: Decimal
    base_price: Decimal
    #: Already with commission.
    unit_price: Decimal
    kind: ItemKind
    origin: str = "auto"
    #: Stage the line belongs to (`buffet`, …); `None` for the shared reserve.
    stage: str | None = None
    specific_price: Decimal | None = None
    #: Why reconcile must keep its hands off: `fixed_quantity`, `named`, `shared`.
    locks: tuple[str, ...] = field(default_factory=tuple)
    #: Shared-plate group the line stands for.
    group: str | None = None

    @property
    def total(self) -> Decimal:
        return self.unit_price * self.quantity

    @property
    def counts_as_food_weight(self) -> bool:
        """Инвариант I6: only food rows in grams add up into the weight of the menu."""
        return self.kind is ItemKind.FOOD and normalize(self.unit) == "гр" and self.output > 0

    @property
    def weight(self) -> Decimal:
        return self.output * self.quantity if self.counts_as_food_weight else Decimal("0")

    @property
    def is_ops(self) -> bool:
        return self.slot_key.startswith("@")

    def with_quantity(self, quantity: Decimal) -> EstimateLine:
        return replace(self, quantity=quantity)


def total_cost(lines: list[EstimateLine]) -> Decimal:
    return sum((line.total for line in lines), Decimal("0"))


def total_weight(lines: list[EstimateLine]) -> Decimal:
    return sum((line.weight for line in lines), Decimal("0"))
