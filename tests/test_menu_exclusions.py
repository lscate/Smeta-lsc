from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from catering_bot.menu_exclusions import (
    DEFAULT_EXCLUSIONS_PATH,
    ExclusionGroup,
    MenuExclusions,
    load_exclusions,
)
from catering_bot.models import MenuItem


def item(**updates) -> MenuItem:
    data = dict(
        id=1,
        name="Блюдо",
        price=Decimal("100"),
        output=Decimal("100"),
        unit="гр",
        event="Фуршет",
        submenu1="Закуски",
        submenu2="Мясо",
        submenu3="",
        section="Холодные закуски",
    )
    data.update(updates)
    return MenuItem(**data)


def test_the_shipped_list_covers_the_agreed_rules():
    exclusions = load_exclusions()
    codes = {group.code for group in exclusions.groups}

    # sea_restaurant добавлен 2026-09-20 по ответам заказчика 1.4 и 1.6: блок морского
    # ресторана (#955–1010) в автоподбор не идёт, но остаётся доступен по запросу.
    assert codes == {
        "garnish", "vegetarian", "kazan_pilaf", "sea_urchin", "oysters", "corn",
        "sea_restaurant",
    }
    sea = next(group for group in exclusions.groups if group.code == "sea_restaurant")
    assert sea.mode == "on_request"
    garnish = next(group for group in exclusions.groups if group.code == "garnish")
    urchin = next(group for group in exclusions.groups if group.code == "sea_urchin")
    assert garnish.mode == "on_request"
    assert urchin.mode == "never"


def test_corn_is_never_automatically_selected():
    corn = next(group for group in load_exclusions().groups if group.code == "corn")
    assert corn.mode == "never"
    assert corn.blocks(item(id=623, name="Кукуруза на гриле с морской солью"))


def test_oysters_are_never_automatically_selected():
    oysters = next(group for group in load_exclusions().groups if group.code == "oysters")
    assert oysters.mode == "never"
    assert oysters.blocks(item(id=240, name='"ХАСЕНСКАЯ МИНИ" Японское море'))


def test_a_group_matches_by_every_catalog_column():
    group = ExclusionGroup(
        code="mixed",
        label="Смешанная",
        mode="never",
        item_ids=[7],
        submenus=["Гарниры"],
        proteins=["Веган"],
        sections=["Карвинг"],
        name_patterns=[r"морской еж"],
    )

    assert group.blocks(item(id=7))
    assert group.blocks(item(submenu1="Гарниры"))
    assert group.blocks(item(submenu2="Веган"))
    assert group.blocks(item(section="Карвинг"))
    # «ё» is normalized before the pattern runs, so the file needs one spelling only.
    assert group.blocks(item(name="Морской ёж 1шт"))
    assert not group.blocks(item())


def test_a_name_pattern_does_not_catch_a_similar_word():
    """«Демиглас с ежевикой» is not a sea urchin, and stem matching would say it is."""
    group = ExclusionGroup(
        code="urchin", label="Ёж", mode="never", name_patterns=[r"морск\w*\s+еж|еж\w*\s+морск"]
    )

    assert group.blocks(item(name="Тартар с морским ежом, лангустином"))
    assert not group.blocks(item(name="Демиглас с ежевикой"))
    assert not group.blocks(item(name="Морепродукты на гриле"))


def test_an_excepted_section_leaves_the_row_alone():
    group = ExclusionGroup(
        code="vegetarian",
        label="Вегетарианские",
        name_patterns=[r"\(veg\)"],
        except_sections=["Блюда в стол"],
        except_submenus=["Закуски в стол"],
        request_markers=["вегетариан"],
    )

    assert group.blocks(item(name="Овощная закуска (veg)", section="Салат"))
    assert not group.blocks(item(name="Овощная закуска (veg)", section="Блюда в стол"))
    assert not group.blocks(item(name="Овощная закуска (veg)", submenu1="Закуски в стол"))


def test_the_shipped_vegetarian_group_uses_only_the_name_marker():
    vegetarian = next(
        group for group in load_exclusions().groups if group.code == "vegetarian"
    )

    assert vegetarian.blocks(item(name="Блюдо (veg)", submenu2="Мясо"))
    assert not vegetarian.blocks(item(name="Блюдо без маркера", submenu2="Веган"))


def test_a_requested_group_returns_its_rows_even_when_another_group_blocks_them():
    """Every curated garnish is also «Веган»; asking for one has to deliver one."""
    exclusions = load_exclusions()
    garnish = next(group for group in exclusions.groups if group.code == "garnish")
    vegetarian = next(group for group in exclusions.groups if group.code == "vegetarian")
    potato = item(id=1099, name="Бейби-картофель", submenu1="Гарниры", submenu2="Веган",
                  section="Горячие блюда")

    assert exclusions.blocking(potato, (garnish, vegetarian)) is garnish
    assert exclusions.blocking(potato, (vegetarian,), (garnish,)) is None


def test_a_group_that_selects_nothing_is_rejected():
    with pytest.raises(ValidationError, match="ничего не отбирает"):
        ExclusionGroup(code="empty", label="Пустая", mode="never")


def test_an_opt_in_group_without_a_way_back_is_rejected():
    with pytest.raises(ValidationError, match="нечем запросить"):
        ExclusionGroup(code="stuck", label="Тупик", submenus=["Гарниры"])


def test_duplicate_codes_are_rejected():
    group = {"code": "garnish", "label": "Гарниры", "mode": "never", "submenus": ["Гарниры"]}
    with pytest.raises(ValidationError, match="уникальными"):
        MenuExclusions.model_validate({"version": 1, "groups": [group, group]})


def test_a_missing_file_is_an_error_rather_than_a_silent_empty_list(tmp_path: Path):
    """Planning without the list looks like a working estimate and breaks a rule."""
    with pytest.raises(FileNotFoundError):
        load_exclusions(tmp_path / "absent.json")


def test_the_default_path_is_the_shipped_file():
    assert DEFAULT_EXCLUSIONS_PATH.is_file()
