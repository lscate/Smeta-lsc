"""Dialog-level tests.

The conversation returns `Reply` objects instead of calling Telegram, so these run the
real state machine, planner and menu editor without a single aiogram mock.
"""

from datetime import date, time
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from catering_bot.app import replies
from catering_bot.app.conversation import Conversation, Services
from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.llm import LLMError, OpenAICompatibleLLM
from catering_bot.menu_editor import MenuEditor
from catering_bot.mirror import DialogMirror
from catering_bot.models import (
    Estimate,
    EstimateLine,
    EventFormat,
    MenuConstraint,
    Order,
    OrderStatus,
    OrderUpdate,
    StoredSession,
)
from catering_bot.planner import MenuPlanner

MENU = Path(__file__).parents[1] / "data/configProject_Sheet1.csv"


def order(**updates) -> Order:
    data = dict(
        chat_id=1,
        client_name="Анна",
        client_phone="+7 900 000-00-00",
        guest_count=20,
        event_date=date(2027, 8, 15),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="ул. Тестовая 1",
        budget_total=Decimal("500000"),
        needs_service=False,
        needs_tableware=True,
        preferences="Акцент на закусках. Горячее в стол.",
    )
    data.update(updates)
    return Order(**data)


def make_conversation(session: StoredSession, tmp_path, **overrides) -> Conversation:
    """A conversation with a real planner and editor, but no network and no Telegram."""
    catalog = MenuCatalog(Database(tmp_path / "catalog.sqlite3"))
    catalog.import_csv(MENU)
    planner = MenuPlanner(catalog, commission_percent=Decimal("10"))
    db = Mock()
    db.get_session.return_value = session
    services = Services(
        settings=SimpleNamespace(),
        db=db,
        dialog_log=Mock(),
        catalog=catalog,
        llm=Mock(),
        prompt_loader=SimpleNamespace(load=AsyncMock(return_value="prompt")),
        planner=planner,
        menu_editor=MenuEditor(catalog, planner),
        exporter=Mock(),
        passports=Mock(),
        contracts=Mock(),
        mirror=DialogMirror(None, tmp_path / "dialogs"),
    )
    for key, value in overrides.items():
        setattr(services, key, value)
    return Conversation(services)


