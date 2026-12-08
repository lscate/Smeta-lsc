"""Catalog groups the automatic composition is not allowed to propose by itself.

Ported from v1 `catering_bot/menu_exclusions.py`. Two things changed and nothing else:
the module no longer imports the v1 `MenuItem` (it matches against a small protocol, so
`core/catalog` does not depend on the frozen version), and the result of applying the
list is now *stored on the row* at import time as `auto_selectable` plus a reason,
instead of being recomputed inside the planner on every call.

Three different reasons share one list on purpose. A garnish and a vegetarian dish are
ordinary catalog rows the owner wants a *manager* to decide on; a sea urchin is a row
that must not reach a draft at all.

The list itself is data (`data/menu_exclusions.json`, shared with v1) so the owner can
extend it without a release; the matching rules stay here and under test.

An exclusion removes a row from the *automatic* selection only. The menu editor, an
explicit category quantity and a manager's manual addition still reach the whole
catalog — «гарниры ставит только менеджер» is exactly that rule and not a hard block.

One row may belong to several groups, and a requested group returns its own rows in
full: a garnish can also carry the `(veg)` marker, so under a plain «any active group
wins» rule asking for a garnish could silently produce nothing.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field, PrivateAttr, model_validator

CODE_PATTERN = r"^[a-z][a-z0-9_]*$"

DEFAULT_EXCLUSIONS_PATH = (
    Path(__file__).resolve().parents[3] / "data" / "menu_exclusions.json"
)


class Excludable(Protocol):
    """The four catalog columns the stop list matches on."""

    id: int
    name: str
    submenu1: str
    submenu2: str
    section: str


def normalize(value: str) -> str:
    return " ".join(value.casefold().replace("ё", "е").split())


class ExclusionGroup(BaseModel):
    """One named group of catalog rows plus the words that unlock it again.

    Matching is a union: a row belongs to the group when any of the criteria answers.
    `item_ids` names single rows, the three column criteria name whole catalog groups,
    and `name_patterns` is the escape hatch for a group the columns do not express.
    """

    code: str = Field(pattern=CODE_PATTERN)
    label: str = Field(min_length=1)
    reason: str = ""
    # `on_request` is opt-in: a manager wish brings the group back. `never` is the
    # planner's own blocklist — only a manual addition can still place such a row.
    mode: Literal["on_request", "never"] = "on_request"
    item_ids: list[int] = Field(default_factory=list)
    # `Submenu-1` of the CSV, e.g. «Гарниры».
    submenus: list[str] = Field(default_factory=list)
    # `Submenu-2` of the CSV, the protein column, e.g. «Веган».
    proteins: list[str] = Field(default_factory=list)
    # `Sign` of the CSV — the estimate section, e.g. «Карвинг».
    sections: list[str] = Field(default_factory=list)
    # Regular expressions over the normalized dish name; «ё» is already «е» there.
    name_patterns: list[str] = Field(default_factory=list)
    # Estimate sections the group never reaches. The banquet cold table is a standard
    # part of the offer, not an opt-in vegetarian menu.
    except_sections: list[str] = Field(default_factory=list)
    # Exact catalog rows exempt from a broad group.  «Фрукты на шпажке» is marked
    # `(veg)` by the source CSV, but is a standard fruit course rather than a client
    # request for a vegetarian menu.
    except_item_ids: list[int] = Field(default_factory=list)
    # `Submenu-1` groups which the exclusion never reaches. The banquet cold table
    # calls this group «Закуски в стол», while its estimate section is «Блюда в стол».
    except_submenus: list[str] = Field(default_factory=list)
    # Words in a manager's wish that turn the group back on. Ignored when `never`.
    request_markers: list[str] = Field(default_factory=list)
    # Tag codes whose refusal implies this group: «без мяса» asks for the vegetarian
    # rows even though the manager never typed the word «вегетарианское».
    request_when_tags_excluded: list[str] = Field(default_factory=list)

    _item_ids: frozenset[int] = PrivateAttr(default=frozenset())
    _submenus: frozenset[str] = PrivateAttr(default=frozenset())
    _proteins: frozenset[str] = PrivateAttr(default=frozenset())
    _sections: frozenset[str] = PrivateAttr(default=frozenset())
    _except_sections: frozenset[str] = PrivateAttr(default=frozenset())
    _except_item_ids: frozenset[int] = PrivateAttr(default=frozenset())
    _except_submenus: frozenset[str] = PrivateAttr(default=frozenset())
    _patterns: tuple[re.Pattern[str], ...] = PrivateAttr(default=())

    @model_validator(mode="after")
    def validate_group(self) -> ExclusionGroup:
        if not any(
            (self.item_ids, self.submenus, self.proteins, self.sections, self.name_patterns)
        ):
            raise ValueError(
                f"Группа исключений {self.code!r} ничего не отбирает: нужен хотя бы один "
                "критерий (item_ids, submenus, proteins, sections, name_patterns)"
            )
        if self.mode == "on_request" and not (
            self.request_markers or self.request_when_tags_excluded
        ):
            raise ValueError(
                f"Группа {self.code!r} помечена on_request, но её нечем запросить: "
                "задайте request_markers или request_when_tags_excluded"
            )
        return self

    def model_post_init(self, __context: Any) -> None:
        self._item_ids = frozenset(self.item_ids)
        self._submenus = frozenset(normalize(value) for value in self.submenus)
        self._proteins = frozenset(normalize(value) for value in self.proteins)
        self._sections = frozenset(normalize(value) for value in self.sections)
        self._except_sections = frozenset(normalize(value) for value in self.except_sections)
        self._except_item_ids = frozenset(self.except_item_ids)
        self._except_submenus = frozenset(normalize(value) for value in self.except_submenus)
        self._patterns = tuple(re.compile(pattern) for pattern in self.name_patterns)

    @property
    def request_pattern(self) -> str:
        """Alternation the planner feeds to its own «is this refused?» reader."""
        return "|".join(rf"{re.escape(marker)}\w*" for marker in self.request_markers)

    def blocks(self, item: Excludable) -> bool:
        if (
            item.id in self._except_item_ids
            or normalize(item.section) in self._except_sections
            or normalize(item.submenu1) in self._except_submenus
        ):
            return False
        return (
            item.id in self._item_ids
            or normalize(item.submenu1) in self._submenus
            or normalize(item.submenu2) in self._proteins
            or normalize(item.section) in self._sections
            or any(pattern.search(normalize(item.name)) for pattern in self._patterns)
        )


class MenuExclusions(BaseModel):
    version: int = Field(ge=1)
    groups: list[ExclusionGroup] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_codes(self) -> MenuExclusions:
        codes = [group.code for group in self.groups]
        if len(codes) != len(set(codes)):
            raise ValueError("Коды групп исключений должны быть уникальными")
        return self

    @classmethod
    def from_path(cls, path: Path | str) -> MenuExclusions:
        return cls.model_validate_json(Path(path).read_text(encoding="utf-8"))

    def by_code(self, code: str) -> ExclusionGroup | None:
        return next((group for group in self.groups if group.code == code), None)

    @property
    def never(self) -> tuple[ExclusionGroup, ...]:
        return tuple(group for group in self.groups if group.mode == "never")

    @property
    def on_request(self) -> tuple[ExclusionGroup, ...]:
        return tuple(group for group in self.groups if group.mode == "on_request")

    def blocking(
        self,
        item: Excludable,
        active: tuple[ExclusionGroup, ...],
        requested: tuple[ExclusionGroup, ...] = (),
    ) -> ExclusionGroup | None:
        """The active group that keeps this row out, or None when it may be selected.

        A group the manager asked for wins over every active one: a garnish can also
        have the `(veg)` marker, and a request for a garnish has to deliver a garnish.
        """
        if any(group.blocks(item) for group in requested):
            return None
        return next((group for group in active if group.blocks(item)), None)

    def catalog_state(self, item: Excludable) -> CatalogExclusionState:
        """What the stop list says about a row outside of any particular brief.

        This is what the catalog stores and the catalog page shows: a hard block with a
        reason, and separately the groups that merely wait for a request. A brief still
        goes through `blocking()`, which knows what was asked for.
        """
        hard = next((group for group in self.never if group.blocks(item)), None)
        pending = [group.code for group in self.on_request if group.blocks(item)]
        return CatalogExclusionState(
            blocked_by=hard.code if hard else None,
            block_reason=(hard.reason or hard.label) if hard else None,
            on_request_groups=pending,
        )


class CatalogExclusionState(BaseModel):
    model_config = {"frozen": True}

    blocked_by: str | None = None
    block_reason: str | None = None
    on_request_groups: list[str] = Field(default_factory=list)


MANUAL_BLOCK_CODE = "manual"
MANUAL_BLOCK_REASON = "Выключено вручную менеджером"


class AutoSelectState(BaseModel):
    """The three stored fields that decide whether the selection may take a row.

    Computed in exactly one place. In v1 the same question was answered by three copies
    of the rule that drifted apart; here the importer, the stop-list refresh and the
    manager's toggle all call this function and cannot disagree.
    """

    model_config = {"frozen": True}

    auto_selectable: bool
    auto_block_code: str | None
    auto_block_reason: str | None


def resolve_auto_state(
    state: CatalogExclusionState, manual: bool | None, reason: str | None = None
) -> AutoSelectState:
    """`manual` is the manager's decision; `None` means «follow the stop list»."""
    if manual is False:
        return AutoSelectState(
            auto_selectable=False,
            auto_block_code=MANUAL_BLOCK_CODE,
            auto_block_reason=reason or MANUAL_BLOCK_REASON,
        )
    if manual is True:
        # An explicit «yes» overrides the stop list; that it was a person and not the
        # data is still visible through `manual_auto_selectable`.
        return AutoSelectState(auto_selectable=True, auto_block_code=None, auto_block_reason=None)
    return AutoSelectState(
        auto_selectable=state.blocked_by is None,
        auto_block_code=state.blocked_by,
        auto_block_reason=state.block_reason,
    )


@lru_cache(maxsize=4)
def load_exclusions(path: Path | str = DEFAULT_EXCLUSIONS_PATH) -> MenuExclusions:
    """Read and cache the list. A missing file is an error, not an empty list.

    Silently planning without the exclusions would look like a working estimate while
    quietly breaking a business rule, which is the one failure mode nobody notices.
    """
    return MenuExclusions.from_path(path)
