import shutil
import subprocess
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from catering_bot.catalog import MenuCatalog
from catering_bot.db import Database
from catering_bot.exporters import (
    DEFAULT_XLSX_TEMPLATE,
    XLSX_DETAIL_ROWS,
    XLSX_TOTAL_ROWS,
    EstimateExporter,
    _sum_ranges,
)
from catering_bot.models import EventFormat, Order
from catering_bot.planner import MenuPlanner

MENU = Path(__file__).parents[1] / "data/configProject_Sheet1.csv"

FIRST_MENU_ROW = 12
TOTALS_FIRST_LABEL = "Итого гр. на 1 персону"


def template_styles(source_ws):
    """Styles the canonical book uses for its heading and its detail rows.

    They are not uniform: the «Доп. расходы» block is styled differently from the food
    blocks, so a generated row is checked for membership rather than against one row.
    """
    from catering_bot.exporters import XLSX_BLOCKS

    headings = {source_ws.cell(head, 1)._style for head, _ in XLSX_BLOCKS}
    details = {
        source_ws.cell(row, 1)._style for _, rows in XLSX_BLOCKS for row in rows
    }
    return headings, details


def sheet_layout(ws):
    """Headings and detail rows of a generated book, read from the sheet itself.

    The layout is no longer fixed: a block grows to fit its section, so a test cannot
    assume the template's row numbers. A detail row is one that carries a quantity.
    """
    headings: dict[int, str] = {}
    details: list[tuple[int, str, str]] = []
    section = None
    for row in range(FIRST_MENU_ROW, ws.max_row + 1):
        name = ws[f"A{row}"].value
        if name is None:
            continue
        if str(name) == TOTALS_FIRST_LABEL:
            break
        if ws[f"D{row}"].value is None:
            section = str(name)
            headings[row] = section
        else:
            details.append((row, section, str(name)))
    return headings, details


