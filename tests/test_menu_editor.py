from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.menu_editor import MenuEditor
from catering_bot.models import EventFormat, MenuEditRequest, Order, PendingMenuEdit, StoredSession
from catering_bot.planner import MenuPlanner

MENU = Path(__file__).parents[1] / "data/configProject_Sheet1.csv"


def pin(session, planner, item_id: int, section: str, skip: int = 0) -> None:
    """Put a named dish into the draft, replacing the first line of its section.

    These tests are about the editor, so the draft must contain the dish they talk
    about regardless of what the composition rules happen to pick. Since 2026-09-07 the
    planner chooses by `Хит`, price segment and meat/fish balance, and the German potato
    salad is no longer the automatic buffet salad it used to be.
    """
    lines = session.estimate.lines
    index = [i for i, line in enumerate(lines) if line.section == section][skip]
    replacement = planner._line(planner.catalog.get(item_id), lines[index].quantity)
    lines[index] = planner._spread_commission([replacement])[0]


@pytest.fixture
def session_and_editor(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    planner = MenuPlanner(catalog)
    order = Order(
        chat_id=1,
        client_name="Иван",
        client_phone="+79000000000",
        guest_count=20,
        event_date=date(2027, 8, 15),
        start_time=time(18),
        end_time=time(0),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="ул. Академиков 20",
        budget_total=Decimal("500000"),
        needs_service=False,
        needs_tableware=True,
        preferences=(
            "Акцент на закусках, канапе с мясом, рыбой и фруктами, горячее в стол"
        ),
    )
    session = StoredSession(order=order, estimate=planner.build(order))
    pin(session, planner, 259, "Холодные закуски")
    # The ambiguity tests below need two pineapple lines in the draft, so one is pinned
    # here the same way the German potato salad used to be.
    pin(session, planner, 272, "Холодные закуски", skip=1)
    pin(session, planner, 492, "Салат")
    return session, MenuEditor(catalog, planner)



def test_ambiguous_source_becomes_pending_choice(session_and_editor):
    session, editor = session_and_editor
    result = editor.handle(session, MenuEditRequest(
        action="replace", source="ананас", target="что-нибудь другое"
    ))

    assert session.estimate is not None
    assert session.pending_menu_edit is not None
    assert session.pending_menu_edit.stage == "source"
    assert len(session.pending_menu_edit.source_candidates) >= 2
    assert "несколько" in result.text
    assert result.choices[-1] == ("Отменить", "edit:cancel")


def test_vague_target_offers_alternatives_then_applies_atomically(session_and_editor):
    session, editor = session_and_editor
    source_id = next(
        line.item_id for line in session.estimate.lines if line.name.startswith("Креветка с лаймом")
    )
    before_ids = {line.item_id for line in session.estimate.lines}

    result = editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=source_id, target="что-нибудь другое"
    ))
    assert result.choices
    assert session.pending_menu_edit.stage == "target"
    target_id = session.pending_menu_edit.target_candidates[0]
    applied = editor.select_target(session, target_id)

    after_ids = {line.item_id for line in session.estimate.lines}
    assert applied.changed
    assert source_id not in after_ids and target_id in after_ids
    assert before_ids - {source_id} <= after_ids
    assert len(session.estimate_history) == 1


def test_add_fish_only_offers_buffet_items(session_and_editor):
    session, editor = session_and_editor
    result = editor.handle(session, MenuEditRequest(action="add", target="рыбу"))

    assert result.choices
    assert session.pending_menu_edit.stage == "target"
    # Buffet and banquet dishes are mutually usable; coffee-break-only rows remain out.
    assert all(
        MenuPlanner.item_events(editor.catalog.get(item_id)) & {"фуршет", "банкет"}
        for item_id in session.pending_menu_edit.target_candidates
    )


def test_quantity_can_be_changed_by_a_typed_delta(session_and_editor):
    session, editor = session_and_editor
    line = next(line for line in session.estimate.lines if line.item_id == 492)

    prompt = editor.edit_item(session, line.item_id, "quantity")
    assert "+25" in prompt.text
    result = editor.answer_pending_text(session, "+25")

    changed = next(line for line in session.estimate.lines if line.item_id == 492)
    assert result.changed
    assert changed.quantity == line.quantity + 25


