"""SQLite schema of v2 (05-data-model.md, 5).

The database is separate from v1 (`runtime/v2.sqlite3`) on purpose: v1 sessions store a
serialized `Order` that does not exist in v2.

Stage 1 created the catalog tables, stage 2 the rules and the slot templates; tags,
estimates and deals arrive with their own stages and are added to this metadata then.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import (
    Boolean,
    Column,
    Engine,
    Float,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    create_engine,
    event,
    func,
)

metadata = MetaData()

#: Versions are labelled `v0001` and ordered by the number, never by the timestamp: two
#: writes in the same second are ordinary, and a tie on time would make «which version is
#: current» depend on row order (08-roadmap.md, решение от 2026-09-17). Both the catalog
#: and the rules use these two helpers so the rule lives in one place.
VERSION_PREFIX = "v"


def version_label(number: int) -> str:
    return f"{VERSION_PREFIX}{number:04d}"


def version_seq(column):
    """The numeric part of a version label, for ORDER BY and MAX."""
    return func.cast(func.substr(column, len(VERSION_PREFIX) + 1), Integer)

#: The catalog, one row per CSV `ID`. `catalog_version` records the version that last
#: wrote the row, so a diff between imports is readable after the fact.
menu_items = Table(
    "menu_items",
    metadata,
    Column("id", Integer, primary_key=True),
    Column("name", String, nullable=False),
    # Money and weight are stored as text and read back as Decimal: SQLite REAL would
    # turn 1 185 ₽ into 1184.9999999999998 on the way out.
    Column("price", String, nullable=False),
    Column("output", String, nullable=False, server_default="0"),
    Column("unit", String, nullable=False, server_default=""),
    Column("events_json", String, nullable=False, server_default="[]"),
    Column("submenu1", String, nullable=False, server_default=""),
    Column("submenu2", String, nullable=False, server_default=""),
    Column("submenu3", String, nullable=False, server_default=""),
    Column("section", String, nullable=False, server_default=""),
    Column("kind", String, nullable=False),
    # Derived index, not money: REAL so that sorting and range filters happen in SQL.
    # The exact value is recomputed from price/output when a Decimal is needed.
    Column("specific_price", Float, nullable=True),
    Column("is_hit", Boolean, nullable=False, server_default="0"),
    Column("protein", String, nullable=True),
    # Effective flag = manual override when set, otherwise the stop list's verdict.
    Column("auto_selectable", Boolean, nullable=False, server_default="1"),
    Column("auto_block_code", String, nullable=True),
    Column("auto_block_reason", String, nullable=True),
    # NULL = follow the stop list. A manager's decision survives re-import.
    Column("manual_auto_selectable", Boolean, nullable=True),
    Column("on_request_json", String, nullable=False, server_default="[]"),
    Column("catalog_version", String, nullable=False, server_default=""),
    Column("updated_at", String, nullable=False, server_default=""),
)

# The indexes the selection actually uses (05-data-model.md, 5).
Index("ix_menu_items_pool", menu_items.c.kind, menu_items.c.section, menu_items.c.specific_price)
Index("ix_menu_items_submenu", menu_items.c.kind, menu_items.c.submenu1)

catalog_versions = Table(
    "catalog_versions",
    metadata,
    Column("version", String, primary_key=True),
    Column("imported_at", String, nullable=False),
    Column("source_hash", String, nullable=False),
    Column("rows_total", Integer, nullable=False),
    Column("rows_changed", Integer, nullable=False),
    Column("rows_added", Integer, nullable=False, server_default="0"),
    Column("rows_updated", Integer, nullable=False, server_default="0"),
    Column("rows_removed", Integer, nullable=False, server_default="0"),
    Column("note", String, nullable=False, server_default=""),
)


# --------------------------------------------------------------------------- rules ---
# One monotonic version covers both tables: an estimate stores a single `rules_version`,
# and reproducing it a month later has to bring back the norms **and** the templates it
# was built with. Both tables are append-only and sparse — a save writes only what
# changed, and reading version V takes, per key, the newest row with version ≤ V.

rules_versions = Table(
    "rules_versions",
    metadata,
    Column("version", String, primary_key=True),
    Column("created_at", String, nullable=False),
    Column("author", String, nullable=False, server_default=""),
    Column("note", String, nullable=False, server_default=""),
)

#: One row per top-level group of `RuleSet` («staff», «money», …). Flat on purpose
#: (05-data-model.md, 3): a norm is found by its key without knowing the whole shape.
rules = Table(
    "rules",
    metadata,
    Column("key", String, primary_key=True),
    Column("version", String, primary_key=True),
    Column("value_json", String, nullable=False),
    Column("created_at", String, nullable=False),
)

format_templates = Table(
    "format_templates",
    metadata,
    Column("format", String, primary_key=True),
    Column("version", String, primary_key=True),
    Column("slots_json", String, nullable=False),
    Column("default_grams", String, nullable=False),
    Column("note", String, nullable=False, server_default=""),
    Column("created_at", String, nullable=False),
)

# Saved estimates are the shared state edited by the web constructor, chat and Telegram.
# A revision stores a complete result snapshot so undo and audit do not depend on a later
# catalog import or planner release.
estimates = Table(
    "estimates",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("brief_json", String, nullable=False),
    Column("rules_version", String, nullable=False, server_default=""),
    Column("result_json", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
)
estimate_revisions = Table(
    "estimate_revisions",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("estimate_id", Integer, nullable=False),
    Column("result_json", String, nullable=False),
    Column("reason", String, nullable=False, server_default="edit"),
    Column("created_at", String, nullable=False),
)

#: The nine typical estimates (format × budget level). A preset only points at an
#: ordinary saved estimate, so the manager edits it with the same constructor; the
#: Telegram bot copies that estimate into a new one instead of editing the original.
estimate_presets = Table(
    "estimate_presets",
    metadata,
    Column("key", String, primary_key=True),
    Column("format", String, nullable=False),
    Column("level", String, nullable=False),
    Column("position", Integer, nullable=False),
    Column("estimate_id", Integer, nullable=False),
    Column("updated_at", String, nullable=False),
)


def _register_functions(connection: sqlite3.Connection, _record: object) -> None:
    """SQLite `lower()` does not touch Cyrillic; every filter uses `casefold()` instead.

    Learned the hard way in v1 (01-knowledge-base.md, 2.3): without this, a search for
    «Салат» misses every row written as «САЛАТ».
    """
    connection.create_function("casefold", 1, _casefold, deterministic=True)


def _casefold(value: str | None) -> str | None:
    return value.casefold().replace("ё", "е") if value is not None else None


def create_db_engine(path: Path | str, *, echo: bool = False) -> Engine:
    """Engine for a SQLite file, with the catalog schema present."""
    target = Path(path)
    if str(target) != ":memory:":
        target.parent.mkdir(parents=True, exist_ok=True)
        url = f"sqlite+pysqlite:///{target}"
    else:
        url = "sqlite+pysqlite://"
    engine = create_engine(url, echo=echo, future=True)
    event.listen(engine, "connect", _register_functions)
    with engine.begin() as connection:
        connection.exec_driver_sql("PRAGMA journal_mode=WAL")
        connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    metadata.create_all(engine)
    return engine
