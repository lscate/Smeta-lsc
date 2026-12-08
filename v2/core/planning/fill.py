"""Step 6: filling the slots (04-planning-pipeline.md, шаг 6).

Hard filters come first and nothing later undoes them: the brief's refusals, on-request
groups nobody asked for, rows lighter than `min_dish_output` (ingredients, not dishes),
and anything already used — by id or by normalized name.

A client's wish outranks all of them. «Шашлычки на горячее» at 4,2 ₽/г in a slot whose
corridor ends at 3,3 is still the client's word, and the corridor is only our way of
spreading the money: reconcile pays for the wish with the rest of the menu. The wish has
a quota — one row, three for «побольше», or its `minimum_positions` — and once it is met
the wish stops outranking anything, so «больше шашлычков» is not «одни шашлычки».

A wish that names a slot («побольше брускетт») or was routed to one by the skeleton
counts only there: otherwise a bruschetta at 13 ₽/г takes a place in «Горячее» because
the wish for bruschettas was still open. A wish without a home counts across the plan.

The soft ones — the slot's ₽/г corridor, the price ceiling of one position, the price
spread of a banquet category — do not remove a row, they rank it lower. A candidate that
breaks a soft limit is taken only when the ones that keep it have run out, and that is
written into the trace and the diagnostics. So a narrow corridor thins the choice instead
of silently emptying a slot, and nobody has to guess why an expensive dish is there.

Quantity is constrained rather than freely rounded. One ordinary row is a half or full
guest serving and the category total is a whole number of guest servings: on 50 guests,
25 + 25 and 50 + 50 are valid while 75 and 125 are not. Reconcile changes a whole
category only through those valid vectors.
"""

from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal

from v2.core import text_match
from v2.core.catalog.models import MenuItem, Protein, normalize
from v2.core.estimate.models import EstimateLine, commission_multiplier, with_commission
from v2.core.planning.brief import MenuConstraint, NormalizedBrief
from v2.core.planning.matching import BriefMatcher, matches_item
from v2.core.planning.skeleton import (
    ActiveSlot,
    Stage,
    max_kinds,
    shared_bounds,
    slot_portions,
    split_bounds,
    split_portions,
)
from v2.core.planning.trace import DiagnosticCode, Trace
from v2.core.rules.models import RuleSet

_ROUNDING = {"ceil": ROUND_CEILING, "round": ROUND_HALF_UP, "floor": ROUND_FLOOR}
#: «нечётная позиция мясу, чётная рыбе» (04, шаг 6, п. 3).
_ALTERNATE = (Protein.MEAT, Protein.FISH)
#: Share of common name stems above which two rows are one dish with another sauce:
#: «Овощи крудите с соусом блю-чиз» and «… с соусом Коктейль» share 9 stems of 12.
#: Two bruschettas with different toppings share 2 of 5 and stay distinct.
_NEAR_DUPLICATE = 0.6
#: The leading part of `rank_key` a seeded variation may not cross: wish, soft limits,
#: near duplicate, hit, premium ingredient, wish weight, protein.
_TIER = 7
#: Шаг, которым сравнивается попадание порции в слот. Грубее самих величин: иначе
#: разница в пять граммов перебивала бы близость к коридору ₽/г.
_OUTPUT_STEP = Decimal("0.1")


def wish_quota(constraint: MenuConstraint, cap: int | None = None) -> int:
    """How many rows of one slot a wish claims before it stops outranking the rest.

    «Побольше» means three kinds. The template's `count.max`, not a global two-kind
    shortcut, is the effective upper bound.
    """
    wanted = constraint.minimum_positions or (3 if constraint.priority == "more" else 1)
    return min(wanted, cap) if cap else wanted


def wish_weight(constraint: MenuConstraint) -> int:
    """«Побольше» weighs double. Deliberately not the fuzzy name score: that one prefers
    short names, and «Шашлычок из телятины» beat the cheaper «Мини-шашлычок куриный …»
    for no reason a manager could see."""
    return 2 if constraint.priority == "more" else 1