def test_manual_line_survives_draft_recalculation(session_and_editor):
    session, editor = session_and_editor
    session.pending_menu_edit = PendingMenuEdit(
        request=MenuEditRequest(action="add"), stage="manual"
    )

    result = editor.answer_pending_text(session, "Домашний пирог; 850; 1200; 2")

    assert result.changed
    added = next(line for line in session.estimate.lines if line.name == "Домашний пирог")
    assert added.item_id is None
    assert added.output == Decimal("1200") and added.quantity == Decimal("2")
    assert added.section == "Десерт"


def test_manual_line_uses_the_matching_section_already_in_the_draft(session_and_editor):
    session, editor = session_and_editor
    source = next(line for line in session.estimate.lines if line.item_id and line.kind == "menu")
    catalog_item = editor.catalog.get(source.item_id)
    assert catalog_item is not None
    session.pending_menu_edit = PendingMenuEdit(
        request=MenuEditRequest(action="add"), stage="manual"
    )

    result = editor.answer_pending_text(
        session, f"{catalog_item.name}; 850; 120; 2"
    )

    added = next(line for line in session.estimate.lines if line.item_id is None)
    assert result.changed
    assert added.section == source.section
    assert "Ручные позиции" not in {line.section for line in session.estimate.lines}


def test_replacement_candidates_are_not_limited_to_source_section(session_and_editor):
    session, editor = session_and_editor
    result = editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target="горячее"
    ))

    assert result.choices
    assert any(
        editor.catalog.get(item_id).section != "Салат"
        for item_id in session.pending_menu_edit.target_candidates
    )


def test_search_variants_recover_mini_pies_from_pie_wish(session_and_editor):
    session, editor = session_and_editor
    candidates = editor._catalog_candidates(
        "пироги", session, search_variants=["пирожок"]
    )

    assert candidates
    assert any("пирож" in item.name.casefold() for item in candidates)


def test_dish_wish_matcher_preserves_original_and_cross_format_match(session_and_editor):
    session, editor = session_and_editor
    session.order.event_format = EventFormat.BANQUET

    wish = editor.match_dish_wish("рулетики из баклажанов", session)

    assert wish.text == "рулетики из баклажанов"
    assert wish.match_status == "exact"
    assert wish.candidate_item_ids
    assert wish.format_eligible


@pytest.mark.parametrize(("wish_text", "expected"), [
    ("Сырная тарелка", "Ассорти из сыров"),
    ("Мясная тарелка", "Мясное ассорти"),
    ("Овощная тарелка", "Овощное ассорти"),
    ("Пирог с капутой", "Пирожок с капустой"),
    ("Пирог с яблоком", "Пирожок с яблоком"),
    ("Плов говядина", "Плов в казане"),
    ("Люля говядина", "Шашлычок из телятины"),
])
def test_dish_wish_aliases_find_catalog_equivalent(session_and_editor, wish_text, expected):
    session, editor = session_and_editor
    session.order.event_format = EventFormat.BANQUET

    wish = editor.match_dish_wish(wish_text, session)

    first = editor.catalog.get(wish.candidate_item_ids[0])
    assert first is not None
    assert expected.casefold() in first.name.casefold()
    assert wish.format_eligible


def test_add_buffet_station_offers_matching_animation_candidates(session_and_editor):
    session, editor = session_and_editor
    result = editor.handle(session, MenuEditRequest(
        action="add",
        target="станцию с шашлыком или жаровню морепродуктов можно",
    ))

    assert result.choices
    assert session.pending_menu_edit.stage == "target"
    all_animation_ids = {
        item.id for item in editor.catalog.candidates(event="Анимация", section="Анимация")
    }
    assert all_animation_ids > {669, 670, 1098}
    assert set(session.pending_menu_edit.target_candidates) <= all_animation_ids
    assert {669, 670, 1098} & set(session.pending_menu_edit.target_candidates)
    assert 698 not in session.pending_menu_edit.target_candidates


