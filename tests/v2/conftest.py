from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine

from v2.core.catalog.exclusions import load_exclusions
from v2.core.catalog.importer import import_catalog
from v2.core.rules.repository import seed as seed_rules
from v2.db.schema import create_db_engine

ROOT = Path(__file__).resolve().parents[2]
CATALOG_CSV = ROOT / "data" / "configProject_Sheet1.csv"
EXCLUSIONS = ROOT / "data" / "menu_exclusions.json"


@pytest.fixture(scope="session")
def catalog_csv() -> Path:
    return CATALOG_CSV


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_db_engine(tmp_path / "v2.sqlite3")
    yield engine
    engine.dispose()


@pytest.fixture
def catalog(engine: Engine) -> Engine:
    """The real 1 100-row catalog: the numbers in the docs are asserted against it."""
    import_catalog(engine, CATALOG_CSV, exclusions=load_exclusions(EXCLUSIONS))
    return engine


@pytest.fixture
def seeded(engine: Engine) -> Engine:
    """Empty catalog, but rules at their initial version v0001."""
    seed_rules(engine)
    return engine


@pytest.fixture
def catalog_with_rules(catalog: Engine) -> Engine:
    """Both stores loaded: what a template validated against real data needs."""
    seed_rules(catalog)
    return catalog