def near_duplicate(item: MenuItem, chosen: list[MenuItem]) -> bool:
    stems = set(text_match.terms(item.name))
    for other in chosen:
        theirs = set(text_match.terms(other.name))
        union = stems | theirs
        if union and len(stems & theirs) / len(union) >= _NEAR_DUPLICATE:
            return True
    return False


@dataclass(slots=True)
class SlotState:
    """A filled slot, kept for reconcile: its candidates, its portions and its bounds.

    `portions` — сумма порций категории. Она неприкосновенна: балансировщик может
    менять число видов, но не сумму (ответ 1.12), и делит её между видами только
    поровну.
    Для блюд в стол сумма не задана (`None`) — у ассорти своя норма на группу.
    """

    slot: ActiveSlot
    #: After the hard filters, before «already used». Sorted by ₽/г.
    candidates: list[MenuItem]
    min_qty: int
    max_qty: int
    rejected: list[dict] = field(default_factory=list)
    #: Сумма порций категории; `None` у блюд в стол — у ассорти норма на группу.
    portions: int | None = None
    kinds_cap: int = 1
    rules: RuleSet | None = None
    guests: int = 0

    def bounds(self, kinds: int) -> tuple[int, int]:
        """Границы одного вида при данном числе видов."""
        if self.portions is None or self.rules is None:
            return self.min_qty, self.max_qty
        return split_bounds(self.portions, kinds)


