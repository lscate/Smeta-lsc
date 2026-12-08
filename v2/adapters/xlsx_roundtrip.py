"""Смета XLSX туда и обратно: служебная разметка при выгрузке и чтение правленого файла.

The workbook is v1's (`catering_bot.exporters`) and by itself says nothing about the
estimate it came from. On export two things are added:

* column I of every line row holds the key of the line («v2:12» — its index in the
  estimate at export time). The column is hidden, and a key travels with its row when the
  manager moves, sorts or deletes rows; a row typed in by hand has no key.
* a hidden sheet keeps the brief, the edit log and the header as exported. The file
  rebuilds its own estimate from it on any server, whatever happened to the original
  since, and the header can be compared field by field.

Reading turns the sheet back into plain values; what they mean for the estimate is decided
in `v2.core.estimate.reimport`.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any
from zipfile import BadZipFile

from openpyxl import load_workbook

META_SHEET = "v2"
META_MARK = "ai-catering-v2/xlsx"
META_VERSION = 1
KEY_COLUMN = "I"
KEY_PREFIX = "v2:"
#: A cell holds up to 32 767 characters; the JSON is split over column A.
CHUNK = 30000
#: Header of the v1 template, filled by `EstimateExporter.to_xlsx`.
HEADER_CELLS = {"client_name": "B1", "client_phone": "B2", "event_date": "B4",
                "address": "B5", "guests": "B6", "time": "B7", "manager_name": "B8"}
#: First block heading of the template; lines and headings follow until the totals.
FIRST_BLOCK_ROW = 12
TOTALS_START = "итого гр"
TOTAL_LABEL = "итого"


class SheetError(ValueError):
    """The file cannot be read back as an estimate; the message is for the manager."""


@dataclass(frozen=True, slots=True)
class SheetRow:
    row: int
    #: Index of the line at export; `None` for a row added by hand.
    key: int | None
    #: Block heading above the row, as written («Холодные закуски / Салаты»).
    heading: str
    name: str
    output: Decimal | None
    quantity: Decimal | None
    unit_price: Decimal | None
    unit: str


@dataclass(frozen=True, slots=True)
class SheetEstimate:
    meta: dict[str, Any]
    header: dict[str, str]
    rows: list[SheetRow]
    #: «Итого» as last calculated by Excel, if the file was saved there.
    cached_total: Decimal | None


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return " ".join(str(value).split())


def header_values(ws) -> dict[str, str]:
    return {field: _text(ws[cell].value) for field, cell in HEADER_CELLS.items()}


def tag(ws, keys: list[tuple[int, int]], meta: dict[str, Any]) -> None:
    """Mark line rows with their keys and store the snapshot on a hidden sheet."""
    for row, index in keys:
        ws[f"{KEY_COLUMN}{row}"] = f"{KEY_PREFIX}{index}"
    ws.column_dimensions[KEY_COLUMN].hidden = True
    payload = json.dumps({**meta, "header": header_values(ws)}, ensure_ascii=False)
    sheet = ws.parent.create_sheet(META_SHEET)
    sheet.sheet_state = "hidden"
    sheet["A1"] = META_MARK
    sheet["B1"] = META_VERSION
    for offset in range(0, len(payload), CHUNK):
        sheet.cell(row=2 + offset // CHUNK, column=1, value=payload[offset:offset + CHUNK])


def _meta(workbook) -> dict[str, Any]:
    if META_SHEET not in workbook.sheetnames or workbook[META_SHEET]["A1"].value != META_MARK:
        raise SheetError("В файле нет служебных данных бота v2. Загрузите смету XLSX, "
                         "выгруженную кнопкой «📄 КП и смета» после 25.09.2026, — старые "
                         "выгрузки и файлы v1 обратно не читаются.")
    sheet = workbook[META_SHEET]
    if sheet["B1"].value != META_VERSION:
        raise SheetError(f"Неизвестная версия служебных данных: {sheet['B1'].value}")
    chunks = []
    for row in range(2, sheet.max_row + 1):
        value = sheet.cell(row=row, column=1).value
        if not value:
            break
        chunks.append(str(value))
    try:
        return json.loads("".join(chunks))
    except ValueError:
        raise SheetError("Служебные данные в файле повреждены.") from None


def _number(value: Any, row: int, title: str) -> Decimal | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise SheetError(f"Строка {row}: «{title}» — не число")
    if isinstance(value, int | float):
        return Decimal(str(value))
    text = re.sub(r"[\s ₽]|руб\.?", "", str(value)).replace(",", ".")
    try:
        return Decimal(text)
    except InvalidOperation:
        raise SheetError(f"Строка {row}: «{value}» в столбце «{title}» — не число") from None


def _key(value: Any) -> int | None:
    text = _text(value)
    if text.startswith(KEY_PREFIX) and text[len(KEY_PREFIX):].isdigit():
        return int(text[len(KEY_PREFIX):])
    return None


def read(content: bytes) -> SheetEstimate:
    try:
        workbook = load_workbook(BytesIO(content), data_only=False)
        cached = load_workbook(BytesIO(content), data_only=True)
    except (BadZipFile, KeyError, OSError, ValueError):
        raise SheetError("Не получилось открыть файл как XLSX.") from None
    meta = _meta(workbook)
    ws = workbook[workbook.sheetnames[0]]
    rows: list[SheetRow] = []
    heading = ""
    cached_total: Decimal | None = None
    totals = False
    for row in range(FIRST_BLOCK_ROW, ws.max_row + 1):
        name = _text(ws[f"A{row}"].value)
        label = name.casefold()
        if label.startswith(TOTALS_START):
            totals = True
        if totals:
            if label == TOTAL_LABEL:
                value = cached[ws.title][f"C{row}"].value
                cached_total = Decimal(str(value)) if isinstance(value, int | float) else None
            continue
        key = _key(ws[f"{KEY_COLUMN}{row}"].value)
        output = _number(ws[f"C{row}"].value, row, "Выход")
        quantity = _number(ws[f"D{row}"].value, row, "Кол-во")
        price = _number(ws[f"E{row}"].value, row, "Цена")
        if key is None and output is None and quantity is None and price is None:
            if name:
                heading = name
            continue
        rows.append(SheetRow(row=row, key=key, heading=heading, name=name, output=output,
                             quantity=quantity, unit_price=price,
                             unit=_text(ws[f"H{row}"].value)))
    return SheetEstimate(meta=meta, header=header_values(ws), rows=rows, cached_total=cached_total)
