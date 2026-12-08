"""Nine typical estimates: format × budget level.

The table below is only the **seed** of each preset. Once written, a preset is an
ordinary saved estimate that the manager edits by hand in `/estimates/:id`; the numbers
here are not read again unless the preset is reset. The budgets are the manager's
matrix from 2026-09-23 (08-roadmap.md, «Типовые сметы»), 50 guests in Moscow; grams
fall back to the format template unless the banquet matrix names them.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Engine, delete, insert, select

from v2.core.formats import EventFormat
from v2.db.schema import estimate_presets

LEVEL_TITLES: dict[str, str] = {"budget": "Бюджет", "middle": "Средний", "premium": "Премиум"}
PRESET_GUESTS = 50
PRESET_CITY = "Москва"
PRESET_SEED = 7


@dataclass(frozen=True, slots=True)
class PresetSpec:
    format: EventFormat
    level: str
    budget_per_guest: Decimal
    grams_per_guest: Decimal | None = None

    @property
    def key(self) -> str:
        return f"{self.format.value}.{self.level}"

    def brief(self) -> dict[str, Any]:
        brief: dict[str, Any] = {
            "guests": PRESET_GUESTS,
            "formats": [self.format.value],
            "budget_per_guest": str(self.budget_per_guest),
            "city": PRESET_CITY,
            "seed": PRESET_SEED,
        }
        if self.grams_per_guest is not None:
            brief["grams_per_guest"] = str(self.grams_per_guest)
        return brief


PRESETS: tuple[PresetSpec, ...] = (
    PresetSpec(EventFormat.BUFFET, "budget", Decimal("3922")),
    PresetSpec(EventFormat.BUFFET, "middle", Decimal("7425")),
    PresetSpec(EventFormat.BUFFET, "premium", Decimal("10928")),
    PresetSpec(EventFormat.BANQUET, "budget", Decimal("6652"), Decimal("1100")),
    PresetSpec(EventFormat.BANQUET, "middle", Decimal("19401"), Decimal("1300")),
    PresetSpec(EventFormat.BANQUET, "premium", Decimal("32149"), Decimal("1300")),
    PresetSpec(EventFormat.COFFEE_BREAK, "budget", Decimal("2803")),
    PresetSpec(EventFormat.COFFEE_BREAK, "middle", Decimal("3443")),
    PresetSpec(EventFormat.COFFEE_BREAK, "premium", Decimal("4083")),
)
PRESETS_BY_KEY: dict[str, PresetSpec] = {spec.key: spec for spec in PRESETS}


def listing(engine: Engine) -> list[dict[str, Any]]:
    """Stored presets in matrix order: format rows, budget levels left to right."""
    with engine.connect() as connection:
        rows = connection.execute(
            select(estimate_presets).order_by(estimate_presets.c.position)
        ).all()
    return [dict(row._mapping) for row in rows]


def get(engine: Engine, key: str) -> dict[str, Any] | None:
    with engine.connect() as connection:
        row = connection.execute(
            select(estimate_presets).where(estimate_presets.c.key == key)
        ).first()
    return dict(row._mapping) if row else None


def bind(engine: Engine, spec: PresetSpec, estimate_id: int) -> None:
    """Point the preset at an estimate; a reset replaces the pointer, not the old estimate."""
    with engine.begin() as connection:
        connection.execute(delete(estimate_presets).where(estimate_presets.c.key == spec.key))
        connection.execute(insert(estimate_presets).values(
            key=spec.key, format=spec.format.value, level=spec.level,
            position=PRESETS.index(spec), estimate_id=estimate_id,
            updated_at=datetime.now(UTC).isoformat(),
        ))