class Selector:
    """Shared state of one plan's selection: what is used, the seed, the soft limits."""

    def __init__(
        self,
        normalized: NormalizedBrief,
        rules: RuleSet,
        matcher: BriefMatcher,
        commission: Decimal,
    ) -> None:
        self.normalized = normalized
        self.rules = rules
        self.matcher = matcher
        self.guests = normalized.guests
        self.seed = normalized.seed
        self.commission = commission
        self.multiplier = commission_multiplier(self.commission)
        self.price_cap = (
            normalized.budget_per_guest * rules.money.max_dish_price_share
        )
        self.used_ids: set[int] = set()
        self.used_names: set[str] = set()
        self.named = [c for c in normalized.brief.preferences if c.scope == "dish"]
        self.wishes = [c for c in normalized.brief.preferences if c.scope != "dish"]
        #: Wish index → the slot it lives in; see `set_homes`.
        self.homes: dict[int, str] = {}
        #: Every row placed so far, for the quota of a wish without a home slot.
        self.picked: dict[int, MenuItem] = {}
        self.items: dict[int, MenuItem] = {}
        self._wish_cache: dict[int, tuple[int, ...]] = {}
        #: «с выездом повара» автоподбор не ставит ни в одном формате (ответ заказчика
        #: 1.7 от 2026-09-19): наличие повара в смете права на такое блюдо не даёт.
        #: Остаётся только явная просьба — названное блюдо или пожелание.
        self.cook_marker = (
            "" if rules.staff.cook_items_by_default else normalize(rules.staff.cook_item_marker)
        )

    # ----------------------------------------------------------------- hard filters --
    def hard_filter(self, slot: ActiveSlot) -> tuple[list[MenuItem], list[dict]]:
        kept: list[MenuItem] = []
        rejected: list[dict] = []
        min_output = self.rules.catalog.min_dish_output
        # Сумма порций категории фиксирована (ответ 1.12), поэтому строка тяжелее
        # нескольких целевых порций — не порция, а блюдо на стол: каждому гостю по
        # запеканке в 975 г балансировщик выдавать не должен.
        ceiling = (
            slot.output_target * self.rules.catalog.max_portion_output_ratio
            if slot.spec.kind == "food" and slot.output_target
            else None
        )
        for item in slot.pool:
            if slot.spec.filters.proteins_include and item.protein not in slot.spec.filters.proteins_include:
                rejected.append({"item_id": item.id, "reason": "белок не входит в состав слота"})
                continue
            if item.protein in slot.spec.filters.proteins_exclude:
                rejected.append({"item_id": item.id, "reason": f"белок {item.protein.value} запрещён для слота"})
                continue
            if slot.carries_weight and item.output <= min_output:
                rejected.append({"item_id": item.id, "reason": f"выход {item.output} ≤ {min_output} г — ингредиент"})
                continue
            if ceiling and item.output > ceiling:
                rejected.append({
                    "item_id": item.id,
                    "reason": f"выход {item.output} г > {ceiling.quantize(Decimal('1'))} г — "
                    "это блюдо на стол, а не порция гостю",
                })
                continue
            if self.cook_marker and self.cook_marker in normalize(item.name) and not self.requested(item):
                rejected.append({"item_id": item.id, "reason": "блюдо с выездом повара — только по явной просьбе"})
                continue
            refusal = self.matcher.refusal(item, set(slot.spec.allow_on_request_groups))
            if refusal is not None:
                rejected.append({"item_id": item.id, "reason": f"{refusal.source}: {refusal.detail}"})
                continue
            kept.append(item)
        kept.sort(key=lambda i: (i.specific_price or Decimal("0"), i.id))
        return kept, rejected

    def requested(self, item: MenuItem) -> bool:
        """Клиент назвал это блюдо сам — словом в пожеланиях или названием позиции."""
        return any(
            matches_item(item, constraint) for constraint in self.normalized.brief.preferences
        )

    def available(self, candidates: list[MenuItem]) -> list[MenuItem]:
        return [
            item
            for item in candidates
            if item.id not in self.used_ids and normalize(item.name) not in self.used_names
        ]

    def protein_candidates(self, slot: ActiveSlot, candidates: list[MenuItem], position: int) -> list[MenuItem]:
        """Keep an alternate meat/fish slot balanced whenever its pool permits it."""
        if slot.spec.filters.protein != "alternate" or not self.rules.selection.protein_balance:
            return candidates
        wanted = _ALTERNATE[position % len(_ALTERNATE)]
        matching = [item for item in candidates if item.protein is wanted]
        return matching or candidates

    def use(self, item: MenuItem) -> None:
        self.used_ids.add(item.id)
        self.used_names.add(normalize(item.name))
        self.picked[item.id] = item
        self.items[item.id] = item

    def release(self, item_id: int, name: str) -> None:
        self.used_ids.discard(item_id)
        self.used_names.discard(normalize(name))
        self.picked.pop(item_id, None)

    # ----------------------------------------------------------------- soft limits ---
    def soft_level(self, slot: ActiveSlot, item: MenuItem, anchor: Decimal | None) -> int:
        """0 — within every soft limit. Each broken one pushes the row further back."""
        level = 0
        if slot.band and item.specific_price is not None:
            low, high = slot.band
            if not low <= item.specific_price <= high:
                level += 1
        if self.price_cap and with_commission(item.price, self.commission) > self.price_cap:
            level += 2
        if anchor is not None and self._spread_applies(slot):
            ratio = self.rules.money.price_spread_ratio
            if abs(item.price - anchor) > anchor * ratio:
                level += 1
        return level

    def _spread_applies(self, slot: ActiveSlot) -> bool:
        return slot.stage in self.rules.money.price_spread_formats and slot.spec.kind == "food"

    def soft_reasons(self, slot: ActiveSlot, item: MenuItem, anchor: Decimal | None) -> list[str]:
        reasons: list[str] = []
        if slot.band and item.specific_price is not None:
            low, high = slot.band
            if item.specific_price < low:
                reasons.append(f"₽/г {item.specific_price} < коридора {low}")
            elif item.specific_price > high:
                reasons.append(f"₽/г {item.specific_price} > коридора {high}")
        if self.price_cap and with_commission(item.price, self.commission) > self.price_cap:
            reasons.append(f"цена {with_commission(item.price, self.commission)} > потолка {self.price_cap.quantize(Decimal('1'))}")
        if anchor is not None and self._spread_applies(slot):
            ratio = self.rules.money.price_spread_ratio
            if abs(item.price - anchor) > anchor * ratio:
                reasons.append(f"разброс цены к {anchor} > {ratio * 100}%")
        return reasons

    # ----------------------------------------------------------------- ranking -------
    def set_homes(self, stages: list[Stage]) -> None:
        self.homes = {
            index: slot.key
            for stage in stages
            for slot in stage.slots
            for index in slot.wishes
        }

    def wishes_of(self, item: MenuItem) -> tuple[int, ...]:
        """Indexes of the wishes a row answers. Cached: reconcile asks for every action."""
        cached = self._wish_cache.get(item.id)
        if cached is None:
            cached = tuple(
                index
                for index, constraint in enumerate(self.normalized.brief.preferences)
                if matches_item(item, constraint)
            )
            self._wish_cache[item.id] = cached
        return cached

    def wish_counts(self, lines: list[EstimateLine]) -> dict[int, int]:
        """Rows answering each wish, counted where the wish lives (I-wish of reconcile)."""
        preferences = self.normalized.brief.preferences
        counts = dict.fromkeys(range(len(preferences)), 0)
        for line in lines:
            item = self.items.get(line.item_id) if line.item_id is not None else None
            if item is None:
                continue
            for index in self.wishes_of(item):
                home = self.homes.get(index)
                if home is None or home == line.slot_key:
                    counts[index] += 1
        return counts

    def open_wish(self, slot: ActiveSlot, item: MenuItem, chosen: list[MenuItem]) -> float:
        """The wishes this row answers whose quota is not met yet, weighted."""
        preferences = self.normalized.brief.preferences
        total = 0.0
        for index in self.wishes_of(item):
            home = self.homes.get(index)
            if home is not None and home != slot.key:
                continue
            constraint = preferences[index]
            pool = chosen if home is not None else [*self.picked.values(), *chosen]
            met = sum(1 for other in {i.id: i for i in pool}.values() if index in self.wishes_of(other))
            if met < wish_quota(constraint, self.rules.selection.max_kinds_per_slot):
                total += wish_weight(constraint)
        return total

    def is_premium(self, item: MenuItem) -> bool:
        """Говяжья вырезка, креветки, лосось — то, что заказчик назвал топом сметы (1.11).

        Ингредиент, а не блюдо: правило накрывает холодные, горячие и закуски разом,
        поэтому ищется по названию, а не по подменю.
        """
        name = normalize(item.name)
        return any(
            normalize(word) in name for word in self.rules.selection.premium_ingredients if word
        )

    def fit_gap(self, slot: ActiveSlot, item: MenuItem) -> Decimal:
        """Насколько порция этого блюда промахивается мимо слота — по весу и по деньгам.

        Количество больше не свободно (ответ 1.12): слот отдаёт заданное число порций,
        поэтому и вес, и стоимость категории выбираются здесь, выходом и ценой одной
        позиции. Меры складываются, потому что одна без другой уводит: только по весу
        премиальный фуршет собирается из тяжёлой дешёвой еды на треть бюджета, только по
        цене — из дорогой мелочи, которой не хватает на граммовку.
        """
        gap = Decimal("0")
        if slot.output_target and slot.output_target > 0 and item.output > 0:
            gap += abs(item.output - slot.output_target) / slot.output_target
        if slot.price_target and slot.price_target > 0:
            gap += abs(item.price - slot.price_target) / slot.price_target
        return gap.quantize(_OUTPUT_STEP)

    def rank_key(self, slot: ActiveSlot, item: MenuItem, chosen: list[MenuItem]) -> tuple:
        selection = self.rules.selection
        preferences = self.normalized.brief.preferences
        anchor = chosen[0].price if chosen else None
        position = len(chosen)
        protein_miss = 0
        if slot.spec.filters.protein == "alternate" and selection.protein_balance:
            protein_miss = 0 if item.protein is _ALTERNATE[position % 2] else 1
        stems = set(text_match.terms(item.name))
        overlap = sum(len(stems & set(text_match.terms(other.name))) for other in chosen)
        distance = (
            abs(item.specific_price - slot.band_center)
            if slot.band_center is not None and item.specific_price is not None
            else item.price
        )
        return (
            -round(self.open_wish(slot, item, chosen), 3),
            self.soft_level(slot, item, anchor),
            1 if near_duplicate(item, chosen) else 0,
            0 if (item.is_hit or not selection.hits_first) else 1,
            0 if self.is_premium(item) else 1,
            -sum(wish_weight(preferences[index]) for index in self.wishes_of(item)),
            protein_miss,
            overlap,
            self.fit_gap(slot, item),
            distance,
            item.id,
        )

    def pick(self, slot: ActiveSlot, pool: list[MenuItem], chosen: list[MenuItem]) -> MenuItem | None:
        """The best candidate, with seeded variation among the near-equal top ones."""
        if not pool:
            return None
        ranked = sorted(pool, key=lambda item: self.rank_key(slot, item, chosen))
        best = ranked[0]
        tier = self.rank_key(slot, best, chosen)[:_TIER]
        selection = self.rules.selection
        reference = best.specific_price or best.price
        close = [
            item
            for item in ranked[: max(1, selection.variation_pool)]
            if self.rank_key(slot, item, chosen)[:_TIER] == tier
            and abs((item.specific_price or item.price) - reference) <= reference * selection.variation_ratio
        ]
        rng = random.Random(f"{self.seed}:{slot.key}:{len(chosen)}")
        return close[rng.randrange(len(close))] if close else best

    # ----------------------------------------------------------------- quantities ----
    def shared_quantity(self, slot: ActiveSlot, item: MenuItem, per_item_weight: Decimal) -> tuple[int, Decimal]:
        """Блюда в стол: количество по-прежнему считается из веса и зажимается нормой.

        Правило «порций ровно N» на ассорти не распространяется (ответ 1.18), и это
        единственное количество, которое балансировщику остаётся двигать.
        """
        raw = per_item_weight / item.output if item.output > 0 else Decimal("0")
        mode = _ROUNDING[slot.spec.portion.rounding]
        rounded = int(raw.quantize(Decimal("1"), rounding=mode))
        low, high = shared_bounds(slot, self.guests)
        return max(low, min(high, rounded)), raw

    def line(self, slot: ActiveSlot, item: MenuItem, quantity: int | Decimal, *, group: str | None = None) -> EstimateLine:
        locks: list[str] = []
        if slot.fixed_quantity is not None:
            locks.append("fixed_quantity")
        if any(matches_item(item, constraint) for constraint in self.named):
            locks.append("named")
        if any(matches_item(item, constraint) for constraint in self.wishes):
            locks.append("preferred")
        if slot.spec.kind == "shared":
            locks.append("shared")
        return EstimateLine(
            item_id=item.id,
            slot_key=slot.key,
            section=item.section,
            name=item.name,
            output=item.output,
            unit=item.unit,
            quantity=Decimal(quantity),
            base_price=item.price,
            unit_price=with_commission(item.price, self.commission),
            kind=item.kind,
            stage=slot.stage.value,
            specific_price=item.specific_price,
            locks=tuple(locks),
            group=group,
        )


