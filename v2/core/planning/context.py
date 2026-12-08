"""Everything `plan()` reads, gathered before it runs.

The pipeline is a pure function (04-planning-pipeline.md): no database, no network, no
LLM inside. This module is the one place that talks to the database on its behalf, and
it translates slot filters into catalog rows through `rules.pools.slot_filter` — the same
translation the `/rules` editor counts its pools with, so the number next to a slot in
the editor is the number of rows the planner really gets.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sqlalchemy import Engine, select

from v2.core.catalog import repository as catalog
from v2.core.catalog.exclusions import MenuExclusions, load_exclusions
from v2.core.catalog.importer import current_version as catalog_version
from v2.core.catalog.models import ItemKind, MenuItem
from v2.core.formats import EventFormat
from v2.core.rules import repository as rules_repo
from v2.core.rules.models import FormatTemplate, RuleSet
from v2.core.rules.pools import slot_filter
from v2.db.schema import menu_items

#: Kinds the reserve looks up by name or id: staff prices, requested drinks, animation.
_RESERVE_KINDS = (ItemKind.STAFF, ItemKind.DRINK, ItemKind.ANIMATION)


@dataclass(frozen=True, slots=True)
class PlanningContext:
    rules: RuleSet
    templates: dict[EventFormat, FormatTemplate]
    #: format → slot key → the rows its filters select (auto-selectable only).
    pools: dict[EventFormat, dict[str, list[MenuItem]]]
    #: Staff, drinks and animation rows, for the reserve.
    reserve_items: list[MenuItem] = field(default_factory=list)
    exclusions: MenuExclusions | None = None
    catalog_version: str = ""
    rules_version: str = ""


def _rows(engine: Engine, filters: catalog.CatalogFilter) -> list[MenuItem]:
    clauses = catalog.build_where(filters)
    statement = select(menu_items).order_by(menu_items.c.id)
    if clauses:
        statement = statement.where(*clauses)
    with engine.connect() as connection:
        return [catalog.row_to_item(row) for row in connection.execute(statement).all()]


def load_context(
    engine: Engine,
    formats: list[EventFormat] | None = None,
    *,
    rules_version: str | None = None,
) -> PlanningContext:
    """Rules as of `rules_version` (the newest by default) and the current catalog."""
    rules = rules_repo.load_rules(engine, rules_version)
    templates = rules_repo.load_templates(engine, rules_version)
    wanted = formats or list(EventFormat)
    pools = {
        event_format: {
            slot.key: _rows(engine, slot_filter(slot)) for slot in templates[event_format].slots
        }
        for event_format in wanted
    }
    reserve: list[MenuItem] = []
    for kind in _RESERVE_KINDS:
        reserve.extend(_rows(engine, catalog.CatalogFilter(kind=kind)))
    return PlanningContext(
        rules=rules,
        templates=templates,
        pools=pools,
        reserve_items=reserve,
        exclusions=load_exclusions(),
        catalog_version=catalog_version(engine) or "",
        rules_version=rules_version or rules_repo.current_version(engine) or "",
    )