@pytest.fixture
def planned(tmp_path):
    """A session that already has an estimate built from a complete order."""
    base = order()
    session = StoredSession(order=base, dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    session.estimate = conversation.services.planner.build(base)
    pin(session, conversation.services.planner, 492, "Салат")
    session.order.status = OrderStatus.MENU_PROPOSED
    return session, conversation


# ------------------------------------------------------------------- rendering


def test_estimate_preview_shows_operations_breakdown_and_budget_usage():
    base = order(budget_total=Decimal("100000"))
    estimate = Estimate(
        order=base,
        lines=[
            EstimateLine(
                section="Холодные закуски", name="Канапе",
                quantity=Decimal(20), unit_price=Decimal(2500),
            ),
            EstimateLine(
                section="Аренда оборудования", name="Сервировка и оборудование",
                quantity=Decimal(20), unit_price=Decimal(400), kind="equipment",
            ),
            EstimateLine(
                section="Логистика", name="Доставка туда и обратно",
                quantity=Decimal(2), unit_price=Decimal(4000), kind="logistics",
            ),
        ],
    )
    preview = replies.estimate_preview(estimate)

    assert "Сервировка и оборудование — 20 × 400 ₽ = 8 000 ₽" in preview
    assert "Доставка туда и обратно — 2 × 4 000 ₽ = 8 000 ₽" in preview
    assert "Еда: 50 000 ₽" in preview
    assert "использовано 66.0%" in preview
    assert "резерв 34 000 ₽" in preview
    assert "Комиссия: 0% распределена в ценах." in preview


def test_every_position_is_printed_and_notes_are_a_separate_message():
    """During assembly a hidden line is a line nobody checked."""
    base = order(budget_total=Decimal("1000000"))
    estimate = Estimate(
        order=base,
        lines=[
            EstimateLine(
                section="Холодные закуски", name=f"Канапе {index}",
                quantity=Decimal(20), unit_price=Decimal(250),
            )
            for index in range(30)
        ],
        warnings=["Проверьте состав", "Бюджет использован на 5%"],
    )

    preview, notes = replies.estimate_messages(estimate)

    assert "…ещё" not in preview
    for index in range(30):
        assert f"Канапе {index} —" in preview
    assert "Проверить менеджеру" not in preview
    assert notes == ["Проверить менеджеру:\n• Проверьте состав\n• Бюджет использован на 5%"]


def test_a_long_message_is_split_on_line_boundaries_instead_of_being_cut():
    text = "\n".join(f"• позиция номер {index}" for index in range(400))

    parts = replies.split_message(text)

    assert len(parts) > 1
    assert all(len(part) <= replies.TEXT_LIMIT for part in parts)
    assert "\n".join(parts) == text


def test_section_token_is_stable_and_fits_telegram_limits():
    token = replies.section_token("Холодные закуски")
    assert token == replies.section_token("Холодные закуски")
    assert token != replies.section_token("Салат")
    replies.Button(text="Раздел", data=f"edit:sec:{token}")  # must not raise


def test_raw_exclusion_fallback_is_generic_and_splits_a_list():
    constraints = Conversation._raw_menu_exclusions("Без блинов и гарниров, исключить оливки.")

    assert [constraint.text for constraint in constraints] == ["блинов", "гарниров", "оливки"]


def test_menu_constraints_are_split_into_separate_groups_with_variants():
    text = (
        "Собери меню фуршета на 50 человек, без блинов и гарниров, "
        "больше брускет и канапе шашлычки на горячие"
    )
    preferences = Conversation._normalize_menu_constraints([
        MenuConstraint(
            text="больше брускет",
            search_variants=["брускетты", "хлеб с начинкой"],
            priority="more",
        ),
        MenuConstraint(
            text="канапе и шашлычки на горячие",
            search_variants=["канапе", "мини-закуски", "шашлычки"],
        ),
        # This is the kind of duplicate object the provider returned in the dialog.
        MenuConstraint(text="Канапе", search_variants=["Канапе"]),
    ])
    exclusions = Conversation._normalize_menu_constraints(
        Conversation._raw_menu_exclusions(text)
    )

    assert [constraint.text for constraint in preferences] == [
        "брускет", "канапе", "шашлычки",
    ]
    assert len(preferences) == len({constraint.text for constraint in preferences})
    assert all(constraint.search_variants for constraint in preferences)
    assert [constraint.text for constraint in exclusions] == ["блинов", "гарниров"]
    assert all(constraint.search_variants for constraint in exclusions)
    assert "панкейки" in exclusions[0].search_variants


# --------------------------------------------------- estimate invalidation


@pytest.mark.asyncio
async def test_refusing_a_dish_invalidates_the_estimate(planned):
    session, conversation = planned
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(shared_plates={"cheese": False})
    ))

    reply = await conversation.on_text(1, "Уберите сырную нарезку")

    assert session.estimate is None
    assert session.order.shared_plates["cheese"] is False
    assert session.order.status == OrderStatus.READY_FOR_MENU
    assert "прежняя смета сброшена" in reply.text


@pytest.mark.asyncio
async def test_reworded_preferences_do_not_throw_away_the_estimate(planned):
    """The model rewrites `preferences` on every turn; that alone must change nothing."""
    session, conversation = planned
    before = [line.model_dump_json() for line in session.estimate.lines]
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(
            preferences="Акцент на закусках, горячее в стол. Клиент дружелюбный."
        )
    ))

    await conversation.on_text(1, "спасибо, всё отлично")

    assert session.estimate is not None
    assert [line.model_dump_json() for line in session.estimate.lines] == before