# ------------------------------------------------------------------------ slots -------


def package_capacity(name: str, pattern: str) -> int | None:
    """Вместимость строки-пакета в порциях: «Мобильная кофейня (60 порций)» → 60."""
    match = re.search(pattern, normalize(name))
    return int(match.group(1)) if match else None


def cover_with_packages(
    items: list[MenuItem], guests: int, pattern: str, multiplier: Decimal
) -> list[tuple[MenuItem, int]]:
    """Самый дешёвый набор пакетов, который покрывает всех гостей.

    Заказчик 2026-09-19: «если 50 человек, то мы берём кофейную станцию на 50 человек».
    Пакеты в каталоге дискретны (60 и 100 порций), поэтому покрытие ищется по деньгам, а
    не по числу пакетов: на 120 гостей два пакета по 60 дешевле, чем 100 + 60.
    """
    options = [
        (item, capacity)
        for item in items
        if (capacity := package_capacity(item.name, pattern)) and capacity > 0
    ]
    if not options:
        return []
    best: list[tuple[Decimal, dict[int, int]] | None] = [None] * (guests + 1)
    best[0] = (Decimal("0"), {})
    for covered in range(1, guests + 1):
        for item, capacity in options:
            previous = best[max(0, covered - capacity)]
            if previous is None:
                continue
            price = item.price * multiplier
            cost = previous[0] + price
            if best[covered] is None or cost < best[covered][0]:
                counts = dict(previous[1])
                counts[item.id] = counts.get(item.id, 0) + 1
                best[covered] = (cost, counts)
    chosen = best[guests]
    if chosen is None:
        return []
    by_id = {item.id: item for item, _ in options}
    return [(by_id[item_id], count) for item_id, count in sorted(chosen[1].items())]


