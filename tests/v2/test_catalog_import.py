"""Import: idempotency by `ID`, versioning, and survival of a manager's toggle."""

from __future__ import annotations

import csv
from decimal import Decimal
from pathlib import Path

from sqlalchemy import Engine, select

from v2.core.catalog import repository as repo
from v2.core.catalog.importer import (
    current_version,
    import_catalog,
    inspect,
    read_csv,
    reapply_exclusions,
)
from v2.db.schema import catalog_versions, menu_items


def _copy_csv(source: Path, target: Path, mutate) -> Path:
    with source.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        fields = list(reader.fieldnames or ())
        rows = mutate(list(reader))
    with target.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    return target


def test_first_import_creates_a_version(engine: Engine, catalog_csv: Path) -> None:
    diff = import_catalog(engine, catalog_csv)
    assert diff.created_version and diff.version == "v0001"
    assert diff.rows_total == 1100 and len(diff.added) == 1100
    with engine.connect() as connection:
        assert connection.execute(select(menu_items.c.id)).rowcount != 0
        stored = connection.execute(select(catalog_versions)).one()
    assert stored._mapping["rows_total"] == 1100
    assert stored._mapping["source_hash"] == diff.source_hash


def test_reimport_of_the_same_file_changes_nothing(catalog: Engine, catalog_csv: Path) -> None:
    diff = import_catalog(catalog, catalog_csv)
    assert diff.rows_changed == 0
    assert not diff.created_version
    assert diff.unchanged == 1100
    with catalog.connect() as connection:
        # An import that changed nothing must not invent a version, otherwise every
        # estimate would point at a different one for no reason.
        assert connection.execute(select(catalog_versions)).all().__len__() == 1


def test_changed_row_is_updated_and_versioned(
    catalog: Engine, catalog_csv: Path, tmp_path: Path
) -> None:
    def bump_price(rows: list[dict[str, str]]) -> list[dict[str, str]]:
        rows[0]["Price"] = "999"
        return rows

    path = _copy_csv(catalog_csv, tmp_path / "changed.csv", bump_price)
    diff = import_catalog(catalog, path)
    assert diff.updated == [1] and not diff.added and not diff.removed
    assert diff.version == "v0002" and diff.created_version
    assert repo.get_item(catalog, 1).price == 999
    # Untouched rows keep the version that last wrote them: the diff stays readable.
    assert repo.get_item(catalog, 2).catalog_version == "v0001"


def test_removed_row_disappears(catalog: Engine, catalog_csv: Path, tmp_path: Path) -> None:
    path = _copy_csv(catalog_csv, tmp_path / "short.csv", lambda rows: rows[:-3])
    diff = import_catalog(catalog, path)
    assert len(diff.removed) == 3
    assert repo.get_item(catalog, diff.removed[0]) is None
    assert repo.list_items(catalog).total == 1097


def test_manual_toggle_survives_reimport(catalog: Engine, catalog_csv: Path, tmp_path: Path) -> None:
    # The whole point of a stable ID: a price refresh must not undo a manager.
    repo.set_auto_selectable(catalog, 300, False, reason="Не сезон")
    path = _copy_csv(
        catalog_csv,
        tmp_path / "bumped.csv",
        lambda rows: [{**row, "Price": "1"} if row["ID"] == "300" else row for row in rows],
    )
    import_catalog(catalog, path)
    item = repo.get_item(catalog, 300)
    assert item.price == 1
    assert item.auto_selectable is False
    assert item.manual_auto_selectable is False
    assert item.auto_block_reason == "Не сезон"


def test_force_rewrites_every_row(catalog: Engine, catalog_csv: Path) -> None:
    diff = import_catalog(catalog, catalog_csv, force=True)
    assert diff.created_version and diff.version == "v0002"
    assert diff.rows_changed == 0  # the source is identical, only the stored values are refreshed
    assert repo.get_item(catalog, 1).catalog_version == "v0002"
    assert current_version(catalog) == "v0002"


def test_reapply_exclusions_without_a_catalog_change(catalog: Engine) -> None:
    repo.set_auto_selectable(catalog, 251, True)  # a sea urchin, unblocked by hand
    assert repo.get_item(catalog, 251).auto_selectable is True
    assert reapply_exclusions(catalog) == 0  # the manual decision is not overridden
    repo.set_auto_selectable(catalog, 251, None)  # handed back to the stop list
    item = repo.get_item(catalog, 251)
    assert item.auto_selectable is False and item.auto_block_code == "sea_urchin"


def test_the_ingredient_threshold_comes_from_outside(catalog_csv: Path) -> None:
    """Порог — норма из правил: подняв его, менеджер увидит больше строк-ингредиентов,
    не трогая код импорта."""
    items = read_csv(catalog_csv)
    default = {
        warning["item_id"] for warning in inspect(items) if warning["code"] == "INGREDIENT_LIKE_ROW"
    }
    raised = {
        warning["item_id"]
        for warning in inspect(items, min_dish_output=Decimal("30"))
        if warning["code"] == "INGREDIENT_LIKE_ROW"
    }
    assert default == {182, 810}
    assert default < raised