@pytest.mark.asyncio
async def test_initial_buffet_station_request_waits_for_manager_choice(tmp_path):
    session = StoredSession(order=Order(chat_id=1), dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    requested_order = order(
        guest_count=40,
        budget_total=Decimal("250000"),
        budget_min_total=Decimal("200000"),
        include_animation=True,
    )
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(
            **requested_order.model_dump(exclude={"chat_id", "status"}),
        )
    ))

    reply = await conversation.on_text(
        1,
        "Максим, фуршет на 40 человек. Станцию с шашлыком или жаровню "
        "морепродуктов можно.",
    )

    assert "Выберите позицию для добавления" in reply.text
    assert session.pending_menu_edit is not None
    assert session.pending_menu_edit.stage == "target"
    assert session.order.include_animation is False
    assert session.estimate is not None
    assert not any(line.section == "Анимация" for line in session.estimate.lines)
    assert session.order.status == OrderStatus.EDIT_PENDING
    assert session.order.animation_item_id is None


def test_station_negation_is_not_converted_to_an_add_request():
    buffet = order()

    assert MenuEditor.parse_buffet_animation_request(
        "На фуршет станцию с шашлыком не надо", buffet
    ) is None


def test_plain_shashlik_is_not_treated_as_an_animation_station(tmp_path):
    session = StoredSession(order=order(), dialog_id="test")
    conversation = make_conversation(session, tmp_path)

    assert not conversation.services.menu_editor.is_buffet_animation_request(
        "шашлычки на горячее", session.order
    )


@pytest.mark.asyncio
async def test_manual_menu_edits_survive_an_unrelated_message(planned):
    session, conversation = planned
    line = next(x for x in session.estimate.lines if x.kind == "menu")
    conversation.services.menu_editor.edit_item(session, line.item_id, "increase")
    edited = next(x for x in session.estimate.lines if x.item_id == line.item_id).quantity
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(occasion="день рождения")
    ))

    await conversation.on_text(1, "это на день рождения")

    kept = next(x for x in session.estimate.lines if x.item_id == line.item_id)
    assert kept.quantity == edited


@pytest.mark.asyncio
async def test_initial_dish_requests_build_without_contact_fields(tmp_path):
    from catering_bot.models import MenuEditRequest

    base = order(
        client_name=None,
        client_phone=None,
        event_date=None,
        venue_city=None,
        venue_address=None,
    )
    session = StoredSession(order=base, dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        side_effect=[
            OrderUpdate(menu_actions=[MenuEditRequest(
                action="add", target_item_id=269, target="Рулетик из баклажана",
                section_hint="Блюда в стол",
                search_variants=["рулетик из баклажана с орехами"],
            )]),
            OrderUpdate(
                client_name="Анна",
                client_phone="+7 900 000-00-00",
                event_date=date(2027, 8, 15),
                venue_city="Москва",
                venue_address="ул. Тестовая, 1",
            ),
        ]
    ))

    first = await conversation.on_text(1, "Добавьте рулетики из баклажанов")

    assert "Добавил" in first.text
    assert not session.pending_menu_actions
    assert len(session.dish_wishes) == 1
    assert session.dish_wishes[0].text == "Рулетик из баклажана"
    assert session.dish_wishes[0].search_variants == ["рулетик из баклажана с орехами"]
    assert session.estimate is not None
    assert 269 in {line.item_id for line in session.estimate.lines}


@pytest.mark.asyncio
async def test_tableware_request_does_not_become_a_waitstaff_request(tmp_path):
    base = order(needs_service=None, needs_tableware=None)
    session = StoredSession(order=base, dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(needs_service=True, needs_tableware=True)
    ))

    reply = await conversation.on_text(1, "Сервировка нужна")

    assert session.order.needs_service is None
    assert session.order.needs_tableware is True
    assert "Обслуживание: —" in reply.text
    assert "Сервировка и посуда: да" in reply.text


@pytest.mark.asyncio
async def test_category_quantities_are_kept_when_llm_omits_them(tmp_path):
    base = order()
    session = StoredSession(order=base, dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(preferences="фуршет по ТЗ")
    ))

    reply = await conversation.on_text(1, (
        "Холодные закуски по 25 шт\nСалаты по 25шт\nГорячие блюда по 25шт\n"
        "Гарниры по 25шт\nБрускетты по 25шт\nВыход грамм 700 грамм на человека\n"
        "Без кукурузы"
    ))

    assert session.order.section_quantities == {
        "Холодные закуски": Decimal(25), "Салат": Decimal(25),
        "Горячие блюда": Decimal(25), "Гарниры": Decimal(25), "Брускетты": Decimal(25),
    }
    assert any(item.text == "кукурузы" for item in session.order.menu_exclusions)
    assert session.order.min_food_grams_per_person == Decimal(700)
    assert "Брускетты: 25 шт." in reply.text


