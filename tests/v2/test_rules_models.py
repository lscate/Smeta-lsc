"""Shape of the slot templates and the norms (05-data-model.md, 3)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from v2.core.formats import EventFormat, heaviest, title
from v2.core.rules.defaults import default_rules, default_templates
from v2.core.rules.models import (
    ONE,
    WEIGHT_BEARING_KINDS,
    CountRange,
    share,
)


@pytest.mark.parametrize("event_format", list(EventFormat))
def test_every_default_template_sums_to_one(event_format: EventFormat) -> None:
    """Инвариант I8 on the shipped templates, before anything is ever edited."""
    template = default_templates()[event_format]
    assert template.weight_share_total == ONE


def test_optional_slots_stay_out_of_the_sum() -> None:
    """A dessert slot must not make the buffet unsaveable: it joins by renormalization."""
    template = default_templates()[EventFormat.BUFFET]
    optional = [slot for slot in template.slots if slot.is_optional]
    assert {slot.key for slot in optional} == {"dessert", "garnish", "pastry"}
    assert sum((slot.weight_share for slot in template.slots), Decimal("0")) > ONE
    assert template.weight_share_total == ONE


def test_shared_plates_carry_weight() -> None:
    """«Блюда в стол» are catalog food rows; leaving them outside the weight budget is
    what makes seven ассорти add 435 г/гость on top of the menu (01, раздел 4)."""
    assert "shared" in WEIGHT_BEARING_KINDS
    assert "drink" not in WEIGHT_BEARING_KINDS
    banquet = default_templates()[EventFormat.BANQUET]
    assert banquet.slot("shared").carries_weight
    assert banquet.slot("shared").weight_share > 0


def test_drinks_have_no_weight_share() -> None:
    """Кофейная станция на кофе-брейке — формат, но не еда (инвариант I6)."""
    coffee = default_templates()[EventFormat.COFFEE_BREAK]
    station = coffee.slot("coffee_station")
    assert station.kind == "drink"
    assert station.weight_share == 0
    assert not station.carries_weight


def test_the_coffee_break_offers_a_coffee_station_and_nothing_else_to_drink() -> None:
    """Ответы заказчика 1.1 и 1.16: по умолчанию только кофейная станция на всех гостей."""
    coffee = default_templates()[EventFormat.COFFEE_BREAK]
    drinks = [slot for slot in coffee.slots if slot.kind == "drink"]
    assert [slot.key for slot in drinks] == ["coffee_station"]
    assert drinks[0].portion.mode == "package"
    assert coffee.slot("tea_coffee") is None


def test_cost_share_inherits_weight_share() -> None:
    slot = default_templates()[EventFormat.BUFFET].slot("hot")
    assert slot.cost_share is None
    assert slot.effective_cost_share == slot.weight_share


def test_shares_are_quantized_on_the_way_in() -> None:
    """`0.35` from YAML and `Decimal('0.3500')` from the editor must compare equal."""
    assert share("0.35") == share(Decimal("0.3500"))
    slot = default_templates()[EventFormat.COFFEE_BREAK].slot("pastry")
    assert str(slot.weight_share) == "0.3000"


def test_target_grams_follow_the_reference_proposals() -> None:
    """900 / 1 200 / 350 / 900 (04-planning-pipeline.md, шаг 2), не минимумы v1."""
    templates = default_templates()
    assert templates[EventFormat.BUFFET].default_grams_per_guest == Decimal("900")
    assert templates[EventFormat.BANQUET].default_grams_per_guest == Decimal("1200")
    assert templates[EventFormat.COFFEE_BREAK].default_grams_per_guest == Decimal("350")
    assert templates[EventFormat.DELIVERY].default_grams_per_guest == Decimal("900")


def test_count_range_clamps() -> None:
    count = CountRange(target=2, min=1, max=3)
    assert count.clamp(0) == 1
    assert count.clamp(9) == 3
    assert count.clamp(2) == 2


def test_heaviest_stage_decides_the_operational_reserve() -> None:
    """Свадьба = welcome-фуршет + банкет: расходы считаются по банкету (01, раздел 3)."""
    assert heaviest([EventFormat.BUFFET, EventFormat.BANQUET]) is EventFormat.BANQUET
    assert heaviest([EventFormat.COFFEE_BREAK, EventFormat.DELIVERY]) is EventFormat.COFFEE_BREAK
    with pytest.raises(ValueError):
        heaviest([])


def test_formats_have_russian_titles() -> None:
    assert title(EventFormat.COFFEE_BREAK) == "Кофе-брейк"


def test_v1_norms_are_carried_over() -> None:
    """01-knowledge-base.md, раздел 5 — перенос как начальная версия правил."""
    rules = default_rules()
    assert rules.staff.waiters_per_guests[EventFormat.BANQUET] == 10
    # Фуршет — 1 на 20 (ответ заказчика 2.3), кофе-брейк остался на норме v1.
    assert rules.staff.waiters_per_guests[EventFormat.BUFFET] == 20
    assert rules.staff.waiters_per_guests[EventFormat.COFFEE_BREAK] == 30
    assert rules.staff.cooks_by_default[EventFormat.BANQUET] is True
    assert rules.staff.cooks_by_default[EventFormat.BUFFET] is False
    assert rules.staff.banquet_manager_price == Decimal("15000")
    assert rules.staff.fallback_staff_price == Decimal("7500")
    assert rules.service.serving_per_guest[EventFormat.BANQUET] == Decimal("600")
    assert rules.service.serving_per_guest[EventFormat.BUFFET] == Decimal("400")
    assert rules.logistics.delivery_price[EventFormat.BANQUET]["region"] == Decimal("8000")
    assert rules.logistics.trips == 2
    # Комиссия по умолчанию — ноль (ответ заказчика 2.1), любая другая приходит в брифе.
    assert rules.money.commission_percent == Decimal("0")
    assert rules.money.max_dish_price_share == Decimal("0.5")
    assert rules.money.price_spread_ratio == Decimal("0.15")
    assert rules.selection.variation_pool == 3
    assert rules.selection.variation_ratio == Decimal("0.20")
    # Минимум порций одного вида: 0,15 вместо 0,3. Сумма порций категории теперь
    # фиксирована (ответ 1.12), и этот минимум работает потолком на число видов.
    assert rules.weight.minimum_menu_portion_ratio == Decimal("0.15")


def test_the_norms_of_the_call_of_2026_09_19_are_in_the_rules() -> None:
    """Ответы заказчика 1.7, 1.11, 1.12 и 2.8 — нормы, а не числа в коде."""
    rules = default_rules()
    assert rules.staff.cook_items_by_default is False
    assert rules.staff.staff_meal_price == Decimal("500")
    assert rules.selection.max_kinds_per_slot == 5
    assert rules.selection.premium_ingredients == ["говяжья вырезка", "креветк", "лосос"]
    assert "portion_split_tolerance" not in type(rules.weight).model_fields
    assert rules.catalog.max_portion_output_ratio == Decimal("2.5")


def test_price_spread_applies_to_banquet_only() -> None:
    """Заказчик назвал 15% для банкета и прямо снял его с фуршета (01, 9.3)."""
    assert default_rules().money.price_spread_formats == [EventFormat.BANQUET]


def test_weight_tolerance_is_two_sided() -> None:
    """Главное отличие от v1: у граммовки появилась верхняя граница."""
    assert default_rules().weight.weight_tolerance == Decimal("0.10")


def test_every_norm_carries_its_explanation() -> None:
    """Страница `/rules` показывает пояснение и значение v1 рядом с полем: они объявлены
    в модели и нигде больше."""
    from v2.core.rules.models import RuleSet

    for key in RuleSet.model_fields:
        group = RuleSet.model_fields[key].annotation
        for name, info in group.model_fields.items():
            assert info.description, f"{key}.{name} без пояснения"


def test_the_ingredient_threshold_is_a_norm_not_a_constant() -> None:
    """Ответ на вопрос этапа 1 про #182/#810/#1079: граница «блюдо или ингредиент» —
    редактируемая норма, а не число, зашитое в импортёр."""
    from decimal import Decimal as _Decimal

    from v2.core.catalog.importer import DEFAULT_MIN_DISH_OUTPUT

    assert default_rules().catalog.min_dish_output == _Decimal("5")
    assert default_rules().catalog.min_dish_output == DEFAULT_MIN_DISH_OUTPUT
