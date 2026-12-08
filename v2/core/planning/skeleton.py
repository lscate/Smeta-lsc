"""Step 4: brief → slots (04-planning-pipeline.md, шаг 4).

The template is the format; the brief modifies it by pure transformations, each written
to the trace: a refusal removes a slot and its share is redistributed, a wish raises the
number of kinds, a request switches an optional slot on, a client refusal takes a group
off the table. There is no `if format == …` anywhere below.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from decimal import Decimal

from v2.core import text_match
from v2.core.catalog.models import MenuItem
from v2.core.formats import EventFormat
from v2.core.planning.brief import NormalizedBrief
from v2.core.planning.context import PlanningContext
from v2.core.planning.matching import BriefMatcher, matches_item, matches_title
from v2.core.planning.trace import DiagnosticCode, Trace
from v2.core.rules.models import ONE, RuleSet, SlotSpec, share
from v2.core.rules.validation import redistribute


@dataclass(slots=True)
class ActiveSlot:
    """A slot of this particular plan: the template's spec plus what the brief did to it."""

    stage: EventFormat
    spec: SlotSpec
    pool: list[MenuItem]
    count_target: int
    weight_share: Decimal = Decimal("0")
    cost_share: Decimal = Decimal("0")
    fixed_quantity: Decimal | None = None
    groups: list[str] = field(default_factory=list)
    #: Indexes into `brief.preferences` of the wishes this slot is home to: its title
    #: names them («побольше брускетт») or they were routed here by the pool.
    wishes: set[int] = field(default_factory=set)
    # Filled by allocate.
    weight_target: Decimal = Decimal("0")
    budget: Decimal = Decimal("0")
    band: tuple[Decimal, Decimal] | None = None
    band_center: Decimal | None = None
    #: Сумма порций категории (ответ 1.12) и то, что из неё следует: сколько должна
    #: весить и стоить одна порция, чтобы слот попал в свою долю веса и денег.
    portions: int = 0
    output_target: Decimal | None = None
    price_target: Decimal | None = None

    @property
    def key(self) -> str:
        return f"{self.stage.value}.{self.spec.key}"

    @property
    def carries_weight(self) -> bool:
        return self.spec.carries_weight


def slot_portions(slot: ActiveSlot, guests: int, kinds: int | None = None) -> int:
    """Minimum valid total for a food category.

    A row is half or one guest serving.  A category is allowed only whole guest
    servings, never 1.5 or 2.5: on 50 guests, two rows start at 25 + 25, three at
    50 + 25 + 25, four at 25 × 4.  More whole rounds may be added by reconcile, but
    this function supplies the smallest valid total for the chosen number of kinds.
    """
    if slot.fixed_quantity is not None:
        return max(1, int(slot.fixed_quantity))
    count = max(1, kinds if kinds is not None else slot.count_target)
    return max(1, guests * math.ceil(count / 2))


def split_portions(total: int, kinds: int) -> list[int]:
    """Smallest half-serving distribution that totals whole guest servings.

    `total` is a multiple of the guest count and has been produced by
    :func:`slot_portions`.  For an odd count, one item receives a full guest serving;
    all other items receive halves.  Odd guest counts keep the one-portion remainder
    in a half pair (51 → 26 + 25), never inventing a fractional dish.
    """
    kinds = max(1, kinds)
    rounds = math.ceil(kinds / 2)
    guests, remainder = divmod(total, rounds)
    if remainder:
        # Fixed quantities do not use this path.  Keep a deterministic, whole-number
        # fallback rather than silently dropping portions.
        base, rest = divmod(total, kinds)
        return [base + (1 if index < rest else 0) for index in range(kinds)]
    low, odd = divmod(guests, 2)
    halves = [low + 1, low] if odd else [low, low]
    result: list[int] = []
    if kinds % 2:
        result.append(guests)
    while len(result) < kinds:
        result.extend(halves)
    return result[:kinds]


