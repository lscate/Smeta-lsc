"""Смета XLSX туда и обратно: выгруженный файл, поправленный вручную, открывается копией
сметы с правками из файла (`adapters.xlsx_roundtrip`, `core.estimate.reimport`)."""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from sqlalchemy import Engine

from v2.adapters import xlsx_roundtrip
from v2.api.deps import get_engine
from v2.api.main import app
from v2.bot.main import V2TelegramBot
from v2.core.catalog import repository as catalog_repository
from v2.core.catalog.models import ItemKind

BRIEF = {"guests": 50, "formats": ["buffet"], "budget_per_guest": "5000", "grams_per_guest": "700"}
DEAL = {"client_name": "Анна Иванова", "client_phone": "+7 900 000-00-00",
        "event_date": "2026-10-25", "start_time": "18:00", "end_time": "23:00"}


@pytest.fixture
def client(catalog_with_rules: Engine) -> Iterator[TestClient]:
    app.dependency_overrides[get_engine] = lambda: catalog_with_rules
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


@pytest.fixture
def estimate(client: TestClient) -> dict:
    created = client.post("/api/estimates", json={"brief": BRIEF}).json()
    applied = client.post(f"/api/estimates/{created['id']}/proposals/apply", json={"edits": [
        {"action": "set_deal", "deal": DEAL},
        {"action": "set_address", "address": "Тверская, 1"}]})
    assert applied.status_code == 200, applied.text
    return client.get(f"/api/estimates/{created['id']}").json()


def _workbook(client: TestClient, estimate_id: int):
    response = client.get(f"/api/estimates/{estimate_id}/export/xlsx")
    assert response.status_code == 200
    return load_workbook(BytesIO(response.content))


def _rows(ws) -> dict[int, int]:
    """Line index at export → row of the sheet."""
    return {int(ws[f"I{row}"].value[3:]): row for row in range(1, ws.max_row + 1)
            if str(ws[f"I{row}"].value or "").startswith("v2:")}


def _upload(client: TestClient, workbook) -> dict:
    buffer = BytesIO()
    workbook.save(buffer)
    response = client.post("/api/estimates/import", content=buffer.getvalue())
    assert response.status_code == 200, response.text
    return response.json()


def _food(lines: list[dict]) -> list[int]:
    return [index for index, line in enumerate(lines)
            if line["kind"] == "food" and Decimal(line["quantity"]) > 0]


def test_export_marks_every_shown_line_and_hides_the_snapshot(client: TestClient, estimate: dict) -> None:
    workbook = _workbook(client, estimate["id"])
    ws = workbook.active
    shown = [index for index, line in enumerate(estimate["result"]["lines"])
             if Decimal(line["quantity"]) > 0]
    rows = _rows(ws)
    assert sorted(rows) == shown
    assert all(ws[f"A{row}"].value == estimate["result"]["lines"][index]["name"]
               for index, row in rows.items())
    assert ws.column_dimensions["I"].hidden
    assert workbook[xlsx_roundtrip.META_SHEET].sheet_state == "hidden"


def test_untouched_file_opens_an_identical_copy(client: TestClient, estimate: dict) -> None:
    imported = _upload(client, _workbook(client, estimate["id"]))
    assert imported["id"] != estimate["id"]
    assert imported["source_estimate_id"] == estimate["id"]
    assert imported["report"] == ["строки сметы совпадают с файлом"]
    assert imported["result"]["lines"] == estimate["result"]["lines"]
    assert imported["result"]["deal"] == estimate["result"]["deal"]
    assert imported["result"]["totals"] == estimate["result"]["totals"]


