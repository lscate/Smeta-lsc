from datetime import date, time
from decimal import Decimal

from catering_bot.models import (
    EventFormat,
    MenuConstraint,
    MenuEditRequest,
    Order,
    OrderUpdate,
    StoredSession,
)


def test_required_fields_and_update():
    order = Order(chat_id=1)
    assert "имя клиента" in order.missing_required_fields

    update = OrderUpdate(
        client_name="Анна",
        client_phone="+7 900 000-00-00",
        guest_count=50,
        event_date=date(2026, 10, 10),
        start_time=time(18),
        end_time=time(22),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Москва",
        budget_per_person=Decimal("5000"),
        min_food_grams_per_person=Decimal("700"),
    )
    update.apply_to(order)
    assert not order.missing_required_fields
    assert order.effective_budget == Decimal("250000")
    assert order.min_food_grams_per_person == Decimal("700")


def test_phone_and_city_are_required_before_menu():
    order = Order(chat_id=1)
    assert "телефон" in order.missing_required_fields
    assert "город" in order.missing_required_fields
    assert "телефон" not in order.missing_estimate_fields
    OrderUpdate(
        guest_count=20, event_format=EventFormat.BUFFET, budget_total=Decimal("50000")
    ).apply_to(order)
    assert not order.missing_estimate_fields


def test_card_name_uses_saved_genitive_or_common_name_fallback():
    assert Order(chat_id=1, client_name="Иван").card_client_name == "Ивана"
    assert Order(
        chat_id=1, client_name="Иван", client_name_genitive="Ивана"
    ).card_client_name == "Ивана"


def test_old_session_defaults_and_explicit_dessert_refusal():
    order = Order.model_validate({"chat_id": 1})
    assert order.shared_plates == {} and order.include_desserts is None
    OrderUpdate(include_desserts=True).apply_to(order)
    OrderUpdate(include_desserts=False).apply_to(order)
    assert order.include_desserts is False


def test_legacy_replacement_payloads_load_without_reviving_the_field():
    """Sessions written before the editor existed must still open, minus the dead field."""
    order = Order.model_validate({
        "chat_id": 1,
        "menu_replacements": {"картофельный салат": "цезарь"},
        "legacy_replacements_migrated": False,
    })
    assert not hasattr(order, "menu_replacements")
    assert Order.model_validate_json(order.model_dump_json()).chat_id == 1


def test_menu_actions_are_commands_not_order_fields_and_old_sessions_still_load():
    order = Order(chat_id=1)
    update = OrderUpdate(menu_actions=[MenuEditRequest(action="add", target="рыбу")])
    update.apply_to(order)
    assert not hasattr(order, "menu_actions")
    session = StoredSession.model_validate({"order": {"chat_id": 1}})
    assert session.pending_menu_edit is None
    assert session.estimate_history == []


def test_new_per_order_calculation_fields_survive_a_session_round_trip():
    order = Order(chat_id=1, budget_total=Decimal("250000"))
    OrderUpdate(
        budget_min_total=Decimal("200000"),
        commission_percent=Decimal("0"),
        logistics_total=Decimal("12000"),
        drink_requests=["кофе-станция", "чай"],
        menu_sections=["Холодные закуски"],
        section_quantities={"Салат": Decimal("25"), "Брускетты": Decimal("25")},
    ).apply_to(order)

    restored = Order.model_validate_json(order.model_dump_json())
    assert restored.target_budget == Decimal("200000")
    assert restored.commission_percent == 0
    assert restored.logistics_total == Decimal("12000")
    assert restored.drink_requests == ["кофе-станция", "чай"]
    assert restored.menu_sections == ["Холодные закуски"]
    assert restored.section_quantities == {"Салат": Decimal("25"), "Брускетты": Decimal("25")}


def test_structured_menu_constraints_survive_an_old_session_round_trip():
    order = Order.model_validate({"chat_id": 1})
    OrderUpdate(
        menu_exclusions=[
            MenuConstraint(text="без гарниров", search_variants=["рис", "гречка"])
        ],
        menu_preferences=[
            MenuConstraint(
                text="больше канапе", search_variants=["Канапе"], priority="more",
                minimum_positions=3,
            )
        ],
    ).apply_to(order)

    restored = Order.model_validate_json(order.model_dump_json())
    assert restored.menu_exclusions[0].search_variants == ["рис", "гречка"]
    assert restored.menu_preferences[0].minimum_positions == 3


def test_a_null_inside_a_collection_does_not_discard_the_whole_order():
    """The 2026-09-16 answer that broke a complete buffet request.

    The provider reports a category mentioned without a number as `null`. Validating
    that strictly threw away guests, format, budget and exclusions as well.
    """
    update = OrderUpdate.model_validate({
        "guest_count": 50,
        "event_format": "фуршет",
        "budget_per_person": 3000,
        "min_food_grams_per_person": 700,
        "menu_exclusions": [{"text": "без блинов", "search_variants": ["блины"]}, None],
        "section_quantities": {"Брускетты": None},
    })

    assert update.guest_count == 50
    assert update.budget_per_person == Decimal("3000")
    assert update.min_food_grams_per_person == Decimal("700")
    assert [constraint.text for constraint in update.menu_exclusions] == ["без блинов"]
    assert not update.section_quantities

    order = update.apply_to(Order(chat_id=1))
    assert order.missing_estimate_fields == []
    assert order.section_quantities == {}


def test_a_real_category_quantity_still_survives_the_cleanup():
    update = OrderUpdate.model_validate({
        "section_quantities": {"Салат": 25, "Брускетты": None},
    })

    assert update.section_quantities == {"Салат": Decimal(25)}
