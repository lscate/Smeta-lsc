"""Step 7: reconcile — the only balancer (04-planning-pipeline.md, шаг 7).

The one place in the project allowed to change a composition that is already built. It
works on the most violated axis (weight before money) and applies the action with the
greatest effect on it and the least damage to the other axis. Every applied action is a
trace step with the numbers.

Ответ заказчика 1.12 от 2026-09-19 забрал у него главный рычаг: сумма порций категории
равна числу гостей, и добирать вес или бюджет лишними порциями нельзя. Делится она между
видами только поровну (2026-09-21: «20 + 30 нельзя, либо 25 + 25, либо одно на 50»), так
что переноса порций между видами тоже нет. Осталось три действия, и ни одно не меняет
ни сумму, ни ровный делёж:

1. замена блюда внутри категории — на соседа по ₽/г, на край пула или на блюдо, которое
   закрывает разрыв по деньгам; количество строки при этом сохраняется;
2. ±1 вид в категории: сумма порций делится заново;
3. количество ассорти — у блюд в стол своя норма, и правило 1.12 их не касается.

Из-за этого вес перестал быть полностью управляемым: его выбирает выход блюда. Если
нужной граммовки в пуле нет, балансировщик не выдумывает порции, а оставляет диагноз.

What it may not touch: the brief's refusals (the candidates are already filtered), named
dishes, fixed quantities, shared plates beyond their portion range, and the minimum of
`ceil(0,3 × гостей)` portions of an ordinary position — and the wishes: no action may
leave a wish with fewer rows than its quota (or than it had, if it never reached it).
Otherwise the cheapest way to the budget is to trade the client's skewers back for a
pancake.

Not converged within `max_reconcile_steps` — not silence but a diagnosis: which axis,
by how much, what blocks it and the two options the manager has.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from itertools import product

from v2.core.estimate.models import EstimateLine, total_cost, total_weight
from v2.core.planning.fill import Selector, SlotState, near_duplicate, wish_quota
from v2.core.planning.skeleton import slot_portions, split_portions
from v2.core.planning.targets import Targets
from v2.core.planning.trace import DiagnosticCode, Trace

_ZERO = Decimal("0")
_EPSILON = Decimal("0.000001")
#: Order of preference among actions of equal effect (шаг 7: 1 → 2 → 3).
_RANK = {"quantity": 0, "swap": 1, "remove": 2, "add": 2}


@dataclass(frozen=True, slots=True)
class Action:
    kind: str
    slot: str
    lines: list[EstimateLine]
    description: str
    item_ids: tuple[int, ...]
    released: tuple[tuple[int, str], ...] = ()
    taken: tuple[int, ...] = ()


def _goal(
    declared: Decimal,
    band: tuple[Decimal, Decimal],
    reachable: tuple[Decimal, Decimal] | None,
) -> tuple[Decimal, tuple[Decimal, Decimal]]:
    """Цель, в которую можно попасть, и допуск вокруг неё.

    Сумма порций категории задана (ответ 1.12), поэтому у состава есть свои пол и потолок
    и по весу, и по деньгам. Гнаться за целью вне этих границ — значит проесть шаги
    балансировщика и вторую ось: премиальный фуршет так собирался из тяжёлой дешёвой еды.
    Приёмка (инварианты I1 и I2) остаётся при заявленных числах, и диагноз тоже.
    """
    if not reachable or reachable[1] <= 0 or reachable[0] <= declared <= reachable[1]:
        return declared, band
    goal = min(max(declared, reachable[0]), reachable[1])
    if declared <= 0 or goal <= 0:
        return declared, band
    low, high = band
    return goal, (goal * low / declared, goal * high / declared)


def _distance(value: Decimal, band: tuple[Decimal, Decimal]) -> Decimal:
    low, high = band
    if value < low:
        return low - value
    if value > high:
        return value - high
    return _ZERO


class Reconciler:
    def __init__(self, targets: Targets, selector: Selector, states: list[SlotState], trace: Trace) -> None:
        self.targets = targets
        # Цель по весу, в которую можно попасть. Если заявленной граммовки при этой сумме
        # порций не бывает (ответ 1.12), балансировщик целится в ближайшую достижимую
        # границу, а не проедает шаги и деньги на недостижимую: приёмка всё равно
        # останется при заявленной цифре и диагнозе с числами (инвариант I1).
        self.weight_goal, self.weight_band = _goal(
            targets.weight_target, targets.weight_band, targets.weight_reachable
        )
        self.cost_goal, self.cost_band = _goal(
            targets.budget_total, targets.cost_band, targets.cost_reachable
        )
        for name, goal, declared, reachable in (
            ("weight_goal", self.weight_goal, targets.weight_target, targets.weight_reachable),
            ("cost_goal", self.cost_goal, targets.budget_total, targets.cost_reachable),
        ):
            if goal != declared:
                trace.add(
                    "target",
                    name,
                    inputs={"declared": declared, "reachable": list(reachable or ())},
                    outputs={"goal": goal.quantize(Decimal("1"))},
                    math="заявленная цель вне достижимых границ состава: "
                    "балансировщик целится в ближайшую достижимую",
                )
        self.selector = selector
        self.states = {state.slot.key: state for state in states}
        self.trace = trace
        self.items = {item.id: item for state in states for item in state.candidates}
        #: Rows reconcile has taken out. They never come back in the same run: without
        #: this a swap A → B followed by B → A with a different quantity looks like two
        #: improvements and the balancer walks in circles until its step limit.
        self.tabu: set[int] = set()

    def _free(self, state: SlotState):
        return [item for item in self.selector.available(state.candidates) if item.id not in self.tabu]

    # ------------------------------------------------------------------ measures ----
    def violations(self, lines: list[EstimateLine]) -> tuple[Decimal, Decimal]:
        weight = total_weight(lines)
        cost = total_cost(lines)
        v_weight = _distance(weight, self.weight_band) / self.weight_goal if self.weight_goal else _ZERO
        v_cost = _distance(cost, self.cost_band) / self.cost_goal if self.cost_goal else _ZERO
        return v_weight, v_cost

    def target_errors(self, lines: list[EstimateLine]) -> tuple[Decimal, Decimal]:
        """Relative distance to the two *targets*, not merely to their allowed bands.

        The bands decide whether the finished estimate is acceptable.  They must not be
        the optimiser's objective: treating every point inside a ±10 % rectangle as
        equally good made reconcile stop at its first edge (for example 632 g for a
        700 g brief and 7 237 ₽ for an 8 000 ₽ brief).
        """
        weight = total_weight(lines)
        cost = total_cost(lines)
        e_weight = abs(weight - self.weight_goal) / self.weight_goal if self.weight_goal else _ZERO
        e_cost = abs(cost - self.cost_goal) / self.cost_goal if self.cost_goal else _ZERO
        return e_weight, e_cost

    # ------------------------------------------------------------------ actions -----
    def _adjustable(self, line: EstimateLine) -> SlotState | None:
        if line.is_ops or line.item_id is None or not line.counts_as_food_weight:
            return None
        return self.states.get(line.slot_key)

    def _actions(self, lines: list[EstimateLine], axis: str) -> list[Action]:
        weight = total_weight(lines)
        cost = total_cost(lines)
        weight_gap = self.weight_goal - weight
        cost_gap = self.cost_goal - cost
        actions: list[Action] = []
        per_slot: dict[str, list[int]] = {}
        for index, line in enumerate(lines):
            if line.slot_key in self.states:
                per_slot.setdefault(line.slot_key, []).append(index)

        for index, line in enumerate(lines):
            state = self._adjustable(line)
            if state is None:
                continue
            kinds = len(per_slot.get(line.slot_key, [])) or 1
            low, high = state.bounds(kinds)
            # 1. Количество ассорти остаётся свободным в своей норме. Для обычной еды
            # варианты количества генерируются целой категорией ниже: иначе одно
            # изменение превратит допустимые 25 + 25 в запрещённые 75 на 50 гостей.
            if state.portions is None and "fixed_quantity" not in line.locks:
                step = weight_gap / line.output if axis == "weight" else cost_gap / line.unit_price
                for fraction in (Decimal("1"), Decimal("0.5")):
                    wanted = int((line.quantity + step * fraction).to_integral_value())
                    new_qty = max(low, min(high, wanted))
                    if new_qty != line.quantity:
                        changed = list(lines)
                        changed[index] = line.with_quantity(Decimal(new_qty))
                        actions.append(Action("quantity", line.slot_key, changed,
                                              f"#{line.item_id} qty {line.quantity} → {new_qty}",
                                              (line.item_id,)))
            # 2. замена блюда внутри той же категории, количество строки сохраняется
            if not set(line.locks) & {"fixed_quantity", "named", "shared"}:
                actions.extend(self._swaps(lines, index, line, state, weight_gap, cost_gap))
            # 3a. один вид меньше: сумма порций делится заново
            present = per_slot.get(line.slot_key, [])
            if not set(line.locks) - {"preferred"} and len(present) > max(1, state.slot.spec.count.min):
                changed = [other for position, other in enumerate(lines) if position != index]
                changed = self._respread(changed, line.slot_key, state)
                actions.append(Action("remove", line.slot_key, changed,
                                      f"убрать #{line.item_id}, порции разделить заново", (line.item_id,),
                                      released=((line.item_id, line.name),)))

        # The client allows half or one serving of every kind, but a category total
        # only in whole guest servings.  Enumerate the small finite set at once so a
        # balancing action can never create 75 or 125 portions for 50 guests.
        for key, state in self.states.items():
            present = per_slot.get(key, [])
            if state.portions is None or not present:
                continue
            if any("fixed_quantity" in lines[index].locks for index in present):
                continue
            current = tuple(int(lines[index].quantity) for index in present)
            for quantities in self._category_quantities(state, len(present)):
                if quantities == current:
                    continue
                changed = list(lines)
                for index, quantity in zip(present, quantities, strict=True):
                    changed[index] = changed[index].with_quantity(Decimal(quantity))
                actions.append(Action(
                    "quantity", key, changed,
                    f"пересчитать порции категории: {' + '.join(map(str, current))} → "
                    f"{' + '.join(map(str, quantities))}",
                    tuple(lines[index].item_id for index in present if lines[index].item_id is not None),
                ))
        # 3b. один вид больше
        for key, state in self.states.items():
            slot = state.slot
            present = per_slot.get(key, [])
            if slot.spec.kind != "food" or not present:
                continue
            cap = min(state.kinds_cap, slot.spec.count.max or state.kinds_cap)
            if len(present) >= cap:
                continue
            chosen = [self.items[lines[i].item_id] for i in present if lines[i].item_id in self.items]
            free = self.selector.protein_candidates(slot, self._free(state), len(chosen))
            preferred = self.selector.pick(slot, free, chosen)
            # An extra kind can itself supply a full serving. Only trying the
            # minimum re-spread forces a two-step move (add, then raise every
            # quantity); the first step may worsen both targets and be rejected.
            premium = sorted(free, key=lambda item: (item.price, item.output, item.id), reverse=True)[:4]
            for item in {candidate.id: candidate for candidate in [preferred, *premium] if candidate}.values():
                if near_duplicate(item, chosen):
                    continue
                new_line = self.selector.line(slot, item, 1)
                # A category with a fixed quantity («салаты по 25») keeps its total: a new kind
                # may only share it, never arrive as a full serving on top.
                for full in (False,) if slot.fixed_quantity is not None else (False, True):
                    changed = (
                        [*lines, self.selector.line(slot, item, state.guests)]
                        if full else self._respread([*lines, new_line], key, state)
                    )
                    actions.append(Action(
                        "add", key, changed,
                        f"добавить #{item.id}, {'полная порция' if full else 'минимальный круг'}",
                        (item.id,), taken=(item.id,),
                    ))
        return actions

    def _category_quantities(self, state: SlotState, kinds: int) -> list[tuple[int, ...]]:
        """Valid half/full-serving vectors for an ordinary food category."""
        guests = state.guests
        if guests <= 0:
            return []
        half_low, half_high = divmod(guests, 2)
        choices = sorted({max(1, half_low), max(1, half_low + half_high), guests})
        return [
            quantities
            for quantities in product(choices, repeat=kinds)
            if sum(quantities) % guests == 0
        ]

    def _respread(self, lines: list[EstimateLine], slot_key: str, state: SlotState) -> list[EstimateLine]:
        """Give a changed category its smallest valid half/full-serving distribution."""
        if state.portions is None:
            return lines
        positions = [index for index, line in enumerate(lines) if line.slot_key == slot_key]
        if not positions:
            return lines
        quantities = split_portions(slot_portions(state.slot, state.guests, len(positions)), len(positions))
        result = list(lines)
        for position, quantity in zip(positions, quantities, strict=True):
            result[position] = result[position].with_quantity(Decimal(quantity))
        return result

    def _swaps(
        self,
        lines: list[EstimateLine],
        index: int,
        line: EstimateLine,
        state: SlotState,
        weight_gap: Decimal,
        cost_gap: Decimal,
    ) -> list[Action]:
        current = line.specific_price or _ZERO
        position = sum(1 for other in lines[:index] if other.slot_key == line.slot_key)
        free = sorted(
            (
                i
                for i in self.selector.protein_candidates(state.slot, self._free(state), position)
                if i.specific_price is not None
            ),
            key=lambda item: (item.specific_price, item.id),
        )
        cheaper = [i for i in free if i.specific_price < current]
        pricier = [i for i in free if i.specific_price > current]
        # Neighbours are useful for a small correction, but they are not enough for an
        # 8 000 ₽ / 400 g brief: walking from 4 ₽/g to 15 ₽/g one catalogue row at a
        # time exhausts the step budget.  Add direct jumps to both extremes, the slot's
        # target ₽/g, and the ₽/g that would close the current money gap while keeping
        # this line's grams.  `_best` still decides whether the jump improves both axes.
        anchors: list[Decimal] = []
        if state.slot.band_center is not None:
            anchors.append(state.slot.band_center)
        if line.weight > 0:
            desired_client = line.unit_price / line.output + cost_gap / line.weight
            anchors.append(desired_client / self.selector.multiplier)
        nearest = [
            min(free, key=lambda item, anchor=anchor: (abs(item.specific_price - anchor), item.id))
            for anchor in anchors
            if free
        ]
        jumps = ([free[0], free[-1]] if free else []) + nearest
        if "preferred" in line.locks and line.item_id in self.selector.items:
            wishes = self.selector.wishes_of(self.selector.items[line.item_id])
            jumps += [i for i in cheaper if set(self.selector.wishes_of(i)) & set(wishes)][:1]
            jumps += [i for i in reversed(pricier) if set(self.selector.wishes_of(i)) & set(wishes)][:1]
        options = {i.id: i for i in (*cheaper[-2:], *pricier[:2], *jumps)}
        # «Овощи крудите с соусом блю-чиз» рядом с «… с соусом Коктейль» — это один вид с
        # другим соусом. Подбор это правило знает (rank_key), и балансировщик обязан знать
        # его тоже: иначе почти-дубль возвращается в слот заменой.
        siblings = [
            self.items[other.item_id]
            for other in lines
            if other.slot_key == line.slot_key
            and other.item_id not in (None, line.item_id)
            and other.item_id in self.items
        ]
        actions: list[Action] = []
        for item in options.values():
            if near_duplicate(item, siblings):
                continue
            # Количество строки переезжает на новое блюдо как есть: менять его вместе с
            # заменой значило бы менять сумму порций категории (ответ 1.12). У ассорти
            # своя норма, и там количество по-прежнему можно пересчитать под вес.
            if state.portions is None:
                item_price = item.price * self.selector.multiplier
                quantities = {
                    int((line.weight / item.output).to_integral_value()),
                    int(((line.weight + weight_gap) / item.output).to_integral_value()),
                    int(((line.total + cost_gap) / item_price).to_integral_value()),
                    int(line.quantity),
                }
            else:
                quantities = {int(line.quantity)}
            kinds = sum(1 for other in lines if other.slot_key == line.slot_key)
            low, high = state.bounds(kinds)
            for wanted in quantities:
                qty = wanted if state.portions is not None else max(low, min(high, wanted))
                changed = list(lines)
                changed[index] = self.selector.line(state.slot, item, qty)
                actions.append(Action(
                    "swap", line.slot_key, changed,
                    f"#{line.item_id} ({current} ₽/г, {line.output} г) → "
                    f"#{item.id} ({item.specific_price} ₽/г, {item.output} г) × {qty}",
                    (line.item_id, item.id),
                    released=((line.item_id, line.name),), taken=(item.id,),
                ))
        return actions

    # ------------------------------------------------------------------ loop --------
    def run(self, lines: list[EstimateLine]) -> list[EstimateLine]:
        limit = self.selector.rules.selection.max_reconcile_steps
        steps = 0
        exhausted = False
        while True:
            v_weight, v_cost = self.violations(lines)
            e_weight, e_cost = self.target_errors(lines)
            if e_weight <= _EPSILON and e_cost <= _EPSILON:
                break
            if steps >= limit:
                exhausted = True
                break
            best = None
            # First enter the valid rectangle; once there, stay in it and approach its
            # centre.  This keeps an already valid menu valid while no longer treating
            # the whole ±10 % rectangle as one equally good point.
            if v_weight or v_cost:
                axes = ("weight", "cost") if v_weight >= v_cost else ("cost", "weight")
            else:
                axes = ("weight", "cost") if e_weight >= e_cost else ("cost", "weight")
            for axis in axes:
                primary = (
                    (v_weight if axis == "weight" else v_cost)
                    if v_weight or v_cost
                    else (e_weight if axis == "weight" else e_cost)
                )
                if primary <= _EPSILON:
                    continue
                best = self._best(
                    lines, axis, primary, v_weight, v_cost, e_weight, e_cost
                )
                if best is not None:
                    break
            if best is None:
                break
            _, action = best
            before_w, before_c = total_weight(lines), total_cost(lines)
            lines = action.lines
            for item_id, name in action.released:
                self.selector.release(item_id, name)
                self.tabu.add(item_id)
            for item_id in action.taken:
                self.selector.use(self.items[item_id])
            steps += 1
            self.trace.add(
                "reconcile",
                action.kind,
                slot=action.slot,
                inputs={"axis": axis, "step": steps},
                outputs={
                    "weight": total_weight(lines),
                    "cost": total_cost(lines),
                    "delta_weight": total_weight(lines) - before_w,
                    "delta_cost": total_cost(lines) - before_c,
                },
                math=action.description,
                items=list(action.item_ids),
            )
        self._diagnose(lines, exhausted, steps)
        return lines

    def _keeps_wishes(self, before: dict[int, int], lines: list[EstimateLine]) -> bool:
        after = self.selector.wish_counts(lines)
        preferences = self.selector.normalized.brief.preferences
        cap = self.selector.rules.selection.max_kinds_per_slot
        return all(
            after[index] >= min(count, wish_quota(preferences[index], cap))
            for index, count in before.items()
        )

    def _best(
        self,
        lines,
        axis: str,
        primary: Decimal,
        v_weight: Decimal,
        v_cost: Decimal,
        e_weight: Decimal,
        e_cost: Decimal,
    ):
        best: tuple | None = None
        wishes = self.selector.wish_counts(lines)
        for action in self._actions(lines, axis):
            if action.kind in ("swap", "remove") and not self._keeps_wishes(wishes, action.lines):
                continue
            new_v_weight, new_v_cost = self.violations(action.lines)
            new_e_weight, new_e_cost = self.target_errors(action.lines)
            outside = bool(v_weight or v_cost)
            new_primary = (
                (new_v_weight if axis == "weight" else new_v_cost)
                if outside
                else (new_e_weight if axis == "weight" else new_e_cost)
            )
            if new_primary >= primary - _EPSILON:
                continue
            # Once both values are in their allowed bands, improve the worst
            # relative target error first. A perfect weight must not freeze the
            # menu at the very bottom of the budget band.
            old_quality = (v_weight + v_cost, max(e_weight, e_cost), e_weight + e_cost)
            new_quality = (
                new_v_weight + new_v_cost,
                max(new_e_weight, new_e_cost),
                new_e_weight + new_e_cost,
            )
            if new_quality >= old_quality:
                continue
            score = (*new_quality, _RANK[action.kind], action.description)
            if best is None or score < best[0]:
                best = (score, action)
        return best

    # ------------------------------------------------------------------ diagnosis ---
    def _diagnose(self, lines: list[EstimateLine], exhausted: bool, steps: int) -> None:
        t = self.targets
        weight = total_weight(lines)
        cost = total_cost(lines)
        food_lines = [line for line in lines if line.counts_as_food_weight]
        food_cost = total_cost(food_lines)
        per_gram = food_cost / weight if weight > 0 else t.target_specific
        guests = Decimal(t.guests)
        low_w, high_w = t.weight_band
        low_c, high_c = t.cost_band

        def ceil(value: Decimal) -> Decimal:
            return value.quantize(Decimal("1"), ROUND_CEILING)

        stuck_max = sorted({line.slot_key for line in food_lines if self._at(line, "max", lines)})
        stuck_min = sorted({line.slot_key for line in food_lines if self._at(line, "min", lines)})
        common = {"steps": steps, "grams_per_guest": (weight / guests).quantize(Decimal("1")),
                  "budget_per_guest": (cost / guests).quantize(Decimal("1"))}
        if weight < low_w:
            short = low_w - weight
            self.trace.diagnose(DiagnosticCode.WEIGHT_UNDER, "warning", weight=weight, band=[low_w, high_w],
                                short_by=short, slots_at_max=stuck_max,
                                raise_budget_by=ceil(short * per_gram),
                                lower_grams_to=(weight / guests).quantize(Decimal("1")), **common)
        elif weight > high_w:
            excess = weight - high_w
            self.trace.diagnose(DiagnosticCode.WEIGHT_OVER, "warning", weight=weight, band=[low_w, high_w],
                                over_by=excess, slots_at_min=stuck_min,
                                raise_grams_to=(weight / guests).quantize(Decimal("1")), **common)
        if cost > high_c:
            over = cost - high_c
            self.trace.diagnose(DiagnosticCode.BUDGET_OVER, "warning", cost=cost, band=[low_c, high_c],
                                over_by=over, raise_budget_by=ceil(cost - t.budget_total),
                                lower_grams_by=Decimal(math.ceil(over / per_gram / guests)) if per_gram else None,
                                **common)
        elif cost < low_c:
            under = low_c - cost
            self.trace.diagnose(DiagnosticCode.BUDGET_UNDER, "info", cost=cost, band=[low_c, high_c],
                                under_by=under, lower_budget_to=ceil(cost),
                                raise_grams_by=Decimal(math.ceil(under / per_gram / guests)) if per_gram else None,
                                **common)
        if exhausted:
            self.trace.diagnose(DiagnosticCode.RECONCILE_EXHAUSTED, "warning", steps=steps)

    def _at(self, line: EstimateLine, end: str, lines: list[EstimateLine]) -> bool:
        state = self.states.get(line.slot_key)
        if state is None:
            return False
        kinds = sum(1 for other in lines if other.slot_key == line.slot_key)
        low, high = state.bounds(kinds)
        return line.quantity >= high if end == "max" else line.quantity <= low


def reconcile(lines: list[EstimateLine], targets: Targets, selector: Selector, states: list[SlotState], trace: Trace) -> list[EstimateLine]:
    return Reconciler(targets, selector, states, trace).run(lines)
