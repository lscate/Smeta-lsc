"""What the dialog produces, and how an order or estimate is rendered for the manager.

A `Reply` is data, not a Telegram call. The conversation builds one; `handlers.py`
turns it into messages. That keeps the whole dialog testable without aiogram mocks.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from catering_bot.exporters import money
from catering_bot.models import Estimate, Order, PassportData

CHOICE_LABEL_LIMIT = 60
# Telegram rejects a message longer than 4096 characters; the margin leaves room for
# the client's own formatting of what it sends.
TEXT_LIMIT = 3900


@dataclass(frozen=True)
class Button:
    text: str
    data: str

    def __post_init__(self) -> None:
        if len(self.data.encode("utf-8")) > 64:
            raise ValueError(f"Telegram callback_data слишком длинная: {self.data!r}")


@dataclass(frozen=True)
class Document:
    path: Path
    caption: str


@dataclass
class Reply:
    """Text, an optional keyboard and optional documents, in that sending order."""

    text: str = ""
    # Messages sent after `text` and before the documents. A manager reads the menu and
    # the notes about it as two different things, so they are two messages.
    extra_texts: list[str] = field(default_factory=list)
    buttons: list[list[Button]] = field(default_factory=list)
    documents: list[Document] = field(default_factory=list)
    alert: str | None = None
    notice: str | None = None
    dialog_id: str | None = None

    @classmethod
    def message(cls, text: str, choices: list[tuple[str, str]] | None = None) -> Reply:
        return cls(text=text, buttons=column(choices or []))

    @classmethod
    def refuse(cls, text: str) -> Reply:
        """Answer a stale or impossible tap without posting a new message."""
        return cls(alert=text)

    @property
    def is_empty(self) -> bool:
        return not self.text and not self.documents


def column(choices: list[tuple[str, str]]) -> list[list[Button]]:
    """One button per row, labels trimmed to what Telegram will actually show."""
    return [
        [Button(
            text=label if len(label) <= CHOICE_LABEL_LIMIT
            else label[: CHOICE_LABEL_LIMIT - 1] + "…",
            data=data,
        )]
        for label, data in choices
    ]


def section_token(section: str) -> str:
    """Stable id for a menu section.

    The previous keyboard encoded a position in a sorted list, so any change to the
    estimate silently repointed the button at a different section.
    """
    return hashlib.blake2s(section.encode("utf-8"), digest_size=4).hexdigest()


def menu_keyboard() -> list[list[Button]]:
    return column([("Составить меню", "make_menu")])


def approval_keyboard() -> list[list[Button]]:
    return column([
        ("Утвердить меню", "approve_menu"),
        ("Редактировать меню", "edit:open"),
        ("Пересобрать меню", "rebuild_menu"),
    ])


def contract_keyboard() -> list[list[Button]]:
    return column([("Перейти к договору", "start_contract")])


def passport_keyboard() -> list[list[Button]]:
    return column([
        ("Данные верны", "confirm_passport"),
        ("Отменить", "cancel_passport"),
    ])


def passport_prompt_keyboard() -> list[list[Button]]:
    return column([("Вернуться к меню", "cancel_passport")])


def order_summary(order: Order, requested_menu: list[str] | None = None) -> str:
    budget = money(order.effective_budget) if order.effective_budget else "—"
    if order.budget_min_total and order.effective_budget:
        budget = f"{money(order.budget_min_total)}–{money(order.effective_budget)}"
    commission = (
        f"{order.commission_percent:g}%"
        if order.commission_percent is not None else "по настройке"
    )
    start = order.start_time.strftime("%H:%M") if order.start_time else "—"
    end = order.end_time.strftime("%H:%M") if order.end_time else "—"
    exclusions = "; ".join(constraint.text for constraint in order.menu_exclusions) or "—"
    menu_preferences = "; ".join(
        constraint.text for constraint in order.menu_preferences
    ) or "—"
    section_quantities = "; ".join(
        f"{section}: {quantity:g} шт."
        for section, quantity in order.section_quantities.items()
    ) or "—"
    minimum_output = (
        f"Минимальный выход: {order.min_food_grams_per_person:g} г/гостя\n"
        if order.min_food_grams_per_person is not None
        else "Минимальный выход: по норме формата\n"
    )
    return (
        "Данные заказа:\n"
        f"Клиент: {order.client_name or '—'}\n"
        f"Телефон: {order.client_phone or '—'}\n"
        f"Дата и время: {order.event_date or '—'}, {start}–{end}\n"
        f"Формат: {order.format_label}\n"
        f"Гостей: {order.guest_count or '—'}\n"
        f"Город: {order.venue_city or '—'}\n"
        f"Адрес: {order.venue_address or '—'}\n"
        f"Бюджет: {budget}\n"
        + minimum_output
        + (
        f"Комиссия: {commission}\n"
        f"Логистика: {money(order.logistics_total) if order.logistics_total is not None else 'по тарифу'}\n"
        f"Обслуживание: {_tristate(order.needs_service)}\n"
        f"Повара дополнительно: {_tristate(order.needs_cooks)}\n"
        f"Сервировка и посуда: {_tristate(order.needs_tableware)}\n"
        f"Предпочтения: {order.preferences or '—'}\n"
        f"Пожелания к меню: {menu_preferences}\n"
        f"Количество по категориям: {section_quantities}\n"
        f"Исключения: {exclusions}"
        )
        + (
            "\nЗапрошенные блюда: " + "; ".join(requested_menu)
            if requested_menu else ""
        )
    )


def _tristate(value: bool | None) -> str:
    return "да" if value is True else "нет" if value is False else "—"


def estimate_preview(estimate: Estimate) -> str:
    # Every position is printed. While the estimate is being assembled, a hidden line is
    # a line nobody checked: the manager approves what they can see, and long texts are
    # split into several messages by `split_message()` instead of being cut short.
    menu_lines = [line for line in estimate.lines if line.kind in {"menu", "drink"}]
    preview = "\n".join(_line(line) for line in menu_lines)
    operational = [line for line in estimate.lines if line.kind not in {"menu", "drink"}]
    operations = "\n".join(_line(line) for line in operational)
    subtotals = {
        "Еда": estimate.subtotal("menu"),
        "Напитки": estimate.subtotal("drink"),
        "Персонал": estimate.subtotal("staff"),
        "Сервировка и оборудование": estimate.subtotal("equipment"),
        "Логистика": estimate.subtotal("logistics"),
    }
    breakdown = "\n".join(
        f"• {label}: {money(value)}" for label, value in subtotals.items() if value
    )
    food_weight = sum(
        (line.output * line.quantity for line in estimate.lines if line.kind == "menu"),
        Decimal(0),
    )
    food_per_guest = (
        food_weight / Decimal(estimate.order.guest_count)
        if estimate.order.guest_count else Decimal(0)
    )
    budget = estimate.order.effective_budget
    budget_status = ""
    if budget:
        reserve = budget - estimate.total
        utilization = estimate.total / budget * Decimal("100")
        budget_status = (
            f"\nБюджет: {money(budget)}; использовано {utilization:.1f}%"
            + (f"; резерв {money(reserve)}" if reserve >= 0 else "")
        )
    return (
        f"Предложение:\n{preview}\n\n"
        + (f"Дополнительные расходы:\n{operations}\n\n" if operations else "")
        + f"Разбивка:\n{breakdown}\n\n"
        f"Итого: {money(estimate.total)} ({money(estimate.per_person)} на гостя)\n"
        f"Выход еды: {food_weight / Decimal(1000):,.1f} кг "
        f"({food_per_guest:,.0f} г на гостя)\n"
        f"Комиссия: {estimate.commission_percent:g}% распределена в ценах."
        f"{budget_status}"
    )


def manager_notes(estimate: Estimate) -> str:
    """What the manager has to reconcile, as its own message after the estimate."""
    if not estimate.warnings:
        return ""
    return "Проверить менеджеру:\n" + "\n".join(f"• {w}" for w in estimate.warnings)


def estimate_messages(estimate: Estimate) -> tuple[str, list[str]]:
    """The estimate and the notes about it, in sending order."""
    notes = manager_notes(estimate)
    return estimate_preview(estimate), [notes] if notes else []


def split_message(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """Cut a long message on line boundaries; Telegram refuses more than 4096 chars."""
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:  # a single line longer than the whole limit
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if not current:
            current = line
        elif len(current) + 1 + len(line) <= limit:
            current += "\n" + line
        else:
            chunks.append(current)
            current = line
    if current:
        chunks.append(current)
    return chunks


def _line(line) -> str:
    return (
        f"• {line.name} — {line.quantity:g} × {money(line.unit_price)} "
        f"= {money(line.total)}"
    )


def passport_summary(passport: PassportData) -> str:
    return (
        "Проверьте распознанные данные:\n"
        f"ФИО: {passport.full_name}\n"
        f"Паспорт: {passport.series} {passport.number}\n"
        f"Дата рождения: {passport.birth_date:%d.%m.%Y}\n"
        f"Место рождения: {passport.birth_place}\n"
        f"Выдан: {passport.issued_by}\n"
        f"Дата выдачи: {passport.issue_date:%d.%m.%Y}\n"
        f"Код подразделения: {passport.department_code}\n"
        f"Регистрация: {passport.registration_address or 'не распознана'}\n\n"
        "Если что-то распознано неверно — пришлите правильные реквизиты текстом."
    )
