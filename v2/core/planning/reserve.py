"""Step 1: the operational reserve, computed **before** the food (04, шаг 1).

Staff, serving, logistics, the format's own drinks (tea and coffee on a coffee break),
requested drinks and an animation station are obligations, not food: they must not
compete with dishes for the budget. What is left after them is the food budget.

Computed once, by the heaviest stage (01-knowledge-base.md, 3).
"""

from __future__ import annotations

import math
from decimal import Decimal

from v2.core import text_match
from v2.core.catalog.models import ItemKind, MenuItem, normalize
from v2.core.estimate.models import (
    OPS_ANIMATION,
    OPS_DRINKS,
    OPS_LOGISTICS,
    OPS_SERVICE,
    OPS_STAFF,
    EstimateLine,
    with_commission,
)
from v2.core.formats import EventFormat, heaviest
from v2.core.planning.brief import NormalizedBrief
from v2.core.planning.context import PlanningContext
from v2.core.planning.trace import DiagnosticCode, Trace
from v2.core.rules.models import RuleSet


def commission_of(normalized: NormalizedBrief, rules: RuleSet) -> Decimal:
    value = normalized.brief.commission_percent
    return Decimal(value) if value is not None else rules.money.commission_percent


def tariff(city: str, rules: RuleSet) -> str:
    """Moscow or region. A region marker wins over the city name («Москва, МО, …»)."""
    folded = normalize(city)
    if any(normalize(marker) in folded for marker in rules.logistics.region_markers):
        return "region"
    if any(normalize(name) == folded for name in rules.logistics.moscow_names):
        return "moscow"
    return "region"


def _line(
    item: MenuItem | None,
    *,
    slot_key: str,
    name: str,
    section: str,
    quantity: int | Decimal,
    base_price: Decimal,
    commission: Decimal,
    kind: ItemKind,
    stage: str | None = None,
) -> EstimateLine:
    return EstimateLine(
        item_id=item.id if item else None,
        slot_key=slot_key,
        section=item.section if item else section,
        name=item.name if item else name,
        output=item.output if item else Decimal("0"),
        unit=item.unit if item else "",
        quantity=Decimal(quantity),
        base_price=base_price,
        unit_price=with_commission(base_price, commission),
        kind=item.kind if item else kind,
        stage=stage,
    )


def _by_name(items: list[MenuItem], name: str, kind: ItemKind) -> MenuItem | None:
    wanted = normalize(name)
    return next((i for i in items if i.kind is kind and normalize(i.name) == wanted), None)


def cooks_planned(normalized: NormalizedBrief, rules: RuleSet) -> bool:
    """Will the estimate carry cooks? The reserve puts them in, the filling asks first.

    One predicate for both, because «с выездом повара» on the menu without a cook in the
    staff lines is exactly the estimate v1 used to forbid.
    """
    brief = normalized.brief
    main = heaviest(normalized.formats)
    if not rules.staff.cooks_per_guests.get(main):
        return False
    if brief.needs_cooks is not None:
        return brief.needs_cooks
    return rules.staff.cooks_by_default.get(main, False)


