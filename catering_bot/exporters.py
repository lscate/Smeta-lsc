from __future__ import annotations

import re
from collections import defaultdict
from copy import copy
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_RIGHT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from catering_bot.business_rules import ESTIMATE_SECTION_ORDER, section_rank
from catering_bot.models import Estimate, EstimateLine

DEFAULT_XLSX_TEMPLATE = (
    Path(__file__).parents[1] / "data/calculates/Кристина 08.09— копия.xlsx"
)
XLSX_BLOCKS = (
    (12, (13, 14, 15, 16)),
    (17, (18, 19)),
    (20, (21, 22)),
    (23, (24,)),
    (25, (26,)),
    (27, (28, 29, 30, 31)),
)
XLSX_DETAIL_ROWS = tuple(row for _, rows in XLSX_BLOCKS for row in rows)
XLSX_INPUT_COLUMNS = ("A", "C", "D", "E", "H")
XLSX_ROW_COLUMNS = ("A", "C", "D", "E", "F", "G", "H")
XLSX_COLUMN_COUNT = 8
# «Итого гр. на 1 персону», «Сумма на 1 персону», «Сумма по меню»,
# «Сумма по доп. расходам и персоналом», «Итого» — rows of the template, before any
# expansion pushes them down.
XLSX_TOTAL_ROWS = (34, 35, 36, 37, 38)

# One definition, shared with the planner: the estimate is already stored in this
# order, and both PDFs group by the same key.
SECTION_ORDER = list(ESTIMATE_SECTION_ORDER)


def safe_filename(value: str) -> str:
    cleaned = re.sub(r"[^\w\-.]+", "_", value.strip(), flags=re.UNICODE)
    return cleaned.strip("_.")[:80] or "estimate"


def money(value: Decimal) -> str:
    return f"{value:,.0f} ₽".replace(",", " ")


def _insert_rows(ws, at: int, count: int) -> None:
    """Insert blank rows before `at`, taking the template's layout down with them.

    `openpyxl.insert_rows` moves cell values and their styles and nothing else: merged
    ranges and row heights keep pointing at the old numbers, and formulas are never
    translated. Everything the canonical workbook relies on is therefore moved by hand
    here, and the formulas are rebuilt from the final row numbers afterwards.
    """
    merges = [cell_range.bounds for cell_range in ws.merged_cells.ranges]
    heights = {
        row: (dimension.height, dimension.hidden)
        for row, dimension in ws.row_dimensions.items()
    }
    ws.insert_rows(at, count)

    for cell_range in list(ws.merged_cells.ranges):
        ws.merged_cells.ranges.remove(cell_range)
    for min_col, min_row, max_col, max_row in merges:
        shift = count if min_row >= at else 0
        ws.merge_cells(
            start_row=min_row + shift, start_column=min_col,
            end_row=max_row + shift, end_column=max_col,
        )
    for row in sorted(heights, reverse=True):
        if row < at:
            continue
        height, hidden = heights[row]
        ws.row_dimensions[row + count].height = height
        ws.row_dimensions[row + count].hidden = hidden


def _clone_row(ws, source: int, target: int) -> None:
    """Give an inserted row the look of the template row it continues."""
    ws.row_dimensions[target].height = ws.row_dimensions[source].height
    ws.row_dimensions[target].hidden = ws.row_dimensions[source].hidden
    for column in range(1, XLSX_COLUMN_COUNT + 1):
        ws.cell(row=target, column=column)._style = copy(
            ws.cell(row=source, column=column)._style
        )
    ws.merge_cells(start_row=target, start_column=1, end_row=target, end_column=2)


def _sum_ranges(column: str, rows: list[int]) -> str:
    """`SUM` argument covering exactly these rows: «F13:F19,F21:F22»."""
    if not rows:
        return ""
    spans: list[tuple[int, int]] = []
    for row in sorted(rows):
        if spans and row == spans[-1][1] + 1:
            spans[-1] = (spans[-1][0], row)
        else:
            spans.append((row, row))
    return ",".join(
        f"{column}{start}" if start == end else f"{column}{start}:{column}{end}"
        for start, end in spans
    )


def _grouped(estimate: Estimate):
    groups: dict[str, list[EstimateLine]] = defaultdict(list)
    for line in estimate.lines:
        groups[line.section].append(line)
    keys = sorted(groups, key=lambda key: (*section_rank(key, groups[key][0].kind), key))
    return [(key, groups[key]) for key in keys]


