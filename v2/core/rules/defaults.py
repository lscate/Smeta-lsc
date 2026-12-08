"""The initial version of the rules: v1's norms and the composition of the four formats.

This module is a **seed**, not a source of truth. It writes version `v0001` into the
database once; from then on the templates live there and are edited in `/rules`. Nothing
in the pipeline reads this file — otherwise the DoD of stage 2 («состав фуршета меняется
правкой шаблона без единой строки кода») would be a lie.

The composition follows 01-knowledge-base.md, 3.1, with the gap towards the real
proposals of 3.2 closed where the catalog allows it: v1 offered 8 kinds on a buffet while
the reference proposals average 11,4 food lines. The slots that close that gap are marked
in `note`.
"""

from __future__ import annotations

from decimal import Decimal

from v2.core.catalog.models import Protein
from v2.core.formats import EventFormat
from v2.core.rules.models import (
    CountRange,
    FormatTemplate,
    PortionPolicy,
    PortionRange,
    RuleSet,
    SlotFilters,
    SlotSpec,
)


def _portion(target: str, minimum: str, maximum: str) -> PortionPolicy:
    return PortionPolicy(
        per_guest=PortionRange(
            target=Decimal(target), min=Decimal(minimum), max=Decimal(maximum)
        ),
        rounding="ceil",
    )


#: Ordinary food rows are half or one guest serving; category totals are constrained in
#: the planner to whole guest servings.
#: Два вида — 25 + 25 на пятьдесят гостей, один вид — 50. Прежние «0,5 × гостей на
#: позицию» (HALF) и «1,0 × гостей на позицию» (FULL) означали порцию каждого вида и
#: давали 35 + 35, которые заказчик назвал недопустимыми.
# One item may be half or one serving per guest.  The category total is constrained by
# the planner to whole guest servings (see `slot_portions`), not by making every slot
# contain exactly one serving in total.
MENU = _portion("1.0", "0.5", "1.0")
#: Блюда в стол под правило не попадают: у ассорти своя норма — старт ceil(гости/10),
#: потолок ceil(гости/5), и это единственное количество, которое балансировщик двигает.
SHARED = _portion("0.1", "0.1", "0.2")
#: Кофейная станция: строка каталога сама пакет на N порций, и количество считается
#: покрытием числа гостей (ответы заказчика 1.1 и 1.16).
STATION = PortionPolicy(
    per_guest=PortionRange(target=Decimal("1.0"), min=Decimal("1.0"), max=Decimal("1.0")),
    rounding="ceil",
    mode="package",
)


