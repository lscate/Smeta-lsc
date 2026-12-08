"""The v2 copy of the matcher: v1's cases still hold, plus the diminutives v1 patched by hand."""

import pytest

from v2.core import text_match


@pytest.mark.parametrize(("query", "name"), [
    ("рыба", "Рыбное ассорти"),
    ("мясо", "Мясная нарезка"),
    ("лосось", "Брускетта с лососем"),
    ("креветки", "Креветка с лаймом"),
    ("чеснок", "Курица с чесноком"),
    # The fleeting vowel of a diminutive: a wish for «шашлычки» used to find no skewer.
    ("шашлычки", "Мини-шашлычок куриный, маринованный в соусе Песто"),
    ("шашлычок", "Шашлычки из курицы"),
    ("пирожки", "Пирожок с капустой и яйцом (круглый)"),
    ("кусочки", "Кусочек торта"),
    # «без блинов» has to reach the diminutive too.
    ("блины", "Блинчик песто с икрой из феты"),
])
def test_word_forms_find_the_dish(query, name):
    assert text_match.matches(name, text_match.terms(query))


@pytest.mark.parametrize(("query", "name"), [
    ("салат", "Сало с чесноком"),
    ("рыба", "Рыжики маринованные"),
    ("сыр", "Сырники со сметаной"),
    ("шашлычки", "Шашлык из баранины на мангале"),
])
def test_similar_looking_but_different_words_do_not_match(query, name):
    assert not text_match.matches(name, text_match.terms(query))
