"""DTOs of `/api/rules` (06-api.md, «Правила»).

The same rule as the catalog DTOs: numbers that are money, weight or a share leave as
**strings**, because the browser would turn `0.45` back into a float and the editor would
save the drift back into the database.

`rules` and `template` travel as the plain `model_dump(mode="json")` of the domain models
rather than as a second hand-written shape: the editor round-trips whatever it was given,
and a field added to `RuleSet` reaches the page without a change here.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class FindingOut(BaseModel):
    """A validation finding: a code with a payload, never a formatted string."""

    code: str
    severity: str
    message: str
    slot: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


class ValidationOut(BaseModel):
    ok: bool
    weight_share_total: str
    findings: list[FindingOut] = Field(default_factory=list)


class VersionOut(BaseModel):
    version: str
    created_at: str
    author: str
    note: str


class RuleFieldOut(BaseModel):
    """One norm as the «Нормы и тарифы» tab renders it."""

    name: str
    description: str
    unit: str = ""
    #: What v1 used, for the comparison column. `None` — the norm is new in v2.
    v1: str | None = None


class RuleGroupOut(BaseModel):
    key: str
    title: str
    fields: list[RuleFieldOut] = Field(default_factory=list)


class RulesOut(BaseModel):
    version: str | None
    created_at: str | None = None
    author: str = ""
    note: str = ""
    rules: dict[str, Any]
    yaml: str
    groups: list[RuleGroupOut] = Field(default_factory=list)
    validation: ValidationOut


class SlotPoolOut(BaseModel):
    """How many catalog rows the slot's filters really select, and their ₽/г."""

    slot: str
    size: int
    min: str | None = None
    median: str | None = None
    max: str | None = None


class TemplateOut(BaseModel):
    version: str | None
    format: str
    title: str
    template: dict[str, Any]
    yaml: str
    validation: ValidationOut
    pools: list[SlotPoolOut] = Field(default_factory=list)


class TemplateSummaryOut(BaseModel):
    format: str
    title: str
    slots: int
    weight_share_total: str
    default_grams_per_guest: str
    ok: bool


class TemplatesOut(BaseModel):
    version: str | None
    templates: list[TemplateSummaryOut]


class SaveMeta(BaseModel):
    author: str = ""
    note: str = ""


class RulesIn(SaveMeta):
    """Either the structured payload or the YAML the editor was showing — not both."""

    rules: dict[str, Any] | None = None
    yaml: str | None = None


class TemplateIn(SaveMeta):
    template: dict[str, Any] | None = None
    yaml: str | None = None


class SaveOut(BaseModel):
    version: str
    #: `false` when the payload matched what was stored: no version is invented.
    created: bool
    changed: list[str]