def split_bounds(total: int, kinds: int) -> tuple[int, int]:
    """Bounds of the valid initial half/full-serving distribution."""
    portions = split_portions(total, kinds)
    return min(portions), max(portions)


def max_kinds(slot: ActiveSlot, guests: int, rules: RuleSet) -> int:
    """Потолок числа видов: норма подбора и минимум порций одного вида.

    Сумма порций категории фиксирована, поэтому каждый лишний вид делает порции мельче:
    при 0,15 и пятидесяти гостях вид тоньше семи порций — это уже не еда.
    """
    cap = max(1, rules.selection.max_kinds_per_slot)
    if slot.spec.count.max:
        cap = min(cap, slot.spec.count.max)
    floor_portions = max(1, math.ceil(guests * rules.weight.minimum_menu_portion_ratio))
    # Every kind has at least half a guest serving; the template's own count limit is
    # normally the meaningful ceiling, while this retains the configured safety floor.
    by_minimum = max(1, (guests // 2) // floor_portions * 2)
    return max(1, min(cap, by_minimum))


def shared_bounds(slot: ActiveSlot, guests: int) -> tuple[int, int]:
    """Блюда в стол: старт ceil(гости/10), потолок ceil(гости/5).

    Ассорти под правило «порций ровно N» не подпадают — у них своя норма (ответ 1.18
    прямо выводит блюда в стол из правил категории), и это единственное количество,
    которое балансировщику остаётся двигать.
    """
    portion = slot.spec.portion.per_guest
    low = max(1, math.ceil(guests * portion.min))
    high = max(low, math.ceil(guests * portion.max))
    return low, high


@dataclass(slots=True)
class Stage:
    format: EventFormat
    slots: list[ActiveSlot]
    #: Share of the whole event's weight and food money this stage carries.
    ratio: Decimal = ONE


#: The optional slots with this trigger join when the budget is on the edge: the verdict
#: of step 3 is `lean` or `infeasible`. Cheap filling food (pies on a buffet) is what made
#: v1 reach 700 г/гость at 3 000 ₽, and a template states it instead of a code branch.
LEAN_TRIGGER = "lean_budget"


def _triggers(
    normalized: NormalizedBrief,
    matcher: BriefMatcher,
    slots: list[SlotSpec],
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    """Trigger → what raised it. A wish naming an optional slot raises that slot."""
    brief = normalized.brief
    raised: dict[str, str] = dict(extra or {})
    if brief.include_desserts:
        raised["desserts"] = "include_desserts"
    if any(brief.shared_plates.values()):
        raised["shared_plates"] = "shared_plates"
    for code in sorted(matcher.requested_codes):
        raised.setdefault(code, f"запрошена группа «{code}»")
    for slot in slots:
        if not slot.is_optional or slot.optional_trigger in raised:
            continue
        for constraint in brief.preferences:
            if matches_title(slot.title, constraint):
                raised[slot.optional_trigger] = f"пожелание «{constraint.raw}»"
    if brief.include_desserts is False:
        # «Десерты не нужны» wins over a wish that happens to mention one.
        raised.pop("desserts", None)
    return raised


def _fixed_quantity(slot: SlotSpec, fixed: dict[str, Decimal]) -> tuple[str, Decimal] | None:
    for label, quantity in fixed.items():
        terms = text_match.terms(label)
        if terms and (text_match.matches(slot.title, terms) or label.strip() == slot.key):
            return label, Decimal(quantity)
    return None


def build_stage(
    event_format: EventFormat,
    normalized: NormalizedBrief,
    context: PlanningContext,
    matcher: BriefMatcher,
    trace: Trace,
    extra_triggers: dict[str, str] | None = None,
) -> Stage:
    template = context.templates[event_format]
    brief = normalized.brief
    pools = context.pools.get(event_format, {})
    raised = _triggers(normalized, matcher, template.slots, extra_triggers)
    refused_plates = {name.casefold() for name, on in brief.shared_plates.items() if on is False}

    active: list[ActiveSlot] = []
    dropped: set[str] = set()
    for spec in template.slots:
        key = f"{event_format.value}.{spec.key}"
        if spec.is_optional and spec.optional_trigger not in raised:
            trace.add("skeleton", "slot_off", slot=key, inputs={"trigger": spec.optional_trigger})
            continue
        if spec.is_optional:
            trace.add(
                "skeleton",
                "slot_added",
                slot=key,
                inputs={"trigger": spec.optional_trigger, "by": raised[spec.optional_trigger]},
            )
        refusal = next((c for c in brief.exclusions if matches_title(spec.title, c)), None)
        if refusal is not None:
            dropped.add(spec.key)
            trace.add("skeleton", "slot_removed", slot=key, inputs={"exclusion": refusal.raw})
            trace.diagnose(
                DiagnosticCode.SLOT_REMOVED, "info", key, exclusion=refusal.raw, title=spec.title
            )
            continue

        slot = ActiveSlot(
            stage=event_format,
            spec=spec,
            pool=list(pools.get(spec.key, [])),
            count_target=spec.count.target,
            groups=list(spec.groups),
        )
        for index, constraint in enumerate(brief.preferences):
            if not matches_title(spec.title, constraint):
                continue
            slot.wishes.add(index)
            before = slot.count_target
            wanted = before + (1 if constraint.priority == "more" else 0)
            if constraint.minimum_positions:
                wanted = max(wanted, constraint.minimum_positions)
            slot.count_target = spec.count.clamp(wanted) if spec.count.max else wanted
            if slot.count_target != before:
                trace.add(
                    "skeleton",
                    "count_changed",
                    slot=key,
                    inputs={"preference": constraint.raw},
                    outputs={"count": slot.count_target},
                    math=f"count {before} → {slot.count_target}",
                )
        fixed = _fixed_quantity(spec, brief.fixed_quantities)
        if fixed is not None:
            slot.fixed_quantity = fixed[1]
            trace.add(
                "skeleton",
                "portion_fixed",
                slot=key,
                inputs={"fixed_quantity": fixed[0]},
                outputs={"quantity": fixed[1]},
            )
        if spec.kind == "shared" and refused_plates:
            kept = [group for group in slot.groups if group.casefold() not in refused_plates]
            for group in slot.groups:
                if group not in kept:
                    trace.add("skeleton", "shared_group_off", slot=key, inputs={"group": group, "by": "client"})
            slot.groups = kept
            slot.count_target = min(slot.count_target, len(kept))
            if not kept:
                dropped.add(spec.key)
                trace.add("skeleton", "slot_removed", slot=key, inputs={"reason": "все группы отключены клиентом"})
                continue
        active.append(slot)

    _route_wishes(active, normalized, template.slots, trace)
    _cap_kinds(active, normalized.guests, context.rules, trace)
    _apply_shares(active, dropped, trace, event_format)
    return Stage(format=event_format, slots=active)


def _cap_kinds(active: list[ActiveSlot], guests: int, rules: RuleSet, trace: Trace) -> None:
    """Apply the template and configurable safety ceiling, not an arbitrary two-kind cap."""
    for slot in active:
        if slot.spec.kind != "food":
            continue
        cap = max_kinds(slot, guests, rules)
        if slot.count_target <= cap:
            continue
        before = slot.count_target
        slot.count_target = max(min(slot.spec.count.min, cap), cap)
        trace.add(
            "skeleton",
            "count_capped",
            slot=slot.key,
            inputs={
                "max_kinds_per_slot": rules.selection.max_kinds_per_slot,
                "portions": slot_portions(slot, guests),
            },
            outputs={"count": slot.count_target},
            math=f"count {before} → {slot.count_target}: предел видов категории",
        )


def _route_wishes(
    active: list[ActiveSlot], normalized: NormalizedBrief, specs: list[SlotSpec], trace: Trace
) -> None:
    """«Побольше шашлычков» names no slot: it goes to the slot whose pool holds most of them.

    Without this a wish that is not a slot title only nudges the ranking, and «побольше»
    changes nothing — on the reference buffet the skewers lost to a pancake.
    """
    for index, constraint in enumerate(normalized.brief.preferences):
        if constraint.scope == "dish" or any(matches_title(spec.title, constraint) for spec in specs):
            continue
        if constraint.priority != "more" and not constraint.minimum_positions:
            continue
        counted = [
            (sum(1 for item in slot.pool if matches_item(item, constraint)), -position, slot)
            for position, slot in enumerate(active)
            if slot.spec.kind == "food" and slot.fixed_quantity is None
        ]
        matching, _, slot = max(counted, default=(0, 0, None), key=lambda row: row[:2])
        if slot is None or not matching:
            continue
        slot.wishes.add(index)
        before = slot.count_target
        wanted = before + (1 if constraint.priority == "more" else 0)
        if constraint.minimum_positions:
            wanted = max(wanted, constraint.minimum_positions)
        slot.count_target = slot.spec.count.clamp(wanted) if slot.spec.count.max else wanted
        if slot.count_target != before:
            trace.add(
                "skeleton",
                "count_changed",
                slot=slot.key,
                inputs={"preference": constraint.raw, "routed_by": "pool", "matching_rows": matching},
                outputs={"count": slot.count_target},
                math=f"count {before} → {slot.count_target} (в пуле {matching} подходящих строк)",
            )


def _apply_shares(active: list[ActiveSlot], dropped: set[str], trace: Trace, stage: EventFormat) -> None:
    """Σ over the weight-bearing active slots back to exactly 1 (инвариант I8)."""
    weights = redistribute([slot.spec for slot in active], set())
    template_total = sum(
        (slot.spec.weight_share for slot in active if slot.carries_weight), Decimal("0")
    )
    for slot in active:
        slot.weight_share = weights.get(slot.spec.key, Decimal("0"))
    cost_total = sum(
        (slot.spec.effective_cost_share for slot in active if slot.carries_weight), Decimal("0")
    )
    for slot in active:
        if slot.carries_weight and cost_total > 0:
            slot.cost_share = share(slot.spec.effective_cost_share / cost_total)
    if dropped or template_total != ONE:
        trace.add(
            "skeleton",
            "shares_redistributed",
            slot=stage.value,
            inputs={"removed": sorted(dropped), "sum_before": template_total},
            outputs={slot.key: slot.weight_share for slot in active if slot.carries_weight},
            math=f"каждая доля / {template_total}",
        )


def has_trigger(normalized: NormalizedBrief, context: PlanningContext, trigger: str) -> bool:
    return any(
        slot.optional_trigger == trigger
        for event_format in normalized.formats
        for slot in context.templates[event_format].slots
    )


def build_skeleton(
    normalized: NormalizedBrief,
    context: PlanningContext,
    matcher: BriefMatcher,
    trace: Trace,
    extra_triggers: dict[str, str] | None = None,
) -> list[Stage]:
    stages = [
        build_stage(event_format, normalized, context, matcher, trace, extra_triggers)
        for event_format in normalized.formats
    ]
    # Several stages share one weight target and one food budget, in proportion to the
    # default grams of each format: a welcome buffet before a banquet is the lighter part.
    grams = {
        stage.format: context.templates[stage.format].default_grams_per_guest for stage in stages
    }
    total = sum(grams.values(), Decimal("0"))
    for stage in stages:
        stage.ratio = grams[stage.format] / total if total > 0 else ONE / len(stages)
    if len(stages) > 1:
        trace.add(
            "skeleton",
            "stages_split",
            outputs={stage.format.value: stage.ratio.quantize(Decimal("0.0001")) for stage in stages},
            math=" : ".join(f"{grams[s.format]} г" for s in stages),
        )
    return stages
