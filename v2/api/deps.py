"""Shared dependencies: settings and the database engine.

The engine is created once per process. `core` never sees FastAPI, and the router never
sees SQL — it passes the engine to `core.catalog` and formats the result.
"""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy import Engine

from v2.config import Settings, load_settings
from v2.db.schema import create_db_engine


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """The engine, and nothing else: no writes happen when a dependency is resolved.

    Filling the database is a separate, visible step — `v2.cli import-catalog` and
    `v2.cli seed-rules`. An empty rules store is not an error either: `core.rules` reads
    missing keys as their defaults, so `/rules` opens with something to edit and the
    first save becomes version v0001.
    """
    settings = get_settings()
    return create_db_engine(settings.absolute(settings.database_path))
