"""Step 5: weight, money and the ₽/г corridor of each slot (04, шаг 5).

The corridor *is* the offer level — computed from the money instead of guessed from
three thresholds of budget per guest. At 12 000 ₽ per guest and 900 г the corridor moves
the selection to the expensive end by itself.
"""

from __future__ import annotations

from decimal import Decimal

from v2.core.estimate.models import commission_multiplier
from v2.core.planning.skeleton import Stage, shared_bounds, slot_portions
from v2.core.planning.targets import STEP, Targets
from v2.core.planning.trace import Trace
from v2.core.rules.models import RuleSet


def shared_portions(slot, guests: int) -> int:
    """Блюда в стол считаются на группу: стартовое количество каждой из них."""
    return shared_bounds(slot, guests)[0] * max(1, slot.count_target)


def allocate(stages: list[Stage], targets: Targets, rules: RuleSet, trace: Trace) -> None:
    multiplier = commission_multiplier(targets.commission_percent)
    guests = targets.guests
    band = rules.selection.slot_band
    for stage in stages:
        stage_weight = targets.weight_target * stage.ratio
        stage_budget = targets.food_budget * stage.ratio
        for slot in stage.slots:
            if not slot.carries_weight:
                continue
            slot.weight_target = stage_weight * slot.weight_share
            slot.budget = stage_budget * slot.cost_share
            # Количество порций категории задано правилом 1.12, поэтому доля веса и
            # доля денег превращаются в требование к одной порции: столько-то граммов
            # и столько-то рублей. Вес слота теперь выбирается блюдом, а не количеством.
            slot.portions = (
                shared_portions(slot, guests)
                if slot.spec.kind == "shared"
                else slot_portions(slot, guests)
            )
            if slot.portions > 0:
                slot.output_target = slot.weight_target / slot.portions
                slot.price_target = slot.budget / slot.portions / multiplier
            if slot.weight_target > 0 and slot.budget > 0:
                center = (slot.budget / slot.weight_target / multiplier).quantize(STEP)
                slot.band_center = center
                slot.band = ((center * (1 - band)).quantize(STEP), (center * (1 + band)).quantize(STEP))
            trace.add(
                "allocate",
                "slot_targets",
                slot=slot.key,
                inputs={"weight_share": slot.weight_share, "cost_share": slot.cost_share},
                outputs={
                    "weight_target": slot.weight_target.quantize(Decimal("1")),
                    "budget": slot.budget.quantize(Decimal("1")),
                    "band": list(slot.band) if slot.band else None,
                    "portions": slot.portions,
                    "output_target": slot.output_target.quantize(Decimal("1")) if slot.output_target else None,
                    "price_target": slot.price_target.quantize(Decimal("1")) if slot.price_target else None,
                },
                math=(
                    f"вес {stage_weight.quantize(Decimal('1'))} × {slot.weight_share}; "
                    f"деньги {stage_budget.quantize(Decimal('1'))} × {slot.cost_share}; "
                    f"₽/г центр {slot.band_center} ± {band * 100}%; "
                    f"{slot.portions} порций на категорию"
                ),
            )