def test_adding_buffet_station_replaces_random_animation_and_survives_rebuild(
    session_and_editor,
):
    session, editor = session_and_editor
    planner = editor.planner
    session.order.budget_total = Decimal("1000000")
    session.order.budget_min_total = Decimal("1000000")
    random_station = editor.catalog.get(698)
    session.estimate.lines.append(
        planner._line(random_station, 1).model_copy(update={"section": "Анимация"})
    )

    result = editor.handle(session, MenuEditRequest(action="add", target_item_id=675))
    station = next(
        line for line in session.estimate.lines if line.section == "Анимация"
    )

    assert result.changed
    assert station.item_id == 675
    assert station.quantity == 1
    assert session.order.animation_item_id == 675
    assert session.estimate.total <= session.order.effective_budget
    assert not any("стена из пончиков" in line.name.casefold()
                   for line in session.estimate.lines)
    rebuilt = planner.build(session.order, variation_seed=23)
    assert any(line.item_id == 675 for line in rebuilt.lines)
    assert not any(line.item_id == 698 for line in rebuilt.lines)


def test_add_to_table_rejects_banquet_candidates_for_buffet(session_and_editor):
    session, editor = session_and_editor
    request = MenuEditor.parse_text("Добавь рыбу ещё в стол")[0]
    assert request.section_hint == "Блюда в стол"
    result = editor.handle(session, request)
    assert not result.choices
    assert not result.changed
    assert session.pending_menu_edit is None
    assert "нельзя добавлять в фуршет" in result.text


def test_direct_banquet_item_id_can_be_added_to_buffet(session_and_editor):
    session, editor = session_and_editor
    result = editor.handle(
        session, MenuEditRequest(action="add", target_item_id=417)
    )
    assert result.changed
    assert 417 in {line.item_id for line in session.estimate.lines}


def test_buffet_items_are_offered_for_banquet(session_and_editor):
    session, editor = session_and_editor
    session.order.event_format = EventFormat.BANQUET
    result = editor.handle(session, MenuEditRequest(
        action="add", target="рулетик из баклажана"
    ))

    assert result.choices
    ids = session.pending_menu_edit.target_candidates
    assert any("баклажан" in editor.catalog.get(item_id).name.casefold() for item_id in ids)


def test_manually_adding_a_dish_that_exceeds_budget_is_kept(session_and_editor):
    session, editor = session_and_editor
    current = session.estimate.total
    session.order.budget_total = current
    session.estimate.order.budget_total = current
    item = next(
        item for item in editor.catalog.candidates(event="Фуршет")
        if item.price * session.order.guest_count > current
    )

    result = editor.handle(session, MenuEditRequest(action="add", target_item_id=item.id))

    assert result.changed
    assert item.id in {line.item_id for line in session.estimate.lines}
    assert session.estimate.total > session.order.effective_budget
    assert any("превышает бюджет" in warning for warning in session.estimate.warnings)


def test_explicit_wish_is_added_for_every_guest_even_over_budget(session_and_editor):
    session, editor = session_and_editor
    item = next(
        item for item in editor.catalog.candidates(event="Фуршет")
        if item.name == "Овощной рулетик в азиатском стиле (veg)"
    )
    session.dish_wishes = [editor.match_dish_wish("овощной рулетик", session)]
    session.order.budget_total = Decimal("100000")
    session.order.budget_min_total = None

    result = editor.handle_many(
        session,
        [MenuEditRequest(action="add", target="овощной рулетик")],
        fulfill_explicit_wishes=True,
    )

    added = next(line for line in session.estimate.lines if line.item_id == item.id)
    candidate_prices = [
        editor.catalog.get(item_id).price
        for item_id in session.dish_wishes[0].candidate_item_ids
    ]
    assert result.changed
    assert added.quantity == session.order.guest_count
    assert added.unit_price <= min(candidate_prices) * (
        Decimal(1) + editor.planner.commission_for(session.order) / Decimal(100)
    )
    assert session.estimate.total > session.order.effective_budget
    assert any("превышает бюджет" in warning for warning in session.estimate.warnings)


def test_explicit_menu_list_does_not_keep_unrequested_automatic_dishes(session_and_editor):
    session, editor = session_and_editor
    session.order.event_format = EventFormat.BANQUET
    session.estimate = editor.planner.build(
        session.order, allow_partial=True, explicit_menu_only=True
    )
    names = ["Мясная тарелка", "Плов говядина", "Пирог с яблоком"]
    session.dish_wishes = [editor.match_dish_wish(name, session) for name in names]

    result = editor.handle_many(
        session,
        [MenuEditRequest(action="add", target=name) for name in names],
        fulfill_explicit_wishes=True,
    )

    food = [line.name.casefold() for line in session.estimate.lines if line.kind == "menu"]
    assert result.changed
    assert any("мясное ассорти" in name for name in food)
    assert any("плов в казане" in name for name in food)
    assert any("пирожок с яблоком" in name for name in food)
    assert not any("такос" in name or "оливье" in name or "мороженое" in name for name in food)


