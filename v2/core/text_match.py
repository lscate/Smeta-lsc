"""Russian-aware fuzzy matching between free text and catalog dish names.

Ported from v1 (`catering_bot/text_match.py`), which it has since outgrown in one respect:
the fleeting vowel of diminutives (see `_FLEETING`). v1 patched that with a hard-coded
«шашлыч» check inside the planner; here it is the stemmer's job, so every wish and every
refusal gets it. Covered by `tests/v2/test_text_match.py`.

Words are normalized and lightly stemmed, then compared by stem prefix, so «рыба»,
«рыбу», «рыбное» and «рыбный» collapse to one another without per-word special cases in
the callers.
"""

from __future__ import annotations

import re
from functools import lru_cache

MIN_STEM = 3

# Ordered longest-first so that «ого» wins over «о» for the same word.
_SUFFIXES = (
    "ами", "ями", "ого", "его", "ому", "ему", "ыми", "ими",
    "ая", "яя", "ое", "ее", "ые", "ие", "ых", "их", "ей", "ой", "ый", "ий",
    "ом", "ем", "ов", "ев", "ах", "ях", "ью", "ья", "ье", "ам", "ям",
    "ы", "и", "а", "я", "о", "е", "у", "ю", "й", "ь",
)

# Noun -> adjective endings, the only gap allowed between two stems of one root, plus the
# diminutive «чик»: «без блинов» has to reach «Блинчик песто с икрой из феты».
_DERIVATIONAL = frozenset({
    "н", "ьн", "нн", "ов", "ев", "ск", "ьск", "чн", "ян", "ан", "ин", "енн", "чик", "т",
})

# Diminutives lose their vowel in every other form: шашлычок → шашлычки, пирожок →
# пирожки, кусочек → кусочка. Without collapsing it «шашлычки» never finds «Мини-шашлычок»,
# which is how a wish for skewers produced a menu without a single one. Limited to the
# diminutive consonants so that «чеснок» / «чеснока» keep matching each other.
_FLEETING = re.compile(r"([чжш])[ое]к$")

# Words that carry no selection meaning inside a request.
_STOPWORDS = frozenset({
    "еще", "добавь", "добавить", "убери", "убрать", "удали", "удалить",
    "замени", "заменить", "замените", "поменяй", "поменять", "поменяйте",
    "исключи", "исключить", "стол", "мне", "нам", "пожалуйста", "блюдо", "блюда",
    "что", "нибудь", "другое", "другой", "другим", "какое", "какой", "любое",
    "любой", "вариант", "усмотрение", "ваше", "штук", "штуки", "порций", "порции",
    "для", "или", "как", "так", "это", "вот", "там", "тут", "они", "оно",
})


def normalize(text: str) -> str:
    return " ".join(text.casefold().replace("ё", "е").split())


def words(text: str) -> list[str]:
    return re.findall(r"[а-яa-z0-9]+", normalize(text))


@lru_cache(maxsize=65536)
def stem(word: str) -> str:
    if len(word) >= 6 and _FLEETING.search(word):
        return _FLEETING.sub(r"\1к", word)
    for suffix in _SUFFIXES:
        if word.endswith(suffix) and len(word) - len(suffix) >= MIN_STEM:
            return word[: -len(suffix)]
    return word


def terms(text: str, *, keep_stopwords: bool = False) -> list[str]:
    """Meaningful stems of a phrase, in order, without duplicates."""
    return list(_terms(text, keep_stopwords))


@lru_cache(maxsize=16384)
def _terms(text: str, keep_stopwords: bool) -> tuple[str, ...]:
    # Cached: the planner ranks the same catalog names thousands of times per plan.
    result: list[str] = []
    for word in words(text):
        if not keep_stopwords and word in _STOPWORDS:
            continue
        value = stem(word)
        # Prepositions and particles stem to something too short to match anything.
        if len(value) >= MIN_STEM and value not in result:
            result.append(value)
    return tuple(result)


def term_matches(term: str, candidate_stem: str) -> bool:
    """Two stems match when they are equal or differ by one derivational suffix.

    Plain prefix matching is too loose here: it makes «сало» match «салат». Only the
    suffixes that actually build an adjective from a noun are allowed, which keeps
    «рыб»→«рыбн» and «фрукт»→«фруктов» while rejecting «сал»→«салат».
    """
    if term == candidate_stem:
        return True
    shorter, longer = sorted((term, candidate_stem), key=len)
    if len(shorter) < MIN_STEM or not longer.startswith(shorter):
        return False
    return longer[len(shorter):] in _DERIVATIONAL


@lru_cache(maxsize=16384)
def _name_stems(name: str) -> tuple[str, ...]:
    return tuple(stem(word) for word in words(name))


def matches(name: str, query_terms: list[str]) -> bool:
    """True when every query term is present in the name."""
    if not query_terms:
        return False
    candidates = _name_stems(name)
    return all(
        any(term_matches(term, candidate) for candidate in candidates)
        for term in query_terms
    )


def score(name: str, query_terms: list[str]) -> float:
    """How well a name answers the query: 0.0 when a term is missing.

    An exact stem is worth more than a prefix, and a short name carrying the terms is
    worth more than a long one, so «Цезарь» outranks «Салат Цезарь с креветками гриль».
    """
    if not query_terms:
        return 0.0
    candidates = _name_stems(name)
    if not candidates:
        return 0.0
    total = 0.0
    for term in query_terms:
        best = 0.0
        for candidate in candidates:
            if candidate == term:
                best = max(best, 1.0)
            elif term_matches(term, candidate):
                best = max(best, 0.85)
        if best == 0.0:
            return 0.0
        total += best
    return total / len(query_terms) + 1.0 / (1.0 + len(candidates))


def search_terms(text: str) -> list[str]:
    """Stems suitable for a SQL LIKE '%stem%' catalog lookup."""
    return terms(text)


def best(names: dict[int, str], query: str) -> list[int]:
    """Ids of the names answering the query, best first."""
    query_terms = terms(query)
    scored = [
        (score(name, query_terms), key) for key, name in names.items()
    ]
    return [key for value, key in sorted(scored, key=lambda pair: -pair[0]) if value > 0]