@pytest.mark.asyncio
async def test_guest_count_change_does_invalidate_the_estimate(planned):
    session, conversation = planned
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(guest_count=40)
    ))

    await conversation.on_text(1, "гостей будет 40")

    assert session.estimate is None


# ------------------------------------------------------------- menu editing


@pytest.mark.asyncio
async def test_plain_text_replacement_reaches_the_editor(planned):
    session, conversation = planned
    assert 492 in {line.item_id for line in session.estimate.lines}
    conversation.services.llm = SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(preferences=session.order.preferences)
    ))

    reply = await conversation.on_text(1, "Замени салат с куриной грудкой на цезарь")

    assert session.order.status == OrderStatus.EDIT_PENDING
    assert reply.buttons
    applied = await conversation.on_callback(1, "edit:target:438")
    ids = {line.item_id for line in session.estimate.lines}
    assert 492 not in ids and 438 in ids
    assert session.order.status == OrderStatus.MENU_PROPOSED
    assert "Заменил" in applied.text


@pytest.mark.asyncio
async def test_stale_section_button_is_refused_without_touching_the_menu(planned):
    session, conversation = planned
    before = session.estimate.model_dump_json()

    reply = await conversation.on_callback(1, "edit:sec:deadbeef")

    assert reply.alert == "Этого раздела больше нет в меню."
    assert session.estimate.model_dump_json() == before


@pytest.mark.asyncio
async def test_malformed_callback_data_does_not_raise(planned):
    session, conversation = planned
    reply = await conversation.on_callback(1, "edit:item:не-число")
    assert reply.alert
    assert session.estimate is not None


@pytest.mark.asyncio
async def test_section_buttons_survive_a_menu_change(planned):
    """Sections are addressed by a stable token, not by position in a sorted list."""
    session, conversation = planned
    opened = await conversation.on_callback(1, "edit:open")
    salad_button = next(
        button for row in opened.buttons for button in row if button.text == "Салат"
    )
    line = next(x for x in session.estimate.lines if x.section == "Холодные закуски")
    conversation.services.menu_editor.handle(
        session, MenuEditor.parse_text(f"убери {line.name}")[0]
    )

    reply = await conversation.on_callback(1, salad_button.data)

    assert "Раздел «Салат»" in reply.text


# ---------------------------------------------------------------- passport


@pytest.mark.asyncio
async def test_text_passport_with_common_labels_reaches_confirmation(planned):
    session, conversation = planned
    session.order.status = OrderStatus.AWAITING_PASSPORT
    completion = AsyncMock(return_value=SimpleNamespace(choices=[SimpleNamespace(
        message=SimpleNamespace(content=(
            '{"фамилия":"Иванов","имя":"Иван","отчество":"Иванович",'
            '"серия":"1234","номер":"567890",'
            '"кем_выдан":"ОМВД России по району Тестовый",'
            '"дата_выдачи":"01.02.2020","код_подразделения":"123456",'
            '"дата_рождения":"03.04.1990","место_рождения":"г. Тестов",'
            '"адрес_регистрации":null}'
        ))
    )]))
    llm = object.__new__(OpenAICompatibleLLM)
    llm.client = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=completion))
    )
    llm.model = "test-model"
    conversation.services.llm = llm

    reply = await conversation.on_text(1, (
        "ФИО: Иванов Иван Иванович\nСерия и номер паспорта: 1234 567890\n"
        "Кем выдан: ОМВД России по району Тестовый\nДата выдачи: 01.02.2020\n"
        "Код подразделения: 123-456\nДата рождения: 03.04.1990\n"
        "Место рождения: г. Тестов"
    ))

    assert session.order.status == OrderStatus.PASSPORT_REVIEW
    assert session.passport.registration_address is None
    assert session.passport.issue_date == date(2020, 2, 1)
    assert any(
        button.data == "confirm_passport" for row in reply.buttons for button in row
    )


