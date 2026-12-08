"""The only public entry point of the planner: `plan(brief, context) -> PlanResult`.

Pure: no database, no network, no LLM. The catalog and the rules come in through the
`PlanningContext` (see `context.load_context`). Every step writes to the trace and does
not touch the results of the previous ones except through a trace record.

One ordering departs from the picture in 04: the skeleton is built **before** the money,
because the format's own drinks (tea and coffee on a coffee break) are slots of the
template and an obligation of the reserve at the same time. The reserve needs to know
which of them the brief left in place before it can say what is left for the food.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal

from v2.core.catalog.models import ItemKind, MenuItem, normalize
from v2.core.estimate.models import EstimateLine, total_cost, total_weight
from v2.core.formats import heaviest
from v2.core.planning import edits as estimate_edits
from v2.core.planning.allocate import allocate
from v2.core.planning.brief import Brief, NormalizedBrief, normalize_brief
from v2.core.planning.context import PlanningContext
from v2.core.planning.fill import Selector, fill_drinks, fill_food
from v2.core.planning.invariants import InvariantCheck, check, fingerprint
from v2.core.planning.matching import BriefMatcher
from v2.core.planning.reconcile import reconcile
from v2.core.planning.reserve import build_reserve, commission_of, cooks_planned
from v2.core.planning.skeleton import LEAN_TRIGGER, Stage, build_skeleton, has_trigger
from v2.core.planning.targets import (
    Feasibility,
    Targets,
    check_feasibility,
    compute_targets,
)
from v2.core.planning.trace import Diagnostic, DiagnosticCode, Trace, TraceStep


@dataclass(frozen=True, slots=True)
class SlotSummary:
    """One row of the «Слоты» panel: plan against fact, per slot (07-ui.md, 4)."""

    key: str
    stage: str
    title: str
    kind: str
    required: bool
    weight_share: Decimal
    weight_target: Decimal
    weight: Decimal
    budget: Decimal
    cost: Decimal
    band: tuple[Decimal, Decimal] | None
    count_target: int
    count: int


@dataclass(frozen=True, slots=True)
class PlanResult:
    normalized: NormalizedBrief
    lines: list[EstimateLine]
    targets: Targets | None
    feasibility: Feasibility | None
    slots: list[SlotSummary]
    diagnostics: list[Diagnostic]
    trace: list[TraceStep]
    invariants: list[InvariantCheck]
    catalog_version: str
    rules_version: str
    fingerprint: str
    stopped: bool = False
    totals: dict[str, Decimal] = field(default_factory=dict)
    #: Kept internally so an unsaved manual draft can be checked with the same rules.
    stages: list[Stage] = field(default_factory=list, repr=False, compare=False)
    matcher: BriefMatcher | None = field(default=None, repr=False, compare=False)
    #: Where the event is held; set by the constructor, the planner never reads it.
    address: str | None = None
    #: Client, phone, date and time of the event (`set_deal`); documents only.
    deal: dict[str, str] = field(default_factory=dict)


def _check_cook_items(lines: list[EstimateLine], prepared: _Prepared, context: PlanningContext) -> None:
    """Блюдо «с выездом повара» без повара в смете — предупреждение, а не отказ.

    Ответ заказчика 1.7: такие блюда автоподбор не ставит вовсе, а по явной просьбе
    клиента ставит. Тогда смену повара надо посчитать, и менеджер должен это увидеть.
    """
    marker = normalize(context.rules.staff.cook_item_marker)
    if not marker or cooks_planned(prepared.normalized, context.rules):
        return
    named = [line for line in lines if marker in normalize(line.name) and not line.is_ops]
    if named:
        prepared.trace.diagnose(
            DiagnosticCode.COOK_ITEM_WITHOUT_COOK,
            "warning",
            items=[{"item_id": line.item_id, "name": line.name} for line in named],
        )


def item_index(context: PlanningContext) -> dict[int, MenuItem]:
    items: dict[int, MenuItem] = {item.id: item for item in context.reserve_items}
    for pools in context.pools.values():
        for pool in pools.values():
            items.update((item.id, item) for item in pool)
    return items


def _ordered(lines: list[EstimateLine], stages: list[Stage]) -> list[EstimateLine]:
    """Stage by stage in the template's order, the reserve at the end."""
    order: dict[str, int] = {}
    for stage in stages:
        for slot in stage.slots:
            order.setdefault(slot.key, len(order))
    return sorted(
        lines,
        key=lambda line: (
            line.is_ops,
            order.get(line.slot_key, len(order)),
            line.slot_key,
            line.item_id or 0,
        ),
    )


