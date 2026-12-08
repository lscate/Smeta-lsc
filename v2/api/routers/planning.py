"""`/api/plan` — the debugging entry point of the planner (06-api.md, «Планирование»).

Nothing is saved. An unfinished brief is `422 BRIEF_INCOMPLETE` with the list of what is
missing; an estimate that breaks an invariant is `200` with the diagnosis — the manager
needs the result together with the reason, not an empty screen.
"""

from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.schemas.planning import GridRequest, PlanRequest, feasibility_out, plan_out
from v2.core.planning.brief import BriefIncomplete
from v2.core.planning.context import PlanningContext, load_context
from v2.core.planning.grid import DEFAULT_BUDGETS_PER_GUEST, run_grid
from v2.core.planning.pipeline import assess, item_index, plan
from v2.core.planning.trace import jsonable
from v2.core.rules import repository as rules_repo

router = APIRouter(prefix="/api/plan", tags=["plan"])

EngineDep = Annotated[Engine, Depends(get_engine)]


def _context(engine: Engine, request: PlanRequest) -> PlanningContext:
    version = request.rules_version
    if version is not None and rules_repo.get_version(engine, version) is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "RULES_VERSION_NOT_FOUND", "message": f"Нет версии правил {version}"},
        )
    return load_context(engine, request.brief.formats or None, rules_version=version)


def _incomplete(error: BriefIncomplete) -> HTTPException:
    return HTTPException(
        status_code=422,
        detail={"code": "BRIEF_INCOMPLETE", "message": str(error), "missing": error.missing},
    )


@router.post("/preview")
def preview(request: PlanRequest, engine: EngineDep) -> dict[str, Any]:
    context = _context(engine, request)
    try:
        result = plan(request.brief, context, seed=request.seed)
    except BriefIncomplete as error:
        raise _incomplete(error) from None
    return plan_out(result, include_trace=request.include_trace, items=item_index(context))


@router.post("/feasibility")
def feasibility(request: PlanRequest, engine: EngineDep) -> dict[str, Any]:
    context = _context(engine, request)
    try:
        result = assess(request.brief, context, seed=request.seed)
    except BriefIncomplete as error:
        raise _incomplete(error) from None
    return feasibility_out(result)


@router.post("/grid")
def grid(request: GridRequest, engine: EngineDep) -> dict[str, Any]:
    version = request.rules_version
    if version is not None and rules_repo.get_version(engine, version) is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "RULES_VERSION_NOT_FOUND", "message": f"Нет версии правил {version}"},
        )
    grams = (
        {key: tuple(values) for key, values in request.grams_per_guest.items()}
        if request.grams_per_guest is not None
        else None
    )
    result = run_grid(
        engine,
        formats=tuple(request.formats),
        guests=tuple(request.guests),
        budgets_per_guest=tuple(request.budgets_per_guest or DEFAULT_BUDGETS_PER_GUEST),
        grams_per_guest=grams,
        city=request.city,
        seeds=tuple(request.seeds),
        rules_version=version,
    )
    return {
        "catalog_version": result.catalog_version,
        "rules_version": result.rules_version,
        "summary": result.summary,
        "cells": [
            {
                **jsonable(asdict(cell)),
                "format": cell.format.value,
            }
            for cell in result.cells
        ],
    }