def test_quantity_change_and_undo(session_and_editor):
    session, editor = session_and_editor
    line = next(line for line in session.estimate.lines if line.kind == "menu")
    original = line.quantity

    changed = editor.edit_item(session, line.item_id, "increase")
    assert changed.changed
    assert next(x for x in session.estimate.lines if x.item_id == line.item_id).quantity == original + 1
    undone = editor.handle(session, MenuEditRequest(action="undo"))
    assert undone.changed
    assert next(x for x in session.estimate.lines if x.item_id == line.item_id).quantity == original


def test_cancel_pending_does_not_change_estimate(session_and_editor):
    session, editor = session_and_editor
    before = session.estimate.model_dump_json()
    editor.handle(session, MenuEditRequest(
        action="replace", source="ананас", target="что-нибудь другое"
    ))
    result = editor.handle(session, MenuEditRequest(action="cancel"))
    assert session.pending_menu_edit is None
    assert session.estimate.model_dump_json() == before
    assert "отменено" in result.text


def test_pending_choice_can_be_answered_with_full_name(session_and_editor):
    session, editor = session_and_editor
    editor.handle(session, MenuEditRequest(
        action="replace", source="ананас", target="что-нибудь другое"
    ))
    chosen_id = session.pending_menu_edit.source_candidates[0]
    chosen = editor.catalog.get(chosen_id)
    result = editor.answer_pending_text(session, chosen.name)
    assert result.choices
    assert session.pending_menu_edit.stage == "target"
    assert session.pending_menu_edit.selected_source_id == chosen_id


def test_ivan_replacements_and_followup_are_queued_without_poisoning(session_and_editor):
    session, editor = session_and_editor
    actions = [
        MenuEditRequest(action="replace", source="салат с куриной грудкой", target="цезарь"),
        MenuEditRequest(action="replace", source="ананас", target="что-нибудь другое"),
    ]
    first = editor.handle_many(session, actions)
    assert first.choices and len(session.pending_menu_edit.queued) == 1

    editor.select_target(session, 438)
    assert session.pending_menu_edit.stage == "source"
    assert len(session.pending_menu_edit.queued) == 0
    fruit_id = next(
        item_id for item_id in session.pending_menu_edit.source_candidates
        if editor.catalog.get(item_id).name.startswith("Ананас на гриле")
    )
    editor.select_source(session, fruit_id)
    assert session.pending_menu_edit.stage == "target"
    replacement_id = session.pending_menu_edit.target_candidates[0]
    result = editor.select_target(session, replacement_id)

    assert result.changed
    assert session.pending_menu_edit is None
    assert session.estimate is not None
    ids = {line.item_id for line in session.estimate.lines}
    assert 492 not in ids and 438 in ids
    assert fruit_id not in ids and replacement_id in ids


# Behaviour ported from the removed planner-side replacement path: the editor is now the
# only thing that resolves «замени X на Y», so the same guarantees are asserted here.


