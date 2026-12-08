"""What a slot's filters actually select from the catalog.

This is the feedback the `/rules` editor needs: a filter that matches nothing is a broken
template, and without a number next to the slot that only becomes visible in stage 3, as
an empty required slot in somebody's estimate. It is also the bridge the filling step of
the pipeline will use, so the translation «slot filters → catalog query» exists once.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import Engine

from v2.core.catalog import repository as catalog
from v2.core.catalog.models import ItemKind, Protein
from v2.core.rules.models import FormatTemplate, SlotSpec
from v2.core.rules.validation import Finding

#: Which catalog rows a slot of this kind may ever contain. `shared` draws from food —
#: «блюда в стол» are ordinary catalog dishes — and `service` is not filled from the menu.
_KINDS: dict[str, ItemKind | None] = {
    "food": ItemKind.FOOD,
    "shared": ItemKind.FOOD,
    "drink": ItemKind.DRINK,
    "service": None,
}

#: `alternate` means «нечётная позиция мясу, чётная рыбе» inside the slot, so the pool
#: itself is not narrowed by protein — only an explicit family narrows it.
_PROTEINS: dict[str, Protein | None] = {
    "any": None,
    "alternate": None,
    "meat": Protein.MEAT,
    "fish": Protein.FISH,
    "vegan": Protein.VEGAN,
}


@dataclass(frozen=True, slots=True)
class SlotPool:
    slot: str
    size: int
    #: ₽/г of the pool, `None` for a slot that carries no weight and has no гр-rows.
    minimum: Decimal | None = None
    median: Decimal | None = None
    maximum: Decimal | None = None


def slot_filter(slot: SlotSpec, *, auto_selectable_only: bool = True) -> catalog.CatalogFilter:
    """Translate a slot's requirements into a catalog query.

    `auto_selectable_only` mirrors the pipeline: the automatic selection only ever sees
    rows the stop list allows, so the number shown in the editor is the number the
    selection will really have to work with.
    """
    return catalog.CatalogFilter(
        events=list(slot.filters.events),
        sections=list(slot.filters.sections),
        submenus=list(slot.filters.submenus),
        submenus_exclude=list(slot.filters.submenus_exclude),
        name_exclude=list(slot.filters.name_exclude),
        q=slot.filters.name_query,
        kind=_KINDS.get(slot.kind),
        protein=_PROTEINS.get(slot.filters.protein),
        auto_selectable=True if auto_selectable_only else None,
        # A weight-bearing slot can only use rows that have grams (инвариант I6).
        has_specific_price=True if slot.carries_weight else None,
    )


def slot_pool(engine: Engine, slot: SlotSpec, *, auto_selectable_only: bool = True) -> SlotPool:
    filters = slot_filter(slot, auto_selectable_only=auto_selectable_only)
    distribution = catalog.filtered_distribution(engine, filters)
    size = catalog.count_matching(engine, filters)
    return SlotPool(
        slot=slot.key,
        size=size,
        minimum=distribution.minimum,
        median=distribution.percentiles.get(50),
        maximum=distribution.maximum,
    )


def template_pools(
    engine: Engine, template: FormatTemplate, *, auto_selectable_only: bool = True
) -> dict[str, SlotPool]:
    return {
        slot.key: slot_pool(engine, slot, auto_selectable_only=auto_selectable_only)
        for slot in template.slots
    }


def pool_findings(pools: dict[str, SlotPool], template: FormatTemplate) -> list[Finding]:
    """The part of the validation that needs the catalog in front of it.

    Kept out of `validation.py` on purpose: that module has to stay a pure function of the
    template, so a template can be checked in a test without importing a database.
    """
    findings: list[Finding] = []
    for slot in template.slots:
        pool = pools.get(slot.key)
        if pool is None:
            continue
        if pool.size == 0:
            findings.append(
                Finding(
                    "SLOT_POOL_EMPTY",
                    "error" if slot.required else "warning",
                    "Фильтры слота не отбирают из каталога ни одной позиции",
                    slot.key,
                    {"size": 0},
                )
            )
        elif pool.size < slot.count.target:
            findings.append(
                Finding(
                    "SLOT_POOL_THIN",
                    "warning",
                    f"В пуле {pool.size} позиций, а слот просит {slot.count.target} видов: "
                    "разнообразия не будет",
                    slot.key,
                    {"size": pool.size, "target": slot.count.target},
                )
            )
    return findings