def _fill_package_slot(
    slot, selector: Selector, candidates: list[MenuItem], rejected: list[dict], trace: Trace
) -> list[EstimateLine]:
    pattern = selector.rules.service.package_portions_pattern
    picks = cover_with_packages(
        selector.available(candidates), selector.guests, pattern, selector.multiplier
    )
    lines: list[EstimateLine] = []
    for item, count in picks:
        selector.use(item)
        lines.append(selector.line(slot, item, count))
    capacity = sum(
        (package_capacity(item.name, pattern) or 0) * count for item, count in picks
    )
    trace.add(
        "reserve",
        "package_slot",
        slot=slot.key,
        inputs={"pool_size": len(candidates), "guests": selector.guests},
        outputs={"items": [item.id for item, _ in picks], "capacity": capacity},
        rejected=rejected,
        math=f"самое дешёвое покрытие {selector.guests} гостей пакетами: {capacity} порций",
        items=[item.id for item, _ in picks],
    )
    if not picks and slot.spec.required:
        trace.diagnose(DiagnosticCode.SLOT_EMPTY, "warning", slot.key, title=slot.spec.title)
    return lines


def fill_drinks(stages: list[Stage], selector: Selector, trace: Trace) -> list[EstimateLine]:
    """The format's own drinks (tea and coffee on a coffee break) — part of the reserve."""
    lines: list[EstimateLine] = []
    for stage in stages:
        for slot in stage.slots:
            if slot.spec.kind != "drink":
                continue
            candidates, rejected = selector.hard_filter(slot)
            if slot.spec.portion.mode == "package":
                lines.extend(_fill_package_slot(slot, selector, candidates, rejected, trace))
                continue
            chosen: list[MenuItem] = []
            for _ in range(slot.count_target):
                item = selector.pick(slot, selector.available(candidates), chosen)
                if item is None:
                    break
                chosen.append(item)
                selector.use(item)
            # The norm is for the whole slot: tea and coffee together, a cup per guest.
            per_guest = slot.spec.portion.per_guest.target
            kinds = max(1, len(chosen))
            quantity = math.ceil(selector.guests * per_guest / kinds)
            for item in chosen:
                lines.append(selector.line(slot, item, quantity))
            trace.add(
                "reserve",
                "drink_slot",
                slot=slot.key,
                inputs={"pool_size": len(candidates)},
                outputs={"items": [i.id for i in chosen], "qty": quantity},
                rejected=rejected,
                math=f"{per_guest} на гостя на весь слот: ceil({selector.guests} × {per_guest} / {kinds} вида) = {quantity} каждого",
                items=[i.id for i in chosen],
            )
            if not chosen and slot.spec.required:
                trace.diagnose(DiagnosticCode.SLOT_EMPTY, "warning", slot.key, title=slot.spec.title)
    return lines


