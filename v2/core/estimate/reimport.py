"""A re-uploaded estimate XLSX → commands of the edit log (06-api.md, «Импорт XLSX»).

The sheet is the truth for whatever it shows: names, output, quantities, client prices,
the header. It is not a new plan: the file rebuilds the estimate it was exported from
(brief + edit log from its hidden sheet), and every difference becomes an ordinary
command of the log — `set_guests`/`set_deal`/`set_address` first, then `update`, `delete`
and `add` over lines. The result is therefore explainable by the same trace and can be
undone with the same «Отменить правку».

Two passes, because `set_guests` rescales quantities and may add or drop the staff-meal
row: the header commands are replayed first, and the lines are compared with what they
produced. Quantities in the sheet are absolute, so after a new guest count the rescaled
quantities are overwritten by the ones the manager wrote.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from v2.core.catalog.models import MenuItem, normalize

if TYPE_CHECKING:
    from v2.adapters.xlsx_roundtrip import SheetEstimate, SheetRow

PRICE_TOLERANCE = Decimal("0.005")
AMOUNT_TOLERANCE = Decimal("0.0005")
_DATE_DOTTED = re.compile(r"^(\d{1,2})\.(\d{1,2})\.(\d{2,4})$")


class ReimportError(ValueError):
    """A value in the sheet cannot become a command; the message names the cell."""


@dataclass
class ImportReport:
    notes: list[str] = field(default_factory=list)
    updated: int = 0
    deleted: int = 0
    added: int = 0
    added_from_catalog: int = 0

    def summary(self) -> list[str]:
        counts = []
        if self.updated:
            counts.append(f"изменено строк: {self.updated}")
        if self.deleted:
            counts.append(f"удалено: {self.deleted}")
        if self.added:
            counts.append(f"добавлено: {self.added} (из каталога {self.added_from_catalog})")
        return [", ".join(counts) if counts else "строки сметы совпадают с файлом", *self.notes]


def _date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        pass
    match = _DATE_DOTTED.match(value)
    if match:
        day, month, year = (int(part) for part in match.groups())
        try:
            return date(year + 2000 if year < 100 else year, month, day).isoformat()
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(value).date().isoformat()
    except ValueError:
        raise ReimportError(f"Дата «{value}» не распознана: нужна вида 25.10.2026") from None


def _times(value: str) -> tuple[str, str]:
    parts = [part.strip() for part in re.split(r"[–—-]", value) if part.strip()]
    if len(parts) != 2:
        raise ReimportError(f"Время «{value}» не распознано: нужно вида 18:00–23:00")
    return parts[0].replace(".", ":"), parts[1].replace(".", ":")


def header_edits(sheet: SheetEstimate, city: str, report: ImportReport) -> list[dict[str, Any]]:
    """Commands for the header fields the manager changed since export."""
    exported = sheet.meta.get("header", {})
    changed = {key: value for key, value in sheet.header.items() if value != exported.get(key, "")}
    edits: list[dict[str, Any]] = []
    if "guests" in changed:
        try:
            guests = int(Decimal(changed["guests"].replace(",", ".")))
        except ArithmeticError:
            raise ReimportError(f"Количество персон «{changed['guests']}» — не число") from None
        if guests < 1:
            raise ReimportError("Количество персон должно быть больше нуля")
        edits.append({"action": "set_guests", "guests": guests})
        report.notes.append(f"гостей: {exported.get('guests') or '—'} → {guests}, "
                            "количества взяты из файла как есть")
    deal: dict[str, str] = {}
    for key in ("client_name", "client_phone", "manager_name"):
        if key in changed:
            deal[key] = changed[key]
    if "client_name" in changed:
        # The genitive was made for the old name; the card falls back to «заказчика».
        deal["client_name_genitive"] = ""
    if "event_date" in changed:
        deal["event_date"] = _date(changed["event_date"]) if changed["event_date"] else ""
    if "time" in changed:
        start, end = _times(changed["time"]) if changed["time"] else ("", "")
        deal.update(start_time=start, end_time=end)
    if deal:
        edits.append({"action": "set_deal", "deal": deal})
        report.notes.append("обновлены данные сделки из шапки")
    if "address" in changed:
        value = changed["address"]
        prefix = f"{city}, "
        if value.casefold().startswith(prefix.casefold()):
            value = value[len(prefix):]
        elif normalize(value) != normalize(city):
            report.notes.append(f"адрес записан как есть, город сметы остался «{city}» — "
                                "если город другой, скажите это боту")
        if normalize(value) != normalize(city) and value:
            edits.append({"action": "set_address", "address": value})
    return edits


def _same(line: dict[str, Any], identity: dict[str, Any], *, by_name: bool = True) -> bool:
    return (line.get("item_id") == identity.get("item_id")
            and line.get("slot_key") == identity.get("slot_key")
            and (not by_name or normalize(line.get("name") or "") == normalize(identity.get("name") or "")))


def _match(lines: list[dict[str, Any]], rows: list[SheetRow],
           identities: dict[str, dict[str, Any]]) -> dict[int, int]:
    """Row number → index of the line it shows. The index at export is tried first; if
    the header commands shifted the lines, the same item in the same slot is looked up."""
    used: set[int] = set()
    matched: dict[int, int] = {}
    for row in rows:
        identity = identities.get(str(row.key)) if row.key is not None else None
        if identity is None:
            continue
        found = None
        if row.key < len(lines) and row.key not in used and _same(lines[row.key], identity):
            found = row.key
        for strict in (True, False):
            if found is not None:
                break
            found = next((index for index, line in enumerate(lines)
                          if index not in used and _same(line, identity, by_name=strict)), None)
        if found is not None:
            used.add(found)
            matched[row.row] = found
    return matched


def _differs(new: Decimal | None, old: Any, tolerance: Decimal) -> bool:
    return new is not None and abs(new - Decimal(str(old or 0))) > tolerance


def line_edits(
    lines: list[dict[str, Any]], sheet: SheetEstimate, find_item: Callable[[str], MenuItem | None],
    report: ImportReport,
) -> list[dict[str, Any]]:
    """`update` for changed rows, `delete` for lines missing from the sheet (or zeroed),
    `add` for rows typed in by hand — from the catalog when the name is exactly a
    catalog name, otherwise a manual line in the section of its block."""
    identities = sheet.meta.get("lines", {})
    matched = _match(lines, sheet.rows, identities)
    updates: list[dict[str, Any]] = []
    deleted: set[int] = set()
    added: list[dict[str, Any]] = []
    section_above: dict[str, str] = {}
    for row in sheet.rows:
        index = matched.get(row.row)
        if index is None:
            if row.key is not None:
                report.notes.append(f"строка {row.row} «{row.name}» не нашлась в смете, "
                                    "добавлена как новая")
            if not row.name or not row.quantity:
                continue
            item = find_item(row.name)
            edit: dict[str, Any] = {"action": "add", "quantity": str(row.quantity)}
            if row.unit_price is not None:
                edit["unit_price"] = str(row.unit_price)
            if item is not None:
                edit["item_id"] = item.id
                report.added_from_catalog += 1
            else:
                heading = row.heading.split(" / ")[0].strip()
                edit.update(name=row.name, unit=row.unit or "шт",
                            output=str(row.output or 0),
                            section=section_above.get(row.heading) or heading or "Ручные позиции")
                if row.unit_price is None:
                    report.notes.append(f"строка {row.row} «{row.name}»: цены нет, поставлено 0 ₽")
            added.append(edit)
            continue
        line = lines[index]
        section_above[row.heading] = line.get("section") or ""
        if not row.name or not row.quantity:
            deleted.add(index)
            continue
        change: dict[str, Any] = {}
        if row.name != " ".join((line.get("name") or "").split()):
            change["name"] = row.name
        if _differs(row.quantity, line.get("quantity"), AMOUNT_TOLERANCE):
            change["quantity"] = str(row.quantity)
        if _differs(row.unit_price, line.get("unit_price"), PRICE_TOLERANCE):
            change["unit_price"] = str(row.unit_price)
        if _differs(row.output if row.output is not None else Decimal(0), line.get("output"),
                    AMOUNT_TOLERANCE):
            change["output"] = str(row.output or 0)
        if row.unit and normalize(row.unit) != normalize(line.get("unit") or ""):
            change["unit"] = row.unit
        if change:
            updates.append({"action": "update", "line_id": index, **change})
    shown = set(matched.values())
    for index, line in enumerate(lines):
        if index not in shown and Decimal(str(line.get("quantity") or 0)) > 0:
            deleted.add(index)
    report.updated += len(updates)
    report.deleted += len(deleted)
    report.added += len(added)
    # Replayed sequentially: in-place changes keep the indexes valid, deletes go from the
    # bottom up, additions land at the end (the same order as `order_batch`).
    return [*updates, *({"action": "delete", "line_id": index} for index in sorted(deleted, reverse=True)),
            *added]