def build_reserve(
    normalized: NormalizedBrief,
    context: PlanningContext,
    drink_lines: list[EstimateLine],
    trace: Trace,
) -> list[EstimateLine]:
    """Every operational line of the estimate. `drink_lines` — the format's drink slots."""
    rules = context.rules
    brief = normalized.brief
    guests = normalized.guests
    commission = commission_of(normalized, rules)
    main = heaviest(normalized.formats)
    lines: list[EstimateLine] = []
    #: Сколько человек персонала в смете: по ним считается питание (ответ 2.8).
    staff_heads = 0

    # --- персонал -------------------------------------------------------------------
    staff = rules.staff
    per_waiter = staff.waiters_per_guests.get(main)
    if brief.needs_service is not False and per_waiter:
        waiter = _by_name(context.reserve_items, staff.waiter_catalog_name, ItemKind.STAFF)
        count = math.ceil(guests / per_waiter)
        price = waiter.price if waiter else staff.fallback_staff_price
        lines.append(
            _line(waiter, slot_key=OPS_STAFF, name="Официант", section="Персонал",
                  quantity=count, base_price=price, commission=commission, kind=ItemKind.STAFF)
        )
        staff_heads += count
        trace.add("reserve", "waiters", slot=OPS_STAFF, outputs={"qty": count, "price": price},
                  math=f"ceil({guests} / {per_waiter}) = {count}",
                  items=[waiter.id] if waiter else [])

    per_cook = staff.cooks_per_guests.get(main)
    wants_cooks = cooks_planned(normalized, rules)
    animation = None
    if brief.animation_item_id is not None:
        animation = next(
            (i for i in context.reserve_items if i.id == brief.animation_item_id), None
        )
    if (wants_cooks and per_cook) or animation is not None:
        cook = _by_name(context.reserve_items, staff.cook_catalog_name, ItemKind.STAFF)
        base = math.ceil(guests / per_cook) if wants_cooks and per_cook else 0
        extra = staff.extra_cook_for_animation if animation is not None else 0
        count = base + extra
        if count:
            price = cook.price if cook else staff.fallback_staff_price
            lines.append(
                _line(cook, slot_key=OPS_STAFF, name="Повар", section="Персонал",
                      quantity=count, base_price=price, commission=commission, kind=ItemKind.STAFF)
            )
            staff_heads += count
            trace.add("reserve", "cooks", slot=OPS_STAFF, outputs={"qty": count, "price": price},
                      math=f"{base} по норме 1/{per_cook} + {extra} на анимацию",
                      items=[cook.id] if cook else [])

    if main is EventFormat.BANQUET and staff.banquet_manager and brief.needs_service is not False:
        lines.append(
            _line(None, slot_key=OPS_STAFF, name="Менеджер банкетной службы", section="Персонал",
                  quantity=1, base_price=staff.banquet_manager_price, commission=commission,
                  kind=ItemKind.STAFF)
        )
        staff_heads += 1
        trace.add("reserve", "banquet_manager", slot=OPS_STAFF,
                  outputs={"price": staff.banquet_manager_price})

    # --- питание персонала (ответ заказчика 2.8 от 2026-09-19) ----------------------
    if staff_heads and staff.staff_meal_price > 0:
        lines.append(
            _line(None, slot_key=OPS_STAFF, name=staff.staff_meal_name, section="Персонал",
                  quantity=staff_heads, base_price=staff.staff_meal_price,
                  commission=commission, kind=ItemKind.SERVICE)
        )
        trace.add("reserve", "staff_meals", slot=OPS_STAFF,
                  outputs={"qty": staff_heads, "price": staff.staff_meal_price},
                  math=f"{staff.staff_meal_price} ₽ × {staff_heads} человек персонала")

    # --- сервировка -----------------------------------------------------------------
    serving = rules.service.serving_per_guest.get(main, Decimal("0"))
    if brief.needs_tableware is not False and serving > 0:
        lines.append(
            _line(None, slot_key=OPS_SERVICE, name="Сервировка", section="Сервировка",
                  quantity=guests, base_price=serving, commission=commission,
                  kind=ItemKind.SERVICE)
        )
        trace.add("reserve", "serving", slot=OPS_SERVICE,
                  math=f"{serving} ₽ × {guests} гостей = {serving * guests} ₽")

    # --- логистика ------------------------------------------------------------------
    if brief.logistics_total is not None:
        logistics = Decimal(brief.logistics_total)
        trips, per_trip, how = 1, logistics, "задано в брифе"
    else:
        zone = tariff(normalized.city, rules)
        per_trip = rules.logistics.delivery_price[main][zone]
        trips = rules.logistics.trips
        logistics = per_trip * trips
        how = f"{zone}: {per_trip} ₽ × {trips}"
    if logistics > 0:
        lines.append(
            _line(None, slot_key=OPS_LOGISTICS, name="Доставка", section="Логистика",
                  quantity=trips, base_price=per_trip, commission=commission,
                  kind=ItemKind.LOGISTICS)
        )
        trace.add("reserve", "logistics", slot=OPS_LOGISTICS, math=how)

    # --- напитки --------------------------------------------------------------------
    lines.extend(drink_lines)
    lines.extend(_requested_drinks(normalized, context, commission, trace))

    # --- анимация -------------------------------------------------------------------
    if brief.animation_item_id is not None:
        if animation is None:
            trace.diagnose(DiagnosticCode.ANIMATION_NOT_FOUND, "warning", OPS_ANIMATION,
                           item_id=brief.animation_item_id)
        else:
            lines.append(
                _line(animation, slot_key=OPS_ANIMATION, name=animation.name,
                      section=animation.section, quantity=1, base_price=animation.price,
                      commission=commission, kind=ItemKind.ANIMATION)
            )
            trace.add("reserve", "animation", slot=OPS_ANIMATION, items=[animation.id])

    total = sum((line.total for line in lines), Decimal("0"))
    trace.add(
        "reserve",
        "reserve_total",
        inputs={"heaviest": main.value, "commission_percent": commission},
        outputs={"ops_total": total, "lines": len(lines)},
    )
    return lines


def _requested_drinks(
    normalized: NormalizedBrief, context: PlanningContext, commission: Decimal, trace: Trace
) -> list[EstimateLine]:
    """Drinks only by request and only by name (01-knowledge-base.md, 3.1)."""
    service = context.rules.service
    guests = normalized.guests
    drinks = [item for item in context.reserve_items if item.kind is ItemKind.DRINK]
    lines: list[EstimateLine] = []
    for request in normalized.brief.drink_requests:
        ranked = text_match.best({item.id: item.name for item in drinks}, request)
        if not ranked:
            trace.diagnose(DiagnosticCode.DRINK_NOT_FOUND, "warning", OPS_DRINKS, request=request)
            continue
        item = next(i for i in drinks if i.id == ranked[0])
        if service.lemonade_marker and normalize(service.lemonade_marker) in normalize(item.name):
            litres = math.ceil(guests / service.lemonade_litres_per_guests)
            per_unit = item.output / 1000 if item.output > 0 else Decimal("1")
            quantity = math.ceil(Decimal(litres) / per_unit)
            how = f"ceil({guests} / {service.lemonade_litres_per_guests}) = {litres} л → {quantity} шт"
        else:
            quantity = guests
            how = f"по одной на гостя: {guests}"
        lines.append(
            _line(item, slot_key=OPS_DRINKS, name=item.name, section=item.section,
                  quantity=quantity, base_price=item.price, commission=commission,
                  kind=ItemKind.DRINK)
        )
        trace.add("reserve", "drink_requested", slot=OPS_DRINKS, inputs={"request": request},
                  outputs={"item_id": item.id, "qty": quantity}, math=how, items=[item.id])
    return lines