def fill_food(stages: list[Stage], selector: Selector, trace: Trace) -> tuple[list[EstimateLine], list[SlotState]]:
    states: list[SlotState] = []
    selector.set_homes(stages)
    for stage in stages:
        for slot in stage.slots:
            if not slot.carries_weight:
                continue
            candidates, rejected = selector.hard_filter(slot)
            selector.items.update({item.id: item for item in candidates})
            if slot.spec.kind == "shared":
                low, high = shared_bounds(slot, selector.guests)
                states.append(SlotState(slot, candidates, low, high, rejected, rules=selector.rules))
                continue
            total = slot_portions(slot, selector.guests)
            cap = max_kinds(slot, selector.guests, selector.rules)
            low, high = split_bounds(total, min(slot.count_target, cap))
            states.append(
                SlotState(
                    slot, candidates, low, high, rejected,
                    portions=total, kinds_cap=cap, rules=selector.rules, guests=selector.guests,
                )
            )
    # Narrowest pool first: a slot with three candidates must not lose its only fitting
    # row to a slot that has two hundred.
    order = sorted(states, key=lambda s: (len(s.candidates), s.slot.key))
    lines: list[EstimateLine] = []
    for state in order:
        if state.slot.spec.kind == "shared":
            lines.extend(_fill_shared(state, selector, trace))
        else:
            lines.extend(_fill_slot(state, selector, trace))
    return lines, states


