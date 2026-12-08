"""DTOs of `/api/plan` (06-api.md, «Планирование»).

Money, weight and ₽/г leave as strings — the browser formats them and never adds them up.
Diagnostics leave as a code plus numbers: the sentence is written by the page, not here.
"""

from __future__ import annotations

from dataclasses import asdict
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

from v2.core.catalog.models import MenuItem
from v2.core.estimate.models import EstimateLine
from v2.core.formats import FORMAT_TITLES, EventFormat
from v2.core.planning.brief import Brief
from v2.core.planning.pipeline import FeasibilityResult, PlanResult
from v2.core.planning.targets import Feasibility, Targets
from v2.core.planning.trace import Diagnostic, TraceStep, jsonable


class PlanEdit(BaseModel):
    """One sequential edit of the current preview lines.

    `line_id` is the line index visible in the immediately preceding response. The UI
    replays the same ordered list on every request, so deletes and additions remain
    deterministic without inventing a database identity for an unsaved estimate.
    """

    action: Literal["add", "update", "replace", "delete", "set_guests", "set_staff", "set_address",
                    "set_deal"]
    line_id: int | None = None
    item_id: int | None = None
    slot_key: str | None = None
    stage: str | None = None
    section: str | None = None
    name: str | None = None
    output: Decimal | None = Field(default=None, ge=0)
    unit: str | None = None
    quantity: Decimal | None = Field(default=None, ge=0)
    base_price: Decimal | None = Field(default=None, ge=0)
    unit_price: Decimal | None = Field(default=None, ge=0)
    #: Estimate-level commands (`v2.core.planning.edits`): guests, staff and the address.
    guests: int | None = Field(default=None, ge=1)
    role: Literal["waiter", "cook"] | None = None
    address: str | None = Field(default=None, max_length=500)
    city: str | None = Field(default=None, max_length=120)
    #: `set_deal`: client_name, client_phone, event_date (ISO), start_time, end_time, …
    deal: dict[str, str | None] | None = None


class PlanRequest(BaseModel):
    brief: Brief
    seed: int | None = None
    include_trace: bool = True
    #: Build with an older version of the rules — the way to compare two versions.
    rules_version: str | None = None
    #: Draft-only line operations used by `/debug`; the estimate is still not persisted.
    edits: list[PlanEdit] = Field(default_factory=list)


class GridRequest(BaseModel):
    """Omitted axes use the reviewed defaults from `core.planning.grid`."""

    formats: list[EventFormat] = Field(default_factory=lambda: list(EventFormat))
    guests: list[int] = Field(default_factory=lambda: [50])
    budgets_per_guest: list[Decimal] | None = None
    grams_per_guest: dict[EventFormat, list[Decimal]] | None = None
    city: str = "Москва"
    seeds: list[int] = Field(default_factory=lambda: [7])
    rules_version: str | None = None


def _line(line: EstimateLine, index: int) -> dict[str, Any]:
    return jsonable(
        {
            "id": index,
            "item_id": line.item_id,
            "slot_key": line.slot_key,
            "stage": line.stage,
            "section": line.section,
            "name": line.name,
            "output": line.output,
            "unit": line.unit,
            "quantity": line.quantity,
            "unit_price": line.unit_price,
            "base_price": line.base_price,
            "total": line.total,
            "weight": line.weight,
            "specific_price": line.specific_price,
            "kind": line.kind,
            "origin": line.origin,
            "locks": list(line.locks),
            "group": line.group,
            "is_reserve": line.is_ops,
        }
    )


def _targets(targets: Targets) -> dict[str, Any]:
    return jsonable(asdict(targets))


def _feasibility(feasibility: Feasibility) -> dict[str, Any]:
    return jsonable(
        {
            "verdict": feasibility.verdict,
            "blocked": feasibility.blocked,
            "alternatives": feasibility.alternatives,
            "stages": [
                {
                    "stage": stage.stage,
                    "verdict": stage.verdict,
                    "pool_size": stage.pool_size,
                    "percentiles": {f"p{key:02d}": value for key, value in stage.percentiles.items()},
                }
                for stage in feasibility.stages
            ],
        }
    )


def _diagnostic(diagnostic: Diagnostic) -> dict[str, Any]:
    return jsonable(
        {
            "code": diagnostic.code,
            "severity": diagnostic.severity,
            "slot": diagnostic.slot,
            "payload": diagnostic.payload,
        }
    )


def _step(step: TraceStep, index: int) -> dict[str, Any]:
    return jsonable({"id": index, **asdict(step)})


def _names(steps: list[TraceStep], lines: list[EstimateLine], items: dict[int, MenuItem]) -> dict[str, str]:
    """Names of every row the trace mentions — so the page can say what #640 was."""
    ids: set[int] = {line.item_id for line in lines if line.item_id is not None}
    for step in steps:
        ids.update(step.items)
        ids.update(r["item_id"] for r in step.rejected if isinstance(r.get("item_id"), int))
        for key in ("item_id",):
            if isinstance(step.outputs.get(key), int):
                ids.add(step.outputs[key])
    return {str(i): items[i].name for i in sorted(ids) if i in items}


def plan_out(result: PlanResult, *, include_trace: bool, items: dict[int, MenuItem]) -> dict[str, Any]:
    normalized = result.normalized
    return {
        "brief": normalized.brief.model_dump(mode="json"),
        "seed": normalized.seed,
        "guests": normalized.guests,
        "address": result.address,
        "deal": result.deal,
        "formats": [
            {"value": f.value, "title": FORMAT_TITLES[EventFormat(f)]} for f in normalized.formats
        ],
        "catalog_version": result.catalog_version,
        "rules_version": result.rules_version,
        "fingerprint": result.fingerprint,
        "stopped": result.stopped,
        "targets": _targets(result.targets) if result.targets else None,
        "feasibility": _feasibility(result.feasibility) if result.feasibility else None,
        "totals": jsonable(result.totals),
        "lines": [_line(line, index) for index, line in enumerate(result.lines)],
        "slots": [jsonable(asdict(slot)) for slot in result.slots],
        "diagnostics": [_diagnostic(d) for d in result.diagnostics],
        "invariants": [jsonable(asdict(check)) for check in result.invariants],
        "trace": [_step(step, i) for i, step in enumerate(result.trace)] if include_trace else [],
        "item_names": _names(result.trace, result.lines, items),
    }


def feasibility_out(result: FeasibilityResult) -> dict[str, Any]:
    return {
        "seed": result.normalized.seed,
        "targets": _targets(result.targets),
        "feasibility": _feasibility(result.feasibility),
        "reserve": [_line(line, index) for index, line in enumerate(result.reserve)],
        "diagnostics": [_diagnostic(d) for d in result.diagnostics],
    }
