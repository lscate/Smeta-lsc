"""Reading the catalog: filters, pagination and the ₽/г distribution.

Every text filter goes through the SQLite `casefold()` registered in `db/schema.py`;
`lower()` is invisible to Cyrillic and silently returns nothing.

`events` is matched as a list, not with a LIKE over the raw column: 47 rows read
«Кофе-пауза, Фуршет», and a substring match over that column is exactly how a coffee
pause row leaked into a buffet pool in v1.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from sqlalchemy import Engine, Float, Row, Select, and_, func, not_, or_, select, update

from v2.core import text_match
from v2.core.catalog.models import (
    FOOD_EVENTS,
    SPECIFIC_PRICE_STEP,
    ItemKind,
    MenuItem,
    Protein,
    derive_specific_price,
    normalize,
)
from v2.db.schema import menu_items

SortField = Literal["id", "price", "specific_price", "name", "output"]
SortOrder = Literal["asc", "desc"]

PERCENTILES: tuple[int, ...] = (5, 25, 50, 75, 95)
DEFAULT_PER_PAGE = 50
ALLOWED_PER_PAGE = (25, 50, 100)
HISTOGRAM_BINS = 24


@dataclass(slots=True)
class CatalogFilter:
    """The filter panel of `/catalog`, one field per control (07-ui.md, 1)."""

    q: str = ""
    event: str | None = None
    section: str | None = None
    submenu: str | None = None
    # Plural forms for a slot's pool: any of the listed values matches, and the three
    # lists are combined with AND. The panel of `/catalog` fills the singular fields; a
    # slot template fills these, because «канапе и канапе ВИП» is one requirement.
    events: list[str] = field(default_factory=list)
    sections: list[str] = field(default_factory=list)
    submenus: list[str] = field(default_factory=list)
    # Вычитание из уже отобранного: подменю и слова, которых в пуле быть не должно.
    # «Выпечка без блинов» — это фильтр шаблона, а не стоп-лист каталога: на кофе-брейке
    # блины нужны, а на фуршете заказчик их не ставит (ответ 1.4).
    submenus_exclude: list[str] = field(default_factory=list)
    name_exclude: list[str] = field(default_factory=list)
    kind: ItemKind | None = None
    protein: Protein | None = None
    price_min: Decimal | None = None
    price_max: Decimal | None = None
    specific_min: Decimal | None = None
    specific_max: Decimal | None = None
    is_hit: bool | None = None
    auto_selectable: bool | None = None
    has_specific_price: bool | None = None


@dataclass(slots=True)
class Page:
    items: list[MenuItem]
    total: int
    page: int
    per_page: int

    @property
    def pages(self) -> int:
        return max(1, math.ceil(self.total / self.per_page)) if self.per_page else 1


@dataclass(slots=True)
class Distribution:
    """₽/г of one pool: percentiles for feasibility, a histogram for the eye."""

    pool: str
    count: int
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    percentiles: dict[int, Decimal] = field(default_factory=dict)
    histogram: list[dict[str, float | int]] = field(default_factory=list)


def row_to_item(row: Row) -> MenuItem:
    mapping = row._mapping
    price = Decimal(mapping["price"])
    output = Decimal(mapping["output"])
    unit = mapping["unit"]
    return MenuItem(
        id=mapping["id"],
        name=mapping["name"],
        price=price,
        output=output,
        unit=unit,
        events=json.loads(mapping["events_json"]),
        submenu1=mapping["submenu1"],
        submenu2=mapping["submenu2"],
        submenu3=mapping["submenu3"],
        section=mapping["section"],
        kind=ItemKind(mapping["kind"]),
        # Recomputed from the stored Decimals: the REAL column exists for sorting.
        specific_price=derive_specific_price(price, output, unit),
        is_hit=bool(mapping["is_hit"]),
        protein=Protein(mapping["protein"]) if mapping["protein"] else None,
        auto_selectable=bool(mapping["auto_selectable"]),
        auto_block_code=mapping["auto_block_code"],
        auto_block_reason=mapping["auto_block_reason"],
        manual_auto_selectable=mapping["manual_auto_selectable"],
        on_request_groups=json.loads(mapping["on_request_json"]),
        catalog_version=mapping["catalog_version"],
    )


def _casefold(column) -> object:
    return func.casefold(column)


def _events_clause(event: str):
    """Exact membership in the parsed list, expressed over its JSON storage.

    The list is stored as `["Кофе-пауза", "Фуршет"]`, so a needle wrapped in quotes
    matches a whole element and «Фуршет» can never be found inside another value.
    """
    return _casefold(menu_items.c.events_json).like(f'%"{event.casefold()}"%')


def _submenu_clause(values: list[str]):
    """`Submenu-1` **or** `Submenu-2`: the catalog splits one idea across both columns."""
    folded = [value.casefold() for value in values]
    return or_(
        _casefold(menu_items.c.submenu1).in_(folded),
        _casefold(menu_items.c.submenu2).in_(folded),
    )


def build_where(filters: CatalogFilter) -> list:
    clauses: list = []
    if filters.q:
        # Stems, not raw words: «рыбу» has to find «Рыбное ассорти».
        terms = text_match.search_terms(filters.q) or [filters.q.casefold()]
        haystack = _casefold(
            menu_items.c.name + " " + menu_items.c.submenu1 + " " + menu_items.c.submenu2
        )
        clauses.extend(haystack.like(f"%{term}%") for term in terms)
    if filters.event:
        clauses.append(_events_clause(filters.event))
    if filters.events:
        clauses.append(or_(*(_events_clause(event) for event in filters.events)))
    if filters.section:
        clauses.append(_casefold(menu_items.c.section) == filters.section.casefold())
    if filters.sections:
        clauses.append(
            _casefold(menu_items.c.section).in_([value.casefold() for value in filters.sections])
        )
    if filters.submenu:
        clauses.append(_submenu_clause([filters.submenu]))
    if filters.submenus:
        clauses.append(_submenu_clause(filters.submenus))
    if filters.submenus_exclude:
        clauses.append(not_(_submenu_clause(filters.submenus_exclude)))
    for word in filters.name_exclude:
        stem = (text_match.search_terms(word) or [word.casefold()])[0]
        clauses.append(not_(_casefold(menu_items.c.name).like(f"%{stem}%")))
    if filters.kind:
        clauses.append(menu_items.c.kind == filters.kind.value)
    if filters.protein:
        clauses.append(menu_items.c.protein == filters.protein.value)
    if filters.price_min is not None:
        clauses.append(func.cast(menu_items.c.price, Float) >= float(filters.price_min))
    if filters.price_max is not None:
        clauses.append(func.cast(menu_items.c.price, Float) <= float(filters.price_max))
    if filters.specific_min is not None:
        clauses.append(menu_items.c.specific_price >= float(filters.specific_min))
    if filters.specific_max is not None:
        clauses.append(menu_items.c.specific_price <= float(filters.specific_max))
    if filters.is_hit is not None:
        clauses.append(menu_items.c.is_hit == filters.is_hit)
    if filters.auto_selectable is not None:
        clauses.append(menu_items.c.auto_selectable == filters.auto_selectable)
    if filters.has_specific_price:
        clauses.append(menu_items.c.specific_price.is_not(None))
    return clauses


def _apply(statement: Select, filters: CatalogFilter) -> Select:
    clauses = build_where(filters)
    return statement.where(and_(*clauses)) if clauses else statement


_SORT_COLUMNS = {
    "id": menu_items.c.id,
    "name": menu_items.c.name,
    "specific_price": menu_items.c.specific_price,
    "output": func.cast(menu_items.c.output, Float),
    "price": func.cast(menu_items.c.price, Float),
}


def list_items(
    engine: Engine,
    filters: CatalogFilter | None = None,
    *,
    page: int = 1,
    per_page: int = DEFAULT_PER_PAGE,
    sort: SortField = "id",
    order: SortOrder = "asc",
) -> Page:
    filters = filters or CatalogFilter()
    per_page = per_page if per_page in ALLOWED_PER_PAGE else DEFAULT_PER_PAGE
    page = max(1, page)
    column = _SORT_COLUMNS.get(sort, menu_items.c.id)
    direction = column.desc() if order == "desc" else column.asc()
    # NULL ₽/г (a bottle, a waiter hour) always sinks: a manager sorting by the column
    # wants the cheapest gram first, not 150 rows that have no gram at all.
    ordering = [direction, menu_items.c.id.asc()]
    if sort == "specific_price":
        ordering.insert(0, menu_items.c.specific_price.is_(None).asc())

    with engine.connect() as connection:
        total = connection.execute(
            _apply(select(func.count()).select_from(menu_items), filters)
        ).scalar_one()
        rows = connection.execute(
            _apply(select(menu_items), filters)
            .order_by(*ordering)
            .limit(per_page)
            .offset((page - 1) * per_page)
        ).all()
    return Page(items=[row_to_item(row) for row in rows], total=total, page=page, per_page=per_page)


def get_item(engine: Engine, item_id: int) -> MenuItem | None:
    with engine.connect() as connection:
        row = connection.execute(select(menu_items).where(menu_items.c.id == item_id)).one_or_none()
    return row_to_item(row) if row is not None else None


def find_by_name(engine: Engine, name: str) -> MenuItem | None:
    """The catalog item called exactly so (case, «ё» and spaces aside); the lowest id wins."""
    target = normalize(name)
    if not target:
        return None
    needle = max(target.split(), key=len)
    with engine.connect() as connection:
        rows = connection.execute(
            select(menu_items).where(
                func.replace(_casefold(menu_items.c.name), "ё", "е").like(f"%{needle}%"))
            .order_by(menu_items.c.id)
        ).all()
    return next((row_to_item(row) for row in rows if normalize(row.name) == target), None)


def set_auto_selectable(
    engine: Engine, item_id: int, value: bool | None, *, reason: str | None = None
) -> MenuItem | None:
    """Manager's toggle. `None` hands the row back to the stop list.

    The manual decision is stored separately from the effective flag so that a re-import
    — or a change to `menu_exclusions.json` — never quietly overrides a person.
    """
    from v2.core.catalog.exclusions import load_exclusions, resolve_auto_state

    item = get_item(engine, item_id)
    if item is None:
        return None
    auto = resolve_auto_state(load_exclusions().catalog_state(item), value, reason)
    with engine.begin() as connection:
        connection.execute(
            update(menu_items)
            .where(menu_items.c.id == item_id)
            .values(
                auto_selectable=auto.auto_selectable,
                auto_block_code=auto.auto_block_code,
                auto_block_reason=auto.auto_block_reason,
                manual_auto_selectable=value,
            )
        )
    return get_item(engine, item_id)


def bulk_set_auto_selectable(
    engine: Engine, filters: CatalogFilter, value: bool | None, *, reason: str | None = None
) -> int:
    """Apply the toggle to everything the current filter selects (07-ui.md, 1)."""
    with engine.connect() as connection:
        ids = [
            row[0]
            for row in connection.execute(_apply(select(menu_items.c.id), filters)).all()
        ]
    for item_id in ids:
        set_auto_selectable(engine, item_id, value, reason=reason)
    return len(ids)


def count_matching(engine: Engine, filters: CatalogFilter) -> int:
    with engine.connect() as connection:
        return connection.execute(
            _apply(select(func.count()).select_from(menu_items), filters)
        ).scalar_one()


def facets(engine: Engine) -> dict[str, list[str]]:
    """Values for the filter drop-downs, taken from the data rather than hard-coded."""
    with engine.connect() as connection:
        def distinct(column) -> list[str]:
            return [
                value
                for (value,) in connection.execute(
                    select(column).where(column != "").distinct().order_by(column)
                ).all()
            ]

        events: set[str] = set()
        for (raw,) in connection.execute(select(menu_items.c.events_json).distinct()).all():
            events.update(json.loads(raw))
        return {
            "events": sorted(events),
            "sections": distinct(menu_items.c.section),
            "submenus": distinct(menu_items.c.submenu1),
            "kinds": [kind.value for kind in ItemKind],
            "proteins": [protein.value for protein in Protein],
        }


def percentile(values: list[float], share: float) -> float:
    """Nearest-rank percentile — the method the reference table in 04 was built with."""
    if not values:
        raise ValueError("Пустая выборка")
        # (callers check `count` first; this keeps the error honest instead of NaN)
    index = min(len(values) - 1, max(0, math.ceil(share * len(values)) - 1))
    return values[index]


def _distribution(pool: str, values: list[float]) -> Distribution:
    values = sorted(values)
    if not values:
        return Distribution(pool=pool, count=0)
    # Same step as `specific_price` itself. Rounding a percentile to kopecks here would
    # make the feasibility threshold depend on the rounding rule: the coffee pause p05
    # is exactly 2,175 ₽/г, and the reference table in 04 prints it as 2,17.
    step = SPECIFIC_PRICE_STEP
    return Distribution(
        pool=pool,
        count=len(values),
        minimum=Decimal(str(values[0])).quantize(step),
        maximum=Decimal(str(values[-1])).quantize(step),
        percentiles={
            share: Decimal(str(percentile(values, share / 100))).quantize(step)
            for share in PERCENTILES
        },
        histogram=_histogram(values),
    )


def _histogram(values: list[float], bins: int = HISTOGRAM_BINS) -> list[dict[str, float | int]]:
    """Equal-width bins over the p00–p95 range.

    The tail is cut at p95 deliberately: a single 44,86 ₽/г row would otherwise squash
    the whole distribution into the first bin and make the picture useless. Everything
    above p95 is collected into the last bucket, which is marked `overflow`.
    """
    low, high = values[0], percentile(values, 0.95)
    if high <= low:
        return [{"from": low, "to": high, "count": len(values), "overflow": 0}]
    width = (high - low) / bins
    counts = [0] * bins
    overflow = 0
    for value in values:
        if value > high:
            overflow += 1
            continue
        index = min(bins - 1, int((value - low) / width))
        counts[index] += 1
    result: list[dict[str, float | int]] = [
        {
            "from": round(low + width * index, 4),
            "to": round(low + width * (index + 1), 4),
            "count": count,
            "overflow": 0,
        }
        for index, count in enumerate(counts)
    ]
    if overflow:
        result.append({"from": round(high, 4), "to": round(values[-1], 4), "count": overflow, "overflow": 1})
    return result


def _pool_values(engine: Engine, filters: CatalogFilter) -> list[float]:
    with engine.connect() as connection:
        return [
            row[0]
            for row in connection.execute(
                _apply(
                    select(menu_items.c.specific_price).where(
                        menu_items.c.specific_price.is_not(None)
                    ),
                    filters,
                )
            ).all()
        ]


def food_pools(engine: Engine, *, auto_selectable_only: bool = False) -> list[Distribution]:
    """₽/г distribution per event pool — the input of the feasibility check.

    Only `kind=food` rows with a real ₽/г take part (инвариант I6). Reproduces the
    reference table of 04-planning-pipeline.md, section 3, which is asserted in tests.
    """
    pools: list[Distribution] = []
    for event in FOOD_EVENTS:
        filters = CatalogFilter(
            event=event.value,
            kind=ItemKind.FOOD,
            auto_selectable=True if auto_selectable_only else None,
        )
        pools.append(_distribution(event.value, _pool_values(engine, filters)))
    everything = CatalogFilter(
        kind=ItemKind.FOOD, auto_selectable=True if auto_selectable_only else None
    )
    pools.append(_distribution("Вся еда", _pool_values(engine, everything)))
    return pools


def filtered_distribution(engine: Engine, filters: CatalogFilter) -> Distribution:
    """₽/г of whatever the manager is looking at right now — the page's histogram."""
    return _distribution("current", _pool_values(engine, filters))
