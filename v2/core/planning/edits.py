"""Estimate-level commands of the constructor: guests, staff and the address.

Line commands (add/update/replace/delete) touch one row. These three change numbers the
planner derived from the brief, so they recompute exactly those rows with the same norms
the reserve used (`rules.staff`, `rules.logistics`) — never the menu itself. Rebuilding
the plan for a new guest count would pick other dishes and drop the manager's edits.
"""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import date, time
from decimal import ROUND_HALF_UP, Decimal

from v2.core.catalog.models import ItemKind, MenuItem, normalize
from v2.core.estimate.models import (
    OPS_DRINKS,
    OPS_LOGISTICS,
    OPS_SERVICE,
    OPS_STAFF,
    EstimateLine,
    with_commission,
)
from v2.core.formats import EventFormat
from v2.core.planning.reserve import tariff
from v2.core.planning.skeleton import split_portions
from v2.core.rules.models import RuleSet

STAFF_ROLES = ("waiter", "cook")
#: Client details of the deal (05-data-model.md, «Deal»): documents need them, the
#: planner never reads them.
DEAL_FIELDS = ("client_name", "client_name_genitive", "client_phone", "event_date",
               "start_time", "end_time", "manager_name")
_ROLE_TITLES = {"waiter": "Официант", "cook": "Повар"}


def staff_role(line: EstimateLine, rules: RuleSet) -> str | None:
    """Waiter or cook row of the reserve, by the catalog name or the fallback title."""
    if line.slot_key != OPS_STAFF or line.kind is not ItemKind.STAFF:
        return None
    return role_by_name(line.name, rules)


def role_by_name(value: str, rules: RuleSet) -> str | None:
    name = normalize(value)
    if name in (normalize(rules.staff.waiter_catalog_name), normalize(_ROLE_TITLES["waiter"])):
        return "waiter"
    if name in (normalize(rules.staff.cook_catalog_name), normalize(_ROLE_TITLES["cook"])):
        return "cook"
    return None


def _is_staff_meal(line: EstimateLine, rules: RuleSet) -> bool:
    return line.slot_key == OPS_STAFF and normalize(line.name) == normalize(rules.staff.staff_meal_name)


def _staff_norm(role: str, guests: int, main: EventFormat, rules: RuleSet, animation: bool) -> int | None:
    per = (rules.staff.waiters_per_guests if role == "waiter" else rules.staff.cooks_per_guests).get(main)
    if not per:
        return None
    extra = rules.staff.extra_cook_for_animation if role == "cook" and animation else 0
    return math.ceil(guests / per) + extra


def _proportional(quantities: list[Decimal], old: int, new: int) -> list[Decimal]:
    """Scale one category to a new guest count, keeping the sum a whole number.

    A category still split by the portion rule (ответ 1.12: 25 + 25 на пятьдесят) is
    split again by the same rule; a hand-tuned one keeps its proportions by the largest
    remainder, so the sum is exactly `round(sum × new / old)`.
    """
    if not quantities:
        return []
    if any(q != q.to_integral_value() for q in quantities):
        return [(q * new / old).quantize(Decimal("0.01"), ROUND_HALF_UP) for q in quantities]
    ints = [int(q) for q in quantities]
    total_old = sum(ints)
    total_new = int((Decimal(total_old) * new / old).to_integral_value(ROUND_HALF_UP))
    order = sorted(range(len(ints)), key=lambda i: -ints[i])
    if sorted(ints, reverse=True) == sorted(split_portions(total_old, len(ints)), reverse=True):
        fresh = sorted(split_portions(total_new, len(ints)), reverse=True)
        result = [0] * len(ints)
        for position, index in enumerate(order):
            result[index] = fresh[position]
        return [Decimal(value) for value in result]
    raw = [Decimal(q) * total_new / total_old if total_old else Decimal(0) for q in ints]
    floors = [int(value) for value in raw]
    rest = total_new - sum(floors)
    by_fraction = sorted(range(len(ints)), key=lambda i: (-(raw[i] - floors[i]), i))
    for index in by_fraction[:rest]:
        floors[index] += 1
    return [Decimal(value) for value in floors]


def set_guests(
    lines: list[EstimateLine], old: int, new: int, main: EventFormat, rules: RuleSet,
    animation: bool,
) -> list[EstimateLine]:
    """Rescale the estimate to `new` guests without choosing other dishes.

    Food: per category, see `_proportional`; a `fixed_quantity` lock («Салаты: 25») stays.
    Drinks: per guest, rounded up. Serving: one per guest. Waiters and cooks follow the
    norm only while they still equal the norm for the old count — a count the manager set
    by hand is kept. Staff meals follow the staff; logistics does not depend on guests.
    """
    if new == old:
        return lines
    result = list(lines)
    groups: dict[str, list[int]] = {}
    for index, line in enumerate(result):
        if line.is_ops or line.kind is not ItemKind.FOOD or "fixed_quantity" in line.locks:
            continue
        # Shared plates and manual rows stand alone; slot rows share the category sum.
        key = f"#{index}" if line.group or line.slot_key == "manual" else line.slot_key
        groups.setdefault(key, []).append(index)
    for indexes in groups.values():
        scaled = _proportional([result[i].quantity for i in indexes], old, new)
        for index, quantity in zip(indexes, scaled, strict=True):
            result[index] = result[index].with_quantity(max(quantity, Decimal(1)))
    for index, line in enumerate(result):
        if line.slot_key == OPS_DRINKS:
            result[index] = line.with_quantity(Decimal(math.ceil(line.quantity * new / old)))
        elif line.slot_key == OPS_SERVICE and line.quantity == old:
            result[index] = line.with_quantity(Decimal(new))
        elif (role := staff_role(line, rules)) is not None:
            before = _staff_norm(role, old, main, rules, animation)
            after = _staff_norm(role, new, main, rules, animation)
            if before is not None and after is not None and line.quantity == before:
                result[index] = line.with_quantity(Decimal(after))
    return recount_staff_meals(result, rules)