def test_generates_xlsx_and_both_client_pdf_variants(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    order = Order(
        chat_id=1,
        client_name="Дарья",
        client_phone="+7 900 000-00-00",
        guest_count=20,
        event_date=date(2026, 9, 27),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="Лофт Рассвет, Москва",
        budget_total=Decimal(60000),
        needs_service=False,
    )
    estimate = MenuPlanner(catalog).build(order)
    xlsx, photo_pdf, plain_pdf = EstimateExporter(tmp_path / "output").export_variants(estimate)

    assert xlsx.stat().st_size > 1000
    assert photo_pdf.stat().st_size > plain_pdf.stat().st_size
    assert "С_ФОТО" in photo_pdf.name
    assert "БЕЗ_ФОТО" in plain_pdf.name
    if shutil.which("pdfinfo") and shutil.which("pdftotext"):
        for path in (photo_pdf, plain_pdf):
            info = subprocess.check_output(["pdfinfo", str(path)], text=True)
            assert "Pages:           1" in info
            assert "A4" in info
            text = subprocess.check_output(["pdftotext", "-layout", str(path), "-"], text=True)
            assert "Десерт" not in text
            assert "Блюда в стол" not in text
            assert f"{estimate.total:,.2f}".replace(",", " ") in text
            assert "Логистика" in text

    source = load_workbook(DEFAULT_XLSX_TEMPLATE, data_only=False)
    generated = load_workbook(xlsx, data_only=False)
    assert generated.sheetnames == source.sheetnames == ["Лист1"]
    assert [
        (name.name, name.attr_text, name.hidden) for name in generated.defined_names.values()
    ] == [
        (name.name, name.attr_text, name.hidden) for name in source.defined_names.values()
    ]
    source_ws = source["Лист1"]
    generated_ws = generated["Лист1"]
    assert generated_ws.sheet_state == source_ws.sheet_state
    assert generated_ws.max_column == source_ws.max_column
    assert generated_ws.print_area == source_ws.print_area
    assert generated_ws.print_title_rows == source_ws.print_title_rows
    assert generated_ws.print_title_cols == source_ws.print_title_cols
    assert generated_ws.freeze_panes == source_ws.freeze_panes
    assert generated_ws.auto_filter.ref == source_ws.auto_filter.ref
    for attribute in ("orientation", "paperSize", "fitToWidth", "fitToHeight"):
        assert getattr(generated_ws.page_setup, attribute) == getattr(
            source_ws.page_setup, attribute
        )
    for attribute in ("left", "right", "top", "bottom", "header", "footer"):
        assert getattr(generated_ws.page_margins, attribute) == getattr(
            source_ws.page_margins, attribute
        )
    for key in set(source_ws.column_dimensions) | set(generated_ws.column_dimensions):
        assert generated_ws.column_dimensions[key].width == source_ws.column_dimensions[key].width
        assert generated_ws.column_dimensions[key].hidden == source_ws.column_dimensions[key].hidden
    # Everything above the menu is the template's own, untouched apart from the requisites.
    for row in range(1, 12):
        for column in range(1, source_ws.max_column + 1):
            source_cell = source_ws.cell(row, column)
            generated_cell = generated_ws.cell(row, column)
            assert generated_cell._style == source_cell._style
            if source_cell.coordinate not in {f"B{index}" for index in range(1, 9)} | {"A10"}:
                assert generated_cell.value == source_cell.value

    headings, details = sheet_layout(generated_ws)
    assert [name for _, _, name in details] == [line.name for line in estimate.lines]
    assert set(headings.values()) == {line.section for line in estimate.lines}
    heading_styles, detail_styles = template_styles(source_ws)
    # Every detail row keeps the look of a template detail row, every heading of a heading.
    for row in headings:
        assert generated_ws.cell(row, 1)._style in heading_styles
    for row, _, _ in details:
        assert generated_ws.cell(row, 1)._style in detail_styles
        assert generated_ws[f"F{row}"].value == f"=D{row}*E{row}"

    exported_total = sum(
        Decimal(str(generated_ws[f"D{row}"].value or 0))
        * Decimal(str(generated_ws[f"E{row}"].value or 0))
        for row, _, _ in details
    )
    assert exported_total == estimate.total

    service_order = order.model_copy(update={"needs_service": True})
    service_estimate = MenuPlanner(catalog).build(service_order)
    service_xlsx = EstimateExporter(tmp_path / "service").to_xlsx(
        service_estimate, tmp_path / "service" / "estimate.xlsx"
    )
    service_ws = load_workbook(service_xlsx, data_only=False)["Лист1"]
    _, service_details = sheet_layout(service_ws)
    service_total = sum(
        Decimal(str(service_ws[f"D{row}"].value or 0))
        * Decimal(str(service_ws[f"E{row}"].value or 0))
        for row, _, _ in service_details
    )
    assert service_total == service_estimate.total
    # Nothing is collapsed any more: every staff line is written out in full.
    assert [name for _, _, name in service_details] == [
        line.name for line in service_estimate.lines
    ]
    assert not any("сводно" in name.casefold() for _, _, name in service_details)


def test_xlsx_uses_genitive_client_name_in_gastronomic_card(tmp_path):
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    order = Order(
        chat_id=1, client_name="Иван", guest_count=10, event_format=EventFormat.BUFFET,
        budget_total=Decimal("50000"), needs_service=False,
    )
    estimate = MenuPlanner(catalog).build(order)
    path = EstimateExporter(tmp_path / "out").to_xlsx(estimate, tmp_path / "out" / "estimate.xlsx")

    assert load_workbook(path)["Лист1"]["A10"].value == "Гастрономическая карта для Ивана"


def test_xlsx_grows_the_template_and_pushes_the_totals_down(tmp_path):
    """A menu longer than the canonical 14 rows expands the sheet instead of failing.

    The reported error was «В шаблоне XLSX доступно 14 строк, а меню содержит 17»: a
    combined buffet + banquet simply did not fit, and approving the menu died with it.
    """
    catalog = MenuCatalog(Database(tmp_path / "test.sqlite3"))
    catalog.import_csv(MENU)
    order = Order(
        chat_id=1,
        client_name="Кристина",
        client_phone="+7 900 000-00-00",
        guest_count=60,
        event_date=date(2026, 10, 10),
        start_time=time(18),
        end_time=time(23),
        event_format=EventFormat.BANQUET,
        additional_formats=[EventFormat.BUFFET],
        venue_city="Москва",
        venue_address="Москва",
        budget_total=Decimal("900000"),
        needs_service=True,
    )
    estimate = MenuPlanner(catalog, commission_percent=Decimal("10")).build(order)
    assert len(estimate.lines) > len(XLSX_DETAIL_ROWS)

    path = EstimateExporter(tmp_path / "out").to_xlsx(
        estimate, tmp_path / "out" / "estimate.xlsx"
    )
    ws = load_workbook(path, data_only=False)["Лист1"]
    source_ws = load_workbook(DEFAULT_XLSX_TEMPLATE, data_only=False)["Лист1"]

    headings, details = sheet_layout(ws)
    assert [name for _, _, name in details] == [line.name for line in estimate.lines]
    assert ws.max_row > source_ws.max_row

    # An inserted row is indistinguishable from a template one: style and merge. Left to
    # `openpyxl.insert_rows` it would arrive with the default style of an empty cell.
    _, detail_styles = template_styles(source_ws)
    blank_style = source_ws.cell(2, 5)._style
    for row, _, _ in details:
        assert ws.cell(row, 1)._style != blank_style
        assert ws.cell(row, 1)._style in detail_styles
    merged = {str(cell_range) for cell_range in ws.merged_cells.ranges}
    template_merged = {str(cell_range) for cell_range in source_ws.merged_cells.ranges}
    # The canonical book itself leaves one detail row unmerged; expansion must not add
    # any more of them.
    assert sum(f"A{row}:B{row}" not in merged for row, _, _ in details) == sum(
        f"A{row}:B{row}" not in template_merged for row in XLSX_DETAIL_ROWS
    )

    totals = {
        str(ws[f"A{row}"].value): row
        for row in range(details[-1][0] + 1, ws.max_row + 1)
        if ws[f"A{row}"].value
    }
    assert totals["Итого"] > source_ws.max_row - len(XLSX_TOTAL_ROWS)
    menu_rows = [row for row, _, name in details
                 if name in {line.name for line in estimate.lines if line.kind in {"menu", "drink"}}]
    service_rows = [row for row, _, _ in details if row not in menu_rows]
    # The «Итого» of the template silently dropped its last row; the rebuilt formula
    # covers every written line and divides by the real guest count.
    assert ws[f"C{totals['Итого']}"].value == (
        f"=SUM({_sum_ranges('F', menu_rows)},{_sum_ranges('F', service_rows)})"
    )
    assert ws[f"C{totals['Сумма на 1 персону без НДС']}"].value.endswith("/60")
    assert ws[f"C{totals['Сумма по меню']}"].value == f"=SUM({_sum_ranges('F', menu_rows)})"


@pytest.mark.parametrize("with_photos", [True, False])
def test_long_estimate_stays_on_one_page(tmp_path, with_photos):
    if not shutil.which("pdfinfo"):
        pytest.skip("pdfinfo is not installed")
    from catering_bot.models import Estimate, EstimateLine

    estimate = Estimate(order=Order(chat_id=0, guest_count=20), lines=[
        EstimateLine(section="Блюда в стол", name=f"Позиция {index} " + "Описание " * 15,
                     quantity=2, unit_price=1234)
        for index in range(50)
    ])
    path = EstimateExporter(tmp_path).to_client_pdf(
        estimate, tmp_path / "long.pdf", with_photos=with_photos,
    )
    info = subprocess.check_output(["pdfinfo", str(path)], text=True)
    assert "Pages:           1" in info


def test_xlsx_keeps_a_hand_added_dish_in_its_own_section_block(tmp_path):
    """The reported symptom: «в экселе встал внизу — Салат / Доп. расходы».

    Both PDFs and the contract grouped the salad correctly because they render through
    `_grouped()`. `to_xlsx` walked the raw line order, and the editor appended, so the
    dish fell into the last block together with the collapsed extras row.
    """
    from catering_bot.menu_editor import MenuEditor
    from catering_bot.models import MenuEditRequest, StoredSession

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
    editor = MenuEditor(catalog, planner)
    editor.handle(session, MenuEditRequest(
        action="replace", source_item_id=492, target_item_id=437
    ))
    editor.handle(session, MenuEditRequest(action="add", target_item_id=492))

    path = EstimateExporter(tmp_path / "out").to_xlsx(
        session.estimate, tmp_path / "out" / "estimate.xlsx"
    )
    ws = load_workbook(path)["Лист1"]
    _, details = sheet_layout(ws)

    salads = [(row, name) for row, section, name in details if section == "Салат"]
    assert any(name.startswith("Салат с куриной грудкой") for _, name in salads)
    # One block per section now, so the heading is the section itself and never a pair
    # like «Салат / Доп. расходы».
    assert {section for _, section, _ in details if "Салат" in str(section)} == {"Салат"}
    rows = [row for row, _ in salads]
    assert rows == list(range(rows[0], rows[0] + len(rows)))

    exported_total = sum(
        Decimal(str(ws[f"D{row}"].value or 0)) * Decimal(str(ws[f"E{row}"].value or 0))
        for row, _, _ in details
    )
    assert exported_total == session.estimate.total