@pytest.fixture
def salad_session(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    planner = MenuPlanner(catalog, commission_percent=Decimal("10"))
    order = Order(
        chat_id=1,
        client_name="Анна",
        client_phone="+7 900 000-00-00",
        guest_count=20,
        event_date=date(2026, 10, 10),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Москва",
        budget_total=Decimal("500000"),
        needs_service=False,
        needs_tableware=True,
        preferences="Акцент на закусках. Горячее в стол.",
    )
    session = StoredSession(order=order, estimate=planner.build(order))
    pin(session, planner, 492, "Салат")
    pin(session, planner, 494, "Салат", skip=1)
    assert {492, 494} <= {line.item_id for line in session.estimate.lines}
    return session, MenuEditor(catalog, planner)


def test_potato_salad_is_replaced_by_caesar_and_priced_from_catalog(salad_session):
    session, editor = salad_session
    editor.handle_many(session, MenuEditor.parse_text("Заменить салат с куриной грудкой на цезарь"))
    if session.pending_menu_edit:
        editor.select_target(session, 438)

    ids = {line.item_id for line in session.estimate.lines}
    assert 492 not in ids and 438 in ids
    caesar = next(line for line in session.estimate.lines if line.item_id == 438)
    assert caesar.section == "Салат"
    assert caesar.unit_price == Decimal("313.50")
    assert caesar.output == 80


def test_specific_caesar_variant_wins_over_the_plain_one(salad_session):
    session, editor = salad_session
    result = editor.handle(session, MenuEditRequest(
        action="replace", source="салат с куриной грудкой", target="цезарь с креветками"
    ))
    if session.pending_menu_edit:
        assert session.pending_menu_edit.target_candidates[0] == 437
        result = editor.select_target(session, 437)
    assert result.changed
    ids = {line.item_id for line in session.estimate.lines}
    assert 437 in ids and 492 not in ids


@pytest.mark.parametrize(("source", "target", "message"), [
    ("салат с куриной грудкой", "несуществующее блюдо", "Не нашёл подходящих вариантов"),
    ("салат", "цезарь", "несколько"),
    ("салат с куриной грудкой", "плов в казане", "Чем заменить"),
])
def test_unresolvable_replacement_keeps_the_old_dish(salad_session, source, target, message):
    session, editor = salad_session
    result = editor.handle(session, MenuEditRequest(
        action="replace", source=source, target=target
    ))
    assert not result.changed
    assert message in result.text
    assert 492 in {line.item_id for line in session.estimate.lines}


def test_replacing_with_a_dish_already_in_the_menu_is_refused(salad_session):
    session, editor = salad_session
    greek = next(
        line.item_id for line in session.estimate.lines
        if line.item_id and "греческ" in line.name.casefold()
    )
    result = editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target_item_id=greek
    ))
    assert not result.changed
    assert "уже есть в меню" in result.text
    assert 492 in {line.item_id for line in session.estimate.lines}


def test_undo_restores_lines_without_detaching_the_order(session_and_editor):
    """The history holds deep copies; undo must not resurrect a stale order snapshot."""
    session, editor = session_and_editor
    line = next(x for x in session.estimate.lines if x.kind == "menu")
    editor.edit_item(session, line.item_id, "increase")
    session.order.client_name = "Пётр"

    editor.handle(session, MenuEditRequest(action="undo"))

    assert session.estimate.order is session.order
    assert session.estimate.order.client_name == "Пётр"


# The batch of 2026-09-07: a dish added by hand used to get a quantity of its own and
# land at the end of the estimate. See BUGS.md, «Закрыто».


@pytest.fixture
def full_buffet(tmp_path):
    """The reported order: 30 guests, 200 000 ₽, every position at one portion each."""
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    planner = MenuPlanner(catalog, commission_percent=Decimal("10"))
    order = Order(
        chat_id=1,
        client_name="Артем",
        client_phone="+79099099909",
        guest_count=30,
        event_date=date(2026, 9, 12),
        start_time=time(17),
        end_time=time(22),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Ленина 32",
        budget_total=Decimal("1000000"),
        preferences="средиземноморский стиль, с сыром, рыбой",
    )
    session = StoredSession(order=order, estimate=planner.build(order))
    pin(session, planner, 492, "Салат")
    return session, MenuEditor(catalog, planner)


def test_added_dish_is_served_to_as_many_guests_as_the_rest_of_the_draft(full_buffet):
    """Exactly the reported flow: replace the potato salad away, then ask for it back."""
    session, editor = full_buffet
    quantities = [line.quantity for line in session.estimate.lines if line.kind == "menu"]
    # The budget fitter grows portions evenly and stops the moment the target is reached,
    # so the draft is one prevailing quantity with at most a one-portion tail.
    assert max(quantities) - min(quantities) <= 1
    prevailing = max(quantities, key=lambda value: (quantities.count(value), value))
    editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target_item_id=437
    ))
    assert 492 not in {line.item_id for line in session.estimate.lines}

    result = editor.handle(session, MenuEditRequest(action="add", target_item_id=492))

    added = next(line for line in session.estimate.lines if line.item_id == 492)
    assert added.quantity == prevailing, "the editor must not keep a portion rule of its own"
    assert f"{prevailing:g} шт" in result.text
    # ceil(30 * manually_added_portion_ratio) is the answer it used to give.
    assert added.quantity != Decimal(15)