@pytest.mark.asyncio
async def test_incomplete_passport_names_missing_required_fields_only(planned):
    session, conversation = planned
    session.order.status = OrderStatus.AWAITING_PASSPORT
    conversation.services.llm = SimpleNamespace(extract_passport_text=AsyncMock(
        side_effect=LLMError(
            "Паспортные реквизиты указаны не полностью: дата выдачи, место рождения"
        )
    ))

    reply = await conversation.on_text(1, "ФИО: Иванов Иван")

    assert "дата выдачи, место рождения" in reply.text
    assert "Адрес регистрации можно не указывать" in reply.text
    assert session.order.status == OrderStatus.AWAITING_PASSPORT


@pytest.mark.asyncio
async def test_escape_word_leaves_the_passport_flow_instead_of_ocr(planned):
    """Previously any text here went to passport extraction, with no way back."""
    session, conversation = planned
    session.order.status = OrderStatus.AWAITING_PASSPORT
    conversation.services.llm = SimpleNamespace(extract_passport_text=AsyncMock())

    reply = await conversation.on_text(1, "подожди, надо поменять дату")

    conversation.services.llm.extract_passport_text.assert_not_awaited()
    assert session.order.status == OrderStatus.MENU_APPROVED
    assert session.passport is None
    assert "отменено" in reply.text


@pytest.mark.asyncio
async def test_unexpected_document_is_refused_before_it_is_archived(planned):
    session, conversation = planned
    assert conversation.expects_document(1) is False

    reply = await conversation.on_file(1, b"", "", "")

    conversation.services.dialog_log.received_file.assert_not_called()
    assert "Перейти к договору" in reply.text


# ------------------------------------------------------------------ approval


@pytest.mark.asyncio
async def test_approval_writes_documents_into_a_per_dialog_directory(planned):
    session, conversation = planned
    conversation.services.exporter = Mock()
    conversation.services.exporter.export_variants.return_value = (
        Path("a.xlsx"), Path("b.pdf"), Path("c.pdf")
    )

    reply = await conversation.on_callback(1, "approve_menu")

    _, kwargs = conversation.services.exporter.export_variants.call_args
    assert kwargs["directory"] == "test"
    assert [document.path.name for document in reply.documents] == [
        "a.xlsx", "b.pdf", "c.pdf"
    ]
    assert session.order.status == OrderStatus.MENU_APPROVED


@pytest.mark.asyncio
async def test_approval_is_refused_while_an_edit_is_pending(planned):
    session, conversation = planned
    await conversation.on_callback(1, "edit:action:replace:492")
    assert session.order.status == OrderStatus.EDIT_PENDING

    reply = await conversation.on_callback(1, "approve_menu")

    assert "завершите или отмените" in reply.alert
    assert not reply.documents


# The batch of 2026-09-07. See BUGS.md, «Закрыто».


def pin(session, planner, item_id: int, section: str) -> None:
    """Put a named dish into the draft, replacing the first line of its section.

    The reported draft contained the German potato salad. Since 2026-09-07 the planner
    picks by `Хит`, price segment and meat/fish balance and no longer chooses it on its
    own, while these tests are about the dialog and the editor, not the composition.
    """
    lines = session.estimate.lines
    index = next(i for i, line in enumerate(lines) if line.section == section)
    replacement = planner._line(planner.catalog.get(item_id), lines[index].quantity)
    lines[index] = planner._spread_commission([replacement])[0]


@pytest.fixture
def full_buffet(tmp_path):
    """The reported order: 30 guests, 200 000 ₽, one portion per guest everywhere."""
    base = order(
        client_name="Артем",
        client_phone="+79099099909",
        guest_count=30,
        budget_total=Decimal("200000"),
        preferences="средиземноморский стиль, с сыром, рыбой",
    )
    session = StoredSession(order=base, dialog_id="test")
    conversation = make_conversation(session, tmp_path)
    session.estimate = conversation.services.planner.build(base)
    pin(session, conversation.services.planner, 492, "Салат")
    session.order.status = OrderStatus.MENU_PROPOSED
    return session, conversation


