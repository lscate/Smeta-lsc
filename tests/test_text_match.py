import pytest

from catering_bot import text_match


@pytest.mark.parametrize(("query", "name"), [
    ("рыба", "Рыбное ассорти"),
    ("рыбу", "Рыбный стол"),
    ("мясо", "Мясная нарезка"),
    ("сыр", "Ассорти сыров"),
    ("овощи", "Овощная нарезка"),
    ("фрукты", "Фруктовая тарелка"),
    ("лосось", "Брускетта с лососем"),
    ("цезарь", "Цезарь с креветками"),
    ("картофельный салат", "Картофельный немецкий салат"),
    ("креветки", "Креветка с лаймом"),
])
def test_russian_word_forms_find_the_dish(query, name):
    assert text_match.matches(name, text_match.terms(query))


@pytest.mark.parametrize(("query", "name"), [
    # The old four-character truncation matched all of these by accident.
    ("салат", "Сало с чесноком"),
    ("картофельный салат", "Канапе по-украински (сало, лук, картофель)"),
    ("рыба", "Рыжики маринованные"),
    ("сыр", "Сырники со сметаной"),
])
def test_similar_looking_but_different_words_do_not_match(query, name):
    assert not text_match.matches(name, text_match.terms(query))


def test_stopwords_and_prepositions_are_dropped():
    assert text_match.terms("Добавь рыбу ещё в стол") == ["рыб"]
    assert text_match.terms("что-нибудь другое") == []
    assert text_match.terms("замени картофельный салат на цезарь") == [
        "картофельн", "салат", "цезар"
    ]


def test_exact_name_outranks_a_longer_one_carrying_the_same_word():
    query = text_match.terms("цезарь")
    assert text_match.score("Цезарь", query) > text_match.score(
        "Цезарь с креветками, помидорами черри и крутонами", query
    )


def test_missing_term_scores_zero():
    assert text_match.score("Салат Цезарь", text_match.terms("цезарь с крабом")) == 0.0


def test_best_orders_candidates_and_drops_non_matches():
    names = {1: "Салат Цезарь с курицей", 2: "Борщ", 3: "Цезарь"}
    assert text_match.best(names, "цезарь") == [3, 1]