class EstimateExporter:
    def __init__(
        self,
        output_dir: Path | str,
        menu_image_dir: Path | str = "data/kp/dishes",
        xlsx_template_path: Path | str = DEFAULT_XLSX_TEMPLATE,
    ):
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.menu_image_dir = Path(menu_image_dir)
        self.xlsx_template_path = Path(xlsx_template_path)

    def _target_dir(self, directory: Path | str | None) -> Path:
        """Documents of different chats must never share a filename."""
        target = self.output_dir if directory is None else self.output_dir / str(directory)
        target.mkdir(parents=True, exist_ok=True)
        return target

    def export(self, estimate: Estimate) -> tuple[Path, Path]:
        order = estimate.order
        stem = safe_filename(
            f"КП_{order.client_name}_{order.event_date}_{order.guest_count}_гостей"
        )
        xlsx_path = self.output_dir / f"{stem}.xlsx"
        pdf_path = self.output_dir / f"{stem}.pdf"
        self.to_xlsx(estimate, xlsx_path)
        self.to_pdf(estimate, pdf_path)
        return xlsx_path, pdf_path

    def export_variants(
        self, estimate: Estimate, *, directory: Path | str | None = None
    ) -> tuple[Path, Path, Path]:
        order = estimate.order
        stem = safe_filename(
            f"КП_{order.client_name}_{order.event_date}_{order.guest_count}_гостей"
        )
        target = self._target_dir(directory)
        xlsx_path = target / f"{stem}.xlsx"
        photo_path = target / f"{stem}_С_ФОТО.pdf"
        plain_path = target / f"{stem}_БЕЗ_ФОТО.pdf"
        self.to_xlsx(estimate, xlsx_path)
        self.to_client_pdf(estimate, photo_path, with_photos=True)
        self.to_client_pdf(estimate, plain_path, with_photos=False)
        return xlsx_path, photo_path, plain_path

    def _dish_image(self, name: str) -> Path | None:
        normalized = name.casefold()
        mappings = [
            (("ростбиф", "росбиф"), "bruschetta_roastbeef.jpg"),
            (("гребеш", "тайгер милк"), "scallop_tiger_milk.jpg"),
            (("лосос", "семг"), "bruschetta_salmon.jpg"),
            (("фрукт", "шпаж"), "fruit_skewers.jpg"),
            (("кревет", "тигров"), "shrimp_salad.jpg"),
            (("греческ", "фета"), "greek_salad.jpg"),
            (("куриц", "цыплен"), "chicken_souvlaki.jpg"),
            (("форел",), "trout_souvlaki.jpg"),
            (("пахлав",), "baklava.jpg"),
        ]
        for keywords, filename in mappings:
            if any(keyword in normalized for keyword in keywords):
                path = self.menu_image_dir / filename
                return path if path.exists() else None
        direct = self.menu_image_dir / f"{safe_filename(name)}.jpg"
        return direct if direct.exists() else None

    @staticmethod
    def _date_long(value) -> str:
        if not value:
            return "Дата уточняется"
        months = [
            "января", "февраля", "марта", "апреля", "мая", "июня",
            "июля", "августа", "сентября", "октября", "ноября", "декабря",
        ]
        return f"{value.day:02d} {months[value.month - 1]} {value.year}"

    def to_client_pdf(
        self, estimate: Estimate, path: Path | str, *, with_photos: bool
    ) -> Path:
        from catering_bot.client_pdf import render_client_pdf

        return render_client_pdf(
            estimate, Path(path), with_photos=with_photos,
            fonts=self._register_fonts(), groups=_grouped(estimate),
            image_dir=self.menu_image_dir.parent / "images",
        )

    def to_xlsx(self, estimate: Estimate, path: Path | str) -> Path:
        path = Path(path)
        if not self.xlsx_template_path.is_file():
            raise FileNotFoundError(f"Не найден шаблон XLSX: {self.xlsx_template_path}")
        wb = load_workbook(self.xlsx_template_path, data_only=False, keep_links=True)
        ws = wb[wb.sheetnames[0]]
        order = estimate.order
        address = ", ".join(value for value in (order.venue_city, order.venue_address) if value)
        ws["B1"] = order.client_name or ""
        ws["B2"] = order.client_phone or ""
        ws["B3"] = ""
        ws["B4"] = order.event_date
        ws["B5"] = address
        ws["B6"] = order.guest_count or ""
        ws["B7"] = (
            f"{order.start_time.strftime('%H:%M')}–{order.end_time.strftime('%H:%M')}"
            if order.start_time and order.end_time
            else ""
        )
        ws["B8"] = order.manager_name or ""
        ws["A10"] = f"Гастрономическая карта для {order.card_client_name}"

        lines = self._xlsx_lines(estimate)
        blocks, shift = self._expand_xlsx(ws, lines)
        placed = self._fill_xlsx(ws, blocks, estimate)
        self._write_xlsx_totals(ws, placed, estimate, shift)

        # Every formula in the book is rebuilt from the final row numbers, so the cached
        # values inherited from the template are stale by definition.
        wb.calculation.fullCalcOnLoad = True
        path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(path)
        return path

    @staticmethod
    def _xlsx_blocks(lines: list[EstimateLine]) -> list[list[EstimateLine]]:
        """Split the estimate over the six blocks of the template, one section each.

        The template no longer decides how many dishes a block holds — `_expand_xlsx`
        grows it — so a block can now carry a whole section and its heading names exactly
        that section. Sections beyond the sixth share the last block, which is why the
        heading is still joined rather than assumed to be a single name.
        """
        groups: list[list[EstimateLine]] = []
        for line in lines:
            if groups and groups[-1][0].section == line.section:
                groups[-1].append(line)
            else:
                groups.append([line])
        chunks: list[list[EstimateLine]] = [[] for _ in XLSX_BLOCKS]
        for index, group in enumerate(groups):
            chunks[min(index, len(XLSX_BLOCKS) - 1)].extend(group)
        return chunks

    def _expand_xlsx(
        self, ws, lines: list[EstimateLine]
    ) -> tuple[list[tuple[int, list[int], list[EstimateLine]]], int]:
        """Make every block as tall as its section needs, pushing the totals down.

        The canonical workbook holds 14 detail rows. A combined event or a hand-extended
        menu does not fit, and refusing to export was the wrong answer: the manager asked
        for the totals to move down instead. Blocks are grown from the last one upwards so
        that the row numbers of the blocks still to be processed stay valid.
        """
        chunks = self._xlsx_blocks(lines)
        heads = [head for head, _ in XLSX_BLOCKS]
        details = [list(rows) for _, rows in XLSX_BLOCKS]
        shift = 0
        for index in reversed(range(len(XLSX_BLOCKS))):
            extra = len(chunks[index]) - len(details[index])
            if extra <= 0:
                continue
            model = details[index][-1]
            _insert_rows(ws, model + 1, extra)
            for offset in range(extra):
                row = model + 1 + offset
                _clone_row(ws, model, row)
                details[index].append(row)
            for later in range(index + 1, len(XLSX_BLOCKS)):
                heads[later] += extra
                details[later] = [row + extra for row in details[later]]
            shift += extra
        return [
            (heads[index], details[index], chunks[index])
            for index in range(len(XLSX_BLOCKS))
        ], shift

    @staticmethod
    def _fill_xlsx(ws, blocks, estimate: Estimate) -> list[tuple[int, EstimateLine]]:
        guests = estimate.order.guest_count or 1
        placed: list[tuple[int, EstimateLine]] = []
        for heading_row, detail_rows, chunk in blocks:
            sections: list[str] = []
            for line in chunk:
                if line.section not in sections:
                    sections.append(line.section)
            ws[f"A{heading_row}"] = " / ".join(sections)
            for row in detail_rows:
                for column in XLSX_ROW_COLUMNS:
                    ws[f"{column}{row}"] = None
            for row, line in zip(detail_rows, chunk, strict=False):
                ws[f"A{row}"] = line.name
                ws[f"C{row}"] = float(line.output) if line.output else None
                ws[f"D{row}"] = float(line.quantity)
                ws[f"E{row}"] = float(line.unit_price)
                ws[f"H{row}"] = line.unit
                ws[f"F{row}"] = f"=D{row}*E{row}"
                if line.output:
                    ws[f"G{row}"] = f"=(C{row}*D{row})/{guests}"
                placed.append((row, line))
        return placed

    @staticmethod
    def _write_xlsx_totals(ws, placed, estimate: Estimate, shift: int) -> None:
        """Rebuild the five summary formulas over the rows actually written.

        They cannot be preserved verbatim once rows move, and two of them were wrong even
        in place: the template divides by a hard-coded 40 guests and its «Итого» sums
        F13:F30, silently dropping the last row of the extras block.
        """
        guests = estimate.order.guest_count or 1
        menu = [row for row, line in placed if line.kind in {"menu", "drink"}]
        service = [row for row, line in placed if line.kind not in {"menu", "drink"}]
        output_rows = [
            row for row, line in placed
            if line.kind in {"menu", "drink"} and line.output
        ]
        per_guest, per_guest_sum, menu_sum, service_sum, total = (
            row + shift for row in XLSX_TOTAL_ROWS
        )

        def summation(column: str, rows: list[int]) -> str | int:
            ranges = _sum_ranges(column, rows)
            return f"=SUM({ranges})" if ranges else 0

        ws[f"C{per_guest}"] = summation("G", output_rows)
        menu_range = _sum_ranges("F", menu)
        ws[f"C{per_guest_sum}"] = f"=SUM({menu_range})/{guests}" if menu_range else 0
        ws[f"C{menu_sum}"] = summation("F", menu)
        ws[f"C{service_sum}"] = summation("F", service)
        ws[f"C{total}"] = summation("F", menu + service)

    @staticmethod
    def _xlsx_lines(estimate: Estimate) -> list[EstimateLine]:
        """Every line of the estimate, in the canonical order the documents share.

        Nothing is collapsed any more. The template used to hold 14 rows and no more, so
        a long estimate had its staff folded into one subtotal and eventually failed to
        export at all; `_expand_xlsx` now grows the sheet instead, and the workbook is a
        faithful copy of what the manager approved.

        The sort matters on its own: the planner already stores the lines this way, but a
        session saved before that did not, and the block headings are derived from
        whatever order arrives here.
        """
        return sorted(
            estimate.lines, key=lambda line: section_rank(line.section, line.kind)
        )

    @staticmethod
    def _register_fonts() -> tuple[str, str]:
        candidates = [
            Path("/Users/artem/Library/Fonts/PTSans.ttc"),
            Path("/System/Library/Fonts/Supplemental/Arial.ttf"),
            Path("/Users/artem/Library/Fonts/Arial.ttf"),
            Path("/Library/Fonts/Arial Unicode.ttf"),
            Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf"),
            Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
        ]
        font_path = next((candidate for candidate in candidates if candidate.exists()), None)
        if not font_path:
            return "Helvetica", "Helvetica-Bold"
        if "CateringUnicode" not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont("CateringUnicode", font_path))
        return "CateringUnicode", "CateringUnicode"

    def to_pdf(self, estimate: Estimate, path: Path | str) -> Path:
        path = Path(path)
        regular, bold = self._register_fonts()
        doc = SimpleDocTemplate(
            str(path),
            pagesize=landscape(A4),
            leftMargin=12 * mm,
            rightMargin=12 * mm,
            topMargin=12 * mm,
            bottomMargin=12 * mm,
            title=f"КП для {estimate.order.client_name}",
        )
        styles = getSampleStyleSheet()
        normal = ParagraphStyle("CateringNormal", parent=styles["Normal"], fontName=regular, fontSize=8, leading=10)
        heading = ParagraphStyle("CateringHeading", parent=normal, fontName=bold, fontSize=16, leading=19, alignment=TA_CENTER, textColor=colors.HexColor("#203864"))
        right = ParagraphStyle("CateringRight", parent=normal, alignment=TA_RIGHT)
        order = estimate.order
        story = [Paragraph("КОММЕРЧЕСКОЕ ПРЕДЛОЖЕНИЕ", heading), Spacer(1, 4 * mm)]
        info = (
            f"Заказчик: {order.client_name or '—'} &nbsp;&nbsp; "
            f"Дата: {order.event_date or '—'} &nbsp;&nbsp; "
            f"Гостей: {order.guest_count or '—'}<br/>"
            f"Адрес: {order.venue_address or '—'}"
        )
        story.extend([Paragraph(info, normal), Spacer(1, 4 * mm)])

        data = [[
            Paragraph("Наименование", normal), "Выход", "Кол-во", "Цена, руб.", "Сумма, руб.", "Ед."
        ]]
        section_rows: list[int] = []
        for section, lines in _grouped(estimate):
            section_rows.append(len(data))
            data.append([Paragraph(section, normal), "", "", "", "", ""])
            for line in lines:
                data.append([
                    Paragraph(line.name, normal),
                    f"{line.output:g}",
                    f"{line.quantity:g}",
                    f"{line.unit_price:,.2f}".replace(",", " "),
                    f"{line.total:,.2f}".replace(",", " "),
                    line.unit,
                ])
        table = Table(data, colWidths=[145 * mm, 23 * mm, 20 * mm, 30 * mm, 32 * mm, 18 * mm], repeatRows=1)
        commands = [
            ("FONTNAME", (0, 0), (-1, -1), regular),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#4472C4")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("ALIGN", (1, 0), (-1, -1), "RIGHT"),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D9E2F3")),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]
        for section_row in section_rows:
            commands.extend([
                ("SPAN", (0, section_row), (-1, section_row)),
                ("BACKGROUND", (0, section_row), (-1, section_row), colors.HexColor("#D9EAF7")),
                ("FONTNAME", (0, section_row), (-1, section_row), bold),
                ("ALIGN", (0, section_row), (-1, section_row), "LEFT"),
            ])
        table.setStyle(TableStyle(commands))
        story.extend([table, Spacer(1, 4 * mm)])
        summary = (
            f"Меню: {money(estimate.subtotal('menu'))}<br/>"
            f"Напитки: {money(estimate.subtotal('drink'))}<br/>"
            f"Итого на гостя: {money(estimate.per_person)}<br/>"
            f"<b>ИТОГО: {money(estimate.total)}</b>"
        )
        story.append(Paragraph(summary, right))
        doc.build(story)
        return path