def set_staff(
    lines: list[EstimateLine], role: str, quantity: int, rules: RuleSet,
    reserve_items: list[MenuItem], commission: Decimal,
) -> list[EstimateLine]:
    """Exact number of waiters or cooks; 0 removes the row. Staff meals follow."""
    if role not in STAFF_ROLES:
        raise ValueError(f"Неизвестная роль персонала: {role}")
    result = list(lines)
    index = next((i for i, line in enumerate(result) if staff_role(line, rules) == role), None)
    if quantity <= 0:
        if index is not None:
            result.pop(index)
        return recount_staff_meals(result, rules, commission)
    if index is not None:
        result[index] = replace(result[index], quantity=Decimal(quantity), origin="manual")
        return recount_staff_meals(result, rules, commission)
    catalog_name = rules.staff.waiter_catalog_name if role == "waiter" else rules.staff.cook_catalog_name
    item = next((i for i in reserve_items if i.kind is ItemKind.STAFF
                 and normalize(i.name) == normalize(catalog_name)), None)
    price = item.price if item else rules.staff.fallback_staff_price
    line = EstimateLine(
        item_id=item.id if item else None, slot_key=OPS_STAFF,
        section=item.section if item else "Персонал",
        name=item.name if item else _ROLE_TITLES[role],
        output=item.output if item else Decimal(0), unit=item.unit if item else "",
        quantity=Decimal(quantity), base_price=price,
        unit_price=with_commission(price, commission), kind=ItemKind.STAFF, origin="manual",
    )
    result.insert(_after_staff(result), line)
    return recount_staff_meals(result, rules, commission)


def _after_staff(lines: list[EstimateLine]) -> int:
    positions = [i for i, line in enumerate(lines) if line.slot_key == OPS_STAFF]
    return positions[-1] + 1 if positions else len(lines)


def recount_staff_meals(
    lines: list[EstimateLine], rules: RuleSet, commission: Decimal | None = None,
) -> list[EstimateLine]:
    """Питание персонала = число людей персонала (ответ 2.8), after any staff change."""
    heads = sum((line.quantity for line in lines
                 if line.slot_key == OPS_STAFF and line.kind is ItemKind.STAFF), Decimal(0))
    result = list(lines)
    index = next((i for i, line in enumerate(result) if _is_staff_meal(line, rules)), None)
    if index is not None:
        if heads:
            result[index] = result[index].with_quantity(heads)
        else:
            result.pop(index)
    elif heads and rules.staff.staff_meal_price > 0 and commission is not None:
        result.insert(_after_staff(result), EstimateLine(
            item_id=None, slot_key=OPS_STAFF, section="Персонал", name=rules.staff.staff_meal_name,
            output=Decimal(0), unit="", quantity=heads, base_price=rules.staff.staff_meal_price,
            unit_price=with_commission(rules.staff.staff_meal_price, commission),
            kind=ItemKind.SERVICE,
        ))
    return result


def set_deal(current: dict[str, str], values: dict[str, str | None]) -> dict[str, str]:
    """Merge deal fields; an empty value clears one. Dates are ISO, times HH:MM."""
    deal = dict(current)
    for key, value in values.items():
        if key not in DEAL_FIELDS:
            raise ValueError(f"Неизвестное поле сделки: {key}")
        text = (value or "").strip()
        if not text:
            deal.pop(key, None)
            continue
        if key == "event_date":
            text = date.fromisoformat(text).isoformat()
        elif key in ("start_time", "end_time"):
            text = time.fromisoformat(text).strftime("%H:%M")
        deal[key] = text
    return deal


def set_city(
    lines: list[EstimateLine], city: str, main: EventFormat, rules: RuleSet,
    commission: Decimal, logistics_fixed: bool,
) -> list[EstimateLine]:
    """A new city may change the delivery tariff (Москва / область); a sum fixed in the
    brief (`logistics_total`) stays as it is."""
    if logistics_fixed:
        return lines
    per_trip = rules.logistics.delivery_price[main][tariff(city, rules)]
    result = list(lines)
    index = next((i for i, line in enumerate(result) if line.slot_key == OPS_LOGISTICS), None)
    if index is not None:
        result[index] = replace(result[index], base_price=per_trip,
                                unit_price=with_commission(per_trip, commission))
    elif per_trip > 0:
        result.append(EstimateLine(
            item_id=None, slot_key=OPS_LOGISTICS, section="Логистика", name="Доставка",
            output=Decimal(0), unit="", quantity=Decimal(rules.logistics.trips),
            base_price=per_trip, unit_price=with_commission(per_trip, commission),
            kind=ItemKind.LOGISTICS,
        ))
    return result