def test_added_dish_lands_in_its_section_instead_of_at_the_end(full_buffet):
    session, editor = full_buffet
    editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target_item_id=437
    ))
    editor.handle(session, MenuEditRequest(action="add", target_item_id=492))

    sections = [line.section for line in session.estimate.lines]
    salads = [index for index, name in enumerate(sections) if name == "Салат"]
    assert salads == list(range(salads[0], salads[0] + len(salads))), "salads must be contiguous"
    first_operational = next(index for index, line in enumerate(session.estimate.lines)
                             if line.kind not in {"menu", "drink"})
    assert sections.index("Салат") < first_operational
    assert sections[-1] == "Логистика"


def test_a_shared_platter_added_by_hand_is_still_counted_per_table(full_buffet):
    """The prevailing quantity is taken from comparable lines, not from any line."""
    session, editor = full_buffet
    platter = next(
        item for item in editor.catalog.search(
            event="Фуршет", section="Блюда в стол", limit=100
        )
        if item.output >= 400 and item.id not in {
            line.item_id for line in session.estimate.lines
        }
    )
    editor.handle(session, MenuEditRequest(action="add", target_item_id=platter.id))

    added = next(line for line in session.estimate.lines if line.item_id == platter.id)
    assert added.quantity == Decimal(3)  # ceil(30 guests / 10 per plate), not 30


def test_a_dish_offered_for_two_events_survives_a_manual_edit(full_buffet):
    """47 catalog rows read «Кофе-пауза, Фуршет».

    `catalog.search` has always matched them with a LIKE, so the planner could offer one
    for a buffet, while an exact comparison declared the same row foreign and dropped it
    from the draft on the first unrelated edit.
    """
    session, editor = full_buffet
    dual = next(
        item for item in editor.catalog.search(
            event="Фуршет", section="Горячие закуски", cheapest_first=True, limit=100
        )
        if "," in item.event
    )
    assert editor._target_allowed(session, dual)

    editor.handle(session, MenuEditRequest(action="add", target_item_id=dual.id))
    assert dual.id in {line.item_id for line in session.estimate.lines}

    other = next(line for line in session.estimate.lines if line.item_id not in {dual.id, None})
    editor.edit_item(session, other.item_id, "increase")
    assert dual.id in {line.item_id for line in session.estimate.lines}


def test_a_manager_may_still_add_an_excluded_position_by_hand(session_and_editor):
    """The exclusion list stops the automatic composition, not the manager.

    A `(veg)` dish and the sea urchin are on the blocklist; both
    have to remain one manual instruction away, because that is exactly how the owner
    described the rule — «это только менеджер указывает».
    """
    session, editor = session_and_editor

    for item_id in (494, 990):
        result = editor.handle(session, MenuEditRequest(action="add", target_item_id=item_id))
        assert result.changed, item_id
        assert any(line.item_id == item_id for line in session.estimate.lines), item_id


def test_replacing_a_dish_with_a_costlier_one_is_not_blocked_by_the_budget(salad_session):
    """A replacement is a manager's decision; the overrun is a warning, not a refusal."""
    session, editor = salad_session
    session.order.budget_total = session.estimate.total
    session.estimate.order.budget_total = session.estimate.total
    source = next(line for line in session.estimate.lines if line.item_id == 492)
    target = max(
        (
            item for item in editor.catalog.candidates(event="Фуршет", section="Салат")
            if item.id not in {line.item_id for line in session.estimate.lines}
        ),
        key=lambda item: item.price,
    )
    assert target.price > source.unit_price

    result = editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target_item_id=target.id
    ))

    assert result.changed
    ids = {line.item_id for line in session.estimate.lines}
    assert target.id in ids and 492 not in ids
    assert session.estimate.total > session.order.effective_budget
    assert any("превышает бюджет" in warning for warning in session.estimate.warnings)


def test_increasing_a_quantity_over_the_budget_is_kept(salad_session):
    """Same rule for the quantity editor: the manager owns the overrun."""
    session, editor = salad_session
    session.order.budget_total = session.estimate.total
    session.estimate.order.budget_total = session.estimate.total
    line = next(line for line in session.estimate.lines if line.item_id == 492)

    result = editor.handle(session, MenuEditRequest(
        action="set_quantity", source_item_id=492, quantity=line.quantity + Decimal(5)
    ))

    assert result.changed
    updated = next(line for line in session.estimate.lines if line.item_id == 492)
    assert updated.quantity == line.quantity + Decimal(5)
    assert session.estimate.total > session.order.effective_budget
