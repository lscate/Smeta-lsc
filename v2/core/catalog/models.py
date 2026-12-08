"""Catalog domain types and the derived values computed at import time.

Everything here is a pure function of one CSV row. The derivations live in one place on
purpose: in v1 «is this a dish?» was re-decided by every caller through a different
`Sign` comparison, and the weight of an estimate depended on which copy of the rule ran
(see 02-v1-diagnosis.md). In v2 the answer is computed once, stored, and indexed.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, Field

# Prices are money and stay Decimal; ₽/г is quantized to this step for storage and
# display. Four digits keep 0,3 г caviar rows apart without pretending to be exact.
SPECIFIC_PRICE_STEP = Decimal("0.0001")


def normalize(value: str) -> str:
    """Catalog text reduced to a comparable form: case, «ё», stray «\\», whitespace."""
    return " ".join(value.casefold().replace("ё", "е").replace("\\", "").split())


class ItemKind(StrEnum):
    FOOD = "food"
    DRINK = "drink"
    STAFF = "staff"
    EQUIPMENT = "equipment"
    LOGISTICS = "logistics"
    ANIMATION = "animation"
    SERVICE = "service"


class Protein(StrEnum):
    MEAT = "meat"
    FISH = "fish"
    VEGAN = "vegan"


class CatalogEvent(StrEnum):
    """Values actually present in the `Events` column of the CSV.

    Not the same set as the planner's event formats: the column also carries «Напитки»,
    «Анимация» and «Дополнительные расходы», which are catalog sections rather than
    formats, and it has no «доставка» at all. The planner's mapping onto these values is
    the job of the slot templates (этап 2), not of the catalog.
    """

    BUFFET = "Фуршет"
    BANQUET = "Банкет"
    COFFEE_BREAK = "Кофе-пауза"
    BREAKFAST = "Завтрак"
    BRUNCH = "Бранч"
    KIDS = "Детское меню"
    DRINKS = "Напитки"
    ANIMATION = "Анимация"
    EXTRA = "Дополнительные расходы"


#: Food pools the feasibility check reads distributions from (04-planning-pipeline.md, 3).
FOOD_EVENTS: tuple[CatalogEvent, ...] = (
    CatalogEvent.BUFFET,
    CatalogEvent.BANQUET,
    CatalogEvent.COFFEE_BREAK,
    CatalogEvent.BREAKFAST,
    CatalogEvent.BRUNCH,
    CatalogEvent.KIDS,
)

# `Sign` → kind. Written out per value rather than by keyword so that a new section in
# the CSV fails loudly in the import report instead of silently counting as food.
_SERVICE_SECTIONS: dict[str, ItemKind] = {
    "персонал": ItemKind.STAFF,
    "логистика": ItemKind.LOGISTICS,
    "аренда оборудования": ItemKind.EQUIPMENT,
    "аренда посуды": ItemKind.EQUIPMENT,
    "одноразовая посуда": ItemKind.EQUIPMENT,
    "декор": ItemKind.SERVICE,
    "лед": ItemKind.SERVICE,
    "доп. услуги": ItemKind.SERVICE,
}

_DRINK_SECTIONS = frozenset({"безалкогольные напитки", "алкогольные напитки"})

# `Submenu-2` → protein family. The column is curator-written, so the variants are
# listed instead of guessed. «краб», «креветка», «икра» and «рыба» are grouped with
# «рыба/морепродукты»: the planner balances meat against fish, and leaving 8 seafood
# rows without a family would quietly exclude them from that balance.
_PROTEINS: dict[str, Protein] = {
    "мясо": Protein.MEAT,
    "птица": Protein.MEAT,
    "сало": Protein.MEAT,
    "bbq/казан/мангал": Protein.MEAT,
    "рыба": Protein.FISH,
    "рыба/морепродукты": Protein.FISH,
    "моллюски": Protein.FISH,
    "ежи": Protein.FISH,
    "краб": Protein.FISH,
    "креветка": Protein.FISH,
    "икра": Protein.FISH,
    "веган": Protein.VEGAN,
}


def parse_events(raw: str) -> list[str]:
    """`Events` is a comma-separated list, not a string to run LIKE against.

    47 rows read «Кофе-пауза, Фуршет». A LIKE over the raw column is how v1 let a coffee
    pause row into a buffet pool and back; the list is stored and matched exactly.
    """
    return [part.strip() for part in raw.split(",") if part.strip()]


def derive_kind(section: str, events: list[str]) -> ItemKind:
    normalized_section = normalize(section)
    normalized_events = {normalize(event) for event in events}
    if normalized_section == "анимация" or "анимация" in normalized_events:
        return ItemKind.ANIMATION
    if normalized_section in _SERVICE_SECTIONS:
        return _SERVICE_SECTIONS[normalized_section]
    if normalized_section in _DRINK_SECTIONS:
        return ItemKind.DRINK
    return ItemKind.FOOD


def derive_protein(submenu2: str) -> Protein | None:
    return _PROTEINS.get(normalize(submenu2))


def derive_is_hit(submenu3: str) -> bool:
    return "хит" in normalize(submenu3)


def derive_specific_price(price: Decimal, output: Decimal, unit: str) -> Decimal | None:
    """₽ per gram — the primary selection index of v2.

    Defined only where it means something: a weight unit and a positive output. A staff
    hour or a 750 ml bottle has no ₽/г, and inventing one would put it into the food
    pools that feasibility reads (инвариант I6).
    """
    if normalize(unit) != "гр" or output <= 0:
        return None
    return (price / output).quantize(SPECIFIC_PRICE_STEP)


class MenuItem(BaseModel):
    """A catalog row with its derived values. Immutable: it mirrors the CSV."""

    model_config = {"frozen": True}

    id: int
    name: str
    price: Decimal
    output: Decimal = Decimal("0")
    unit: str = ""
    events: list[str] = Field(default_factory=list)
    submenu1: str = ""
    submenu2: str = ""
    submenu3: str = ""
    section: str = ""

    kind: ItemKind = ItemKind.FOOD
    specific_price: Decimal | None = None
    is_hit: bool = False
    protein: Protein | None = None

    auto_selectable: bool = True
    auto_block_code: str | None = None
    auto_block_reason: str | None = None
    #: NULL = follow the stop list; True/False = a manager decided by hand and that
    #: decision survives re-import.
    manual_auto_selectable: bool | None = None
    #: Stop-list groups that only unlock on request («гарнир», «вегетарианское»).
    #: Not a block: the row is available the moment the brief asks for the group.
    on_request_groups: list[str] = Field(default_factory=list)

    catalog_version: str = ""

    @classmethod
    def from_row(cls, row: dict[str, str]) -> MenuItem:
        """Build an item from one `csv.DictReader` row, deriving everything derivable."""
        price = parse_decimal(row["Price"])
        output = parse_decimal(row["Output in gr/ml"])
        unit = row["In"].strip()
        events = parse_events(row["Events"])
        section = row["Sign"].strip()
        return cls(
            id=int(row["ID"]),
            name=row["Descriptions"].strip(),
            price=price,
            output=output,
            unit=unit,
            events=events,
            submenu1=row["Submenu-1"].strip(),
            submenu2=row["Submenu-2"].strip(),
            submenu3=row["Submenu-3"].strip(),
            section=section,
            kind=derive_kind(section, events),
            specific_price=derive_specific_price(price, output, unit),
            is_hit=derive_is_hit(row["Submenu-3"]),
            protein=derive_protein(row["Submenu-2"]),
        )

    @property
    def counts_as_food_weight(self) -> bool:
        """Инвариант I6: only these rows may be added up into the weight of the menu."""
        return self.kind is ItemKind.FOOD and normalize(self.unit) == "гр" and self.output > 0


def parse_decimal(value: str) -> Decimal:
    from decimal import InvalidOperation

    cleaned = (value or "").strip().replace(" ", "").replace(" ", "").replace(",", ".")
    try:
        return Decimal(cleaned or "0")
    except InvalidOperation as error:
        raise ValueError(f"Некорректное число в каталоге: {value!r}") from error
