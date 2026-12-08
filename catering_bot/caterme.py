"""Parse CaterMe order-page text into the bot's deterministic input model.

The website is accessed separately by browser automation.  This module never logs in,
stores credentials, or makes network requests; it only converts an already obtained
page into an ``OrderUpdate``.  Fields hidden by CaterMe are deliberately left absent
so the normal dialog asks the manager for them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from catering_bot.models import EventFormat, OrderUpdate

_ORDER_ID_RE = re.compile(r"Заявка №(\d+)")
_PEOPLE_RE = re.compile(r"\bна\s+(\d+)\s+персон", re.IGNORECASE)
_DATE_TIME_RE = re.compile(
    r"(\d{2}\.\d{2}\.\d{4}).*?\b([кс])\s+(\d{1,2}:\d{2})(?:\s+до\s+(\d{1,2}:\d{2}))?"
)
_BUDGET_RE = re.compile(r"([\d\s\u00a0]+)\s*₽\s*\((\d[\d\s\u00a0]*)\s*₽/чел\)")
_FORMAT_MAP = {
    "доставка блюд и напитков": EventFormat.DELIVERY,
    "фуршет": EventFormat.BUFFET,
    "банкет": EventFormat.BANQUET,
    "кофе-брейк": EventFormat.COFFEE_BREAK,
}


@dataclass(frozen=True)
class CaterMeOrder:
    """A parsed CaterMe lead plus its stable source reference."""

    order_id: str
    source_url: str
    update: OrderUpdate
    missing_from_source: tuple[str, ...]


def _line_after(text: str, label: str) -> str | None:
    lines = [" ".join(line.split()) for line in text.replace("\u00a0", " ").splitlines()]
    for index, line in enumerate(lines[:-1]):
        if line == label:
            return lines[index + 1] or None
    return None


def _city(value: str | None) -> str | None:
    if not value:
        return None
    normalized = value.replace("г ", "").strip()
    return {"Москва": "Москва", "Санкт-Петербург": "Санкт-Петербург"}.get(normalized, normalized)


def _format(value: str | None) -> EventFormat | None:
    if not value:
        return None
    return _FORMAT_MAP.get(value.strip().casefold())


def _money(value: str) -> Decimal:
    return Decimal(value.replace("\u00a0", "").replace(" ", ""))


def parse_order_page(text: str, source_url: str) -> CaterMeOrder:
    """Convert the visible text of a CaterMe order page into an ``OrderUpdate``.

    CaterMe intentionally hides exact address and contact details before an offer is
    chosen.  We do not invent them or substitute a city for the address.
    """
    normalized = text.replace("\u00a0", " ")
    order_match = _ORDER_ID_RE.search(normalized)
    if not order_match:
        raise ValueError("Не найден номер заявки CaterMe")

    title = _line_after(normalized, "Заявка №" + order_match.group(1)) or ""
    people_match = _PEOPLE_RE.search(title) or _PEOPLE_RE.search(normalized)
    date_match = _DATE_TIME_RE.search(normalized)
    budget_match = _BUDGET_RE.search(normalized)
    event_date = start_time = end_time = None
    if date_match:
        event_date = datetime.strptime(date_match.group(1), "%d.%m.%Y").date()
        start_time = datetime.strptime(date_match.group(3), "%H:%M").time()
        if date_match.group(4):
            end_time = datetime.strptime(date_match.group(4), "%H:%M").time()

    preferences = _line_after(normalized, "Доп. пожелания по меню")
    occasion = _line_after(normalized, "Повод проведения")
    update = OrderUpdate(
        guest_count=int(people_match.group(1)) if people_match else None,
        event_date=event_date,
        start_time=start_time,
        end_time=end_time,
        event_format=_format(_line_after(normalized, "Формат")),
        venue_city=_city(_line_after(normalized, "Адрес проведения")),
        budget_total=_money(budget_match.group(1)) if budget_match else None,
        budget_per_person=_money(budget_match.group(2)) if budget_match else None,
        preferences=preferences,
        occasion=occasion,
        needs_tableware=True if _line_after(normalized, "Посуда") else None,
    )
    missing = ["телефон", "точный адрес"]
    if update.end_time is None:
        missing.append("время окончания")
    if update.budget_total is None:
        missing.append("бюджет")
    return CaterMeOrder(order_match.group(1), source_url, update, tuple(missing))
