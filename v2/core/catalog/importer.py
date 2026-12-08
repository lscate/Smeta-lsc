"""Idempotent, versioned import of the catalog CSV.

Two properties matter and are both tested:

1. **Idempotent by `ID`.** Re-running the import over an unchanged file changes nothing
   and creates no version. Tag markup and a manager's `auto_selectable` decision are
   keyed on `ID` and must survive a price refresh.
2. **Versioned.** Every import that actually changes something writes a
   `catalog_versions` row with the source hash and a diff. An estimate stores the
   `catalog_version` it was built with — without it, reproducing an estimate a month
   later is guesswork (03-architecture.md, принцип 5).
"""

from __future__ import annotations

import csv
import hashlib
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Engine, delete, func, insert, select, update

from v2.core.catalog.exclusions import MenuExclusions, load_exclusions, resolve_auto_state
from v2.core.catalog.models import ItemKind, MenuItem, normalize
from v2.db.schema import catalog_versions, menu_items, version_label, version_seq

REQUIRED_COLUMNS = (
    "ID",
    "Descriptions",
    "Price",
    "Output in gr/ml",
    "In",
    "Events",
    "Submenu-1",
    "Submenu-2",
    "Submenu-3",
    "Sign",
)

#: Columns compared to decide whether a row changed. Derived values are functions of
#: these, so comparing the source columns is enough — and it keeps a change of the
#: derivation rules from looking like a change of the catalog.
_SOURCE_FIELDS = (
    "name",
    "price",
    "output",
    "unit",
    "events",
    "submenu1",
    "submenu2",
    "submenu3",
    "section",
)


@dataclass(slots=True)
class ImportDiff:
    """What one import did. Returned by the API so the UI can show it before/after."""

    version: str
    rows_total: int
    added: list[int] = field(default_factory=list)
    updated: list[int] = field(default_factory=list)
    removed: list[int] = field(default_factory=list)
    unchanged: int = 0
    created_version: bool = True
    source_hash: str = ""
    #: Rows the catalog itself is wrong about. Never fatal — a flawed row still has to
    #: reach the manager, who is the only one who can fix the source spreadsheet.
    warnings: list[dict[str, object]] = field(default_factory=list)

    @property
    def rows_changed(self) -> int:
        return len(self.added) + len(self.updated) + len(self.removed)


