"""Validation of a slot template — the gate a template passes before it is stored.

The headline check is инвариант I8: Σ `weight_share` = 1,0. It is checked over the slots
that actually put grams on the table and are always present — `food` and `shared`, not
optional. An optional slot keeps its own share and joins the others by renormalization
when the brief switches it on (04-planning-pipeline.md, шаг 4), so counting it here would
make every template with a dessert slot unsaveable.

Findings are codes with a payload, never strings: the wording belongs to the UI, and
filtering warnings by `startswith(...)` — v1's habit — has to stay impossible
(04-planning-pipeline.md, «Предупреждения и диагнозы»).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

from v2.core.rules.models import (
    KNOWN_TRIGGERS,
    ONE,
    FormatTemplate,
    RuleSet,
    SlotSpec,
    share,
)

Severity = Literal["error", "warning"]

_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True, slots=True)
class Finding:
    code: str
    severity: Severity
    message: str
    slot: str | None = None
    payload: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class ValidationResult:
    findings: list[Finding] = field(default_factory=list)
    weight_share_total: Decimal = Decimal("0")

    @property
    def errors(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors


def validate_template(template: FormatTemplate) -> ValidationResult:
    """Everything that can be decided from the template alone, without the catalog."""
    result = ValidationResult(weight_share_total=template.weight_share_total)
    add = result.findings.append

    if not template.slots:
        add(Finding("TEMPLATE_EMPTY", "error", "В шаблоне нет ни одного слота"))
    if template.default_grams_per_guest <= 0:
        add(
            Finding(
                "GRAMS_NOT_POSITIVE",
                "error",
                "Целевая граммовка должна быть больше нуля",
                payload={"value": str(template.default_grams_per_guest)},
            )
        )

    seen: set[str] = set()
    for slot in template.slots:
        if slot.key in seen:
            add(Finding("SLOT_DUPLICATE_KEY", "error", f"Слот {slot.key} объявлен дважды", slot.key))
        seen.add(slot.key)
        _validate_slot(slot, add)

    total = template.weight_share_total
    if template.base_weight_slots and total != ONE:
        add(
            Finding(
                "WEIGHT_SHARE_SUM",
                "error",
                f"Σ weight_share по постоянным слотам веса = {total}, должно быть 1",
                payload={
                    "total": str(total),
                    "delta": str(total - ONE),
                    "slots": {
                        slot.key: str(slot.weight_share) for slot in template.base_weight_slots
                    },
                },
            )
        )
    if not template.base_weight_slots:
        add(
            Finding(
                "NO_WEIGHT_SLOTS",
                "error",
                "Ни один постоянный слот не несёт вес: граммовку закрывать нечем",
            )
        )

    cost_total = sum(
        (slot.effective_cost_share for slot in template.base_weight_slots), Decimal("0")
    )
    if template.base_weight_slots and cost_total > ONE:
        add(
            Finding(
                "COST_SHARE_OVER",
                "warning",
                f"Σ cost_share по постоянным слотам = {cost_total} — бюджет еды будет "
                "распределён с перебором",
                payload={"total": str(cost_total)},
            )
        )
    return result


def _validate_slot(slot: SlotSpec, add) -> None:
    if not _KEY_RE.match(slot.key):
        add(
            Finding(
                "SLOT_KEY_INVALID",
                "error",
                f"Ключ слота {slot.key!r}: латиница в нижнем регистре, цифры и подчёркивание",
                slot.key,
            )
        )
    if not slot.title.strip():
        add(Finding("SLOT_TITLE_EMPTY", "error", "У слота нет названия", slot.key))

    count = slot.count
    if count.max < 1:
        add(
            Finding(
                "COUNT_MAX_ZERO", "error", "Максимум видов в слоте меньше одного", slot.key,
                {"max": count.max},
            )
        )
    if not (0 <= count.min <= count.target <= count.max):
        add(
            Finding(
                "COUNT_RANGE",
                "error",
                f"Число видов не по порядку: min {count.min} ≤ target {count.target} ≤ "
                f"max {count.max}",
                slot.key,
                {"min": count.min, "target": count.target, "max": count.max},
            )
        )
    # `shared` is exempt: «блюда в стол» are required by the format and still may end up
    # empty, because the client is allowed to switch off every group by name (01, 4).
    if slot.required and slot.kind != "shared" and count.min < 1:
        add(
            Finding(
                "REQUIRED_WITHOUT_MINIMUM",
                "error",
                "Обязательный слот с минимумом ноль: он никогда не станет пустым слотом "
                "с диагнозом, а просто исчезнет",
                slot.key,
            )
        )

    per_guest = slot.portion.per_guest
    if per_guest.min <= 0:
        add(
            Finding(
                "PORTION_MIN_NOT_POSITIVE",
                "error",
                "Минимальная порция на гостя должна быть больше нуля",
                slot.key,
                {"min": str(per_guest.min)},
            )
        )
    if not (per_guest.min <= per_guest.target <= per_guest.max):
        add(
            Finding(
                "PORTION_RANGE",
                "error",
                f"Порции не по порядку: min {per_guest.min} ≤ target {per_guest.target} ≤ "
                f"max {per_guest.max}",
                slot.key,
                {
                    "min": str(per_guest.min),
                    "target": str(per_guest.target),
                    "max": str(per_guest.max),
                },
            )
        )

    if slot.carries_weight and slot.weight_share <= 0:
        add(
            Finding(
                "WEIGHT_SHARE_NOT_POSITIVE",
                "error",
                "Слот несёт вес, но его доля равна нулю: он не получит ни грамма цели",
                slot.key,
            )
        )
    if not slot.carries_weight and slot.weight_share != 0:
        add(
            Finding(
                "WEIGHT_SHARE_ON_WEIGHTLESS",
                "error",
                f"Слот вида {slot.kind} не входит в вес еды (инвариант I6), доля должна "
                "быть нулевой",
                slot.key,
                {"weight_share": str(slot.weight_share)},
            )
        )
    if slot.cost_share is not None and slot.cost_share <= 0:
        add(
            Finding(
                "COST_SHARE_NOT_POSITIVE",
                "error",
                "Доля бюджета слота должна быть больше нуля либо пустой (наследует вес)",
                slot.key,
            )
        )

    if slot.is_optional and slot.optional_trigger not in KNOWN_TRIGGERS:
        add(
            Finding(
                "UNKNOWN_TRIGGER",
                "warning",
                f"Триггер {slot.optional_trigger!r} пока никто не поднимает: слот не "
                "включится ни одним брифом",
                slot.key,
                {"known": sorted(KNOWN_TRIGGERS)},
            )
        )
    if slot.kind == "shared" and not slot.groups:
        add(
            Finding(
                "SHARED_WITHOUT_GROUPS",
                "warning",
                "Слот блюд в стол без списка групп: подставлять будет нечего",
                slot.key,
            )
        )
    if slot.kind != "shared" and slot.groups:
        add(
            Finding(
                "GROUPS_ON_NON_SHARED",
                "warning",
                f"Группы перечислены у слота вида {slot.kind}; их читает только «в стол»",
                slot.key,
            )
        )
    if slot.filters.is_empty:
        add(
            Finding(
                "FILTERS_EMPTY",
                "warning",
                "У слота нет ни одного фильтра: пул — весь каталог",
                slot.key,
            )
        )


def validate_rules(rules: RuleSet) -> ValidationResult:
    """Norms that must hold for the arithmetic downstream to mean anything."""
    result = ValidationResult()
    add = result.findings.append

    money = rules.money
    if not (0 <= money.commission_percent <= 100):
        add(
            Finding(
                "COMMISSION_RANGE",
                "error",
                "Комиссия вне диапазона 0–100%",
                payload={"value": str(money.commission_percent)},
            )
        )
    for name, value in (
        ("budget_min", money.budget_min),
        ("budget_over", money.budget_over),
        ("max_dish_price_share", money.max_dish_price_share),
        ("price_spread_ratio", money.price_spread_ratio),
        ("weight_tolerance", rules.weight.weight_tolerance),
        ("minimum_menu_portion_ratio", rules.weight.minimum_menu_portion_ratio),
        ("slot_band", rules.selection.slot_band),
        ("variation_ratio", rules.selection.variation_ratio),
        ("tag_price_band", rules.selection.tag_price_band),
    ):
        if not (0 <= value <= 1):
            add(
                Finding(
                    "SHARE_OUT_OF_RANGE",
                    "error",
                    f"{name} = {value}: доля должна лежать между 0 и 1",
                    payload={"field": name, "value": str(value)},
                )
            )
    if rules.selection.variation_pool < 1:
        add(Finding("VARIATION_POOL", "error", "Пул вариативности меньше одного кандидата"))
    if rules.selection.max_reconcile_steps < 1:
        add(Finding("RECONCILE_STEPS", "error", "Балансировщику отведено ноль шагов"))
    if rules.logistics.trips < 1:
        add(Finding("TRIPS", "error", "Число сторон доставки меньше одной"))

    for label, mapping in (
        ("waiters_per_guests", rules.staff.waiters_per_guests),
        ("cooks_per_guests", rules.staff.cooks_per_guests),
    ):
        for event_format, value in mapping.items():
            if value is not None and value < 1:
                add(
                    Finding(
                        "STAFF_NORM",
                        "error",
                        f"{label}[{event_format}] = {value}: на одного сотрудника нужен "
                        "хотя бы один гость",
                        payload={"field": label, "format": event_format.value},
                    )
                )

    if rules.catalog.min_dish_output <= 0:
        add(
            Finding(
                "MIN_DISH_OUTPUT",
                "error",
                "Минимальный выход блюда должен быть больше нуля: иначе строка с нулевым "
                "выходом снова считается блюдом",
            )
        )

    shared = rules.shared_plates
    if shared.cap_per_guests > shared.start_per_guests:
        add(
            Finding(
                "SHARED_CAP_BELOW_START",
                "error",
                f"Потолок блюд в стол ceil(гости/{shared.cap_per_guests}) ниже старта "
                f"ceil(гости/{shared.start_per_guests})",
            )
        )
    if not shared.groups:
        add(Finding("SHARED_GROUPS_EMPTY", "warning", "Список блюд в стол пуст"))
    return result


def redistribute(active: list[SlotSpec], dropped: set[str]) -> dict[str, Decimal]:
    """Shares of the weight-bearing slots once `dropped` are gone, re-summing to 1.

    `active` is the list of slots actually in play — the caller has already decided which
    optional slots the brief switched on, so this function never has to guess.

    The one arithmetic in this module, and it is here rather than in the pipeline because
    it is the inverse of the check above: removing «без горячего» has to leave Σ = 1, or
    инвариант I8 fails on the very next step (04-planning-pipeline.md, шаг 4).
    """
    kept = [slot for slot in active if slot.carries_weight and slot.key not in dropped]
    total = sum((slot.weight_share for slot in kept), Decimal("0"))
    if not kept or total <= 0:
        return {}
    result = {slot.key: share(slot.weight_share / total) for slot in kept}
    # Quantization loses a few ten-thousandths; the largest slot absorbs the remainder so
    # the sum is exactly 1 and not 0,9999.
    drift = ONE - sum(result.values(), Decimal("0"))
    if drift:
        anchor = max(result, key=lambda key: result[key])
        result[anchor] = share(result[anchor] + drift)
    return result
