"""Single-page proposal with selectable text and the complete estimate."""
from decimal import Decimal
from html import escape
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Paragraph, Table, TableStyle

from catering_bot.models import Estimate, EventFormat

INK = colors.HexColor("#302B26")
ACCENT = colors.HexColor("#866044")
PAPER = colors.HexColor("#F8F3EC")
RULE = colors.HexColor("#D7C7B7")


def _money(value):
    return f"{value:,.2f} ₽".replace(",", " ")


def render_client_pdf(
    estimate: Estimate, path: Path, *, with_photos: bool,
    fonts: tuple[str, str], groups: list, image_dir: Path,
) -> Path:
    regular, _ = fonts
    width, height = A4
    margin = 12 * mm
    content_width = width - 2 * margin
    sidebar_width = 46 * mm
    gap = 7 * mm
    table_width = content_width - sidebar_width - gap
    order = estimate.order

    def paragraph(text, size=8, color=INK):
        return Paragraph(text, ParagraphStyle(
            "kp", fontName=regular, fontSize=size, leading=size * 1.22, textColor=color,
        ))

    def menu_table(size):
        rows = [[paragraph(v, size - .5, ACCENT) for v in
                 ("Наименование", "Кол-во / выход", "Цена", "Сумма")]]
        sections = []
        for section, lines in groups:
            sections.append(len(rows))
            rows.append([paragraph(escape(section.upper()), size + 1, ACCENT), "", "", ""])
            for line in lines:
                quantity = f"{line.quantity:g}"
                if line.output:
                    quantity += f" × {line.output:g} {escape(line.unit)}"
                rows.append([
                    paragraph(escape(line.name), size), paragraph(quantity, size - .5),
                    paragraph(_money(line.unit_price), size - .5),
                    paragraph(_money(line.total), size - .5),
                ])
        table = Table(rows, colWidths=[table_width * v for v in (.49, .20, .15, .16)])
        commands = [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 4),
            ("TOPPADDING", (0, 0), (-1, -1), 2),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
        ]
        for row in sections:
            commands.extend([
                ("SPAN", (0, row), (-1, row)),
                ("LINEBELOW", (0, row), (-1, row), .4, RULE),
                ("TOPPADDING", (0, row), (-1, row), 7),
                ("BOTTOMPADDING", (0, row), (-1, row), 4),
            ])
        table.setStyle(TableStyle(commands))
        return table

    address = paragraph(escape(order.venue_address or order.venue_city or ""))
    _, address_height = address.wrap(content_width, 100000)
    header_height = max(57 * mm, margin + 98 + address_height + 12)
    footer_height = 22 * mm
    available = height - header_height - footer_height
    for size in (8, 7.5, 7, 6.5):
        table = menu_table(size)
        _, table_height = table.wrap(table_width, 100000)
        if table_height <= available:
            break
    # Oversized manual estimates get a taller single sheet, without tiny text or lost rows.
    height += max(0, table_height - available)
    canvas = Canvas(str(path), pagesize=(width, height))
    canvas.setTitle(f"Коммерческое предложение — {order.client_name or 'LSC'}")
    canvas.setAuthor("LOVE STORY CATERING")
    canvas.setFillColor(PAPER)
    canvas.rect(0, 0, width, height, fill=1, stroke=0)

    def draw(text, x, top, max_width, size=8, color=INK):
        p = paragraph(text, size, color)
        _, h = p.wrap(max_width, 100000)
        p.drawOn(canvas, x, top - h)
        return top - h

    top = height - margin
    draw("LOVE STORY CATERING", margin, top, content_width, 11, ACCENT)
    titles = {
        EventFormat.BANQUET: "БАНКЕТНОЕ МЕНЮ", EventFormat.BUFFET: "ФУРШЕТНОЕ МЕНЮ",
        EventFormat.DELIVERY: "МЕНЮ С ДОСТАВКОЙ", EventFormat.COFFEE_BREAK: "КОФЕ-БРЕЙК",
    }
    stages = order.all_formats
    # A combined event has one menu document, so the heading names both of its stages.
    title = (
        titles.get(stages[0], "МЕНЮ МЕРОПРИЯТИЯ") if len(stages) == 1
        else "МЕНЮ МЕРОПРИЯТИЯ"
    )
    draw(title, margin, top - 24, content_width, 24)
    draw(f"Гастрономическая карта для {escape(order.card_client_name)}",
         margin, top - 59, content_width, 11, ACCENT)
    event_date = order.event_date.strftime("%d.%m.%Y") if order.event_date else "—"
    times = (f"{order.start_time:%H:%M}–{order.end_time:%H:%M}"
             if order.start_time and order.end_time else "")
    draw(f"{event_date} · {times} · {order.guest_count or 0} гостей",
         margin, top - 82, content_width, 9)
    address.drawOn(canvas, margin, top - 98 - address_height)
    table_top = height - header_height
    canvas.setStrokeColor(RULE)
    canvas.line(margin, table_top + 5, width - margin, table_top + 5)
    table.drawOn(canvas, margin, table_top - table_height)

    x = margin + table_width + gap
    y = table_top
    if with_photos:
        for filename in ("01_estetichnaya_podacha.png", "02_organizatsiya_pod_klyuch.png"):
            photo = image_dir / filename
            if photo.exists():
                image_height = 36 * mm
                canvas.drawImage(str(photo), x, y - image_height, sidebar_width, image_height,
                                 preserveAspectRatio=True, anchor="c", mask="auto")
                y -= image_height + 9
        y = draw("Примеры подачи и оформления", x, y, sidebar_width, 7, ACCENT) - 17
    y = draw("СТОИМОСТЬ", x, y, sidebar_width, 11, ACCENT) - 12
    for label, value in (
        ("Меню", estimate.subtotal("menu")), ("Напитки", estimate.subtotal("drink")),
        ("Персонал", estimate.subtotal("staff")),
        ("Оборудование", estimate.subtotal("equipment")),
        ("Логистика", estimate.subtotal("logistics")),
    ):
        if value:
            y = draw(f"{label}<br/>{_money(value)}", x, y, sidebar_width, 9) - 10
    grams = sum((line.output * line.quantity for line in estimate.lines
                 if line.kind == "menu" and line.section != "Анимация" and line.unit == "гр"),
                Decimal(0)) / max(order.guest_count or 1, 1)
    y -= 5
    y = draw(f"{grams:,.0f} г / гость".replace(",", " "), x, y, sidebar_width, 10) - 6
    y = draw(f"{_money(estimate.per_person)} / гость", x, y, sidebar_width, 10) - 18
    canvas.setFillColor(ACCENT)
    canvas.roundRect(x - 7, y - 68, sidebar_width + 14, 68, 8, fill=1, stroke=0)
    draw("ИТОГО", x + 2, y - 10, sidebar_width - 4, 10, colors.white)
    draw(_money(estimate.total), x + 2, y - 30, sidebar_width - 4, 17, colors.white)
    canvas.setStrokeColor(RULE)
    canvas.line(margin, 18 * mm, width - margin, 18 * mm)
    draw("LOVE STORY CATERING · lscate.ru", margin, 14 * mm, content_width, 8, ACCENT)
    canvas.showPage()
    canvas.save()
    return path