def _fill_slot(state: SlotState, selector: Selector, trace: Trace) -> list[EstimateLine]:
    slot = state.slot
    chosen: list[MenuItem] = []
    relaxed: list[dict] = []
    wanted = min(slot.count_target, state.kinds_cap)
    for _ in range(wanted):
        pool = selector.protein_candidates(slot, selector.available(state.candidates), len(chosen))
        item = selector.pick(slot, pool, chosen)
        if item is None:
            break
        anchor = chosen[0].price if chosen else None
        reasons = selector.soft_reasons(slot, item, anchor)
        if reasons:
            relaxed.append({"item_id": item.id, "reasons": reasons})
        chosen.append(item)
        selector.use(item)

    trace.add(
        "fill",
        "pool",
        slot=slot.key,
        inputs={
            "pool_size": len(slot.pool),
            "after_hard_filters": len(state.candidates),
            "band": list(slot.band) if slot.band else None,
            "portions": state.portions,
            "kinds_cap": state.kinds_cap,
        },
        rejected=state.rejected,
    )
    if not chosen:
        severity = "warning" if slot.spec.required else "info"
        trace.diagnose(DiagnosticCode.SLOT_EMPTY, severity, slot.key, title=slot.spec.title, pool=len(slot.pool), after_filters=len(state.candidates))
        return []
    if len(chosen) < wanted:
        trace.diagnose(DiagnosticCode.SLOT_THIN, "info", slot.key, wanted=wanted, got=len(chosen))
    if relaxed:
        trace.diagnose(DiagnosticCode.SLOT_BAND_RELAXED, "info", slot.key, band=list(slot.band) if slot.band else None, items=relaxed)

    # Сумма порций категории равна числу гостей и делится между видами (ответ 1.12):
    # 25 + 25 на пятьдесят, 50 на один вид. Ни добора, ни округления вверх на каждый вид.
    total = state.portions or slot_portions(slot, selector.guests)
    quantities = split_portions(total, len(chosen))
    lines: list[EstimateLine] = []
    for item, quantity in zip(chosen, quantities, strict=True):
        line = selector.line(slot, item, quantity)
        lines.append(line)
        trace.add(
            "fill",
            "chose_item",
            slot=slot.key,
            inputs={
                "band": list(slot.band) if slot.band else None,
                "output_target": slot.output_target.quantize(Decimal("1")) if slot.output_target else None,
            },
            outputs={"item_id": item.id, "specific_price": item.specific_price, "qty": quantity, "hit": item.is_hit, "protein": item.protein},
            math=(
                f"qty = {total} порций категории / {len(chosen)} вида = {quantity}; "
                f"вес {item.output} г × {quantity} = {item.output * quantity} г"
            ),
            items=[item.id],
        )
    _report_weight_gap(slot, lines, trace)
    return lines