def _summaries(stages: list[Stage], lines: list[EstimateLine]) -> list[SlotSummary]:
    summaries: list[SlotSummary] = []
    for stage in stages:
        for slot in stage.slots:
            own = [line for line in lines if line.slot_key == slot.key]
            summaries.append(
                SlotSummary(
                    key=slot.key,
                    stage=stage.format.value,
                    title=slot.spec.title,
                    kind=slot.spec.kind,
                    required=slot.spec.required,
                    weight_share=slot.weight_share,
                    weight_target=slot.weight_target.quantize(Decimal("1")),
                    weight=total_weight(own),
                    budget=slot.budget.quantize(Decimal("1")),
                    cost=total_cost(own),
                    band=slot.band,
                    count_target=slot.count_target,
                    count=len(own),
                )
            )
    return summaries


def _totals(lines: list[EstimateLine], guests: int) -> dict[str, Decimal]:
    cost = total_cost(lines)
    weight = total_weight(lines)
    food = total_cost([line for line in lines if line.kind is ItemKind.FOOD])
    # Everything that is not food: staff, serving, logistics and the format's own drinks.
    reserve = cost - food
    return {
        "cost": cost,
        "cost_per_guest": (cost / guests).quantize(Decimal("0.01")),
        "weight": weight,
        "grams_per_guest": (weight / guests).quantize(Decimal("0.1")),
        "food_cost": food,
        "reserve_cost": reserve,
        "specific_price": (food / weight).quantize(Decimal("0.0001")) if weight else Decimal("0"),
    }


@dataclass(slots=True)
class _Prepared:
    normalized: NormalizedBrief
    trace: Trace
    matcher: BriefMatcher
    stages: list[Stage]
    selector: Selector
    reserve: list[EstimateLine]
    targets: Targets
    feasibility: Feasibility


def _prepare(brief: Brief, context: PlanningContext, seed: int | None) -> _Prepared:
    """Steps 0–3: everything up to the verdict, before a single dish is chosen."""
    normalized = normalize_brief(brief, seed, context.rules.logistics.default_city)
    trace = Trace()
    trace.add(
        "normalize",
        "brief",
        inputs={"guests": normalized.guests, "formats": [f.value for f in normalized.formats]},
        outputs={
            "budget_total": normalized.budget_total,
            "budget_per_guest": normalized.budget_per_guest.quantize(Decimal("0.01")),
            "seed": normalized.seed,
        },
    )
    matcher = BriefMatcher(normalized.brief, context.exclusions)
    head = list(trace.steps)
    prepared = _assemble(normalized, context, matcher, trace, None)
    lean_slots = prepared.feasibility.verdict in _LEAN_VERDICTS and has_trigger(
        normalized, context, LEAN_TRIGGER
    )
    if lean_slots:
        # Once more from the skeleton with the lean slots on: they widen the pool, and
        # the verdict and the ₽/г corridors have to be computed over the widened one.
        # The first pass is not in the trace — it is exactly this one minus those slots.
        # A garnish is not one of them: it joins only on request (01, раздел 6).
        trace = Trace(steps=head)
        reason = f"вердикт «{prepared.feasibility.verdict}» без этих слотов"
        prepared = _assemble(normalized, context, matcher, trace, {LEAN_TRIGGER: reason})
    return prepared


_LEAN_VERDICTS = ("lean", "infeasible")


