"""DTOs of the catalog API (06-api.md).

Separate from the domain models on purpose. Two rules hold here and nowhere else:
money and ₽/г leave as **strings** so JavaScript never rounds 1 185,00 ₽ into
1184.9999, and every field name is the one the Vue table binds to.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, Field


def money(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


class MenuItemOut(BaseModel):
    id: int
    name: str
    price: str
    output: str
    unit: str
    events: list[str]
    submenu1: str
    submenu2: str
    submenu3: str
    section: str
    kind: str
    specific_price: str | None
    is_hit: bool
    protein: str | None
    auto_selectable: bool
    auto_block_code: str | None
    auto_block_reason: str | None
    manual_auto_selectable: bool | None
    on_request_groups: list[str]
    catalog_version: str


class PageMeta(BaseModel):
    page: int
    per_page: int
    total: int
    pages: int


class ItemsOut(BaseModel):
    items: list[MenuItemOut]
    meta: PageMeta


class DistributionOut(BaseModel):
    pool: str
    count: int
    min: str | None = None
    max: str | None = None
    #: Keyed by percentile: `{"5": "2.4000", "25": "3.8571", ...}`.
    percentiles: dict[str, str] = Field(default_factory=dict)
    histogram: list[dict[str, float | int]] = Field(default_factory=list)


class StatsOut(BaseModel):
    catalog_version: str | None
    pools: list[DistributionOut]
    current: DistributionOut
    matched: int


class FacetsOut(BaseModel):
    events: list[str]
    sections: list[str]
    submenus: list[str]
    kinds: list[str]
    proteins: list[str]


class ToggleIn(BaseModel):
    """`null` hands the row back to the stop list instead of pinning it by hand."""

    auto_selectable: bool | None = None
    reason: str | None = None


class BulkToggleIn(ToggleIn):
    #: Safety belt: the UI sends the count it showed the manager, and the server
    #: refuses if the filter now matches something else.
    expected_count: int | None = None


class BulkToggleOut(BaseModel):
    affected: int


class ImportOut(BaseModel):
    version: str
    created_version: bool
    rows_total: int
    rows_changed: int
    added: list[int]
    updated: list[int]
    removed: list[int]
    unchanged: int
    source_hash: str
    warnings: list[dict[str, object]]


class ErrorOut(BaseModel):
    error: dict[str, object]
