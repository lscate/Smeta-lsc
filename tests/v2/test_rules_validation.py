"""Инвариант I8 and the rest of the gate a template passes before it is stored."""

from __future__ import annotations

from decimal import Decimal

import pytest

from v2.core.formats import EventFormat
from v2.core.rules.defaults import default_rules, default_templates
from v2.core.rules.models import (
    CountRange,
    FormatTemplate,
    PortionPolicy,
    PortionRange,
    SlotFilters,
    SlotSpec,
)
from v2.core.rules.validation import redistribute, validate_rules, validate_template


def _portion(target: str = "0.5", minimum: str = "0.3", maximum: str = "1.0") -> PortionPolicy:
    return PortionPolicy(
        per_guest=PortionRange(
            target=Decimal(target), min=Decimal(minimum), max=Decimal(maximum)
        )
    )


def _slot(key: str, weight_share: str = "0.5", **overrides) -> SlotSpec:
    base = {
        "key": key,
        "title": key,
        "filters": SlotFilters(events=["Фуршет"]),
        "count": CountRange(target=2, min=1, max=3),
        "weight_share": Decimal(weight_share),
        "portion": _portion(),
    }
    return SlotSpec(**{**base, **overrides})


def _template(*slots: SlotSpec, grams: str = "900") -> FormatTemplate:
    return FormatTemplate(
        format=EventFormat.BUFFET,
        slots=list(slots),
        default_grams_per_guest=Decimal(grams),
    )


def codes(result) -> set[str]:
    return {finding.code for finding in result.findings}


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_shipped_templates_validate(event_format: EventFormat) -> None:
    result = validate_template(default_templates()[event_format])
    assert result.ok, [finding.message for finding in result.errors]


def test_sum_that_misses_one_is_refused_with_the_delta() -> None:
    result = validate_template(_template(_slot("a", "0.5"), _slot("b", "0.4")))
    assert not result.ok
    finding = next(f for f in result.findings if f.code == "WEIGHT_SHARE_SUM")
    assert finding.payload["total"] == "0.9000"
    assert finding.payload["delta"] == "-0.1000"
    assert finding.payload["slots"] == {"a": "0.5000", "b": "0.4000"}


def test_optional_slot_does_not_break_the_sum() -> None:
    """Иначе шаблон с десертами нельзя было бы сохранить ни разу."""
    template = _template(
        _slot("a", "0.5"),
        _slot("b", "0.5"),
        _slot("dessert", "0.2", required=False, optional_trigger="desserts"),
    )
    assert validate_template(template).ok


def test_drink_slot_may_not_carry_weight() -> None:
    """Инвариант I6: напитки норму не закрывают, доля у них обязана быть нулевой."""
    template = _template(_slot("food", "1.0"), _slot("tea", "0.2", kind="drink"))
    assert "WEIGHT_SHARE_ON_WEIGHTLESS" in codes(validate_template(template))


def test_weight_slot_with_zero_share_is_refused() -> None:
    template = _template(_slot("a", "1.0"), _slot("b", "0"))
    assert "WEIGHT_SHARE_NOT_POSITIVE" in codes(validate_template(template))


def test_required_slot_needs_a_minimum() -> None:
    """Обязательный слот с минимумом ноль просто исчезает вместо диагноза SLOT_EMPTY."""
    template = _template(_slot("a", "1.0", count=CountRange(target=1, min=0, max=2)))
    assert "REQUIRED_WITHOUT_MINIMUM" in codes(validate_template(template))


def test_shared_slot_may_drop_to_zero_groups() -> None:
    """Клиент вправе отключить все семь групп поимённо (01, раздел 4)."""
    template = _template(
        _slot(
            "shared",
            "1.0",
            kind="shared",
            count=CountRange(target=7, min=0, max=7),
            groups=["Ассорти солений"],
        )
    )
    assert validate_template(template).ok


def test_count_and_portion_must_be_ordered() -> None:
    template = _template(
        _slot("a", "1.0", count=CountRange(target=5, min=1, max=3), portion=_portion("2", "1", "1"))
    )
    assert {"COUNT_RANGE", "PORTION_RANGE"} <= codes(validate_template(template))


def test_duplicate_slot_keys_are_refused() -> None:
    template = _template(_slot("a", "0.5"), _slot("a", "0.5"))
    assert "SLOT_DUPLICATE_KEY" in codes(validate_template(template))


def test_slot_key_is_machine_readable() -> None:
    template = _template(_slot("Канапе", "1.0"))
    assert "SLOT_KEY_INVALID" in codes(validate_template(template))


def test_template_without_weight_slots_is_refused() -> None:
    template = _template(_slot("tea", "0", kind="drink"))
    assert "NO_WEIGHT_SLOTS" in codes(validate_template(template))


def test_unknown_trigger_is_a_warning_not_an_error() -> None:
    """Триггер можно завести в шаблоне заранее, до того как конвейер научится его поднимать."""
    template = _template(
        _slot("a", "1.0"),
        _slot("x", "0.2", required=False, optional_trigger="пироги"),
    )
    result = validate_template(template)
    assert result.ok
    assert "UNKNOWN_TRIGGER" in {finding.code for finding in result.warnings}


def test_empty_filters_are_a_warning() -> None:
    template = _template(_slot("a", "1.0", filters=SlotFilters()))
    result = validate_template(template)
    assert result.ok
    assert "FILTERS_EMPTY" in {finding.code for finding in result.warnings}


def test_zero_grams_is_refused() -> None:
    assert "GRAMS_NOT_POSITIVE" in codes(validate_template(_template(_slot("a", "1.0"), grams="0")))


def test_redistribute_keeps_the_sum_exactly_one() -> None:
    """Удаление слота «без горячего» обязано оставить Σ = 1, иначе I8 падает сразу."""
    template = default_templates()[EventFormat.BUFFET]
    result = redistribute(template.base_weight_slots, {"hot"})
    assert sum(result.values(), Decimal("0")) == Decimal("1")
    assert "hot" not in result


def test_redistribute_over_thirds_has_no_drift() -> None:
    """Три равные доли не дают 0,9999: остаток забирает крупнейший слот."""
    slots = [_slot("a", "0.34"), _slot("b", "0.33"), _slot("c", "0.33")]
    result = redistribute(slots, set())
    assert sum(result.values(), Decimal("0")) == Decimal("1")


def test_default_rules_validate() -> None:
    assert validate_rules(default_rules()).ok


def test_commission_out_of_range() -> None:
    rules = default_rules()
    broken = rules.model_copy(
        update={"money": rules.money.model_copy(update={"commission_percent": Decimal("120")})}
    )
    assert "COMMISSION_RANGE" in codes(validate_rules(broken))


def test_tolerance_must_be_a_share() -> None:
    rules = default_rules()
    broken = rules.model_copy(
        update={"weight": rules.weight.model_copy(update={"weight_tolerance": Decimal("10")})}
    )
    finding = next(f for f in validate_rules(broken).findings if f.code == "SHARE_OUT_OF_RANGE")
    assert finding.payload["field"] == "weight_tolerance"


def test_shared_plate_cap_below_start_is_refused() -> None:
    rules = default_rules()
    broken = rules.model_copy(
        update={"shared_plates": rules.shared_plates.model_copy(update={"cap_per_guests": 20})}
    )
    assert "SHARED_CAP_BELOW_START" in codes(validate_rules(broken))
