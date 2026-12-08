from datetime import date, time
from decimal import Decimal

import pytest

from catering_bot.app.states import Action, allows, refusal, resolve
from catering_bot.models import (
    Estimate,
    EventFormat,
    MenuEditRequest,
    Order,
    OrderStatus,
    PassportData,
    PendingMenuEdit,
    StoredSession,
)


def complete_order(**updates) -> Order:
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
        budget_total=Decimal("100000"),
    )
    data.update(updates)
    return Order(**data)


def session_with(status: OrderStatus, *, estimate=True, passport=False, pending=False):
    order = complete_order(status=status)
    session = StoredSession(order=order, dialog_id="test")
    if estimate:
        session.estimate = Estimate(order=order, lines=[])
    if passport:
        session.passport = PassportData(
            last_name="Иванов", first_name="Иван", series="1234", number="567890",
            issued_by="ОВД", issue_date=date(2020, 1, 1), department_code="123-456",
            birth_date=date(1990, 1, 1), birth_place="Москва",
        )
    if pending:
        session.pending_menu_edit = PendingMenuEdit(
            request=MenuEditRequest(action="replace"), stage="source"
        )
    return session


def test_incomplete_order_collects_and_allows_nothing():
    session = StoredSession(order=Order(chat_id=1))
    assert resolve(session) == OrderStatus.COLLECTING
    assert not allows(session, Action.MAKE_MENU)
    assert "не хватает" in refusal(session, Action.MAKE_MENU)


def test_complete_order_without_estimate_is_ready_for_menu():
    session = StoredSession(order=complete_order())
    assert resolve(session) == OrderStatus.READY_FOR_MENU
    assert allows(session, Action.MAKE_MENU)
    assert not allows(session, Action.APPROVE_MENU)


@pytest.mark.parametrize("status", [
    OrderStatus.MENU_PROPOSED,
    OrderStatus.MENU_APPROVED,
    OrderStatus.AWAITING_PASSPORT,
    OrderStatus.PASSPORT_REVIEW,
    OrderStatus.CONTRACT_READY,
])
def test_losing_the_estimate_rewinds_every_downstream_state(status):
    """An order change drops the estimate; nothing downstream may stay reachable."""
    session = session_with(status, estimate=False)
    assert resolve(session) == OrderStatus.READY_FOR_MENU
    assert not allows(session, Action.APPROVE_MENU)
    assert not allows(session, Action.START_CONTRACT)


def test_pending_edit_is_a_real_state_and_blocks_approval():
    session = session_with(OrderStatus.MENU_PROPOSED, pending=True)
    assert resolve(session) == OrderStatus.EDIT_PENDING
    assert allows(session, Action.EDIT_MENU)
    assert not allows(session, Action.APPROVE_MENU)
    assert "завершите или отмените" in refusal(session, Action.APPROVE_MENU)


def test_stale_edit_pending_status_without_pending_edit_heals():
    session = session_with(OrderStatus.EDIT_PENDING, pending=False)
    assert resolve(session) == OrderStatus.MENU_PROPOSED
    assert allows(session, Action.APPROVE_MENU)


def test_passport_review_without_passport_falls_back_to_awaiting():
    session = session_with(OrderStatus.PASSPORT_REVIEW, passport=False)
    assert resolve(session) == OrderStatus.AWAITING_PASSPORT
    assert not allows(session, Action.CONFIRM_PASSPORT)


def test_contract_flow_refuses_menu_actions_with_a_way_out():
    session = session_with(OrderStatus.AWAITING_PASSPORT)
    assert not allows(session, Action.APPROVE_MENU)
    assert "Отмените" in refusal(session, Action.APPROVE_MENU)


def test_contract_ready_still_allows_reissue_and_further_edits():
    session = session_with(OrderStatus.CONTRACT_READY, passport=True)
    assert allows(session, Action.REISSUE_CONTRACT)
    assert allows(session, Action.EDIT_MENU)
    assert allows(session, Action.MAKE_MENU)
