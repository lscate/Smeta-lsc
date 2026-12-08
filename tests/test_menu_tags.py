from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.menu_tags import (
    MenuTagCatalog,
    MenuTagger,
    MenuTagTaxonomy,
    TaggingDecision,
    TaggingResponse,
)

ROOT = Path(__file__).parents[1]
MENU = ROOT / "data/configProject_Sheet1.csv"
TAGS = ROOT / "data/menu_tags.json"


def test_seeds_hierarchical_tag_directory_idempotently(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    MenuCatalog(database).import_csv(MENU)
    tags = MenuTagCatalog(database)

    first = tags.seed(TAGS)
    second = tags.seed(TAGS)
    overview = tags.overview()

    assert first == second
    assert first[0] == 7
    assert first[1] >= 90
    assert overview.total_items == 1100
    assert overview.tagged_items == 0
    assert overview.association_count == 0
    cuisine = next(category for category in overview.categories if category.code == "cuisine")
    italian = next(tag for tag in cuisine.tags if tag.code == "italian")
    assert italian.parent_code == "european"
    mediterranean = next(tag for tag in cuisine.tags if tag.code == "mediterranean")
    assert mediterranean.parent_code is None
    allergens = next(category for category in overview.categories if category.code == "allergen")
    assert allergens.sensitive is True


def test_curated_garnish_tags_are_applied_without_llm(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    catalog = MenuCatalog(database)
    catalog.import_csv(MENU)
    tags = MenuTagCatalog(database)
    tags.seed(TAGS)
    overrides = ROOT / "data/menu_tag_overrides.json"

    assert tags.apply_overrides(overrides) == 29
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT m.id, t.code, link.reviewed, link.source
            FROM menu_items m
            JOIN menu_item_tags link ON link.menu_item_id = m.id
            JOIN menu_tags t ON t.id = link.tag_id
            WHERE m.id BETWEEN 1099 AND 1103
            ORDER BY m.id, t.code
            """
        ).fetchall()

    assert len(rows) == 29
    assert {row["reviewed"] for row in rows} == {1}
    assert {row["source"] for row in rows} == {"manual:catalog"}


def test_reviewed_links_survive_menu_refresh(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    catalog = MenuCatalog(database)
    catalog.import_csv(MENU)
    tags = MenuTagCatalog(database)
    tags.seed(TAGS)
    with database.connect() as connection:
        tag_id = connection.execute(
            "SELECT id FROM menu_tags WHERE code = 'mediterranean'"
        ).fetchone()[0]
        connection.execute(
            """
            INSERT INTO menu_item_tags(menu_item_id, tag_id, source, confidence, reviewed)
            VALUES (436, ?, 'manual', 1, 1)
            """,
            (tag_id,),
        )

    catalog.import_csv(MENU, force=True)
    overview = tags.overview()

    assert overview.tagged_items == 1
    mediterranean = next(
        tag
        for category in overview.categories
        for tag in category.tags
        if tag.code == "mediterranean"
    )
    assert mediterranean.item_count == 1
    assert mediterranean.reviewed_count == 1


def test_taxonomy_rejects_unknown_parent():
    with pytest.raises(ValidationError, match="неизвестный родитель"):
        MenuTagTaxonomy.model_validate({
            "version": 1,
            "categories": [{
                "code": "cuisine",
                "name": "Кухня",
                "tags": [{"code": "italian", "name": "Италия", "parent": "missing"}],
            }],
        })


def test_tagger_accepts_only_complete_known_tag_response_and_counts_cost(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    tagger = MenuTagger(database, SimpleNamespace(model="qwen3.6-35b-a3b"), TAGS)

    decisions = tagger._validate(TaggingResponse(items=[
        TaggingDecision(item_id=1, tags=["italian", "pasta"]),
        TaggingDecision(item_id=2, tags=["fish"]),
    ]), {1, 2})

    assert [decision.item_id for decision in decisions] == [1, 2]
    assert tagger._cost(prompt=1000, cached=200, completion=500) == Decimal("0.3200")
    alice = MenuTagger(
        Database(tmp_path / "alice.sqlite3"),
        SimpleNamespace(model="gpt://folder/aliceai-llm/latest"), TAGS,
    )
    assert alice._cost(prompt=1000, cached=0, completion=500) == Decimal("1.1000")
    with pytest.raises(ValueError, match="неизвестные теги"):
        tagger._validate(TaggingResponse(items=[
            TaggingDecision(item_id=1, tags=["not_a_tag"]),
            TaggingDecision(item_id=2, tags=["fish"]),
        ]), {1, 2})


def test_tagger_drops_unknown_tags_only_when_valid_tags_remain(tmp_path):
    tagger = MenuTagger(Database(tmp_path / "test.sqlite3"), SimpleNamespace(model="qwen"), TAGS)

    cleaned, dropped = tagger._drop_unknown_tags(TaggingResponse(items=[
        TaggingDecision(item_id=1, tags=["fish", "sauce"]),
    ]))

    assert cleaned.items[0].tags == ["fish"]
    assert dropped == ("sauce",)
    with pytest.raises(ValidationError):
        tagger._drop_unknown_tags(TaggingResponse(items=[
            TaggingDecision(item_id=1, tags=["sauce"]),
        ]))
