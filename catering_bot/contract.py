from __future__ import annotations

import base64
import html
import re
import shutil
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

from num2words import num2words

from catering_bot.models import Estimate, PassportData


class ContractError(RuntimeError):
    pass


def _date_ru(value: date) -> str:
    return value.strftime("%d.%m.%Y")


def _amount_words(value: Decimal) -> str:
    rubles = int(value)
    kopecks = int((value - Decimal(rubles)) * 100)
    words = num2words(rubles, lang="ru")
    return f"{value:,.2f} р. ({words} рублей {kopecks:02d} коп.)".replace(",", " ")


def _money(value: Decimal) -> str:
    return f"{value:,.2f} ₽".replace(",", " ")


def _number(value: Decimal) -> str:
    return f"{value:g}".replace(".", ",")


class ContractRenderer:
    """Fills the supplied Google Docs HTML export and renders it to PDF."""

    def __init__(
        self, template_path: Path | str, output_dir: Path | str, *,
        signature_path: Path | str | None = None, stamp_path: Path | str | None = None,
    ):
        self.template_path = Path(template_path)
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.signature_path = Path(signature_path) if signature_path else None
        self.stamp_path = Path(stamp_path) if stamp_path else None

    def _render_html(self, estimate: Estimate, passport: PassportData) -> str:
        order = estimate.order
        if not order.event_date or not order.event_format or not order.guest_count:
            raise ContractError("В заказе недостаточно данных для договора")
        today = date.today()
        contract_number = f"LSC-{today:%Y-%m-%d}"
        time_range = ""
        if order.start_time and order.end_time:
            time_range = f"с {order.start_time:%H:%M} по {order.end_time:%H:%M}"
        replacements = {
            "номер договора в формате LSC-ГГГ-ММ-ДД": contract_number,
            "дата договора": _date_ru(today),
            "ФИО клиента": passport.full_name,
            "Серия и номер паспорта клиента": f"{passport.series} {passport.number}",
            "Дата рождения клиента": _date_ru(passport.birth_date),
            "Кем выдан паспорт клиента": passport.issued_by,
            "Дата выдачи паспорта клиента": _date_ru(passport.issue_date),
            "Код подразделения паспорта клиента": passport.department_code,
            "Адрес регистрации клиента": passport.registration_address or "НЕ УКАЗАН",
            "Телефон клиента": order.client_phone or "НЕ УКАЗАН",
            "фамилия инициалы клиента": passport.initials,
            "Дата мероприятия": _date_ru(order.event_date),
            "Формат мероприятия": order.format_label.capitalize(),
            "Время мероприятия с и по": time_range,
            "Количество гостей": str(order.guest_count),
            "Стоимость услуг цифра и пропись": _amount_words(estimate.total),
        }
        source = html.unescape(self.template_path.read_text(encoding="utf-8"))
        source = re.sub(r"@import\s+url\(https://themes\.googleusercontent\.com/[^)]+\);", "", source)
        source = source.replace("{DocumentCreateTime~j F Y}", _date_ru(today))
        for key, value in replacements.items():
            source = source.replace("{{" + key + "}}", html.escape(value))
        source = self._replace_estimate_section(source, estimate)
        source = self._replace_parties_section(source, passport)
        source = self._replace_parties_section(source, passport, number=7)
        unresolved = source.count("{{")
        if unresolved:
            raise ContractError(f"В шаблоне осталось незаполненных полей: {unresolved}")
        return source

    @staticmethod
    def _png(path: Path | None, label: str, width: int) -> str:
        if path is None:
            return ""
        try:
            data = path.read_bytes()
        except OSError as error:
            raise ContractError(f"Не удалось прочитать PNG: {label}") from error
        if not data.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ContractError(f"{label}: нужен файл PNG")
        encoded = base64.b64encode(data).decode("ascii")
        return (
            f'<img alt="{label}" src="data:image/png;base64,{encoded}" '
            f'style="max-width:{width}px;max-height:110px;vertical-align:middle"/>'
        )

    def _replace_parties_section(
        self, source: str, passport: PassportData, *, number: int = 9,
    ) -> str:
        paragraphs = list(re.finditer(r"<p\b[^>]*>.*?</p>", source, re.S))

        def plain(match):
            return " ".join(re.sub(r"<[^>]+>", "", match.group()).split())

        heading = next((p for p in paragraphs if re.fullmatch(
            rf"{number}\.\s*Реквизиты сторон", plain(p)
        )), None)
        if heading is None:
            raise ContractError(f"В шаблоне не найден раздел {number} с реквизитами")
        end = source.index("</body>")
        suffix = source[end:]
        if number == 7:
            appendix = next((p for p in paragraphs if p.start() > heading.end()
                             and plain(p).startswith("Приложение №1")), None)
            if appendix is None:
                raise ContractError("В шаблоне не найдено Приложение №1")
            end = appendix.start()
            suffix = (
                '<div class="contract-appendix" style="page-break-before:always">'
                + source[end:source.index("</body>")] + '</div></body></html>'
            )
        tables = re.findall(r"<table\b[^>]*>.*?</table>", source[heading.end():end], re.S)
        if len(tables) != 2:
            raise ContractError("В шаблоне не найдены две таблицы реквизитов")
        company, client = (tables[0], tables[1]) if number == 7 else (tables[1], tables[0])

        def compact(table: str) -> str:
            # Keep the template's actual company/client values; discard exported fixed widths.
            rows = []
            for row in re.findall(r"<tr\b[^>]*>(.*?)</tr>", table, re.S):
                cells = re.findall(r"<td\b[^>]*>(.*?)</td>", row, re.S)
                values = [re.sub(r"<[^>]+>", "", re.sub(
                    r"</(?:p|h[1-6])>", " ", cell
                )) for cell in cells]
                rows.append("<tr>" + "".join(
                    f"<td>{' '.join(value.split())}</td>" for value in values
                ) + "</tr>")
            return '<table class="party-details">' + "".join(rows) + "</table>"

        signature = self._png(self.signature_path, "Подпись исполнителя", 130) or (
            '<div class="signature-placeholder">Место подписи исполнителя</div>'
        )
        stamp = self._png(self.stamp_path, "Печать исполнителя", 110)
        block = (
            '<style>.parties{page-break-inside:avoid;margin-top:20px}'
            '.parties-layout{width:100%;table-layout:fixed;border-collapse:collapse}'
            '.parties-layout>tbody>tr>td{width:50%;vertical-align:top;padding:0 8px}'
            '.party-details{width:100%;border-collapse:collapse;font-size:8pt}'
            '.party-details td{border:1px solid #aaa;padding:4px;word-wrap:break-word}'
            '.party-details td:first-child{width:32%}'
            '.party-signature{font-size:9pt;margin-top:8px;min-height:65px}'
            '.party-signature p{margin:6px 0;line-height:1.3}'
            '.signature-placeholder{border:1px dashed #999;color:#777;'
            'width:125px;height:38px;font-size:8pt;text-align:center;padding:8px}'
            '</style><div class="parties">'
            f'<h3>{number}. Реквизиты сторон</h3>'
            '<table class="parties-layout"><tbody><tr><td><h4>Исполнитель</h4>'
            + compact(company)
            + '</td><td><h4>Заказчик</h4>' + compact(client)
            + '</td></tr><tr><td><div class="party-signature">' + signature + stamp
            + '<p>___________________ Филиппов В.Э.</p></div></td>'
            '<td><div class="party-signature"><p>___________________ '
            + html.escape(passport.initials) + '</p></div></td></tr></tbody></table></div>'
        )
        return source[:heading.start()] + block + suffix

    @staticmethod
    def _replace_estimate_section(source: str, estimate: Estimate) -> str:
        title_index = source.find("8. Смета мероприятия:")
        next_title_index = source.find("9. Реквизиты сторон", title_index)
        if title_index < 0 or next_title_index < 0:
            raise ContractError("В шаблоне не найдена секция «Смета мероприятия»")
        section_start = source.rfind("<p", 0, title_index)
        title_end = source.find("</p>", title_index)
        section_end = source.rfind("<p", 0, next_title_index)
        if section_start < 0 or title_end < 0 or section_end < 0:
            raise ContractError("Не удалось заменить секцию сметы в шаблоне")
        title = source[section_start : title_end + len("</p>")]
        return source[:section_start] + title + ContractRenderer._estimate_table(estimate) + source[section_end:]

    @staticmethod
    def _estimate_table(estimate: Estimate) -> str:
        groups: dict[str, list] = {}
        for line in estimate.lines:
            groups.setdefault(line.section, []).append(line)
        rows: list[str] = []
        for section, lines in groups.items():
            rows.append(
                '<tr class="estimate-section"><td colspan="6">'
                f"{html.escape(section)}</td></tr>"
            )
            for line in lines:
                rows.append(
                    "<tr>"
                    f"<td>{html.escape(line.name)}</td>"
                    f"<td>{_number(line.output)}</td>"
                    f"<td>{_number(line.quantity)}</td>"
                    f"<td>{_money(line.unit_price)}</td>"
                    f"<td>{_money(line.total)}</td>"
                    f"<td>{html.escape(line.unit)}</td>"
                    "</tr>"
                )
        summary = "".join(
            f"<tr><td colspan=\"4\">{html.escape(label)}</td><td colspan=\"2\">{_money(value)}</td></tr>"
            for label, value in (
                ("Еда", estimate.subtotal("menu")),
                ("Напитки", estimate.subtotal("drink")),
                ("Персонал", estimate.subtotal("staff")),
                ("Сервировка и оборудование", estimate.subtotal("equipment")),
                ("Логистика", estimate.subtotal("logistics")),
            )
            if value
        )
        return (
            '<style>'
            '.contract-estimate{border-collapse:collapse;table-layout:fixed;width:100%;'
            'font-size:9pt;line-height:1.3;margin:10px 0 20px}'
            '.contract-estimate tr{page-break-inside:avoid;height:auto}'
            '.contract-estimate th,.contract-estimate td{border:1px solid #777;'
            'padding:6px 4px;text-align:right;vertical-align:top;line-height:1.3;'
            'height:auto;white-space:normal;word-wrap:break-word}'
            '.contract-estimate thead{display:table-row-group}'
            '.contract-estimate tfoot{display:table-row-group}'
            '.contract-estimate th{font-size:8pt;background:#eee}'
            '.contract-estimate th:first-child,.contract-estimate td:first-child{text-align:left}'
            '.contract-estimate .estimate-section td{background:#eee;font-weight:bold;text-align:left}'
            '.contract-estimate tfoot td{font-weight:bold}'
            '</style>'
            '<table class="contract-estimate"><colgroup>'
            '<col style="width:48%"><col style="width:11%"><col style="width:9%">'
            '<col style="width:13%"><col style="width:13%"><col style="width:6%">'
            '</colgroup><thead><tr>'
            '<th>Наименование</th><th>Выход,<br>гр/мл</th><th>Кол-во</th>'
            '<th>Цена</th><th>Сумма</th><th>Ед.</th>'
            '</tr></thead><tbody>'
            + "".join(rows)
            + '</tbody><tfoot>'
            + summary
            + f'<tr><td colspan="4">ИТОГО</td><td colspan="2">{_money(estimate.total)}</td></tr>'
            + f'<tr><td colspan="4">На одного гостя</td><td colspan="2">{_money(estimate.per_person)}</td></tr>'
            + '</tfoot></table>'
        )

    def render(
        self, estimate: Estimate, passport: PassportData, *,
        directory: Path | str | None = None,
    ) -> Path:
        if not shutil.which("wkhtmltopdf"):
            raise ContractError("wkhtmltopdf не установлен")
        source = self._render_html(estimate, passport)
        today = date.today()
        contract_number = f"LSC-{today:%Y-%m-%d}"

        # Two clients with the same surname on the same day must not overwrite each other.
        target = self.output_dir if directory is None else self.output_dir / str(directory)
        target.mkdir(parents=True, exist_ok=True)
        stem = f"Договор_{contract_number}_{passport.last_name}"
        html_path = target / f"{stem}.html"
        pdf_path = target / f"{stem}.pdf"
        html_path.write_text(source, encoding="utf-8")
        result = subprocess.run(
            [
                "wkhtmltopdf",
                "--enable-local-file-access",
                "--encoding",
                "utf-8",
                str(html_path),
                str(pdf_path),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if result.returncode != 0 or not pdf_path.exists() or pdf_path.stat().st_size < 1000:
            raise ContractError(result.stderr.strip() or "Не удалось сформировать PDF договора")
        return pdf_path