def read_csv(path: Path | str) -> list[MenuItem]:
    """Parse the CSV into domain items, deriving kind, ₽/г, protein and hit."""
    with Path(path).open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        missing = [column for column in REQUIRED_COLUMNS if column not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(f"В каталоге нет обязательных колонок: {', '.join(missing)}")
        rows = list(reader)
    items = [MenuItem.from_row(row) for row in rows]
    duplicates = _duplicate_ids(items)
    if duplicates:
        raise ValueError(f"Дублирующиеся ID в каталоге: {sorted(duplicates)}")
    return items


#: Fallback for `min_dish_output` when no rules are passed in — the same value the rules
#: store seeds with. The threshold itself is a norm and lives in `rules.catalog`; this
#: constant exists only so `read_csv` + `inspect` stay usable without a database.
DEFAULT_MIN_DISH_OUTPUT = Decimal("5")


def inspect(
    items: list[MenuItem], *, min_dish_output: Decimal = DEFAULT_MIN_DISH_OUTPUT
) -> list[dict[str, object]]:
    """Rows whose own data makes them useless to the selection.

    A dish priced per gram with a zero output has no ₽/г, so it silently drops out of
    every pool the feasibility check reads. In v1 nothing said so and the row just never
    appeared in an estimate.

    `min_dish_output` is where «блюдо» ends and «ингредиент» begins — a norm the manager
    edits in `/rules`, passed in rather than hard-coded here.
    """
    warnings: list[dict[str, object]] = []
    for item in items:
        if item.kind is ItemKind.FOOD and normalize(item.unit) == "гр" and item.output <= 0:
            warnings.append(
                {
                    "code": "FOOD_WITHOUT_OUTPUT",
                    "item_id": item.id,
                    "name": item.name,
                    "message": "Блюдо в граммах с нулевым выходом: нет ₽/г, в подбор не попадёт",
                }
            )
        if (
            item.kind is ItemKind.FOOD
            and item.specific_price is not None
            and item.output <= min_dish_output
        ):
            warnings.append(
                {
                    "code": "INGREDIENT_LIKE_ROW",
                    "item_id": item.id,
                    "name": item.name,
                    "message": (
                        f"Выход {item.output} г — похоже на ингредиент, а не на блюдо; "
                        "искажает перцентили пула"
                    ),
                }
            )
    return warnings


def _duplicate_ids(items: list[MenuItem]) -> set[int]:
    seen: set[int] = set()
    duplicates: set[int] = set()
    for item in items:
        (duplicates if item.id in seen else seen).add(item.id)
    return duplicates


def source_hash(path: Path | str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


#: Ordering by the version number rather than by `imported_at` — the shared rule lives in
#: `db/schema.py`, because the rules store needs exactly the same one.
_VERSION_SEQ = version_seq(catalog_versions.c.version)


def current_version(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return connection.execute(
            select(catalog_versions.c.version).order_by(_VERSION_SEQ.desc()).limit(1)
        ).scalar_one_or_none()


def _next_version(engine: Engine) -> str:
    with engine.connect() as connection:
        last = connection.execute(select(func.max(_VERSION_SEQ))).scalar_one_or_none()
    return version_label((last or 0) + 1)


def _values(
    item: MenuItem,
    version: str,
    stamp: str,
    exclusions: MenuExclusions,
    manual_reason: str | None = None,
) -> dict[str, object]:
    state = exclusions.catalog_state(item)
    auto = resolve_auto_state(state, item.manual_auto_selectable, manual_reason)
    return {
        "id": item.id,
        "name": item.name,
        "price": str(item.price),
        "output": str(item.output),
        "unit": item.unit,
        "events_json": json.dumps(item.events, ensure_ascii=False),
        "submenu1": item.submenu1,
        "submenu2": item.submenu2,
        "submenu3": item.submenu3,
        "section": item.section,
        "kind": item.kind.value,
        "specific_price": float(item.specific_price) if item.specific_price is not None else None,
        "is_hit": item.is_hit,
        "protein": item.protein.value if item.protein else None,
        "auto_selectable": auto.auto_selectable,
        "auto_block_code": auto.auto_block_code,
        "auto_block_reason": auto.auto_block_reason,
        "manual_auto_selectable": item.manual_auto_selectable,
        "on_request_json": json.dumps(state.on_request_groups, ensure_ascii=False),
        "catalog_version": version,
        "updated_at": stamp,
    }


def _stored_source(row: object) -> dict[str, object]:
    mapping = row._mapping  # type: ignore[attr-defined]
    return {
        "name": mapping["name"],
        "price": Decimal(mapping["price"]),
        "output": Decimal(mapping["output"]),
        "unit": mapping["unit"],
        "events": json.loads(mapping["events_json"]),
        "submenu1": mapping["submenu1"],
        "submenu2": mapping["submenu2"],
        "submenu3": mapping["submenu3"],
        "section": mapping["section"],
    }


def import_catalog(
    engine: Engine,
    path: Path | str,
    *,
    force: bool = False,
    note: str = "",
    exclusions: MenuExclusions | None = None,
    min_dish_output: Decimal = DEFAULT_MIN_DISH_OUTPUT,
) -> ImportDiff:
    """Load the CSV into the database and return what changed.

    `force` re-writes every row and always creates a version; it is the switch to use
    after the derivation rules themselves change (a new `kind`, a new stop-list group),
    because the source columns are then identical while the stored values are stale.
    """
    path = Path(path)
    items = read_csv(path)
    rules = exclusions if exclusions is not None else load_exclusions()
    digest = source_hash(path)
    stamp = datetime.now(UTC).isoformat(timespec="seconds")

    with engine.begin() as connection:
        stored = {row._mapping["id"]: row for row in connection.execute(select(menu_items))}
        incoming = {item.id: item for item in items}

        added = [item_id for item_id in incoming if item_id not in stored]
        removed = [item_id for item_id in stored if item_id not in incoming]
        updated = [
            item_id
            for item_id, item in incoming.items()
            if item_id in stored
            and {field: getattr(item, field) for field in _SOURCE_FIELDS}
            != _stored_source(stored[item_id])
        ]

        diff = ImportDiff(
            version=current_version(engine) or "",
            rows_total=len(items),
            added=sorted(added),
            updated=sorted(updated),
            removed=sorted(removed),
            unchanged=len(incoming) - len(added) - len(updated),
            created_version=False,
            source_hash=digest,
            warnings=inspect(items, min_dish_output=min_dish_output),
        )

        if not diff.rows_changed and not force:
            # Nothing to record: an import that changed nothing must not invent a
            # version, otherwise every estimate points at a different one for no reason.
            return diff

        version = _next_version(engine)
        touched = sorted(set(added) | set(updated)) if not force else sorted(incoming)
        for item_id in touched:
            item = incoming[item_id]
            # The manual toggle lives in the database, not in the CSV; carry it over.
            row = stored.get(item_id)
            manual = row._mapping["manual_auto_selectable"] if row is not None else None
            # …and so does the reason the manager typed with it.
            manual_reason = row._mapping["auto_block_reason"] if row is not None else None
            values = _values(
                item.model_copy(update={"manual_auto_selectable": manual}),
                version,
                stamp,
                rules,
                manual_reason if manual is False else None,
            )
            if item_id in stored:
                connection.execute(
                    update(menu_items).where(menu_items.c.id == item_id).values(**values)
                )
            else:
                connection.execute(insert(menu_items).values(**values))

        if removed:
            connection.execute(delete(menu_items).where(menu_items.c.id.in_(removed)))

        connection.execute(
            insert(catalog_versions).values(
                version=version,
                imported_at=stamp,
                source_hash=digest,
                rows_total=len(items),
                rows_changed=diff.rows_changed,
                rows_added=len(added),
                rows_updated=len(updated),
                rows_removed=len(removed),
                note=note,
            )
        )

    diff.version = version
    diff.created_version = True
    return diff


def reapply_exclusions(engine: Engine, exclusions: MenuExclusions | None = None) -> int:
    """Recompute `auto_selectable` from the stop list without touching the catalog.

    Used after `data/menu_exclusions.json` is edited: the CSV has not changed, so a
    normal import would correctly do nothing.
    """
    rules = exclusions if exclusions is not None else load_exclusions()
    changed = 0
    with engine.begin() as connection:
        for row in connection.execute(select(menu_items)).all():
            mapping = row._mapping
            item = MenuItem(
                id=mapping["id"],
                name=mapping["name"],
                price=Decimal(mapping["price"]),
                submenu1=mapping["submenu1"],
                submenu2=mapping["submenu2"],
                section=mapping["section"],
            )
            manual = mapping["manual_auto_selectable"]
            state = rules.catalog_state(item)
            auto = resolve_auto_state(
                state, manual, mapping["auto_block_reason"] if manual is False else None
            )
            groups = json.dumps(state.on_request_groups, ensure_ascii=False)
            if (
                bool(mapping["auto_selectable"]) == auto.auto_selectable
                and mapping["auto_block_code"] == auto.auto_block_code
                and mapping["auto_block_reason"] == auto.auto_block_reason
                and mapping["on_request_json"] == groups
            ):
                continue
            connection.execute(
                update(menu_items)
                .where(menu_items.c.id == mapping["id"])
                .values(
                    auto_selectable=auto.auto_selectable,
                    auto_block_code=auto.auto_block_code,
                    auto_block_reason=auto.auto_block_reason,
                    on_request_json=groups,
                )
            )
            changed += 1
    return changed
