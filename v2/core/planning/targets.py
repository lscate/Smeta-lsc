"""Steps 2 and 3: the targets, and whether the catalog can meet them at all.

The weight is a target with a two-sided tolerance, not a floor: an estimate that gives
3,7 times the requested grams breaks the invariant exactly like one that gives too little.
`target_specific` — food money per gram — is the index the whole selection runs on, and
comparing it with the ₽/г percentiles of the pool answers, before any dish is chosen,
the question v1 never asked: can this menu be built from this catalog?
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import Literal

from v2.core.catalog.repository import percentile
from v2.core.estimate.models import commission_multiplier
from v2.core.planning.brief import NormalizedBrief
from v2.core.planning.context import PlanningContext
from v2.core.planning.skeleton import Stage, max_kinds, shared_bounds, slot_portions, split_portions
from v2.core.planning.trace import DiagnosticCode, Trace
from v2.core.rules.models import RuleSet

Verdict = Literal["infeasible", "lean", "normal", "premium", "excess", "no_pool"]
_ORDER: dict[str, int] = {"normal": 0, "premium": 1, "lean": 2, "excess": 3, "no_pool": 4, "infeasible": 5}
STEP = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class Targets:
    guests: int
    grams_per_guest: Decimal
    weight_target: Decimal
    weight_band: tuple[Decimal, Decimal]
    budget_total: Decimal
    cost_band: tuple[Decimal, Decimal]
    ops_total: Decimal
    food_budget: Decimal
    commission_percent: Decimal
    #: ₽/г with commission — what the client pays per gram of food.
    target_specific: Decimal
    #: The same in catalog prices: this is what is compared with the pool percentiles.
    target_specific_base: Decimal
    #: Вес, который состав вообще может дать при фиксированной сумме порций (ответ 1.12).
    #: Заполняется после вердикта; `None` — пока не считали. Балансировщик целится внутрь
    #: этих границ, а приёмка (инвариант I1) остаётся при заявленной граммовке.
    weight_reachable: tuple[Decimal, Decimal] | None = None
    #: То же для денег: самое дешёвое и самое дорогое меню этого шаблона, уже в ценах
    #: клиента и вместе с операционным резервом.
    cost_reachable: tuple[Decimal, Decimal] | None = None


@dataclass(frozen=True, slots=True)
class StageFeasibility:
    stage: str
    verdict: Verdict
    pool_size: int
    percentiles: dict[int, Decimal] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Feasibility:
    verdict: Verdict
    stages: list[StageFeasibility]
    #: Two alternatives, in numbers, for the manager to offer the client.
    alternatives: dict[str, Decimal] = field(default_factory=dict)
    #: Границы веса, достижимые при фиксированной сумме порций (ответ 1.12).
    weight_reachable: tuple[Decimal, Decimal] | None = None
    #: Границы итога сметы по тому же составу, в ценах клиента.
    cost_reachable: tuple[Decimal, Decimal] | None = None

    @property
    def blocked(self) -> bool:
        return self.verdict in ("infeasible", "no_pool")


def compute_targets(
    normalized: NormalizedBrief,
    context: PlanningContext,
    stages: list[Stage],
    ops_total: Decimal,
    commission: Decimal,
    trace: Trace,
) -> Targets:
    rules = context.rules
    brief = normalized.brief
    guests = normalized.guests
    if brief.grams_per_guest:
        grams, source = Decimal(brief.grams_per_guest), "бриф"
    else:
        grams = sum(
            (context.templates[stage.format].default_grams_per_guest for stage in stages),
            Decimal("0"),
        )
        source = "шаблон формата"
    weight = grams * guests
    tolerance = rules.weight.weight_tolerance
    weight_band = (weight * (1 - tolerance), weight * (1 + tolerance))

    budget = normalized.budget_total
    money = rules.money
    low = Decimal(brief.budget_min_total) if brief.budget_min_total else budget * (1 - money.budget_min)
    # Open question 8 of the roadmap, decided here: the looser of the two allowances.
    high = budget + max(budget * money.budget_over, money.budget_over_absolute)
    food_budget = budget - ops_total
    multiplier = commission_multiplier(commission)
    specific = (food_budget / weight).quantize(STEP) if weight > 0 else Decimal("0")
    specific_base = (food_budget / weight / multiplier).quantize(STEP) if weight > 0 else Decimal("0")
    targets = Targets(
        guests=guests,
        grams_per_guest=grams,
        weight_target=weight,
        weight_band=weight_band,
        budget_total=budget,
        cost_band=(low, high),
        ops_total=ops_total,
        food_budget=food_budget,
        commission_percent=commission,
        target_specific=specific,
        target_specific_base=specific_base,
    )
    trace.add(
        "target",
        "targets",
        inputs={"grams_per_guest": grams, "grams_source": source, "guests": guests},
        outputs={
            "weight_target": weight,
            "weight_band": list(weight_band),
            "cost_band": [low, high],
            "food_budget": food_budget,
            "target_specific": specific,
            "target_specific_base": specific_base,
        },
        math=(
            f"вес {guests} × {grams} = {weight} г; еда {budget} − {ops_total} = {food_budget} ₽; "
            f"₽/г {food_budget} / {weight} = {specific} (без комиссии {specific_base})"
        ),
    )
    return targets


def _stage_values(stage: Stage, min_output: Decimal) -> list[Decimal]:
    """₽/г of every row the stage's weight slots may draw from, once each.

    An optional slot counts once it is on: requested desserts or the pies of a lean
    buffet are part of this menu, and the verdict is about this menu.
    """
    seen: dict[int, Decimal] = {}
    for slot in stage.slots:
        if not slot.carries_weight:
            continue
        for item in slot.pool:
            if item.specific_price is not None and item.output > min_output:
                seen[item.id] = item.specific_price
    return sorted(seen.values())


def slot_portion_count(slot, guests: int) -> int:
    """Порций в категории: норма 1.12 для еды, собственная норма для блюд в стол."""
    if slot.spec.kind == "shared":
        return shared_bounds(slot, guests)[0] * max(1, slot.count_target)
    return slot_portions(slot, guests)


def achievable_weight(
    stages: list[Stage], weight_target: Decimal, guests: int, rules: RuleSet
) -> tuple[Decimal, Decimal]:
    """Safe outer bounds for every composition allowed by the portion rules.

    An ordinary item can reach a full serving per guest, and reconcile can add
    kinds up to the template cap. The maximum deliberately ignores conflicts
    between slots and soft price limits: an upper bound must never be smaller
    than an estimate the planner itself can produce.
    """
    min_output = rules.catalog.min_dish_output
    ratio = rules.catalog.max_portion_output_ratio
    low = high = Decimal("0")
    for stage in stages:
        for slot in stage.slots:
            if not slot.carries_weight:
                continue
            portions = slot_portion_count(slot, guests)
            if portions <= 0:
                continue
            # Тот же потолок порции, что и в подборе: строка тяжелее нескольких целевых
            # порций — блюдо на стол, и считать её достижимым весом нечестно.
            ceiling = None
            if slot.spec.kind == "food" and ratio > 0:
                ceiling = weight_target * stage.ratio * slot.weight_share / portions * ratio
            outputs = [
                item.output
                for item in slot.pool
                if item.output > min_output and (ceiling is None or item.output <= ceiling)
            ]
            if not outputs:
                continue
            minimum_portions = (
                shared_bounds(slot, guests)[0] * max(1, slot.count_target)
                if slot.spec.kind == "shared"
                else slot_portions(slot, guests, max(1, slot.spec.count.min))
            )
            low += min(outputs) * minimum_portions
            if slot.spec.kind == "shared":
                high += max(outputs) * shared_bounds(slot, guests)[1] * max(1, slot.count_target)
            else:
                # A food kind can have a whole guest serving; the active template
                # permits more kinds than its initial target.
                kinds = min(max_kinds(slot, guests, rules), len(outputs))
                high += sum(sorted(outputs, reverse=True)[:kinds]) * guests
    return low, high


def cheapest_menu(stages: list[Stage], guests: int, rules: RuleSet) -> Decimal | None:
    """Каталожная стоимость самого дешёвого меню, которое допускают слоты шаблона.

    Нижняя граница, на которой стоит вердикт «невозможно». Сумма порций каждой категории
    задана правилом 1.12, поэтому дешевле всего — отдать все порции самым дешёвым за
    порцию строкам слота (их столько, сколько требует `count.min`). Запреты брифа здесь
    не применяются: оценка нарочно оптимистичная, чтобы бриф останавливался только тогда,
    когда его не собрать вообще никак.
    """
    min_output = rules.catalog.min_dish_output
    used: set[int] = set()
    cost = Decimal("0")
    for stage in stages:
        for slot in stage.slots:
            if not slot.carries_weight:
                continue
            rows = sorted(
                (
                    item
                    for item in slot.pool
                    if item.specific_price is not None and item.output > min_output
                    and item.id not in used
                ),
                key=lambda item: (item.price, item.id),
            )
            kinds = max(1, slot.spec.count.min)
            if slot.spec.required and len(rows) < kinds:
                return None
            if not rows:
                continue
            chosen = rows[:kinds]
            used.update(item.id for item in chosen)
            portions = (
                slot_portion_count(slot, guests) if slot.spec.kind == "shared"
                else slot_portions(slot, guests, max(1, slot.spec.count.min))
            )
            for item, quantity in zip(chosen, split_portions(portions, len(chosen)), strict=False):
                cost += item.price * quantity
    return cost


def richest_menu(
    stages: list[Stage], weight_target: Decimal, guests: int, rules: RuleSet
) -> Decimal:
    """Каталожная стоимость самого дорогого меню, которое допускают слоты шаблона.

    Зеркало `cheapest_menu` и такая же оптимистичная оценка. Нужна по той же причине, по
    которой нужен потолок веса: сумма порций задана (ответ 1.12), поэтому и деньги
    упираются в число категорий. Без этой цифры смета на 12 000 ₽/гость выглядит как
    ошибка подбора, хотя дороже этого шаблон физически не собирается — и менеджеру надо
    сказать не «не сошлось», а «по этому составу максимум столько».
    """
    min_output = rules.catalog.min_dish_output
    ratio = rules.catalog.max_portion_output_ratio
    cost = Decimal("0")
    for stage in stages:
        for slot in stage.slots:
            if not slot.carries_weight:
                continue
            portions = slot_portion_count(slot, guests)
            if portions <= 0:
                continue
            ceiling = None
            if slot.spec.kind == "food" and ratio > 0:
                ceiling = weight_target * stage.ratio * slot.weight_share / portions * ratio
            prices = [
                item.price
                for item in slot.pool
                if item.output > min_output
                and (ceiling is None or item.output <= ceiling)
            ]
            if prices:
                if slot.spec.kind == "shared":
                    cost += max(prices) * shared_bounds(slot, guests)[1] * max(1, slot.count_target)
                else:
                    kinds = min(max_kinds(slot, guests, rules), len(prices))
                    cost += sum(sorted(prices, reverse=True)[:kinds]) * guests
    return cost


def _verdict(target: Decimal, p: dict[int, Decimal]) -> Verdict:
    if target < p[5]:
        return "infeasible"
    if target < p[25]:
        return "lean"
    if target <= p[75]:
        return "normal"
    if target <= p[95]:
        return "premium"
    return "excess"


def check_feasibility(
    targets: Targets, stages: list[Stage], context: PlanningContext, trace: Trace
) -> Feasibility:
    min_output = context.rules.catalog.min_dish_output
    results: list[StageFeasibility] = []
    everything: list[Decimal] = []
    for stage in stages:
        values = _stage_values(stage, min_output)
        everything.extend(values)
        if not values:
            results.append(StageFeasibility(stage.format.value, "no_pool", 0))
            continue
        p = {share: percentile(values, share / 100) for share in (5, 25, 50, 75, 95)}
        results.append(
            StageFeasibility(stage.format.value, _verdict(targets.target_specific_base, p), len(values), p)
        )

    multiplier = commission_multiplier(targets.commission_percent)
    rules = context.rules
    reachable = achievable_weight(stages, targets.weight_target, targets.guests, rules)
    cheapest = cheapest_menu(stages, targets.guests, rules)
    richest = richest_menu(stages, targets.weight_target, targets.guests, rules)
    cost_reachable = (
        (cheapest or Decimal("0")) * multiplier + targets.ops_total,
        richest * multiplier + targets.ops_total,
    )
    # What the cost band still allows for food, in catalog prices.
    allowed = (targets.cost_band[1] - targets.ops_total) / multiplier
    fits = cheapest is not None and cheapest <= allowed
    if targets.food_budget <= 0:
        verdict: Verdict = "infeasible"
    else:
        verdict = max((r.verdict for r in results), key=lambda v: _ORDER[v], default="no_pool")
        # The percentile names the zone; only the cheapest menu decides the blocker.
        if verdict == "infeasible" and fits:
            verdict = "lean"
        elif verdict != "no_pool" and not fits:
            verdict = "infeasible"

    alternatives: dict[str, Decimal] = {}
    everything.sort()
    if everything:
        guests = Decimal(targets.guests)
        for share, label in ((5, "minimum"), (50, "median")):
            value = percentile(everything, share / 100) * multiplier
            needed = (targets.ops_total + targets.weight_target * value) / guests
            alternatives[f"budget_per_guest_{label}"] = needed.quantize(Decimal("1"), ROUND_CEILING)
            if targets.food_budget > 0:
                grams = targets.food_budget / value / guests
                alternatives[f"grams_per_guest_{label}"] = Decimal(math.floor(grams))

    feasibility = Feasibility(
        verdict=verdict,
        stages=results,
        alternatives=alternatives,
        weight_reachable=reachable,
        cost_reachable=cost_reachable,
    )
    trace.add(
        "feasibility",
        "verdict",
        inputs={"target_specific_base": targets.target_specific_base},
        outputs={
            "verdict": verdict,
            "stages": {r.stage: {"verdict": r.verdict, "pool": r.pool_size, **{f"p{k:02d}": v for k, v in r.percentiles.items()}} for r in results},
            "alternatives": alternatives,
            "cheapest_menu": cheapest.quantize(Decimal("1")) if cheapest is not None else None,
            "cheapest_menu_allowed": allowed.quantize(Decimal("1")),
            "weight_reachable": [value.quantize(Decimal("1")) for value in reachable],
            "cost_reachable": [value.quantize(Decimal("1")) for value in cost_reachable],
        },
        math=(
            "самое дешёвое меню по правилам шаблона — "
            + (f"{cheapest.quantize(Decimal('1'))} ₽" if cheapest is not None else "не собирается")
            + f" при {allowed.quantize(Decimal('1'))} ₽ на еду (в ценах каталога); "
            f"вес такого состава — от {reachable[0].quantize(Decimal('1'))} до "
            f"{reachable[1].quantize(Decimal('1'))} г"
        ),
    )
    guests = Decimal(targets.guests)
    low_reach, high_reach = reachable
    if high_reach > 0 and not low_reach <= targets.weight_target <= high_reach:
        # Не блокер: смета соберётся, но заявленной граммовки в ней не будет, и менеджер
        # должен увидеть, в каких границах она вообще возможна при этом числе категорий.
        trace.diagnose(
            DiagnosticCode.PORTION_RULE_WEIGHT_LIMIT,
            "warning",
            weight_target=targets.weight_target,
            grams_per_guest=targets.grams_per_guest,
            reachable=[low_reach, high_reach],
            reachable_grams_per_guest=[
                (low_reach / guests).quantize(Decimal("1")),
                (high_reach / guests).quantize(Decimal("1")),
            ],
            categories=sum(
                1 for stage in stages for slot in stage.slots if slot.carries_weight
            ),
        )

    if cost_reachable[1] > 0 and targets.budget_total > cost_reachable[1]:
        # Бюджет больше, чем этот состав способен стоить. Не ошибка подбора и не повод
        # выдумывать порции: столько категорий столько и стоит.
        trace.diagnose(
            DiagnosticCode.PORTION_RULE_BUDGET_LIMIT,
            "warning",
            budget_total=targets.budget_total,
            budget_per_guest=(targets.budget_total / guests).quantize(Decimal("1")),
            reachable=[value.quantize(Decimal("1")) for value in cost_reachable],
            reachable_per_guest=[
                (value / guests).quantize(Decimal("1")) for value in cost_reachable
            ],
            categories=sum(
                1 for stage in stages for slot in stage.slots if slot.carries_weight
            ),
        )

    payload = {
        "target_specific_base": targets.target_specific_base,
        "grams_per_guest": targets.grams_per_guest,
        "budget_per_guest": targets.budget_total / targets.guests,
        **alternatives,
    }
    if targets.food_budget <= 0:
        trace.diagnose(
            DiagnosticCode.FOOD_BUDGET_EXHAUSTED,
            "blocker",
            ops_total=targets.ops_total,
            budget_total=targets.budget_total,
            short_by=-targets.food_budget,
        )
    elif verdict in ("infeasible", "no_pool"):
        trace.diagnose(DiagnosticCode.INFEASIBLE_BRIEF, "blocker", **payload)
    elif verdict == "lean":
        trace.diagnose(DiagnosticCode.FEASIBILITY_LEAN, "warning", **payload)
    elif verdict == "premium":
        trace.diagnose(DiagnosticCode.FEASIBILITY_PREMIUM, "info", **payload)
    elif verdict == "excess":
        trace.diagnose(DiagnosticCode.FEASIBILITY_EXCESS, "warning", **payload)
    return feasibility
