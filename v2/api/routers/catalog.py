"""`/api/catalog` — the endpoints behind the catalog page (06-api.md).

The router holds no business logic: it parses query parameters into a `CatalogFilter`,
calls `core.catalog`, and converts Decimals to strings.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Engine

from v2.api.deps import get_engine, get_settings
from v2.api.schemas.catalog import (
    BulkToggleIn,
    BulkToggleOut,
    DistributionOut,
    FacetsOut,
    ImportOut,
    ItemsOut,
    MenuItemOut,
    PageMeta,
    StatsOut,
    ToggleIn,
    money,
)
from v2.core.catalog import repository as repo
from v2.core.catalog.importer import current_version, import_catalog
from v2.core.catalog.models import ItemKind, MenuItem, Protein
from v2.core.catalog.repository import CatalogFilter, Distribution
from v2.core.rules.repository import load_rules

router = APIRouter(prefix="/api/catalog", tags=["catalog"])

EngineDep = Annotated[Engine, Depends(get_engine)]


def _decimal(value: str | None, field: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(value.replace(",", "."))
    except InvalidOperation:
        raise HTTPException(
            status_code=422,
            detail={"code": "BAD_NUMBER", "message": f"Не число: {field}={value!r}"},
        ) from None


def _filters(
    q: str = "",
    event: str | None = None,
    section: str | None = None,
    submenu: str | None = None,
    kind: ItemKind | None = None,
    protein: Protein | None = None,
    price_min: str | None = None,
    price_max: str | None = None,
    specific_min: str | None = None,
    specific_max: str | None = None,
    is_hit: bool | None = None,
    auto_selectable: bool | None = None,
    has_specific_price: bool | None = None,
) -> CatalogFilter:
    return CatalogFilter(
        q=q.strip(),
        event=event or None,
        section=section or None,
        submenu=submenu or None,
        kind=kind,
        protein=protein,
        price_min=_decimal(price_min, "price_min"),
        price_max=_decimal(price_max, "price_max"),
        specific_min=_decimal(specific_min, "specific_min"),
        specific_max=_decimal(specific_max, "specific_max"),
        is_hit=is_hit,
        auto_selectable=auto_selectable,
        has_specific_price=has_specific_price,
    )


FilterDep = Annotated[CatalogFilter, Depends(_filters)]


def _item_out(item: MenuItem) -> MenuItemOut:
    return MenuItemOut(
        id=item.id,
        name=item.name,
        price=money(item.price) or "0",
        output=money(item.output) or "0",
        unit=item.unit,
        events=item.events,
        submenu1=item.submenu1,
        submenu2=item.submenu2,
        submenu3=item.submenu3,
        section=item.section,
        kind=item.kind.value,
        specific_price=money(item.specific_price),
        is_hit=item.is_hit,
        protein=item.protein.value if item.protein else None,
        auto_selectable=item.auto_selectable,
        auto_block_code=item.auto_block_code,
        auto_block_reason=item.auto_block_reason,
        manual_auto_selectable=item.manual_auto_selectable,
        on_request_groups=item.on_request_groups,
        catalog_version=item.catalog_version,
    )


def _distribution_out(distribution: Distribution) -> DistributionOut:
    return DistributionOut(
        pool=distribution.pool,
        count=distribution.count,
        min=money(distribution.minimum),
        max=money(distribution.maximum),
        percentiles={
            str(share): money(value) or "0" for share, value in distribution.percentiles.items()
        },
        histogram=distribution.histogram,
    )


@router.get("/items", response_model=ItemsOut)
def list_items(
    engine: EngineDep,
    filters: FilterDep,
    page: int = 1,
    per_page: int = Query(default=repo.DEFAULT_PER_PAGE),
    sort: repo.SortField = "id",
    order: repo.SortOrder = "asc",
) -> ItemsOut:
    result = repo.list_items(
        engine, filters, page=page, per_page=per_page, sort=sort, order=order
    )
    return ItemsOut(
        items=[_item_out(item) for item in result.items],
        meta=PageMeta(
            page=result.page, per_page=result.per_page, total=result.total, pages=result.pages
        ),
    )


@router.get("/facets", response_model=FacetsOut)
def facets(engine: EngineDep) -> FacetsOut:
    return FacetsOut(**repo.facets(engine))


@router.get("/stats", response_model=StatsOut)
def stats(engine: EngineDep, filters: FilterDep) -> StatsOut:
    """Percentiles per food pool plus the distribution of the current filter.

    The pools are the reference table of 04-planning-pipeline.md, section 3 — the same
    numbers feasibility reads, so the manager checks them by eye on this page.
    """
    return StatsOut(
        catalog_version=current_version(engine),
        pools=[_distribution_out(pool) for pool in repo.food_pools(engine)],
        current=_distribution_out(repo.filtered_distribution(engine, filters)),
        matched=repo.count_matching(engine, filters),
    )


@router.get("/items/{item_id}", response_model=MenuItemOut)
def get_item(engine: EngineDep, item_id: int) -> MenuItemOut:
    item = repo.get_item(engine, item_id)
    if item is None:
        raise HTTPException(
            status_code=404, detail={"code": "ITEM_NOT_FOUND", "message": f"Позиции {item_id} нет"}
        )
    return _item_out(item)


@router.patch("/items/{item_id}", response_model=MenuItemOut)
def patch_item(engine: EngineDep, item_id: int, payload: ToggleIn) -> MenuItemOut:
    item = repo.set_auto_selectable(
        engine, item_id, payload.auto_selectable, reason=payload.reason
    )
    if item is None:
        raise HTTPException(
            status_code=404, detail={"code": "ITEM_NOT_FOUND", "message": f"Позиции {item_id} нет"}
        )
    return _item_out(item)


@router.post("/items/bulk-toggle", response_model=BulkToggleOut)
def bulk_toggle(engine: EngineDep, filters: FilterDep, payload: BulkToggleIn) -> BulkToggleOut:
    matched = repo.count_matching(engine, filters)
    if payload.expected_count is not None and payload.expected_count != matched:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "FILTER_CHANGED",
                "message": (
                    f"Фильтр сейчас отбирает {matched} позиций, а подтверждали "
                    f"{payload.expected_count}. Обновите список."
                ),
                "matched": matched,
            },
        )
    affected = repo.bulk_set_auto_selectable(
        engine, filters, payload.auto_selectable, reason=payload.reason
    )
    return BulkToggleOut(affected=affected)


@router.post("/import", response_model=ImportOut)
def reimport(engine: EngineDep, force: bool = False, note: str = "") -> ImportOut:
    settings = get_settings()
    diff = import_catalog(
        engine,
        settings.absolute(settings.menu_csv_path),
        force=force,
        note=note,
        # Граница «блюдо или ингредиент» живёт в правилах, а не в импортёре.
        min_dish_output=load_rules(engine).catalog.min_dish_output,
    )
    return ImportOut(
        version=diff.version,
        created_version=diff.created_version,
        rows_total=diff.rows_total,
        rows_changed=diff.rows_changed,
        added=diff.added,
        updated=diff.updated,
        removed=diff.removed,
        unchanged=diff.unchanged,
        source_hash=diff.source_hash,
        warnings=diff.warnings,
    )