BUFFET = FormatTemplate(
    format=EventFormat.BUFFET,
    default_grams_per_guest=Decimal("900"),
    note="Состав v1 плюс фингер-фуд: без него автоподбор давал 8 видов против 11,4 в "
    "референсных КП заказчика (01-knowledge-base.md, 3.2). Доли веса пересчитаны "
    "2026-09-20 под правило «сумма порций категории = гости» (ответ 1.12): при одной "
    "порции на гостя вес слота — это выход блюда, и доля должна повторять выходы пула, "
    "иначе коридор ₽/г слота считается от недостижимого веса.",
    slots=[
        SlotSpec(
            key="canape",
            title="Канапе",
            filters=SlotFilters(
                events=["Фуршет"],
                sections=["Холодные закуски"],
                submenus=["Канапе", "Канапе ВИП"],
                protein="alternate",
            ),
            count=CountRange(target=2, min=2, max=5),
            weight_share=Decimal("0.14"),
            portion=MENU,
        ),
        SlotSpec(
            key="bruschetta",
            title="Брускетты",
            filters=SlotFilters(
                events=["Фуршет"],
                sections=["Холодные закуски"],
                submenus=["Брускетты", "Кростини"],
                protein="alternate",
            ),
            count=CountRange(target=2, min=1, max=4),
            weight_share=Decimal("0.14"),
            portion=MENU,
        ),
        SlotSpec(
            key="finger_food",
            title="Фингер-фуд",
            filters=SlotFilters(
                events=["Фуршет"],
                sections=["Холодные закуски"],
                submenus=["Фингер фуд", "Фингер фуд ВИП"],
            ),
            count=CountRange(target=2, min=1, max=4),
            weight_share=Decimal("0.18"),
            portion=MENU,
            note="Тот самый разрыв с референсными КП: холодных закусок в них 6,1. "
            "Подменю «Закуски» убрано 2026-09-20: под ним лежит блок морского ресторана "
            "(#955–1010, крабы, гребешки, лангустины, устрицы), а заказчик ответил, что "
            "на фуршет он по умолчанию не нужен (ответы 1.4 и 1.6).",
        ),
        SlotSpec(
            key="fruit_skewer",
            title="Фрукты на шпажке",
            filters=SlotFilters(events=["Фуршет"], name_query="фрукты на шпажке"),
            count=CountRange(target=1, min=0, max=1),
            weight_share=Decimal("0.06"),
            portion=MENU,
            required=False,
            note="Не десерт: лёгкая фруктовая позиция фуршета, десерты остаются по запросу.",
        ),
        SlotSpec(
            key="salad",
            title="Салаты",
            filters=SlotFilters(
                events=["Фуршет"],
                sections=["Салат", "Холодные закуски"],
                submenus=["Салаты"],
                protein="alternate",
            ),
            count=CountRange(target=2, min=1, max=3),
            weight_share=Decimal("0.28"),
            portion=MENU,
        ),
        SlotSpec(
            key="hot",
            title="Горячее",
            filters=SlotFilters(
                events=["Фуршет"],
                # A buffet serves mini hot bites; full main courses belong to banquet.
                sections=["Горячие закуски"],
                submenus=["Горячие закуски", "BBQ"],
                proteins_include=[Protein.MEAT, Protein.FISH],
                proteins_exclude=[Protein.VEGAN],
                protein="alternate",
            ),
            count=CountRange(target=2, min=2, max=4),
            weight_share=Decimal("0.20"),
            portion=MENU,
            note="Только мини-горячее из раздела «Горячие закуски»: полноценные стейки "
            "и блюда 200–250 г относятся к банкету. Без подменю «Выпечка» (блины, "
            "панкейки — это завтрак и кофе-пауза), "
            "«Соусы» (не блюдо), «Гарниры» (свой слот), «Закуски» (блок морского "
            "ресторана) и «Пицца» (целая пицца 450 г — вопрос заказчику). Решено "
            "2026-09-18 после панкейка с инжиром на горячее.",
        ),
        SlotSpec(
            key="pastry",
            title="Выпечка",
            filters=SlotFilters(
                events=["Фуршет"],
                sections=["Холодные закуски"],
                submenus=["Выпечка"],
                submenus_exclude=["Блины", "Панкейки"],
                name_exclude=["блин", "панкейк"],
            ),
            count=CountRange(target=2, min=1, max=3),
            weight_share=Decimal("0.30"),
            portion=MENU,
            required=False,
            optional_trigger="lean_budget",
            note="Пирожки и штрудель: сытная дешёвая позиция, на которой v1 собирал "
            "700 г/гость за 3 000 ₽. Включается сама, когда бюджет на грани (вердикт "
            "lean или infeasible), и пожеланием со словом «выпечка». Доля 0,30 — потолок "
            "заказчика «выпечка может занимать 30%» (ответ 1.3). Блины и панкейки "
            "исключены: на фуршет они не ставятся (ответы 1.4 и 1.5).",
        ),
        SlotSpec(
            key="dessert",
            title="Десерты",
            filters=SlotFilters(events=["Фуршет"], sections=["Десерт"], submenus=["Десерты"]),
            count=CountRange(target=2, min=1, max=4),
            weight_share=Decimal("0.12"),
            portion=MENU,
            required=False,
            optional_trigger="desserts",
            note="Десерты выключены во всех форматах и включаются только запросом "
            "(01-knowledge-base.md, 3.1).",
        ),
        SlotSpec(
            key="garnish",
            title="Гарниры",
            filters=SlotFilters(events=["Фуршет"], submenus=["Гарниры"]),
            count=CountRange(target=1, min=1, max=2),
            weight_share=Decimal("0.10"),
            portion=MENU,
            required=False,
            optional_trigger="garnish",
            allow_on_request_groups=["garnish"],
            note="Только по просьбе клиента или менеджера: слово «гарнир» в пожеланиях. "
            "Сам, ни из-за бюджета, ни из-за недобора веса, не включается — ответ "
            "владельца 2026-09-21. Явный запрет «без гарниров» сильнее просьбы.",
        ),
    ],
)


