"""Free-text preferences ↔ controlled tag vocabulary, and the item→tags read model.

Two things live here, both deliberately deterministic and outside the LLM:

* `TagPreferenceParser` turns «средиземноморская кухня, без свинины» into a set of tags
  to prefer and a set to exclude. Arithmetic and menu composition stay in the planner;
  the model never decides what a wish means.
* `MenuTagIndex` reads `menu_item_tags` and expands the hierarchy, so a dish tagged
  «Итальянская» also answers a wish for «Европейская» without the planner knowing the
  shape of the tree.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from catering_bot import text_match
from catering_bot.db import Database
from catering_bot.menu_tags import DEFAULT_TAXONOMY_PATH, MenuTagTaxonomy

# A wish is negative when one of these opens the clause. «не» and «без» are the common
# forms; «аллергия»/«непереносимость» are the ones a manager writes instead of «без».
NEGATION_WORDS = frozenset({"без", "не", "нет", "кроме", "нельзя", "минус"})
NEGATION_PREFIXES = ("исключ", "убер", "убра", "удал", "аллерг", "непереносим", "запрещ")
# Words that may join an enumeration without ending the negation of the previous clause:
# «без свинины, грибов и орехов» is one refusal, not a refusal plus two wishes.
CONJUNCTIONS = frozenset({"и", "или", "а", "также", "ни", "еще", "ещё"})

# Categories whose exclusion is a matter of health rather than taste. The tags are
# produced by an LLM from a dish name, so the planner may use them to drop a dish but
# must never present the result as a checked composition.
SAFETY_CATEGORIES = frozenset({"protein", "ingredient"})


@dataclass(frozen=True)
class TagProfile:
    """What the client's own words ask for, expressed in tag codes.

    `preferred` is soft: it ranks dishes inside the price level the budget already
    chose. `excluded` is hard: a dish carrying one of these tags is dropped.
    """

    preferred: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()

    def __bool__(self) -> bool:
        return bool(self.preferred or self.excluded)


class TagPreferenceParser:
    """Stem-based matching between a wish and the taxonomy's own Russian synonyms."""

    def __init__(self, taxonomy: MenuTagTaxonomy):
        self.taxonomy = taxonomy
        self.names: dict[str, str] = {}
        self.category_of: dict[str, str] = {}
        # code -> list of phrases, each phrase a list of stems that must all be present.
        self.phrases: dict[str, list[list[str]]] = {}
        for category in taxonomy.categories:
            for tag in category.tags:
                self.names[tag.code] = tag.name
                self.category_of[tag.code] = category.code
                if category.sensitive:
                    # Diet and allergen tags are never assigned automatically, so a
                    # phrase matching them would silently do nothing. `planner` warns
                    # about those wishes instead of pretending to have filtered them.
                    continue
                phrases = [
                    stems for stems in
                    (text_match.terms(phrase) for phrase in tag.synonyms)
                    if stems
                ]
                if phrases:
                    self.phrases[tag.code] = phrases

    @staticmethod
    def _negated(words: list[str]) -> bool:
        return any(
            word in NEGATION_WORDS or word.startswith(NEGATION_PREFIXES) for word in words
        )

    def _match(self, stems: list[str]) -> list[tuple[str, frozenset[int]]]:
        """Tags named by this clause, each with the word positions that named it."""
        found: list[tuple[str, frozenset[int]]] = []
        for code, phrases in self.phrases.items():
            for phrase in phrases:
                positions: set[int] = set()
                for term in phrase:
                    hit = next(
                        (
                            index for index, stem in enumerate(stems)
                            if text_match.term_matches(term, stem)
                        ),
                        None,
                    )
                    if hit is None:
                        positions.clear()
                        break
                    positions.add(hit)
                if positions:
                    found.append((code, frozenset(positions)))
                    break
        # «красная рыба» names the red fish, not every fish: a tag recognized by a
        # subset of the same words is the more general reading and is dropped.
        return [
            (code, positions) for code, positions in found
            if not any(
                positions < other for other_code, other in found if other_code != code
            )
        ]

    def parse(self, text: str | None) -> TagProfile:
        preferred: dict[str, None] = {}
        excluded: dict[str, None] = {}
        previous_negative = False
        for segment in re.split(r"[,.;:!?\n()]+", text or ""):
            words = text_match.words(segment)
            if not words:
                continue
            stems = [text_match.stem(word) for word in words]
            matched = self._match(stems)
            negative = self._negated(words)
            if not matched:
                previous_negative = negative
                continue
            consumed = frozenset().union(*(positions for _, positions in matched))
            if not negative and previous_negative and all(
                index in consumed or word in CONJUNCTIONS
                for index, word in enumerate(words)
            ):
                negative = True
            target = excluded if negative else preferred
            for code, _ in matched:
                target[code] = None
            previous_negative = negative
        for code in excluded:
            preferred.pop(code, None)
        return TagProfile(tuple(preferred), tuple(excluded))

    def label(self, code: str) -> str:
        return self.names.get(code, code)

    def labels(self, codes: tuple[str, ...]) -> str:
        return ", ".join(self.label(code) for code in codes)

    def is_safety_tag(self, code: str) -> bool:
        return self.category_of.get(code, "") in SAFETY_CATEGORIES