def _assemble(
    normalized: NormalizedBrief,
    context: PlanningContext,
    matcher: BriefMatcher,
    trace: Trace,
    extra_triggers: dict[str, str] | None,
) -> _Prepared:
    rules = context.rules
    stages = build_skeleton(normalized, context, matcher, trace, extra_triggers)
    commission = commission_of(normalized, rules)
    selector = Selector(normalized, rules, matcher, commission)
    drinks = fill_drinks(stages, selector, trace)
    reserve = build_reserve(normalized, context, drinks, trace)
    targets = compute_targets(normalized, context, stages, total_cost(reserve), commission, trace)
    feasibility = check_feasibility(targets, stages, context, trace)
    # Достижимые границы веса считает вердикт, а нужны они балансировщику: гоняться за
    # граммовкой, которой при этой сумме порций не бывает, значит проесть шаги и бюджет.
    targets = replace(
        targets,
        weight_reachable=feasibility.weight_reachable,
        cost_reachable=feasibility.cost_reachable,
    )
    return _Prepared(normalized, trace, matcher, stages, selector, reserve, targets, feasibility)


@dataclass(frozen=True, slots=True)
class FeasibilityResult:
    normalized: NormalizedBrief
    targets: Targets
    feasibility: Feasibility
    reserve: list[EstimateLine]
    diagnostics: list[Diagnostic]
    trace: list[TraceStep]


def assess(brief: Brief, context: PlanningContext, *, seed: int | None = None) -> FeasibilityResult:
    """Only steps 0–3: targets, ₽/г and the verdict (`POST /api/plan/feasibility`)."""
    prepared = _prepare(brief, context, seed)
    return FeasibilityResult(
        normalized=prepared.normalized,
        targets=prepared.targets,
        feasibility=prepared.feasibility,
        reserve=prepared.reserve,
        diagnostics=list(prepared.trace.diagnostics),
        trace=list(prepared.trace.steps),
    )


def _plan_once(
    brief: Brief, context: PlanningContext, seed: int | None, variation: int
) -> PlanResult:
    """Brief → estimate + trace + diagnostics + invariants. Raises only `BriefIncomplete`."""
    p = _prepare(brief, context, seed)
    if variation:
        p.selector.seed += variation
        p.trace.add(
            "fill", "variation", inputs={"brief_seed": p.normalized.seed},
            outputs={"selection_seed": p.selector.seed},
            math="повтор заполнения с другим детерминированным выбором близких блюд",
        )
    lines = list(p.reserve)
    if not p.feasibility.blocked:
        allocate(p.stages, p.targets, context.rules, p.trace)
        food, states = fill_food(p.stages, p.selector, p.trace)
        lines = reconcile([*p.reserve, *food], p.targets, p.selector, states, p.trace)
    lines = _ordered(lines, p.stages)
    _check_cook_items(lines, p, context)

    print_ = fingerprint(lines, p.normalized.seed, context.catalog_version, context.rules_version)
    invariants = check(lines, p.stages, p.targets, p.matcher, item_index(context), p.trace, print_)
    return PlanResult(
        normalized=p.normalized,
        lines=lines,
        targets=p.targets,
        feasibility=p.feasibility,
        slots=_summaries(p.stages, lines),
        diagnostics=list(p.trace.diagnostics),
        trace=list(p.trace.steps),
        invariants=invariants,
        catalog_version=context.catalog_version,
        rules_version=context.rules_version,
        fingerprint=print_,
        stopped=p.feasibility.blocked,
        totals=_totals(lines, p.normalized.guests),
        stages=p.stages,
        matcher=p.matcher,
    )


def _plan_score(result: PlanResult) -> tuple[Decimal, Decimal]:
    """Prefer meeting both declared bands, then approaching their centres."""
    targets = result.targets
    if targets is None:
        return Decimal("0"), Decimal("0")
    weight = result.totals["weight"]
    cost = result.totals["cost"]
    def miss(value: Decimal, band: tuple[Decimal, Decimal], target: Decimal) -> Decimal:
        return max(band[0] - value, value - band[1], Decimal("0")) / target if target else Decimal("0")
    band_miss = miss(weight, targets.weight_band, targets.weight_target) + miss(
        cost, targets.cost_band, targets.budget_total
    )
    target_miss = (
        abs(weight - targets.weight_target) / targets.weight_target
        + abs(cost - targets.budget_total) / targets.budget_total
    )
    return band_miss, target_miss


