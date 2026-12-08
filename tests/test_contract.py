import shutil
import subprocess
import xml.etree.ElementTree as ET
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

from catering_bot.contract import ContractRenderer
from catering_bot.models import Estimate, EstimateLine, EventFormat, Order, PassportData


def sample_contract():
    order = Order(
        chat_id=1,
        client_name="Иван",
        client_phone="+7 900 000-00-00",
        guest_count=20,
        event_date=date(2026, 8, 15),
        start_time=time(18),
        end_time=time(0),
        event_format=EventFormat.BUFFET,
        venue_city="Москва",
        venue_address="ул. Академиков 20",
        budget_total=Decimal("100000"),
    )
    estimate = Estimate(
        order=order,
        lines=[
            EstimateLine(
                section="Холодные закуски",
                name="Канапе с ростбифом",
                output=Decimal("30"),
                quantity=Decimal("20"),
                unit_price=Decimal("250"),
                unit="гр",
            ),
            EstimateLine(
                section="Логистика",
                name="Доставка туда и обратно",
                quantity=Decimal("2"),
                unit_price=Decimal("4400"),
                kind="logistics",
            ),
        ],
    )
    passport = PassportData(
        last_name="Иванов",
        first_name="Иван",
        series="0000",
        number="000000",
        issued_by="ОВД",
        issue_date=date(2020, 1, 1),
        department_code="000-000",
        birth_date=date(1990, 1, 1),
        birth_place="Москва",
    )
    return estimate, passport


def test_contract_replaces_hard_coded_template_estimate(tmp_path):
    estimate, passport = sample_contract()
    renderer = ContractRenderer(Path("data/doc/LSC.html"), tmp_path)

    rendered = renderer._render_html(estimate, passport)

    assert "Канапе с ростбифом" in rendered
    assert "13 800.00 ₽" in rendered
    assert "375 604" not in rendered
    assert "Станция шашлыков" not in rendered
    assert '<table class="parties-layout"><tbody><tr><td>' in rendered
    assert rendered.index("<h4>Исполнитель</h4>") < rendered.index("<h4>Заказчик</h4>")
    assert "9728059408" in rendered
    assert 'data:image/png' not in rendered

    from PIL import Image

    signature = tmp_path / "signature.png"
    stamp = tmp_path / "stamp.png"
    Image.new("RGBA", (120, 40), (0, 0, 255, 120)).save(signature)
    Image.new("RGBA", (100, 100), (0, 0, 255, 120)).save(stamp)
    signed = ContractRenderer(
        Path("data/doc/LSC.html"), tmp_path,
        signature_path=signature, stamp_path=stamp,
    )._render_html(estimate, passport)
    assert signed.count("data:image/png;base64,") == 4
    assert signed.index("Подпись исполнителя") < signed.index("___________________ Филиппов")
    assert rendered.count('<table class="parties-layout">') == 2
    assert rendered.count('class="signature-placeholder"') == 2
    main = rendered.split('class="contract-appendix"')[0]
    assert "7. Реквизиты сторон" in main
    assert "___________________ Филиппов" in main
    assert "Место подписи исполнителя" in main
    assert 'style="page-break-before:always"' in rendered
    assert '<col style="width:48%">' in rendered
    assert '.contract-estimate thead{display:table-row-group}' in rendered
    assert '.contract-estimate tfoot{display:table-row-group}' in rendered


def test_missing_signature_fails_explicitly(tmp_path):
    import pytest

    from catering_bot.contract import ContractError

    with pytest.raises(ContractError, match="прочитать PNG"):
        ContractRenderer._png(tmp_path / "missing.png", "Подпись", 130)


def test_pdf_parties_page_break_and_multipage_estimate(tmp_path):
    if not all(shutil.which(tool) for tool in ("wkhtmltopdf", "pdftotext")):
        pytest.skip("PDF rendering tools are unavailable")
    estimate, passport = sample_contract()
    estimate.lines = [EstimateLine(
        section="Проверка переноса", name=f"Блюдо{i:03d} " + "Длинное описание блюда " * 8,
        output=250, quantity=20, unit_price=Decimal("1234.56"), unit="гр",
    ) for i in range(65)]
    pdf = ContractRenderer("data/doc/LSC.html", tmp_path).render(estimate, passport)
    xml = subprocess.check_output(["pdftotext", "-bbox", str(pdf), "-"], text=True)
    pages = [list(page.iterfind(".//{*}word"))
             for page in ET.fromstring(xml).iterfind(".//{*}page")]
    parties_page = next(i for i, words in enumerate(pages)
                        if any(w.text == "Реквизиты" for w in words))
    words = pages[parties_page]
    company = next(w for w in words if w.text == "Исполнитель")
    client = next(w for w in words if w.text == "Заказчик")
    assert abs(float(company.attrib["yMin"]) - float(client.attrib["yMin"])) < 1
    assert float(company.attrib["xMax"]) < float(client.attrib["xMin"])
    assert any(w.text == "подписи" for w in words)
    assert pages[parties_page + 1][0].text == "Приложение"
    all_words = [w for words in pages for w in words]
    assert sum(w.text == "ИТОГО" for w in all_words) == 1
    for i in range(65):
        assert sum(w.text == f"Блюдо{i:03d}" for w in all_words) == 1
    header_page = next(words for words in pages if any(w.text == "Кол-во" for w in words))
    header = [next(w for w in header_page if w.text == label)
              for label in ("Наименование", "Выход,", "Кол-во", "Цена", "Сумма", "Ед.")]
    for left, right in zip(header, header[1:], strict=False):
        assert float(left.attrib["xMax"]) < float(right.attrib["xMin"])
    first_row = next(w for w in header_page if w.text == "Блюдо000")
    assert float(first_row.attrib["yMin"]) > max(float(w.attrib["yMax"]) for w in header)


def test_contract_amount_keeps_kopecks():
    from catering_bot.contract import _amount_words, _money

    assert _amount_words(Decimal("98169.50")).startswith("98 169.50 р.")
    assert _money(Decimal("98169.50")) == "98 169.50 ₽"
