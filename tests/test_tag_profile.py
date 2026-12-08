"""Free text → tag vocabulary, and the hierarchy the planner reads dishes through."""

from pathlib import Path

import pytest

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.menu_tags import MenuTagCatalog, MenuTagTaxonomy
from catering_bot.tag_profile import MenuTagIndex, TagPreferenceParser

ROOT = Path(__file__).parents[1]
MENU = ROOT / "data/configProject_Sheet1.csv"
TAGS = ROOT / "data/menu_tags.json"


@pytest.fixture
def parser():
    return TagPreferenceParser(MenuTagTaxonomy.from_path(TAGS))


@pytest.mark.parametrize(("text", "preferred", "excluded"), [
    ("Средиземноморская кухня", ("mediterranean",), ()),
    ("Без свинины", (), ("pork",)),
    ("Не едят баранину", (), ("lamb",)),
    ("Аллергия на орехи", (), ("nuts",)),
    ("Побольше рыбных закусок, без свинины", ("fish",), ("pork",)),
    # One refusal, not a refusal followed by two wishes: an enumeration that names
    # nothing but tags continues the clause it grew out of.
    ("Без свинины, грибов и орехов", (), ("pork", "mushroom", "nuts")),
    # …but a segment that says something of its own starts a new, positive wish.
    ("Без свинины, побольше морепродуктов", ("seafood",), ("pork",)),
    ("Итальянский стиль, гриль, острое", ("italian", "grilled", "spicy"), ()),
    ("", (), ()),
])
def test_wishes_become_tags_with_the_polarity_the_sentence_gave_them(
    parser, text, preferred, excluded
):
    profile = parser.parse(text)

    assert set(profile.preferred) == set(preferred)
    assert set(profile.excluded) == set(excluded)


def test_the_narrower_reading_of_a_phrase_wins(parser):
    """«красная рыба» names the red fish, not every fish in the catalog."""
    profile = parser.parse("Красная рыба обязательно")

    assert profile.preferred == ("red_fish",)


def test_a_refusal_beats_a_wish_for_the_same_tag(parser):
    profile = parser.parse("Грибы любим. Но грибов не надо")

    assert profile.excluded == ("mushroom",)
    assert "mushroom" not in profile.preferred


def test_diet_and_allergen_wishes_never_become_a_silent_filter(parser):
    """Those tags are only ever entered from a technological card, never guessed.

    Matching them here would look like the estimate had been filtered by allergen, which
    is exactly the claim the catalog cannot support.
    """
    profile = parser.parse("Гости веганы, нужно без глютена и без лактозы")

    assert not profile.preferred
    assert not profile.excluded


def test_the_index_answers_a_general_wish_with_a_specific_dish(tmp_path):
    database = Database(tmp_path / "test.sqlite3")
    MenuCatalog(database).import_csv(MENU)
    MenuTagCatalog(database).seed(TAGS)
    with database.connect() as connection:
        tag_id = connection.execute(
            "SELECT id FROM menu_tags WHERE code = 'italian'"
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO menu_item_tags(menu_item_id, tag_id, source) VALUES (436, ?, 'test')",
            (tag_id,),
        )
    index = MenuTagIndex(database, TAGS)

    assert index.tags_for(436) == frozenset({"italian", "european"})
    assert index.tags_for(437) == frozenset()
    assert index.tagged_item_count == 1
    assert not index.is_empty


def test_the_index_sees_markup_added_after_it_was_first_read(tmp_path):
    """The planner is a singleton in the bot process; a tagging run must reach it."""
    database = Database(tmp_path / "test.sqlite3")
    MenuCatalog(database).import_csv(MENU)
    MenuTagCatalog(database).seed(TAGS)
    index = MenuTagIndex(database, TAGS)
    assert index.is_empty

    with database.connect() as connection:
        tag_id = connection.execute(
            "SELECT id FROM menu_tags WHERE code = 'russian'"
        ).fetchone()[0]
        connection.execute(
            "INSERT INTO menu_item_tags(menu_item_id, tag_id, source) VALUES (436, ?, 'test')",
            (tag_id,),
        )
    index.refresh()

    assert index.tags_for(436) == frozenset({"russian"})