def test_changes_in_the_file_become_commands_of_the_copy(
    client: TestClient, catalog_with_rules: Engine, estimate: dict,
) -> None:
    lines = estimate["result"]["lines"]
    workbook = _workbook(client, estimate["id"])
    ws = workbook.active
    rows = _rows(ws)
    food = _food(lines)
    changed, repriced, zeroed, removed, replaced = food[:5]
    ws[f"D{rows[changed]}"] = 77
    ws[f"E{rows[repriced]}"] = 999.5
    ws[f"D{rows[zeroed]}"] = 0
    for column in "ACDEFGHI":  # the row is gone, key included — as Excel deletes a row
        ws[f"{column}{rows[removed]}"] = None
    names = {line["name"] for line in lines}
    catalog_item = next(item for item in catalog_repository.list_items(catalog_with_rules, per_page=100).items
                        if item.kind is ItemKind.FOOD and item.name not in names)
    # A row typed by hand in place of another: no key, so a new line and a deleted one.
    row = rows[replaced]
    ws[f"A{row}"], ws[f"C{row}"], ws[f"D{row}"], ws[f"E{row}"], ws[f"I{row}"] = (
        catalog_item.name, None, 12, None, None)
    manual = rows[removed]
    ws[f"A{manual}"], ws[f"C{manual}"], ws[f"D{manual}"], ws[f"E{manual}"], ws[f"H{manual}"] = (
        "Торт на заказ", 3000, 1, 25000, "гр")
    ws["B6"] = 60
    ws["B1"] = "Пётр Сидоров"
    ws["B4"] = "01.11.2026"
    ws["B7"] = "12:00–16:00"

    imported = _upload(client, workbook)
    result = imported["result"]
    by_name = {line["name"]: line for line in result["lines"]}
    assert result["guests"] == 60
    assert Decimal(by_name[lines[changed]["name"]]["quantity"]) == 77
    # Quantities are what the sheet says, not rescaled to 60 guests.
    assert Decimal(by_name[lines[food[5]]["name"]]["quantity"]) == Decimal(lines[food[5]]["quantity"])
    assert Decimal(by_name[lines[repriced]["name"]]["unit_price"]) == Decimal("999.5")
    for index in (zeroed, removed, replaced):
        assert lines[index]["name"] not in by_name
    added = by_name[catalog_item.name]
    assert added["item_id"] == catalog_item.id and Decimal(added["quantity"]) == 12
    cake = by_name["Торт на заказ"]
    assert (cake["item_id"], Decimal(cake["quantity"]), Decimal(cake["unit_price"]),
            Decimal(cake["output"])) == (None, 1, 25000, 3000)
    assert cake["section"] == lines[removed]["section"]
    assert result["deal"] == {**DEAL, "client_name": "Пётр Сидоров", "event_date": "2026-11-01",
                              "start_time": "12:00", "end_time": "16:00"}
    assert "добавлено: 2 (из каталога 1)" in imported["report"][0]

    # The original is untouched; undo on the copy returns to the exported state.
    assert client.get(f"/api/estimates/{estimate['id']}").json()["result"]["lines"] == lines
    undone = client.post(f"/api/estimates/{imported['id']}/undo").json()
    assert undone["result"]["lines"] == lines

    # The copy exports and reads back again.
    again = _upload(client, _workbook(client, imported["id"]))
    assert again["report"] == ["строки сметы совпадают с файлом"]
    assert again["source_estimate_id"] == imported["id"]


def test_foreign_or_broken_files_are_refused(client: TestClient) -> None:
    buffer = BytesIO()
    Workbook().save(buffer)
    for content in (buffer.getvalue(), b"not a workbook"):
        response = client.post("/api/estimates/import", content=content)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "XLSX_UNREADABLE"


def test_bad_values_name_the_cell(client: TestClient, estimate: dict) -> None:
    workbook = _workbook(client, estimate["id"])
    ws = workbook.active
    row = next(iter(_rows(ws).values()))
    ws[f"D{row}"] = "много"
    buffer = BytesIO()
    workbook.save(buffer)
    response = client.post("/api/estimates/import", content=buffer.getvalue())
    assert response.status_code == 422
    assert f"Строка {row}" in response.json()["error"]["message"]


def test_bot_takes_xlsx_by_name_or_type() -> None:
    class Document:
        def __init__(self, name: str, mime: str) -> None:
            self.file_name, self.mime_type = name, mime

    class Message:
        def __init__(self, document) -> None:
            self.document = document

    assert V2TelegramBot.is_xlsx(Message(Document("Смета.XLSX", "")))
    assert V2TelegramBot.is_xlsx(Message(Document(
        "file", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")))
    assert not V2TelegramBot.is_xlsx(Message(Document("scan.pdf", "application/pdf")))
    assert not V2TelegramBot.is_xlsx(Message(None))