def _report_weight_gap(slot, lines: list[EstimateLine], trace: Trace) -> None:
    """Конфликт слота после 1.12 — не зажатое количество, а недостижимый вес.

    Сумма порций задана, поэтому вес категории — это выход выбранных блюд. Если такого
    выхода в пуле нет, слот не добирает или перебирает свою долю граммовки, и это видно
    числами: сколько граммов нужно было на порцию и сколько дало блюдо.
    """
    if slot.weight_target <= 0 or not lines:
        return
    weight = sum((line.weight for line in lines), Decimal("0"))
    gap = abs(weight - slot.weight_target) / slot.weight_target
    if gap <= Decimal("0.35"):
        return
    trace.diagnose(
        DiagnosticCode.SLOT_CONFLICT,
        "info",
        slot.key,
        weight_target=slot.weight_target.quantize(Decimal("1")),
        weight=weight.quantize(Decimal("1")),
        output_target=slot.output_target.quantize(Decimal("1")) if slot.output_target else None,
        portions=slot.portions,
        items=[{"item_id": line.item_id, "output": line.output, "qty": line.quantity} for line in lines],
    )


def _fill_shared(state: SlotState, selector: Selector, trace: Trace) -> list[EstimateLine]:
    """Блюда в стол: one row per named group, found by the group's name in the pool."""
    slot = state.slot
    picks: list[tuple[str, MenuItem]] = []
    for group in slot.groups[: slot.count_target or len(slot.groups)]:
        terms = text_match.terms(group)
        in_pool = [item for item in slot.pool if text_match.matches(item.name, terms)]
        fitting = [item for item in selector.available(state.candidates) if text_match.matches(item.name, terms)]
        if not fitting:
            code = DiagnosticCode.EXCLUSION_EMPTIED_GROUP if in_pool else DiagnosticCode.SHARED_PLATE_MISSING
            trace.diagnose(code, "warning", slot.key, group=group, in_catalog=len(in_pool))
            continue
        item = selector.pick(slot, fitting, [])
        if item is None:
            continue
        picks.append((group, item))
        selector.use(item)

    trace.add("fill", "pool", slot=slot.key, inputs={"groups": slot.groups, "pool_size": len(slot.pool)}, rejected=state.rejected)
    if not picks:
        return []
    per_item = slot.weight_target / len(picks)
    lines: list[EstimateLine] = []
    conflicts: list[dict] = []
    for group, item in picks:
        quantity, raw = selector.shared_quantity(slot, item, per_item)
        rounded = int(raw.quantize(Decimal("1"), rounding=_ROUNDING[slot.spec.portion.rounding]))
        if quantity != rounded:
            conflicts.append({"item_id": item.id, "group": group, "qty_raw": raw.quantize(Decimal("0.1")), "qty": quantity, "output": item.output})
        lines.append(selector.line(slot, item, quantity, group=group))
        trace.add(
            "fill",
            "chose_item",
            slot=slot.key,
            inputs={"group": group, "per_item_weight": per_item.quantize(Decimal("1"))},
            outputs={"item_id": item.id, "qty": quantity, "specific_price": item.specific_price},
            math=f"qty = {per_item.quantize(Decimal('1'))} г / {item.output} г = {raw.quantize(Decimal('0.1'))} → {quantity} (порции {state.min_qty}…{state.max_qty})",
            items=[item.id],
        )
    if conflicts:
        trace.diagnose(DiagnosticCode.SLOT_CONFLICT, "warning", slot.key, weight_target=slot.weight_target.quantize(Decimal("1")), per_item_weight=per_item.quantize(Decimal("1")), min_qty=state.min_qty, max_qty=state.max_qty, items=conflicts)
    return lines
