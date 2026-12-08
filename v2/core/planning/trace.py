"""Diagnostics and the trace: what the planner decided, and why, as data.

Neither carries prose that a caller would have to parse. A diagnostic is a code plus the
numbers to put into a sentence; the sentence is written at the boundary (UI, Telegram,
PDF). v1 filtered its warnings with `startswith("Расчёт превышает")` — that is exactly
what a code makes impossible (04-planning-pipeline.md, «Предупреждения и диагнозы»).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

Stage = Literal[
    "normalize",
    "skeleton",
    "reserve",
    "target",
    "feasibility",
    "allocate",
    "fill",
    "reconcile",
    "invariants",
]
Severity = Literal["info", "warning", "blocker"]

#: Rejections kept per step. The pool of a buffet slot is two hundred rows; the trace
#: keeps the count of all of them and the reasons of the first ones, which is what a
#: person reading «почему не это блюдо» actually scrolls through.
REJECTED_LIMIT = 40


class DiagnosticCode(StrEnum):
    BUDGET_OVER = "BUDGET_OVER"
    BUDGET_UNDER = "BUDGET_UNDER"
    WEIGHT_OVER = "WEIGHT_OVER"
    WEIGHT_UNDER = "WEIGHT_UNDER"
    INFEASIBLE_BRIEF = "INFEASIBLE_BRIEF"
    FOOD_BUDGET_EXHAUSTED = "FOOD_BUDGET_EXHAUSTED"
    FEASIBILITY_LEAN = "FEASIBILITY_LEAN"
    FEASIBILITY_PREMIUM = "FEASIBILITY_PREMIUM"
    FEASIBILITY_EXCESS = "FEASIBILITY_EXCESS"
    SLOT_EMPTY = "SLOT_EMPTY"
    SLOT_THIN = "SLOT_THIN"
    SLOT_CONFLICT = "SLOT_CONFLICT"
    SLOT_BAND_RELAXED = "SLOT_BAND_RELAXED"
    SLOT_REMOVED = "SLOT_REMOVED"
    #: Правило «сумма порций категории = гости» не даёт набрать заявленную граммовку:
    #: вес теперь выбирается выходом блюда, а не количеством порций (ответ 1.12).
    PORTION_RULE_WEIGHT_LIMIT = "PORTION_RULE_WEIGHT_LIMIT"
    #: То же по деньгам: бюджет больше, чем этот состав способен стоить.
    PORTION_RULE_BUDGET_LIMIT = "PORTION_RULE_BUDGET_LIMIT"
    #: В смете блюдо «с выездом повара», а повара в ней нет: клиент попросил блюдо, и
    #: отказывать ему автоподбор не должен, но смену повара кто-то обязан посчитать.
    COOK_ITEM_WITHOUT_COOK = "COOK_ITEM_WITHOUT_COOK"
    EXCLUSION_EMPTIED_GROUP = "EXCLUSION_EMPTIED_GROUP"
    SHARED_PLATE_MISSING = "SHARED_PLATE_MISSING"
    DRINK_NOT_FOUND = "DRINK_NOT_FOUND"
    ANIMATION_NOT_FOUND = "ANIMATION_NOT_FOUND"
    FIXED_QUANTITY_UNMATCHED = "FIXED_QUANTITY_UNMATCHED"
    RECONCILE_EXHAUSTED = "RECONCILE_EXHAUSTED"
    UNVERIFIED_TAGS = "UNVERIFIED_TAGS"
    DRAFT_REQUIRES_MANAGER = "DRAFT_REQUIRES_MANAGER"
    TAXI_AFTER_MIDNIGHT = "TAXI_AFTER_MIDNIGHT"


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: DiagnosticCode
    severity: Severity
    slot: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class TraceStep:
    stage: Stage
    action: str
    slot: str | None = None
    inputs: dict[str, Any] = field(default_factory=dict)
    outputs: dict[str, Any] = field(default_factory=dict)
    rejected: list[dict[str, Any]] = field(default_factory=list)
    #: Arithmetic spelled out, e.g. «qty = 5250 г / 2 вида / 200 г = 13 → clamp(15)».
    math: str = ""
    #: Catalog ids this step touched — the «почему эта строка здесь» index.
    items: list[int] = field(default_factory=list)


@dataclass(slots=True)
class Trace:
    steps: list[TraceStep] = field(default_factory=list)
    diagnostics: list[Diagnostic] = field(default_factory=list)

    def add(self, stage: Stage, action: str, **fields: Any) -> TraceStep:
        rejected = fields.pop("rejected", [])
        step = TraceStep(stage=stage, action=action, **fields)
        step.rejected = rejected[:REJECTED_LIMIT]
        if len(rejected) > REJECTED_LIMIT:
            step.inputs = {**step.inputs, "rejected_total": len(rejected)}
        self.steps.append(step)
        return step

    def diagnose(
        self, code: DiagnosticCode, severity: Severity, slot: str | None = None, **payload: Any
    ) -> Diagnostic:
        diagnostic = Diagnostic(code=code, severity=severity, slot=slot, payload=payload)
        self.diagnostics.append(diagnostic)
        return diagnostic

    def has(self, code: DiagnosticCode, slot: str | None = None) -> bool:
        return any(
            item.code is code and (slot is None or item.slot == slot)
            for item in self.diagnostics
        )


def jsonable(value: Any) -> Any:
    """Decimals as strings, everything else as JSON understands it."""
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [jsonable(item) for item in value]
    if isinstance(value, StrEnum):
        return value.value
    return value