def _apply_edits(
    result: PlanResult, context: PlanningContext, edits: list[dict],
    extra_items: dict[int, MenuItem] | None = None,
) -> PlanResult:
    """Apply a debug-page draft and run the normal derived calculations again.

    This is deliberately not a second planner: manual rows are an explicit manager
    override. The server remains the only place that calculates totals and invariant
    status, while the original trace is retained as the explanation of the auto part.
    """
    if not edits:
        return result

    from v2.core.catalog.models import ItemKind
    from v2.core.estimate.models import with_commission

    items = item_index(context)
    items.update(extra_items or {})
    lines = list(result.lines)
    normalized = result.normalized
    targets = result.targets
    address = result.address
    deal = dict(result.deal)
    main = heaviest(normalized.formats)
    commission = (result.targets.commission_percent if result.targets
                  else commission_of(normalized, context.rules))
    animation = normalized.brief.animation_item_id is not None
    for source_edit in edits:
        edit = dict(source_edit)
        # Commands are persisted as JSON, so Decimals come back as strings on replay.
        # Normalize them before constructing EstimateLine; otherwise Decimal × str
        # fails when totals are recomputed after adding or editing a row.
        for field_name in ("quantity", "output", "base_price", "unit_price"):
            if edit.get(field_name) is not None:
                edit[field_name] = Decimal(str(edit[field_name]))
        action = edit["action"]
        index = edit.get("line_id")
        # Older chat responses occasionally called a replacement an add while still
        # identifying the source row. Interpret that as replacement to retain its slot.
        if action == "add" and index is not None:
            action = "replace"
        if action in ("update", "replace", "delete") and (
            index is None or index < 0 or index >= len(lines)
        ):
            raise ValueError(f"Строка {index} не найдена")
        if action == "delete":
            lines.pop(index)
            continue
        if action == "set_guests":
            guests = int(edit.get("guests") or 0)
            if guests <= 0:
                raise ValueError("Число гостей должно быть больше нуля")
            lines = estimate_edits.set_guests(lines, normalized.guests, guests, main,
                                              context.rules, animation)
            targets = _scaled_targets(targets, normalized, guests)
            normalized = normalized.model_copy(update={
                "guests": guests,
                "budget_total": normalized.budget_per_guest * guests
                if normalized.brief.budget_total is None else normalized.budget_total,
                "brief": normalized.brief.model_copy(update={"guests": guests}),
            })
            continue
        if action == "set_staff":
            quantity = edit.get("quantity")
            if quantity is None or not edit.get("role"):
                raise ValueError("Для персонала нужны роль и количество")
            lines = estimate_edits.set_staff(lines, edit["role"], int(quantity), context.rules,
                                             context.reserve_items, commission)
            continue
        if action == "set_deal":
            deal = estimate_edits.set_deal(deal, edit.get("deal") or {})
            continue
        if action == "set_address":
            address = (edit.get("address") or "").strip() or address
            city = (edit.get("city") or "").strip()
            if city and normalize(city) != normalize(normalized.city):
                lines = estimate_edits.set_city(lines, city, main, context.rules, commission,
                                                normalized.brief.logistics_total is not None)
                normalized = normalized.model_copy(update={
                    "city": city, "brief": normalized.brief.model_copy(update={"city": city}),
                })
            continue
        if action == "add":
            item = items.get(edit.get("item_id")) if edit.get("item_id") is not None else None
            if item is not None:
                name = item.name
                output = item.output
                unit = item.unit
                base_price = item.price
                kind = item.kind
                section = item.section
                item_id = item.id
                stage = edit.get("stage")
            else:
                name = edit.get("name") or "Ручная позиция"
                output = edit.get("output") if edit.get("output") is not None else Decimal("0")
                unit = edit.get("unit") or "шт"
                base_price = edit.get("base_price")
                if base_price is None:
                    base_price = edit.get("unit_price")
                if base_price is None:
                    base_price = Decimal("0")
                kind = ItemKind.FOOD
                section = edit.get("section") or "Ручные позиции"
                item_id = None
                stage = edit.get("stage")
            slot_key = edit.get("slot_key") or "manual"
            if item is not None and not edit.get("slot_key"):
                matches = [
                    (stage_plan, slot_plan)
                    for stage_plan in result.stages
                    for slot_plan in stage_plan.slots
                    if any(candidate.id == item.id for candidate in slot_plan.pool)
                ]
                section_matches = [
                    pair for pair in matches
                    if item.section and any(
                        normalize(section) == normalize(item.section)
                        for section in pair[1].spec.filters.sections
                    )
                ]
                if len(section_matches) == 1:
                    home = section_matches[0]
                else:
                    # New catalog items can be absent from the planner pool (for
                    # example, a manager may explicitly add a non-auto-selectable
                    # salad). Reuse the section-to-slot mapping already evidenced by
                    # rows in this estimate before falling back to a manual section.
                    existing_section_matches = [
                        (stage_plan, slot_plan)
                        for stage_plan in result.stages
                        for slot_plan in stage_plan.slots
                        if any(
                            line.slot_key == slot_plan.key
                            and normalize(line.section) == normalize(item.section)
                            for line in lines
                        )
                    ]
                    home = (existing_section_matches[0]
                            if len(existing_section_matches) == 1 else
                            matches[0] if len(matches) == 1 else None)
                if home is not None:
                    stage_plan, slot_plan = home
                    slot_key = slot_plan.key
                    stage = stage_plan.format.value
            client_price = (edit.get("unit_price") if edit.get("unit_price") is not None
                            else with_commission(base_price, commission))
            lines.append(EstimateLine(
                item_id=item_id, slot_key=slot_key, section=section,
                name=name, output=output, unit=unit,
                quantity=edit.get("quantity") if edit.get("quantity") is not None else Decimal("1"),
                base_price=base_price, unit_price=client_price, kind=kind,
                origin="manual", stage=stage,
                specific_price=(base_price / output).quantize(Decimal("0.0001"))
                if output > 0 and unit.casefold() in ("гр", "г") else None,
            ))
            continue

        current = lines[index]
        item = items.get(edit.get("item_id")) if edit.get("item_id") is not None else None
        new_base = edit.get("base_price") if edit.get("base_price") is not None else current.base_price
        new_output = edit.get("output") if edit.get("output") is not None else current.output
        new_unit = edit.get("unit") or current.unit
        values = {
            "item_id": item.id if item else current.item_id,
            "slot_key": current.slot_key if action == "replace" else edit.get("slot_key") or current.slot_key,
            "stage": current.stage if action == "replace" else
            edit.get("stage") if edit.get("stage") is not None else current.stage,
            "section": edit.get("section") or current.section,
            "name": edit.get("name") or current.name,
            "output": new_output,
            "unit": new_unit,
            "quantity": edit.get("quantity") if edit.get("quantity") is not None else current.quantity,
            "base_price": new_base,
            "unit_price": edit.get("unit_price") if edit.get("unit_price") is not None
            else with_commission(new_base, commission) if edit.get("base_price") is not None
            else current.unit_price,
            "kind": item.kind if item else current.kind,
            "origin": "manual" if current.origin != "auto" or any(
                key in edit for key in ("item_id", "output", "quantity", "base_price", "unit_price", "name")
            ) else current.origin,
            "locks": current.locks,
            "group": current.group,
            "specific_price": (new_base / new_output).quantize(Decimal("0.0001"))
            if new_output > 0 and new_unit.casefold() in ("гр", "г") else None,
        }
        if item:
            values.update(name=item.name, output=item.output, unit=item.unit,
                          base_price=item.price, section=item.section,
                          unit_price=with_commission(item.price, commission),
                          specific_price=item.specific_price)
        lines[index] = EstimateLine(**values)

    adjusted_codes = {
        DiagnosticCode.BUDGET_OVER, DiagnosticCode.BUDGET_UNDER,
        DiagnosticCode.WEIGHT_OVER, DiagnosticCode.WEIGHT_UNDER,
    }
    trace = Trace(steps=list(result.trace), diagnostics=[
        diagnostic for diagnostic in result.diagnostics if diagnostic.code not in adjusted_codes
    ])
    trace.add("invariants", "manual_edits", outputs={"edits": len(edits), "lines": len(lines),
                                                     "guests": normalized.guests})
    if targets:
        cost = total_cost(lines)
        weight = total_weight(lines)
        if cost > targets.cost_band[1]:
            trace.diagnose(DiagnosticCode.BUDGET_OVER, "warning", value=cost, target=targets.budget_total)
        elif cost < targets.cost_band[0]:
            trace.diagnose(DiagnosticCode.BUDGET_UNDER, "warning", value=cost, target=targets.budget_total)
        if weight > targets.weight_band[1]:
            trace.diagnose(DiagnosticCode.WEIGHT_OVER, "warning", value=weight, target=targets.weight_target)
        elif weight < targets.weight_band[0]:
            trace.diagnose(DiagnosticCode.WEIGHT_UNDER, "warning", value=weight, target=targets.weight_target)
    print_ = fingerprint(lines, normalized.seed, context.catalog_version, context.rules_version)
    invariants = check(lines, result.stages, targets, result.matcher, items, trace, print_)
    slots = []
    for slot in result.slots:
        own = [line for line in lines if line.slot_key == slot.key]
        slots.append(replace(slot, weight=total_weight(own), cost=total_cost(own), count=len(own)))
    return replace(result, normalized=normalized, targets=targets, address=address, deal=deal,
                   lines=lines, slots=slots, diagnostics=list(trace.diagnostics),
                   trace=list(trace.steps), invariants=invariants, fingerprint=print_,
                   totals=_totals(lines, normalized.guests))


