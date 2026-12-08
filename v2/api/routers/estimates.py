"""Saved estimate endpoints used by the web constructor and future Telegram client."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.routers.planning import _context, _incomplete
from v2.api.schemas.planning import PlanEdit, PlanRequest, plan_out
from v2.core.catalog import repository as catalog_repository
from v2.core.estimate import repository
from v2.core.planning.brief import BriefIncomplete
from v2.core.planning.pipeline import item_index, plan

router = APIRouter(prefix="/api/estimates", tags=["estimates"])
EngineDep = Annotated[Engine, Depends(get_engine)]


class EstimateCreate(BaseModel):
    brief: Any
    seed: int | None = None
    rules_version: str | None = None


class EditCommand(BaseModel):
    edit: PlanEdit


class ProposalApply(BaseModel):
    edits: list[PlanEdit] = Field(min_length=1)
    note: str = "Применено из диалога"


def _not_found(estimate_id: int) -> HTTPException:
    return HTTPException(404, detail={"code": "ESTIMATE_NOT_FOUND", "message": f"Смета {estimate_id} не найдена"})


def _rebuild(engine: Engine, brief_data: dict, edits: list[dict], rules_version: str = "") -> dict[str, Any]:
    request = PlanRequest.model_validate({"brief": brief_data, "rules_version": rules_version or None})
    context = _context(engine, request)
    extra_items = {}
    for item_id in {edit.get("item_id") for edit in edits if edit.get("item_id") is not None}:
        item = catalog_repository.get_item(engine, item_id)
        if item is None:
            raise HTTPException(422, detail={"code": "ITEM_NOT_FOUND", "message": f"Позиции каталога {item_id} нет"})
        extra_items[item_id] = item
    try:
        result = plan(request.brief, context, seed=request.brief.seed, edits=edits,
                      extra_items=extra_items)
    except BriefIncomplete as error:
        raise _incomplete(error) from None
    except ValueError as error:
        raise HTTPException(422, detail={"code": "EDIT_INVALID", "message": str(error)}) from None
    return plan_out(result, include_trace=True, items=item_index(context))


@router.post("")
def create_estimate(payload: EstimateCreate, engine: EngineDep) -> dict[str, Any]:
    brief_data = dict(payload.brief)
    if payload.seed is not None:
        brief_data["seed"] = payload.seed
    request = PlanRequest.model_validate({"brief": brief_data, "seed": payload.seed,
                                          "rules_version": payload.rules_version})
    stored_brief = request.brief.model_dump(mode="json")
    result = _rebuild(engine, stored_brief, [], request.rules_version or "")
    estimate_id = repository.create(engine, stored_brief, result,
                                    request.rules_version or "")
    return {"id": estimate_id, "brief": stored_brief, "result": result}


@router.get("/{estimate_id}")
def get_estimate(estimate_id: int, engine: EngineDep) -> dict[str, Any]:
    value = repository.get(engine, estimate_id)
    if value is None:
        raise _not_found(estimate_id)
    return value


@router.post("/{estimate_id}/lines")
def add_line(estimate_id: int, payload: EditCommand, engine: EngineDep) -> dict[str, Any]:
    return _edit(estimate_id, payload.edit, engine)


@router.patch("/{estimate_id}/lines/{line_id}")
def update_line(estimate_id: int, line_id: int, payload: EditCommand, engine: EngineDep) -> dict[str, Any]:
    edit = payload.edit.model_copy(update={"action": "update", "line_id": line_id})
    return _edit(estimate_id, edit, engine)


@router.delete("/{estimate_id}/lines/{line_id}")
def delete_line(estimate_id: int, line_id: int, engine: EngineDep) -> dict[str, Any]:
    return _edit(estimate_id, PlanEdit(action="delete", line_id=line_id), engine)


@router.post("/{estimate_id}/undo")
def undo(estimate_id: int, engine: EngineDep) -> dict[str, Any]:
    saved = repository.undo(engine, estimate_id)
    if saved is None:
        if repository.get(engine, estimate_id) is None:
            raise _not_found(estimate_id)
        raise HTTPException(409, detail={"code": "UNDO_EMPTY", "message": "Нет правки для отмены"})
    result = _rebuild(engine, saved["brief"], saved["edits"], saved["rules_version"])
    repository.set_result(engine, estimate_id, result)
    return {"id": estimate_id, "brief": saved["brief"], "result": result}


@router.post("/{estimate_id}/proposals/apply")
def apply_proposal(estimate_id: int, payload: ProposalApply, engine: EngineDep) -> dict[str, Any]:
    current = repository.get(engine, estimate_id)
    if current is None:
        raise _not_found(estimate_id)
    batch = [edit.model_dump(mode="json", exclude_none=True) for edit in order_batch(payload.edits)]
    edits = current["edits"] + batch
    result = _rebuild(engine, current["brief"], edits, current["rules_version"])
    repository.add_revision(engine, estimate_id, current["brief"], edits, result,
                            payload.note, current["rules_version"])
    return {"id": estimate_id, "brief": current["brief"], "result": result}


def order_batch(edits: list[PlanEdit]) -> list[PlanEdit]:
    """A proposal names lines by their ids in one view of the estimate, while the log is
    replayed sequentially. Keep those ids valid: in-place changes first, then deletes from
    the bottom up (each once), then estimate-level commands, then additions at the end."""
    # An «add» that names a line is replayed as a replacement of that line.
    in_place = [edit for edit in edits if edit.action in ("update", "replace")
                or (edit.action == "add" and edit.line_id is not None)]
    deleted: dict[int, PlanEdit] = {}
    for edit in edits:
        if edit.action == "delete" and edit.line_id is not None:
            deleted.setdefault(edit.line_id, edit)
    commands = [edit for edit in edits if edit.action.startswith("set_")]  # incl. set_deal
    added = [edit for edit in edits if edit.action == "add" and edit.line_id is None]
    return [*in_place, *(deleted[key] for key in sorted(deleted, reverse=True)), *commands, *added]


def _edit(estimate_id: int, edit: PlanEdit, engine: Engine) -> dict[str, Any]:
    current = repository.get(engine, estimate_id)
    if current is None:
        raise _not_found(estimate_id)
    edits = current["edits"] + [edit.model_dump(mode="json", exclude_none=True)]
    result = _rebuild(engine, current["brief"], edits, current["rules_version"])
    repository.add_revision(engine, estimate_id, current["brief"], edits, result,
                            rules_version=current["rules_version"])
    return {"id": estimate_id, "brief": current["brief"], "result": result}