BANQUET = FormatTemplate(
    format=EventFormat.BANQUET,
    default_grams_per_guest=Decimal("1200"),
    note="Блюда в стол занимают долю целевого веса, а не добавляются сверх него: семь "
    "ассорти по ceil(гости/10) — это 435 г/гость до основного меню (01, раздел 4).",
    slots=[
        SlotSpec(
            key="shared",
            title="Блюда в стол",
            kind="shared",
            filters=SlotFilters(
                # The catalog marks both fruit platters as «Фуршет», while the
                # confirmed banquet composition requires one as a shared plate.
                events=["Банкет", "Фуршет"],
                sections=["Блюда в стол", "Хлеб"],
            ),
            count=CountRange(target=7, min=0, max=7),
            weight_share=Decimal("0.28"),
            portion=SHARED,
            groups=[
                "Ассорти солений",
                "Мясное ассорти",
                "Ассорти сыров",
                "Овощное ассорти",
                "Фруктовая тарелка",
                "Хлебная корзина",
                "Рыбное ассорти",
            ],
        ),
        SlotSpec(
            key="cold",
            title="Холодные закуски (велком)",
            filters=SlotFilters(
                events=["Банкет"],
                sections=["Холодные закуски", "Горячие закуски"],
                protein="alternate",
            ),
            count=CountRange(target=2, min=2, max=6),
            weight_share=Decimal("0.11"),
            portion=MENU,
            note="Заказчик 2026-09-19 (ответ 1.13): холодные закуски банкета — это "
            "велком, фуршет для гостей, которые ждут остальных. Отсюда и их число: "
            "в реальных КП их 5–6, а не восемь строк каталога.",
        ),
        SlotSpec(
            key="salad",
            title="Салаты",
            filters=SlotFilters(events=["Банкет"], sections=["Салат"], protein="alternate"),
            count=CountRange(target=2, min=2, max=3),
            weight_share=Decimal("0.17"),
            portion=MENU,
        ),
        SlotSpec(
            key="hot",
            title="Горячие блюда",
            filters=SlotFilters(
                events=["Банкет"],
                sections=["Горячие блюда"],
                protein="alternate",
                proteins_include=[Protein.MEAT, Protein.FISH],
                proteins_exclude=[Protein.VEGAN],
            ),
            count=CountRange(target=2, min=2, max=4),
            weight_share=Decimal("0.44"),
            portion=MENU,
        ),
        SlotSpec(
            key="soup",
            title="Супы",
            filters=SlotFilters(events=["Банкет"], sections=["Суп"]),
            count=CountRange(target=1, min=1, max=2),
            weight_share=Decimal("0.10"),
            portion=MENU,
            required=False,
            optional_trigger="soup",
        ),
        SlotSpec(
            key="dessert",
            title="Десерты",
            filters=SlotFilters(
                events=["Банкет"],
                sections=["Десерт"],
                submenus=["Десерты для банкета", "Десерты"],
            ),
            count=CountRange(target=2, min=1, max=4),
            weight_share=Decimal("0.12"),
            portion=MENU,
            required=False,
            optional_trigger="desserts",
        ),
    ],
)