class MenuTagIndex:
    """Item → tag codes, hierarchy expanded, cached until the link table changes."""

    def __init__(self, database: Database, taxonomy_path: Path | str = DEFAULT_TAXONOMY_PATH):
        self.database = database
        self.taxonomy_path = Path(taxonomy_path)
        self._parser: TagPreferenceParser | None = None
        self._stamp: tuple[int, str] | None = None
        self._by_item: dict[int, frozenset[str]] = {}
        self._parents: dict[str, str | None] = {}
        self._loaded = False

    @property
    def parser(self) -> TagPreferenceParser:
        if self._parser is None:
            self._parser = TagPreferenceParser(MenuTagTaxonomy.from_path(self.taxonomy_path))
        return self._parser

    def profile(self, text: str | None) -> TagProfile:
        return self.parser.parse(text)

    def refresh(self) -> None:
        """Reload when the markup changed. One cheap query per estimate, not per dish.

        The planner is a long-lived singleton in the bot process, so a tagging run or a
        manual review has to become visible without a restart.
        """
        with self.database.connect() as connection:
            stamp = connection.execute(
                "SELECT COUNT(*), COALESCE(MAX(updated_at), '') FROM menu_item_tags"
            ).fetchone()
            if self._loaded and tuple(stamp) == self._stamp:
                return
            parents = {
                row["code"]: row["parent_code"]
                for row in connection.execute(
                    """
                    SELECT t.code, parent.code AS parent_code
                    FROM menu_tags t LEFT JOIN menu_tags parent ON parent.id = t.parent_id
                    """
                ).fetchall()
            }
            links = connection.execute(
                """
                SELECT link.menu_item_id AS item_id, t.code AS code
                FROM menu_item_tags link JOIN menu_tags t ON t.id = link.tag_id
                WHERE t.is_active = 1
                """
            ).fetchall()
        by_item: dict[int, set[str]] = {}
        for row in links:
            codes = by_item.setdefault(row["item_id"], set())
            code: str | None = row["code"]
            seen: set[str] = set()
            while code and code not in seen:
                seen.add(code)
                codes.add(code)
                code = parents.get(code)
        self._by_item = {item_id: frozenset(codes) for item_id, codes in by_item.items()}
        self._parents = parents
        self._stamp = tuple(stamp)
        self._loaded = True

    def _ensure_loaded(self) -> None:
        if not self._loaded:
            self.refresh()

    def tags_for(self, item_id: int) -> frozenset[str]:
        self._ensure_loaded()
        return self._by_item.get(item_id, frozenset())

    def ancestors_of(self, codes: set[str]) -> frozenset[str]:
        """Broader readings of a wish, for when the catalog has no exact answer.

        Nothing in the menu is tagged «японская», but «Салат с тайской заправкой» is
        tagged «паназиатская». A guest asking for Japanese means Asian before they mean
        nothing, so the parent counts — at half the weight of the exact tag.
        """
        self._ensure_loaded()
        result: set[str] = set()
        for code in codes:
            parent = self._parents.get(code)
            seen: set[str] = set()
            while parent and parent not in seen:
                seen.add(parent)
                result.add(parent)
                parent = self._parents.get(parent)
        return frozenset(result - codes)

    @property
    def is_empty(self) -> bool:
        self._ensure_loaded()
        return not self._by_item

    @property
    def tagged_item_count(self) -> int:
        self._ensure_loaded()
        return len(self._by_item)
