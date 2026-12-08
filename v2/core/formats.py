"""The four planning formats.

Deliberately not the same enum as `CatalogEvent`: the `Events` column of the CSV carries
nine values, three of which («Напитки», «Анимация», «Дополнительные расходы») are catalog
sections rather than formats, and it has no «доставка» at all. Mapping a format onto the
catalog events it may draw from is the job of a slot template's `filters.events`, which is
data a manager edits — not a branch in the code (08-roadmap.md, решение от 2026-09-17).
"""

from __future__ import annotations

from enum import StrEnum


class EventFormat(StrEnum):
    BUFFET = "buffet"
    BANQUET = "banquet"
    COFFEE_BREAK = "coffee_break"
    DELIVERY = "delivery"


#: Russian labels for UI, exports and Telegram. The enum values stay latin so that they
#: can be URL path segments and JSON keys without escaping.
FORMAT_TITLES: dict[EventFormat, str] = {
    EventFormat.BUFFET: "Фуршет",
    EventFormat.BANQUET: "Банкет",
    EventFormat.COFFEE_BREAK: "Кофе-брейк",
    EventFormat.DELIVERY: "Доставка",
}

#: «Операционные расходы считаются один раз по самому тяжёлому этапу»
#: (01-knowledge-base.md, 3): банкет > фуршет > кофе-пауза > доставка.
FORMAT_WEIGHT: dict[EventFormat, int] = {
    EventFormat.BANQUET: 4,
    EventFormat.BUFFET: 3,
    EventFormat.COFFEE_BREAK: 2,
    EventFormat.DELIVERY: 1,
}


def heaviest(formats: list[EventFormat]) -> EventFormat:
    """The stage the operational reserve is computed from."""
    if not formats:
        raise ValueError("Мероприятие без форматов")
    return max(formats, key=lambda value: FORMAT_WEIGHT[value])


def title(value: EventFormat) -> str:
    return FORMAT_TITLES[value]
