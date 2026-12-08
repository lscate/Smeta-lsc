"""Does a wish or a refusal concern this dish, this slot, this group?

One module, because three steps ask the same question: the skeleton (does «без горячего»
remove a slot?), the filling (is this row refused?) and инвариант I3 (did a refused row
slip through?). Three copies of «is it refused» would drift apart the way the three copies
of `auto_selectable` did in stage 1.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from v2.core import text_match
from v2.core.catalog.exclusions import ExclusionGroup, MenuExclusions
from v2.core.catalog.models import MenuItem, normalize
from v2.core.planning.brief import Brief, MenuConstraint

#: Слова, которые клиент считает одним и тем же. Пока группа одна: «панкейки тоже
#: считаем блинами» (ответ заказчика 1.5 от 2026-09-19). Стеммер сам доводит «блин» до
#: «блинчика» и «блинного ролла», но до «панкейка» ему не дойти — это разные корни, и
#: связать их может только словарь. Группа симметрична: запрет на панкейки убирает и
#: блины.
SYNONYM_GROUPS: tuple[tuple[str, ...], ...] = (("блин", "панкейк", "pancake"),)


def expand_synonyms(variants: list[str]) -> list[str]:
    """Варианты написания плюс их синонимы — по одному варианту на каждую замену."""
    result = list(variants)
    for variant in variants:
        stems = text_match.terms(variant)
        for group in SYNONYM_GROUPS:
            for word in group:
                if word not in stems:
                    continue
                result.extend(
                    " ".join(other if stem == word else stem for stem in stems)
                    for other in group
                    if other != word
                )
    return list(dict.fromkeys(result))


def item_haystack(item: MenuItem, constraint: MenuConstraint) -> str:
    """A named dish is matched by its name; everything else also by its catalog group."""
    if constraint.scope == "dish":
        return item.name
    return f"{item.name} {item.submenu1} {item.submenu2}"


def constraint_terms(constraint: MenuConstraint) -> list[list[str]]:
    return [
        terms
        for variant in expand_synonyms(constraint.variants)
        if (terms := text_match.terms(variant))
    ]


def matches_item(item: MenuItem, constraint: MenuConstraint) -> str | None:
    """The variant that matched, or `None`. Any variant is enough; all its words must be."""
    haystack = item_haystack(item, constraint)
    for variant in expand_synonyms(constraint.variants):
        terms = text_match.terms(variant)
        if terms and text_match.matches(haystack, terms):
            return variant
    return None


def matches_title(title: str, constraint: MenuConstraint) -> bool:
    """«без горячего» against the slot «Горячие блюда». A named dish never removes a slot."""
    if constraint.scope == "dish":
        return False
    return any(text_match.matches(title, terms) for terms in constraint_terms(constraint))


@dataclass(frozen=True, slots=True)
class Refusal:
    """Why a row is out: the brief's own refusal or the stop list."""

    source: str
    detail: str


class BriefMatcher:
    """The brief's refusals and requests, compiled once per plan."""

    def __init__(self, brief: Brief, exclusions: MenuExclusions | None) -> None:
        self.brief = brief
        self.exclusions = exclusions
        texts = [
            normalize(text)
            for constraint in brief.preferences
            for text in [constraint.raw, *constraint.variants]
        ]
        self._wish_text = " | ".join(texts)
        self.requested_groups: tuple[ExclusionGroup, ...] = tuple(
            group
            for group in (exclusions.on_request if exclusions else ())
            if group.request_markers and re.search(group.request_pattern, self._wish_text)
        )

    @property
    def requested_codes(self) -> set[str]:
        return {group.code for group in self.requested_groups}

    def refusal(self, item: MenuItem, allowed_on_request: set[str] | None = None) -> Refusal | None:
        """Hard refusal first — the brief's, then the on-request groups nobody asked for.

        `never` groups and a manager's manual «выключить» never reach this point: the pool
        is built from auto-selectable rows only.
        """
        for constraint in self.brief.exclusions:
            variant = matches_item(item, constraint)
            if variant:
                return Refusal("exclusion", f"«{constraint.raw}» ({variant})")
        if self.exclusions is not None:
            groups = set(item.on_request_groups)
            # Asking for one on-request group (or a template explicitly enabling it)
            # wins over another marker on the same row: an explicitly admitted garnish
            # must not disappear merely because it is vegetarian too.
            if groups & (self.requested_codes | (allowed_on_request or set())):
                return None
            waiting = groups
            if waiting:
                group = self.exclusions.by_code(sorted(waiting)[0])
                label = group.label if group else sorted(waiting)[0]
                return Refusal("on_request", f"«{label}» — только по запросу")
        return None

    def excluded_by_brief(self, item: MenuItem) -> MenuConstraint | None:
        """Инвариант I3 — the brief's refusals only; the stop list is the catalog's."""
        return next(
            (constraint for constraint in self.brief.exclusions if matches_item(item, constraint)),
            None,
        )