def model_returns(*actions):
    return SimpleNamespace(extract_order_update=AsyncMock(
        return_value=OrderUpdate(menu_actions=list(actions))
    ))


async def replace_salad_and_try_to_add_an_unaffordable_dish(session, conversation):
    """An explicit manual add remains in the draft when it exceeds the budget."""
    from catering_bot.models import MenuEditRequest

    conversation.services.llm = model_returns(
        MenuEditRequest(action="replace", source="салат с куриной грудкой", target="цезарь")
    )
    offered = await conversation.on_text(1, "замени салат с куриной грудкой на цезарь")
    assert "Чем заменить" in offered.text
    await conversation.on_callback(
        1, f"edit:target:{session.pending_menu_edit.target_candidates[0]}"
    )
    assert 492 not in {line.item_id for line in session.estimate.lines}

    conversation.services.llm = model_returns(
        MenuEditRequest(action="add", target="салат с куриной грудкой")
    )
    offered = await conversation.on_text(1, "ладно, добавь салат с куриной грудкой тогда")
    selected_id = session.pending_menu_edit.target_candidates[0]
    offered = await conversation.on_callback(1, f"edit:target:{selected_id}")
    assert "Добавил" in offered.text
    assert selected_id in {line.item_id for line in session.estimate.lines}
    return offered


@pytest.mark.asyncio
async def test_an_unaffordable_dish_is_added_through_the_editor(full_buffet):
    session, conversation = full_buffet
    await replace_salad_and_try_to_add_an_unaffordable_dish(session, conversation)

    assert session.order.status == OrderStatus.MENU_PROPOSED
    assert session.estimate.total > session.order.effective_budget


@pytest.mark.asyncio
async def test_the_preview_lists_the_menu_in_the_same_order_the_documents_use(full_buffet):
    from catering_bot.business_rules import section_rank

    session, conversation = full_buffet
    await replace_salad_and_try_to_add_an_unaffordable_dish(session, conversation)

    ranks = [section_rank(line.section, line.kind) for line in session.estimate.lines]
    assert ranks == sorted(ranks)


@pytest.mark.asyncio
async def test_rebuilding_the_menu_reports_how_the_budget_was_filled(full_buffet):
    session, conversation = full_buffet
    previous = {
        line.item_id for line in session.estimate.lines
        if line.item_id and line.kind == "menu"
    }
    reply = await conversation.on_callback(1, "rebuild_menu")

    assert "использовано" in reply.text
    rebuilt = {
        line.item_id for line in session.estimate.lines
        if line.item_id and line.kind == "menu"
    }
    assert rebuilt != previous
    utilization = session.estimate.total / session.order.effective_budget
    # A discrete next portion may not fit even though the estimate is already within
    # rounding distance of the target; the contractual no-warning floor is 90%.
    assert utilization >= conversation.services.planner.rules.budget_min_ratio
    assert session.estimate.total <= (
        session.order.effective_budget
        + conversation.services.planner.rules.budget_overrun_tolerance
    )


def test_approval_keyboard_offers_an_explicit_menu_rebuild():
    buttons = [button for row in replies.approval_keyboard() for button in row]
    assert ("Пересобрать меню", "rebuild_menu") in {
        (button.text, button.data) for button in buttons
    }


def test_one_unusable_field_does_not_discard_the_rest_of_the_extraction():
    """A single field the model got wrong must not cost the manager the whole message."""
    from catering_bot.llm import validate_order_update

    update = validate_order_update({
        "guest_count": 50,
        "event_format": "фуршет",
        "budget_per_person": "три тысячи",
    })

    assert update.guest_count == 50
    assert update.event_format is EventFormat.BUFFET
    assert update.budget_per_person is None


def test_an_answer_with_nothing_usable_is_still_an_error():
    import pytest as _pytest
    from pydantic import ValidationError

    from catering_bot.llm import validate_order_update

    with _pytest.raises(ValidationError):
        validate_order_update({"guest_count": "пятьдесят"})
