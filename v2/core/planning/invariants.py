"""Step 8: invariants I1–I9, checked after every plan, in production too.

A broken invariant is not an exception but a field of the result and a red marker in the
UI: the manager needs the estimate together with the diagnosis, not an empty screen.

`diagnosed` means the invariant is not met but the plan says so in numbers — which is
exactly what I1 and I2 ask for («вес в коридоре **либо** есть диагноз с числами»).
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal

from v2.core.catalog.models import MenuItem, normalize
from v2.core.estimate.models import EstimateLine, total_cost, total_weight
from v2.core.planning.matching import BriefMatcher
from v2.core.planning.skeleton import Stage, slot_portions
from v2.core.planning.targets import Targets
from v2.core.planning.trace import DiagnosticCode, Trace, jsonable
from v2.core.rules.models import ONE

Status = Literal["ok", "diagnosed", "violated", "info"]


@dataclass(frozen=True, slots=True)
class InvariantCheck:
    code: str
    status: Status
    title: str
    details: dict[str, Any] = field(default_factory=dict)


def fingerprint(lines: list[EstimateLine], seed: int, catalog_version: str, rules_version: str) -> str:
    """I7: `(brief, seed, catalog_version, rules_version)` → byte-identical estimate."""
    payload = {
        "seed": seed,
        "catalog": catalog_version,
        "rules": rules_version,
        "lines": [
            [line.slot_key, line.item_id, line.name, str(line.quantity), str(line.unit_price)]
            for line in lines
        ],
    }
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).hexdigest()[:16]


def check(
    lines: list[EstimateLine],
    stages: list[Stage],
    targets: Targets | None,
    matcher: BriefMatcher,
    items: dict[int, MenuItem],
    trace: Trace,
    print_: str,
) -> list[InvariantCheck]:
    checks: list[InvariantCheck] = []
    weight = total_weight(lines)
    cost = total_cost(lines)

    def banded(code: str, title: str, value: Decimal, band: tuple[Decimal, Decimal], codes: tuple[DiagnosticCode, ...], blocked: bool) -> InvariantCheck:
        low, high = band
        if low <= value <= high:
            return InvariantCheck(code, "ok", title, {"value": value, "band": [low, high]})
        diagnosed = blocked or any(trace.has(c) for c in codes)
        return InvariantCheck(code, "diagnosed" if diagnosed else "violated", title, {"value": value, "band": [low, high]})

    blocked = trace.has(DiagnosticCode.INFEASIBLE_BRIEF) or trace.has(DiagnosticCode.FOOD_BUDGET_EXHAUSTED)
    if targets is not None:
        checks.append(banded("I1", "Вес еды в коридоре", weight, targets.weight_band,
                             (DiagnosticCode.WEIGHT_UNDER, DiagnosticCode.WEIGHT_OVER), blocked))
        checks.append(banded("I2", "Итог в коридоре бюджета", cost, targets.cost_band,
                             (DiagnosticCode.BUDGET_UNDER, DiagnosticCode.BUDGET_OVER), blocked))

    refused = [
        {"item_id": line.item_id, "exclusion": constraint.raw}
        for line in lines
        if line.item_id in items and (constraint := matcher.excluded_by_brief(items[line.item_id]))
    ]
    checks.append(InvariantCheck("I3", "violated" if refused else "ok", "Нет позиций из запретов", {"lines": refused}))

    filled = {line.slot_key for line in lines}
    empty = [
        slot.key
        for stage in stages
        for slot in stage.slots
        if slot.spec.required and slot.spec.kind != "service" and slot.key not in filled
    ]
    undiagnosed = [key for key in empty if not trace.has(DiagnosticCode.SLOT_EMPTY, key)]
    status: Status = "ok" if not empty else ("violated" if undiagnosed and not blocked else "diagnosed")
    checks.append(InvariantCheck("I4", status, "Обязательные слоты заполнены", {"empty": empty}))

    seen_ids: dict[int, int] = {}
    seen_names: dict[str, int] = {}
    for line in lines:
        if line.item_id is None:
            continue
        seen_ids[line.item_id] = seen_ids.get(line.item_id, 0) + 1
        name = normalize(line.name)
        seen_names[name] = seen_names.get(name, 0) + 1
    duplicates = [key for key, count in seen_ids.items() if count > 1]
    duplicate_names = [key for key, count in seen_names.items() if count > 1]
    checks.append(InvariantCheck("I5", "violated" if duplicates or duplicate_names else "ok",
                                 "Нет дублей позиций и названий",
                                 {"ids": duplicates, "names": duplicate_names}))

    weight_slots = {slot.key for stage in stages for slot in stage.slots if slot.carries_weight}
    foreign = [line.item_id for line in lines if line.slot_key in weight_slots and not line.counts_as_food_weight]
    leaking = [line.item_id for line in lines if line.weight > 0 and line.kind.value != "food"]
    checks.append(InvariantCheck("I6", "violated" if foreign or leaking else "ok",
                                 "В вес входят только блюда в граммах",
                                 {"not_food_in_weight_slot": foreign, "non_food_weight": leaking}))

    checks.append(InvariantCheck("I7", "info", "Воспроизводимость: отпечаток сметы", {"fingerprint": print_}))

    sums = {}
    for stage in stages:
        carried = [slot.weight_share for slot in stage.slots if slot.carries_weight]
        if carried:
            sums[stage.format.value] = sum(carried, Decimal("0"))
    broken = {key: value for key, value in sums.items() if value != ONE}
    checks.append(InvariantCheck("I8", "violated" if broken else "ok", "Σ долей веса = 1,0", {"sums": sums}))

    if targets is not None:
        broken_portions = []
        for stage in stages:
            for slot in stage.slots:
                if slot.spec.kind != "food":
                    continue
                own = [line for line in lines if line.slot_key == slot.key]
                if not own:
                    continue
                expected = slot_portions(slot, targets.guests, len(own))
                placed = int(sum(line.quantity for line in own))
                split = [int(line.quantity) for line in own if "fixed_quantity" not in line.locks]
                guests = targets.guests
                low, high = divmod(guests, 2)
                allowed = {max(1, low), max(1, low + high), guests}
                invalid_row = any(quantity not in allowed for quantity in split)
                invalid_total = placed % guests != 0
                if invalid_row or invalid_total:
                    broken_portions.append(
                        {"slot": slot.key, "minimum": expected, "placed": placed, "split": split,
                         "allowed": sorted(allowed)}
                    )
        checks.append(
            InvariantCheck(
                "I10",
                "violated" if broken_portions else "ok",
                "Порции вида — ½ или 1 гостя; сумма категории кратна числу гостей",
                {"slots": broken_portions},
            )
        )

    known = {slot.key for stage in stages for slot in stage.slots}
    orphans = [line.name for line in lines
               if not line.is_ops and line.origin == "auto" and line.slot_key not in known]
    checks.append(InvariantCheck("I9", "violated" if orphans else "ok", "Каждая строка ссылается на свой слот", {"orphans": orphans}))

    trace.add("invariants", "checked", outputs={c.code: c.status for c in checks})
    return [InvariantCheck(c.code, c.status, c.title, jsonable(c.details)) for c in checks]
