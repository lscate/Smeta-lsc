"""Explicit dialog state machine.

Before this module the dialog state lived in three places at once: `OrderStatus`,
the presence of `session.estimate`, and the presence of `session.pending_menu_edit`.
They could disagree, and every handler guarded against that on its own. Here the state
is derived once, inconsistencies are healed, and each action declares the states it is
valid in — so a tap on a stale inline keyboard gets one predictable answer.
"""

from __future__ import annotations

from enum import StrEnum

from catering_bot.models import OrderStatus, StoredSession


class Action(StrEnum):
    MAKE_MENU = "make_menu"
    EDIT_MENU = "edit_menu"
    APPROVE_MENU = "approve_menu"
    START_CONTRACT = "start_contract"
    SEND_PASSPORT = "send_passport"
    CONFIRM_PASSPORT = "confirm_passport"
    REISSUE_CONTRACT = "reissue_contract"


ALLOWED: dict[OrderStatus, frozenset[Action]] = {
    OrderStatus.COLLECTING: frozenset(),
    OrderStatus.READY_FOR_MENU: frozenset({Action.MAKE_MENU}),
    OrderStatus.MENU_PROPOSED: frozenset({
        Action.MAKE_MENU, Action.EDIT_MENU, Action.APPROVE_MENU,
    }),
    OrderStatus.EDIT_PENDING: frozenset({Action.EDIT_MENU, Action.MAKE_MENU}),
    OrderStatus.MENU_APPROVED: frozenset({
        Action.MAKE_MENU, Action.EDIT_MENU, Action.APPROVE_MENU, Action.START_CONTRACT,
    }),
    OrderStatus.AWAITING_PASSPORT: frozenset({Action.SEND_PASSPORT}),
    OrderStatus.PASSPORT_REVIEW: frozenset({
        Action.SEND_PASSPORT, Action.CONFIRM_PASSPORT,
    }),
    OrderStatus.CONTRACT_READY: frozenset({
        Action.MAKE_MENU, Action.EDIT_MENU, Action.APPROVE_MENU,
        Action.START_CONTRACT, Action.REISSUE_CONTRACT,
    }),
}

REFUSALS: dict[Action, str] = {
    Action.MAKE_MENU: "Для расчёта ещё не хватает данных заказа.",
    Action.EDIT_MENU: "Сначала составьте меню — тогда его можно будет править.",
    Action.APPROVE_MENU: "Сначала составьте меню.",
    Action.START_CONTRACT: "Сначала утвердите меню.",
    Action.SEND_PASSPORT: "Документ сейчас не нужен. Нажмите «Перейти к договору».",
    Action.CONFIRM_PASSPORT: "Нет распознанных данных для подтверждения.",
    Action.REISSUE_CONTRACT: (
        "Для перевыпуска договора нужны утверждённое меню и подтверждённый паспорт."
    ),
}

# States in which the estimate is what the manager is currently working on.
WITH_ESTIMATE = frozenset({
    OrderStatus.MENU_PROPOSED,
    OrderStatus.EDIT_PENDING,
    OrderStatus.MENU_APPROVED,
    OrderStatus.AWAITING_PASSPORT,
    OrderStatus.PASSPORT_REVIEW,
    OrderStatus.CONTRACT_READY,
})

PASSPORT_STATES = frozenset({OrderStatus.AWAITING_PASSPORT, OrderStatus.PASSPORT_REVIEW})


def resolve(session: StoredSession) -> OrderStatus:
    """The state the session is really in, healing any stored inconsistency."""
    status = session.order.status
    collecting = (
        OrderStatus.COLLECTING
        if session.order.missing_estimate_fields
        else OrderStatus.READY_FOR_MENU
    )
    if status in WITH_ESTIMATE and session.estimate is None:
        # An order change dropped the estimate; everything downstream is void.
        return collecting
    if session.pending_menu_edit is not None and session.estimate is not None:
        return OrderStatus.EDIT_PENDING
    if status == OrderStatus.EDIT_PENDING:
        return OrderStatus.MENU_PROPOSED
    if status == OrderStatus.PASSPORT_REVIEW and session.passport is None:
        return OrderStatus.AWAITING_PASSPORT
    if status in {OrderStatus.COLLECTING, OrderStatus.READY_FOR_MENU}:
        return collecting
    return status


def allows(session: StoredSession, action: Action) -> bool:
    return action in ALLOWED[resolve(session)]


def refusal(session: StoredSession, action: Action) -> str:
    """Why the action is not available right now, in the manager's terms."""
    state = resolve(session)
    if state == OrderStatus.EDIT_PENDING and action in {
        Action.APPROVE_MENU, Action.START_CONTRACT
    }:
        return "Сначала завершите или отмените изменение меню."
    if state in PASSPORT_STATES and action != Action.SEND_PASSPORT:
        return "Сейчас идёт оформление договора. Отмените его, чтобы вернуться к меню."
    if action == Action.MAKE_MENU and state == OrderStatus.COLLECTING:
        missing = ", ".join(session.order.missing_estimate_fields)
        return f"Для расчёта не хватает: {missing}."
    return REFUSALS[action]