def _scaled_targets(targets: Targets | None, normalized: NormalizedBrief, guests: int) -> Targets | None:
    """Weight is per guest, so its target follows the guests; money follows them only
    when the brief named a budget per guest, not a total sum."""
    if targets is None or not normalized.guests:
        return targets
    k = Decimal(guests) / normalized.guests
    values: dict = {"guests": guests, "weight_target": targets.weight_target * k,
                    "weight_band": tuple(v * k for v in targets.weight_band)}
    if normalized.brief.budget_total is None:
        values.update(budget_total=targets.budget_total * k,
                      cost_band=tuple(v * k for v in targets.cost_band))
    return replace(targets, **values)


def plan(brief: Brief, context: PlanningContext, *, seed: int | None = None,
         edits: list[dict] | None = None,
         extra_items: dict[int, MenuItem] | None = None) -> PlanResult:
    """Try deterministic filling variants only while a declared band is missed."""
    best = _plan_once(brief, context, seed, 0)
    scores = [(0, _plan_score(best))]
    chosen = 0
    attempts = max(1, context.rules.selection.max_plan_attempts)
    for variation in range(1, attempts):
        if best.stopped or _plan_score(best)[0] == 0:
            break
        candidate = _plan_once(brief, context, seed, variation)
        scores.append((variation, _plan_score(candidate)))
        if _plan_score(candidate) < _plan_score(best):
            best = candidate
            chosen = variation
    if len(scores) > 1:
        best = replace(best, trace=[*best.trace, TraceStep(
            stage="reconcile", action="variation_selected",
            inputs={"attempts": [
                {"offset": offset, "band_miss": score[0], "target_miss": score[1]}
                for offset, score in scores
            ]},
            outputs={"selected_offset": chosen, "weight": best.totals["weight"],
                     "cost": best.totals["cost"]},
            math="выбран вариант с меньшим нарушением коридоров, затем с меньшим отклонением от целей",
        )])
    return _apply_edits(best, context, edits or [], extra_items)
