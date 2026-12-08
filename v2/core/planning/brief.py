"""The brief — the only input of the planner (05-data-model.md, 1) — and step 0.

Nothing here is free text that influences the arithmetic: a constraint carries the
manager's words in `raw` for the trace, and the catalog variants in `search_variants`
for the matching. Client details (name, phone, venue) are not part of the brief; they
belong to the deal and never reach the calculation.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from v2.core.formats import EventFormat

ConstraintScope = Literal["dish", "group", "ingredient", "tag"]


class MenuConstraint(BaseModel):
    """One wish or one refusal. Each group is its own object (01-knowledge-base.md, 8.2)."""

    model_config = {"frozen": True}

    raw: str
    #: 2–5 catalog spellings. Empty means «match the raw words», which is what a manager
    #: typing into the debug form produces.
    search_variants: list[str] = Field(default_factory=list)
    scope: ConstraintScope = "ingredient"
    priority: Literal["normal", "more"] = "normal"
    minimum_positions: int | None = None

    @property
    def variants(self) -> list[str]:
        return [variant for variant in self.search_variants if variant.strip()] or [self.raw]


class Brief(BaseModel):
    """Structured request. Every field that the manager did not state is `None`, not a
    default: «не сказано» and «сказано нет» are different answers (needs_service)."""

    guests: int | None = None
    formats: list[EventFormat] = Field(default_factory=list)
    budget_total: Decimal | None = None
    budget_per_guest: Decimal | None = None
    #: Lower end of a «от … до …» budget; the cost band starts here instead of 90 %.
    budget_min_total: Decimal | None = None

    grams_per_guest: Decimal | None = None

    exclusions: list[MenuConstraint] = Field(default_factory=list)
    preferences: list[MenuConstraint] = Field(default_factory=list)
    #: «Салаты: 25» — the key is matched against slot titles.
    fixed_quantities: dict[str, Decimal] = Field(default_factory=dict)
    #: Group name → on/off. `False` is a client refusal and survives every rebuild.
    shared_plates: dict[str, bool] = Field(default_factory=dict)
    include_desserts: bool | None = None
    drink_requests: list[str] = Field(default_factory=list)
    animation_item_id: int | None = None

    needs_service: bool | None = None
    needs_cooks: bool | None = None
    needs_tableware: bool | None = None
    commission_percent: Decimal | None = None
    logistics_total: Decimal | None = None
    city: str | None = None

    seed: int | None = None

    @field_validator("formats")
    @classmethod
    def _unique_formats(cls, value: list[EventFormat]) -> list[EventFormat]:
        # «Фуршет, фуршет» is one stage; the order of the stages is the manager's.
        return list(dict.fromkeys(value))


class BriefIncomplete(ValueError):
    """Not a calculation error: the brief is unfinished (04-planning-pipeline.md, шаг 0)."""

    def __init__(self, missing: list[str]) -> None:
        self.missing = missing
        super().__init__("Бриф неполный: " + ", ".join(missing))


class NormalizedBrief(BaseModel):
    """The brief after step 0: both budget forms known, seed fixed, duplicates merged."""

    model_config = {"frozen": True}

    brief: Brief
    guests: int
    formats: list[EventFormat]
    budget_total: Decimal
    budget_per_guest: Decimal
    city: str
    seed: int


def missing_fields(brief: Brief, default_city: str | None = None) -> list[str]:
    missing: list[str] = []
    if not brief.guests or brief.guests <= 0:
        missing.append("guests")
    if not brief.formats:
        missing.append("formats")
    if not brief.budget_total and not brief.budget_per_guest:
        missing.append("budget")
    if not (brief.city or "").strip() and not (default_city or "").strip():
        missing.append("city")
    return missing


def brief_seed(brief: Brief) -> int:
    """A seed derived from the brief itself: the same brief always gives the same menu.

    Telegram and the «пересобрать» button pass a new seed explicitly (шаг 0).
    """
    payload = brief.model_dump(mode="json", exclude={"seed"})
    digest = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode())
    return int.from_bytes(digest.digest()[:4], "big")


def _merge(constraints: list[MenuConstraint]) -> list[MenuConstraint]:
    """Drop exact duplicates, keep the first spelling and the order."""
    seen: set[tuple] = set()
    result: list[MenuConstraint] = []
    for constraint in constraints:
        key = (
            constraint.raw.casefold().strip(),
            tuple(variant.casefold() for variant in constraint.variants),
            constraint.scope,
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(constraint)
    return result


def normalize_brief(brief: Brief, seed: int | None = None,
                    default_city: str | None = None) -> NormalizedBrief:
    """`default_city` — норма `logistics.default_city`: город, если в брифе не назван."""
    missing = missing_fields(brief, default_city)
    if missing:
        raise BriefIncomplete(missing)
    guests = int(brief.guests or 0)
    if brief.budget_total:
        total = Decimal(brief.budget_total)
        per_guest = total / guests
    else:
        per_guest = Decimal(brief.budget_per_guest or 0)
        total = per_guest * guests
    city = (brief.city or "").strip() or (default_city or "").strip()
    cleaned = brief.model_copy(
        update={
            "exclusions": _merge(brief.exclusions),
            "preferences": _merge(brief.preferences),
            "city": city,
        }
    )
    chosen = seed if seed is not None else brief.seed
    return NormalizedBrief(
        brief=cleaned,
        guests=guests,
        formats=list(brief.formats),
        budget_total=total,
        budget_per_guest=per_guest,
        city=city,
        seed=chosen if chosen is not None else brief_seed(brief),
    )
