from pathlib import Path

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database

MENU = Path(__file__).parents[1] / "data/configProject_Sheet1.csv"


def test_imports_full_catalog_and_searches_structurally(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    assert catalog.import_csv(MENU) == 1100

    results = catalog.search("канапе", event="Фуршет", submenu="Канапе", limit=10)
    assert results
    assert all("фуршет" in item.event.casefold() for item in results)
    assert all("канапе" in (item.name + item.submenu1).casefold() for item in results)


def test_reimport_is_idempotent(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    assert catalog.import_csv(MENU) == 1100
    assert catalog.import_csv(MENU) == 1100
