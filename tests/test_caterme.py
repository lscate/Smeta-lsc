from catering_bot.caterme import parse_order_page
from catering_bot.models import EventFormat


def test_parse_order_page_keeps_hidden_data_missing() -> None:
    lead = parse_order_page(
        """Заявка №319718\nДень рождения на 15 персон\nФормат\nДоставка блюд и напитков
Дата и время\n16.09.2026 (среда) с 12:30 до 13:00\nБюджет\n15 000 ₽ (1000 ₽/чел)
Адрес проведения\nМосква\nПовод проведения\nДень рождения
Доп. пожелания по меню\nПицца, салаты, фрукты, напитки\nПосуда\nОдноразовая
Контактная информация скрыта до выбора предложения заказчиком""",
        "https://caterme.ru/orders/moskva/delivery/319718-example",
    )

    assert lead.order_id == "319718"
    assert lead.update.event_format == EventFormat.DELIVERY
    assert lead.update.guest_count == 15
    assert str(lead.update.event_date) == "2026-09-16"
    assert lead.update.start_time.isoformat() == "12:30:00"
    assert lead.update.end_time.isoformat() == "13:00:00"
    assert lead.update.budget_total == 15000
    assert lead.update.preferences == "Пицца, салаты, фрукты, напитки"
    assert lead.update.needs_tableware is True
    assert lead.update.venue_address is None
    assert lead.missing_from_source == ("телефон", "точный адрес")


def test_parse_order_page_reports_budget_and_end_time_when_not_published() -> None:
    lead = parse_order_page(
        """Заявка №319736\nДоставка блюд и напитков на 15 персон\nФормат
Доставка блюд и напитков\nДата и время\n14.09.2026 (завтра) с 11:30
Бюджет\nОткрыты для предложений\nАдрес проведения\nг Москва""",
        "https://caterme.ru/orders/moskva/delivery/319736-example",
    )

    assert lead.update.budget_total is None
    assert lead.update.end_time is None
    assert lead.missing_from_source == ("телефон", "точный адрес", "время окончания", "бюджет")