COFFEE_BREAK = FormatTemplate(
    format=EventFormat.COFFEE_BREAK,
    default_grams_per_guest=Decimal("350"),
    note="Горячие напитки — это кофейная станция на всех гостей и больше ничего: чай, "
    "какао и порционный кофе заказчик 2026-09-19 из автоподбора убрал, остальные напитки "
    "покупаются на месте отдельно (ответы 1.1 и 1.16). В вес еды станция не входит "
    "(инвариант I6 — в v1 напитки давали 20 кг из 55,5).",
    slots=[
        SlotSpec(
            key="pastry",
            title="Выпечка",
            filters=SlotFilters(events=["Кофе-пауза"], submenus=["Выпечка"]),
            count=CountRange(target=2, min=2, max=5),
            weight_share=Decimal("0.30"),
            portion=MENU,
            note="Доля 0,30 — потолок заказчика «выпечка на кофе-брейке или фуршете "
            "может занимать 30%» (ответ 1.3); было 0,45.",
        ),
        SlotSpec(
            key="sandwich",
            title="Сэндвичи",
            filters=SlotFilters(events=["Кофе-пауза"], submenus=["Сендвичи"]),
            count=CountRange(target=2, min=1, max=3),
            weight_share=Decimal("0.42"),
            portion=MENU,
            note="Подменю в каталоге пишется «Сендвичи» — фильтр повторяет каталог, а не "
            "орфографию.",
        ),
        SlotSpec(
            key="cold",
            title="Холодные закуски",
            filters=SlotFilters(events=["Кофе-пауза"], submenus=["Брускетты", "Орехи", "Сыры"]),
            count=CountRange(target=2, min=1, max=3),
            weight_share=Decimal("0.28"),
            portion=MENU,
            note="Без подменю «Топпинги»: масло, мёд, джемы и сгущёнка — добавка к выпечке, "
            "а не закуска, и занимали место закуски (замечание менеджера 2026-09-18).",
        ),
        SlotSpec(
            key="coffee_station",
            title="Кофейная станция",
            kind="drink",
            filters=SlotFilters(
                events=["Напитки"],
                sections=["Безалкогольные напитки"],
                submenus=["Безалкогольный бар"],
                name_query="мобильная кофейня",
            ),
            count=CountRange(target=1, min=1, max=1),
            weight_share=Decimal("0"),
            portion=STATION,
            note="Ответы заказчика 1.1 и 1.16: по умолчанию на кофе-брейк ставится "
            "кофейная станция на всех гостей, и только она. Строка каталога — пакет на "
            "60 или 100 порций, количество считается самым дешёвым покрытием числа "
            "гостей. Чай, какао и порционный кофе остаются доступны по явной просьбе.",
        ),
        SlotSpec(
            key="shared",
            title="Блюда в стол",
            kind="shared",
            filters=SlotFilters(events=["Кофе-пауза", "Фуршет"], sections=["Блюда в стол"]),
            count=CountRange(target=7, min=0, max=7),
            weight_share=Decimal("0.35"),
            portion=SHARED,
            required=False,
            optional_trigger="shared_plates",
            note="Выключено по умолчанию: фруктовая тарелка в 1 800 г несовместима с "
            "350 г/гость. [открыто] нужны ли блюда в стол на кофе-брейке вообще.",
            groups=[
                "Ассорти солений",
                "Мясное ассорти",
                "Ассорти сыров",
                "Овощное ассорти",
                "Фруктовая тарелка",
                "Хлебная корзина",
                "Рыбное ассорти",
            ],
        ),
        SlotSpec(
            key="dessert",
            title="Десерты",
            filters=SlotFilters(events=["Кофе-пауза", "Фуршет"], sections=["Десерт"]),
            count=CountRange(target=2, min=1, max=3),
            weight_share=Decimal("0.15"),
            portion=MENU,
            required=False,
            optional_trigger="desserts",
        ),
    ],
)


DELIVERY = FormatTemplate(
    format=EventFormat.DELIVERY,
    default_grams_per_guest=Decimal("900"),
    note="«Состав фуршета без блюд в стол» (01, 3.1); у самого фуршета слота «в стол» нет, "
    "поэтому состав совпадает. Отдельный шаблон, а не ссылка на фуршет: менеджер должен "
    "иметь возможность развести их, не трогая код.",
    slots=list(BUFFET.slots),
)


TEMPLATES: dict[EventFormat, FormatTemplate] = {
    EventFormat.BUFFET: BUFFET,
    EventFormat.BANQUET: BANQUET,
    EventFormat.COFFEE_BREAK: COFFEE_BREAK,
    EventFormat.DELIVERY: DELIVERY,
}


def default_rules() -> RuleSet:
    """Нормы v1 (01-knowledge-base.md, разделы 5 и 9.3) в виде данных."""
    return RuleSet()


def default_templates() -> dict[EventFormat, FormatTemplate]:
    return dict(TEMPLATES)
