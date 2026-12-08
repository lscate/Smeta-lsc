"""Typical estimates: the 3 × 3 matrix of format and budget level.

A preset is a saved estimate edited in the ordinary constructor. Clients that start a new
estimate from it (the Telegram bot) get a copy, so the typical estimate itself only
changes when the manager edits it on purpose.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import Engine

from v2.api.deps import get_engine
from v2.api.routers.estimates import _not_found, _rebuild
from v2.core.estimate import presets, repository
from v2.core.formats import FORMAT_TITLES

router = APIRouter(prefix="/api/presets", tags=["presets"])
EngineDep = Annotated[Engine, Depends(get_engine)]


def _spec(key: str) -> presets.PresetSpec:
    spec = presets.PRESETS_BY_KEY.get(key)
    if spec is None:
        raise HTTPException(404, detail={"code": "PRESET_NOT_FOUND", "message": f"Нет типовой сметы {key}"})
    return spec


def _create(engine: Engine, spec: presets.PresetSpec) -> int:
    brief = spec.brief()
    result = _rebuild(engine, brief, [])
    estimate_id = repository.create(engine, brief, result, reason="preset")
    presets.bind(engine, spec, estimate_id)
    return estimate_id


def seed_missing(engine: Engine) -> list[str]:
    """Create the presets that are not stored yet; existing ones are never overwritten."""
    stored = {row["key"] for row in presets.listing(engine)}
    created = []
    for spec in presets.PRESETS:
        if spec.key not in stored:
            _create(engine, spec)
            created.append(spec.key)
    return created


def _summary(engine: Engine, spec: presets.PresetSpec, estimate_id: int | None) -> dict[str, Any]:
    value: dict[str, Any] = {
        "key": spec.key,
        "format": spec.format.value,
        "format_title": FORMAT_TITLES[spec.format],
        "level": spec.level,
        "level_title": presets.LEVEL_TITLES[spec.level],
        "default_budget_per_guest": str(spec.budget_per_guest),
        "default_grams_per_guest": str(spec.grams_per_guest) if spec.grams_per_guest else None,
        "estimate_id": estimate_id,
        "cost_per_guest": None,
        "grams_per_guest": None,
        "guests": None,
    }
    saved = repository.get(engine, estimate_id) if estimate_id else None
    if saved is not None:
        totals = saved["result"].get("totals", {})
        value.update(
            cost_per_guest=totals.get("cost_per_guest"),
            grams_per_guest=totals.get("grams_per_guest"),
            guests=saved["brief"].get("guests"),
            edits=len(saved["edits"]),
        )
    return value


@router.get("")
def list_presets(engine: EngineDep) -> dict[str, Any]:
    stored = {row["key"]: row["estimate_id"] for row in presets.listing(engine)}
    return {"presets": [_summary(engine, spec, stored.get(spec.key)) for spec in presets.PRESETS]}


@router.post("/seed")
def seed(engine: EngineDep) -> dict[str, Any]:
    created = seed_missing(engine)
    return {"created": created, **list_presets(engine)}


@router.post("/{key}/reset")
def reset(key: str, engine: EngineDep) -> dict[str, Any]:
    """Rebuild the preset from its seed; the previously edited estimate stays saved."""
    spec = _spec(key)
    return _summary(engine, spec, _create(engine, spec))


@router.post("/{key}/instantiate")
def instantiate(key: str, engine: EngineDep) -> dict[str, Any]:
    """A new estimate with the preset's brief and manual edits."""
    spec = _spec(key)
    stored = presets.get(engine, key)
    source = repository.get(engine, stored["estimate_id"]) if stored else None
    if source is None:
        if stored:
            raise _not_found(stored["estimate_id"])
        raise HTTPException(409, detail={
            "code": "PRESET_NOT_SEEDED",
            "message": f"Типовая смета {spec.key} ещё не создана: откройте /presets или `seed-presets`",
        })
    result = _rebuild(engine, source["brief"], source["edits"], source["rules_version"])
    estimate_id = repository.create(engine, source["brief"], result, source["rules_version"],
                                    edits=source["edits"], reason=f"from preset {key}")
    return {"id": estimate_id, "brief": source["brief"], "result": result, "preset": key}
