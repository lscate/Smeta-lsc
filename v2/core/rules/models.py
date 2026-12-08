"""Slot templates and operational norms — the data that replaces branches in the code.

Two kinds of configuration live here:

* `FormatTemplate` — what a format is made of. A slot is a **requirement on the
  composition**, not a dish and not a category: which part of the catalog it may draw
  from, how many kinds it wants, which share of the weight target it carries, and how
  many portions per guest one kind means (04-planning-pipeline.md, шаг 4).
* `RuleSet` — the norms that are not about composition: staff, serving, logistics,
  commission, tolerances and the knobs of the selection.

Every number here is a `Decimal`. A `float` weight share would make the Σ = 1.0 check
(инвариант I8) depend on the order the slots were added in.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from v2.core.catalog.models import Protein
from v2.core.formats import EventFormat

#: Shares are stored with four digits — the same step as `specific_price`. Enough for
#: «0,0625 на каждый из шестнадцати», and exact, so Σ can be compared to 1 with `==`.
SHARE_STEP = Decimal("0.0001")
ONE = Decimal("1")

SlotKind = Literal["food", "drink", "shared", "service"]
PortionMode = Literal["per_slot", "package"]
ProteinPolicy = Literal["any", "meat", "fish", "vegan", "alternate"]
Rounding = Literal["ceil", "round", "floor"]

#: Kinds whose slots put grams on the table and therefore share the weight target.
#: `shared` is in here on purpose: «блюда в стол» are catalog food rows, and leaving them
#: outside the weight budget is exactly what makes seven ассорти add 435 г/гость on top of
#: the menu (01-knowledge-base.md, 4). Drinks and service carry no weight (инвариант I6).
WEIGHT_BEARING_KINDS: frozenset[str] = frozenset({"food", "shared"})

#: Triggers a brief may switch an optional slot on with. Not a closed set in the schema —
#: an unknown value is a warning, not an error, so a new trigger can be prepared in the
#: template before the pipeline learns to raise it.
KNOWN_TRIGGERS: frozenset[str] = frozenset(
    {
        "desserts", "garnish", "vegetarian", "soup", "shared_plates", "drinks", "animation",
        # Выпечка фуршета: включается сама, когда бюджет на грани (04, шаг 3).
        "lean_budget",
    }
)


def share(value: Decimal | str | int) -> Decimal:
    """Normalize a share to the storage step, so that equality means equality."""
    return Decimal(str(value)).quantize(SHARE_STEP)


class CountRange(BaseModel):
    """How many **kinds** a slot wants: the target, and the room reconcile may use."""

    model_config = {"frozen": True}

    target: int
    min: int = 0
    max: int = 0

    def clamp(self, value: int) -> int:
        return max(self.min, min(self.max, value))


class PortionRange(BaseModel):
    """Portions of one menu item per guest.

    Ordinary buffet rows use the template's `min..max` as their permitted range.  The
    category still has a separate invariant: its total must be a whole number of guest
    servings.  Thus, for 50 guests and a 0.5..1.0 row range, `25 + 25`, `50`,
    `25 + 25 + 25 + 25`, and `50 + 50` are valid, while totals 75 and 125 are not.
    """

    model_config = {"frozen": True}

    target: Decimal
    min: Decimal
    max: Decimal


class PortionPolicy(BaseModel):
    model_config = {"frozen": True}

    per_guest: PortionRange
    rounding: Rounding = "ceil"
    #: `per_slot` — сумма порций слота считается из `per_guest`. `package` — строка
    #: каталога сама пакет на N порций («Мобильная кофейня (60 порций)»), и количество
    #: считается покрытием числа гостей самыми дешёвыми пакетами.
    mode: PortionMode = "per_slot"


class SlotFilters(BaseModel):
    """The part of the catalog a slot may draw from.

    `events` holds `CatalogEvent` values, not formats — this is where the mapping between
    the two lives. `sections` matches `Sign`, `submenus` matches `Submenu-1` **or**
    `Submenu-2`, because the catalog splits the same idea across both columns.
    """

    model_config = {"frozen": True}

    events: list[str] = Field(default_factory=list)
    sections: list[str] = Field(default_factory=list)
    submenus: list[str] = Field(default_factory=list)
    #: Подменю, которые слот не берёт, даже если они попали под `submenus`. Блины и
    #: панкейки лежат в «Выпечке», а на фуршет заказчик их не ставит (ответ 1.4).
    submenus_exclude: list[str] = Field(default_factory=list)
    name_query: str = ""
    #: Слова, по которым строка выпадает из пула независимо от колонок каталога.
    name_exclude: list[str] = Field(default_factory=list)
    #: Protein families that a slot must never choose.  This is distinct from
    #: `protein`: `alternate` ranks meat/fish in turn, while this field keeps a vegan
    #: fallback from silently becoming the default hot dish.
    proteins_exclude: list[Protein] = Field(default_factory=list)
    #: When non-empty, only these protein families may enter the slot.  Hot dishes use
    #: this to make the meat/fish split a hard default rather than merely a ranking hint.
    proteins_include: list[Protein] = Field(default_factory=list)
    protein: ProteinPolicy = "any"

    @property
    def is_empty(self) -> bool:
        return not (self.events or self.sections or self.submenus or self.name_query)


class SlotSpec(BaseModel):
    """One requirement on the composition (04-planning-pipeline.md, шаг 4)."""

    model_config = {"frozen": True}

    key: str
    title: str
    kind: SlotKind = "food"
    filters: SlotFilters = Field(default_factory=SlotFilters)
    count: CountRange
    #: Share of `weight_target`. Σ over the base weight-bearing slots is exactly 1.
    weight_share: Decimal = Decimal("0")
    #: Share of `food_budget`. `None` inherits `weight_share`, which is the normal case:
    #: a slot that is a tenth of the weight is a tenth of the money unless said otherwise.
    cost_share: Decimal | None = None
    portion: PortionPolicy
    required: bool = True
    #: `None` — a base slot, always present. Otherwise the brief has to ask for it, and
    #: the shares of the base slots are renormalized when it joins them.
    optional_trigger: str | None = None
    #: On-request catalog groups a template explicitly activates itself.  For example,
    #: a garnish is normally manager-only but may join a lean buffet to make up weight.
    allow_on_request_groups: list[str] = Field(default_factory=list)
    #: Named catalog groups a `shared` slot puts on the table («ассорти солений», …).
    #: Empty for every other kind.
    groups: list[str] = Field(default_factory=list)
    note: str = ""

    @field_validator("weight_share")
    @classmethod
    def _quantize_weight(cls, value: Decimal) -> Decimal:
        return share(value)

    @field_validator("cost_share")
    @classmethod
    def _quantize_cost(cls, value: Decimal | None) -> Decimal | None:
        return None if value is None else share(value)

    @property
    def carries_weight(self) -> bool:
        return self.kind in WEIGHT_BEARING_KINDS

    @property
    def is_optional(self) -> bool:
        return self.optional_trigger is not None

    @property
    def effective_cost_share(self) -> Decimal:
        return self.weight_share if self.cost_share is None else self.cost_share


class FormatTemplate(BaseModel):
    """The whole composition of one format. Editable in `/rules`, versioned in the DB."""

    model_config = {"frozen": True}

    format: EventFormat
    slots: list[SlotSpec]
    default_grams_per_guest: Decimal
    note: str = ""

    @property
    def base_weight_slots(self) -> list[SlotSpec]:
        """The slots Σ = 1.0 is checked over: weight-bearing and not optional."""
        return [slot for slot in self.slots if slot.carries_weight and not slot.is_optional]

    @property
    def weight_share_total(self) -> Decimal:
        return sum((slot.weight_share for slot in self.base_weight_slots), Decimal("0"))

    def slot(self, key: str) -> SlotSpec | None:
        return next((slot for slot in self.slots if slot.key == key), None)


# --------------------------------------------------------------------------- норм ы ---
# Everything below is 01-knowledge-base.md, раздел 5 and 9.3 expressed as data. The
# `description` of a field is what the manager reads in `/rules`, and `v1` records the
# value v1 used, so the two are comparable on screen without a second table to maintain.


def _field(default: object, description: str, *, unit: str = "", v1: object = None, **extra):
    return Field(
        default=default,
        description=description,
        json_schema_extra={"unit": unit, "v1": None if v1 is None else str(v1), **extra},
    )


class StaffRules(BaseModel):
    """Персонал (01-knowledge-base.md, 5)."""

    waiters_per_guests: dict[EventFormat, int | None] = _field(
        {
            EventFormat.BANQUET: 10,
            EventFormat.BUFFET: 20,
            EventFormat.COFFEE_BREAK: 30,
            EventFormat.DELIVERY: None,
        },
        "Один официант на N гостей. NULL — официанты не нужны формату. Фуршет — 1 на 20 "
        "(ответ заказчика 2.3 от 2026-09-19; было 1 на 30). Кофе-брейк заказчик не "
        "называл, там осталась норма v1.",
        unit="гостей на официанта",
        v1="банкет 1/10, фуршет и кофе-брейк 1/30",
    )
    cooks_per_guests: dict[EventFormat, int | None] = _field(
        {
            EventFormat.BANQUET: 15,
            EventFormat.BUFFET: 15,
            EventFormat.COFFEE_BREAK: 15,
            EventFormat.DELIVERY: None,
        },
        "Один повар на N гостей, когда повара нужны.",
        v1="1/15",
    )
    cooks_by_default: dict[EventFormat, bool] = _field(
        {
            EventFormat.BANQUET: True,
            EventFormat.BUFFET: False,
            EventFormat.COFFEE_BREAK: False,
            EventFormat.DELIVERY: False,
        },
        "Ставить поваров без запроса. Вне банкета — только по явной просьбе.",
        v1="банкет да, остальное по запросу",
    )
    extra_cook_for_animation: int = _field(
        1, "Дополнительный повар, когда в смете есть анимационная станция.", v1=1
    )
    banquet_manager: bool = _field(True, "Менеджер банкетной службы на банкете.", v1=True)
    banquet_manager_price: Decimal = _field(
        Decimal("15000"), "Стоимость менеджера банкетной службы.", unit="₽", v1=15000
    )
    fallback_staff_price: Decimal = _field(
        Decimal("7500"),
        "Цена смены, когда в каталоге нет точного совпадения по названию должности.",
        unit="₽",
        v1=7500,
    )
    waiter_catalog_name: str = _field(
        "Официант (стандарт)",
        "Строка каталога, из которой берётся цена смены официанта (точное название).",
        v1="Официант (стандарт)",
    )
    cook_catalog_name: str = _field(
        "Повар (стандарт)",
        "Строка каталога, из которой берётся цена смены повара (точное название).",
        v1="Повар (стандарт)",
    )
    cook_item_marker: str = _field(
        "с выездом повара",
        "Слова в названии блюда, которое готовит повар на площадке.",
        v1="«выездом повара» в названии; только при needs_cooks",
    )
    cook_items_by_default: bool = _field(
        False,
        "Ставить блюда «с выездом повара» без явной просьбы. Нет (ответ заказчика 1.7): "
        "ни в одном формате, и наличие повара в смете само по себе права не даёт. "
        "Клиент может назвать такое блюдо пожеланием — тогда оно ставится.",
        v1="ставилось при needs_cooks",
    )
    staff_meal_price: Decimal = _field(
        Decimal("500"),
        "Питание персонала: сумма на каждого человека в смете — официантов, поваров и "
        "менеджера банкетной службы (ответ заказчика 2.8). Ноль — строки не будет.",
        unit="₽ на человека",
        v1="не считалось",
    )
    staff_meal_name: str = _field(
        "Питание персонала", "Название строки питания персонала в смете.", v1=None
    )


class ServiceRules(BaseModel):
    """Сервировка, посуда и напитки по запросу."""

    serving_per_guest: dict[EventFormat, Decimal] = _field(
        {
            EventFormat.BANQUET: Decimal("600"),
            EventFormat.BUFFET: Decimal("400"),
            EventFormat.COFFEE_BREAK: Decimal("400"),
            EventFormat.DELIVERY: Decimal("0"),
        },
        "Сервировка на гостя. Добавляется, пока не сказано явное «нет».",
        unit="₽/гость",
        v1="банкет 600, фуршет и кофе-брейк 400",
    )
    lemonade_litres_per_guests: int = _field(
        5, "Лимонад по запросу: один литр на N гостей.", unit="гостей на литр", v1=5
    )
    package_portions_pattern: str = _field(
        r"\((\d+)\s*(?:порци|коктейл)",
        "Как в названии строки записана её вместимость в порциях: «Мобильная кофейня "
        "(60 порций)». Слот с `portion.mode = package` покрывает этим число гостей "
        "самым дешёвым набором пакетов.",
        v1="не разбиралось",
    )
    lemonade_marker: str = _field(
        "лимонад",
        "Слово в названии напитка, к которому применяется норма литров выше. Остальные "
        "запрошенные напитки ставятся по порции на гостя.",
        v1="лимонад",
    )


class LogisticsRules(BaseModel):
    """Логистика. Тариф выбирается по городу: Москва или регион."""

    delivery_price: dict[EventFormat, dict[Literal["moscow", "region"], Decimal]] = _field(
        {
            EventFormat.BANQUET: {"moscow": Decimal("6000"), "region": Decimal("8000")},
            EventFormat.BUFFET: {"moscow": Decimal("4000"), "region": Decimal("6000")},
            EventFormat.COFFEE_BREAK: {"moscow": Decimal("4000"), "region": Decimal("6000")},
            EventFormat.DELIVERY: {"moscow": Decimal("4000"), "region": Decimal("6000")},
        },
        "Доставка в одну сторону.",
        unit="₽",
        v1="фуршет 4 000/6 000, банкет 6 000/8 000",
    )
    trips: int = _field(
        2, "Число оплачиваемых сторон доставки. [открыто] всегда ли две полные ставки.", v1=2
    )
    default_city: str = _field(
        "Москва",
        "Город мероприятия, если в брифе он не назван (уточнение менеджера 2026-09-24).",
        v1="Москва",
    )
    moscow_names: list[str] = _field(
        ["москва", "мск", "moscow"],
        "Как может быть записан город, чтобы применился московский тариф. Любой другой "
        "город — региональный.",
        v1="Москва",
    )
    region_markers: list[str] = _field(
        ["область", "обл.", "мо,"],
        "Маркеры, которые включают региональный тариф даже при городе «Москва».",
        v1="область, обл., МО,",
    )
    taxi_after_midnight: bool = _field(
        False,
        "Включать такси для персонала после 00:00 в смету. Выключено: менеджер видит "
        "предупреждение и договаривается отдельно.",
        v1=False,
    )


class MoneyRules(BaseModel):
    """Комиссия и границы по деньгам (01-knowledge-base.md, 9.3)."""

    commission_percent: Decimal = _field(
        Decimal("0"),
        "Комиссия по умолчанию — ноль (ответ заказчика 2.1); любая другая ставка приходит "
        "в брифе. Не выводится строкой: каждая цена умножается на 1 + %/100.",
        unit="%",
        v1=10,
    )
    budget_min: Decimal = _field(
        Decimal("0.10"),
        "Недобор бюджета без предупреждения: нижняя граница коридора = бюджет × (1 − это).",
        v1="90% бюджета",
    )
    budget_over: Decimal = _field(
        Decimal("0"),
        "Доля превышения бюджета сверх абсолютного допуска. Ноль — превышение меряется "
        "только рублями ниже.",
        v1=0,
    )
    budget_over_absolute: Decimal = _field(
        Decimal("2000"),
        "Разрешённое превышение бюджета в рублях (правило v1).",
        unit="₽",
        v1=2000,
    )
    max_dish_price_share: Decimal = _field(
        Decimal("0.5"),
        "Потолок цены одной позиции как доля бюджета на гостя.",
        v1=0.5,
    )
    price_spread_ratio: Decimal = _field(
        Decimal("0.15"),
        "Допустимый разброс цен внутри одного слота. Считается по цене позиции (порции), "
        "а не по ₽/г — подтверждено заказчиком 2026-09-19 (ответ 1.18). Ограничение "
        "мягкое: нарушение ранжирует кандидата ниже и видно кодом SLOT_BAND_RELAXED, но "
        "не отсекает его, если этого требует расчёт или пожелание клиента.",
        v1=0.15,
    )
    price_spread_formats: list[EventFormat] = _field(
        [EventFormat.BANQUET],
        "Форматы, где разброс цен ограничен. Только банкет: на фуршет заказчик правило не "
        "распространил. К блюдам в стол и ассорти правило не применяется (ответ 1.18).",
        v1="банкет",
    )


class WeightRules(BaseModel):
    """Граммовка как цель с двусторонним допуском (04-planning-pipeline.md, шаг 2)."""

    weight_tolerance: Decimal = _field(
        Decimal("0.10"),
        "Допуск по весу в обе стороны. В v1 верхней границы не было — отсюда «300 г → 1 110 г».",
        v1="только нижняя граница",
    )
    minimum_menu_portion_ratio: Decimal = _field(
        Decimal("0.15"),
        "Минимум порций одного вида как доля гостей. Позиция в две порции на пятьдесят "
        "гостей — не еда. С правилом «сумма порций категории = гости» этот минимум "
        "работает потолком на число видов: при 1,0 порции на гостя и 0,15 в слоте не "
        "может быть больше шести видов.",
        v1=0.3,
    )


class SelectionRules(BaseModel):
    """Коридоры и вариативность подбора (04-planning-pipeline.md, шаги 5–7)."""

    slot_band: Decimal = _field(
        Decimal("0.25"), "Ширина коридора ₽/г слота вокруг его целевой удельной цены.", v1=None
    )
    variation_pool: int = _field(
        3, "Из скольких верхних кандидатов выбирается один по seed.", v1=3
    )
    variation_ratio: Decimal = _field(
        Decimal("0.20"), "Насколько кандидаты вариативности могут отличаться по цене.", v1=0.20
    )
    tag_price_band: Decimal = _field(
        Decimal("0.35"), "Полоса цены для тегового ранжирования вокруг якоря.", v1=0.35
    )
    max_reconcile_steps: int = _field(
        24,
        "Потолок шагов балансировщика. Не сошлось за столько — выдаётся числовой диагноз, "
        "а не молчание.",
        v1=None,
    )
    max_plan_attempts: int = _field(
        2,
        "Сколько детерминированных вариантов заполнения попробовать, если первый не "
        "попал одновременно в коридоры веса и бюджета.",
        v1=None,
    )
    hits_first: bool = _field(
        True, "Позиция с меткой «Хит» имеет безусловный приоритет внутри слота.", v1=True
    )
    max_kinds_per_slot: int = _field(
        5,
        "Защитный потолок числа видов в одной категории. Реальный предел задаёт `count.max` "
        "самого слота; «побольше» по умолчанию означает три вида.",
        v1="до 5 видов",
    )
    premium_ingredients: list[str] = _field(
        ["говяжья вырезка", "креветк", "лосос"],
        "Ингредиенты, которые заказчик назвал топовыми для сметы (ответ 1.11): блюда с "
        "ними поднимаются в ранжировании сразу после хитов — в холодных, горячих, "
        "закусках, где угодно.",
        v1="не учитывалось",
    )
    protein_balance: bool = _field(
        True, "Баланс мясо/рыба по умолчанию: половина рыба, половина мясо.", v1=True
    )


class SharedPlateRules(BaseModel):
    """Блюда в стол (01-knowledge-base.md, 4).

    Какие форматы их получают — свойство шаблона (слот `kind: shared`), а не этого списка:
    на кофе-брейке слот есть, но выключен до запроса, потому что фруктовая тарелка в
    1 800 г физически несовместима с 350 г/гость.
    """

    groups: list[str] = _field(
        [
            "Ассорти солений",
            "Мясное ассорти",
            "Ассорти сыров",
            "Овощное ассорти",
            "Фруктовая тарелка",
            "Хлебная корзина",
            "Рыбное ассорти",
        ],
        "Семь групп в порядке подстановки. Клиент отключает любую поимённо.",
        v1="те же семь",
    )
    start_per_guests: int = _field(
        10, "Стартовое количество каждой группы: ceil(гости / N).", v1=10
    )
    cap_per_guests: int = _field(5, "Потолок количества: ceil(гости / N).", v1=5)
    fruit_plate_is_dessert: bool = _field(
        False, "Фруктовая тарелка как десерт. Нет: она блюдо в стол, даже если подменю «Десерты».", v1=False
    )


class CatalogRules(BaseModel):
    """Где проходит граница между блюдом и строкой-ингредиентом.

    Ответ на вопрос этапа 1 про `#182 «трюфель1г»` (285 ₽ за 1 г), `#810 «Зефир маракуя»`
    (выход 5 г) и `#1079 «Осьминог»` (выход 0). Чинить исходную таблицу нельзя — она
    принадлежит заказчику и перезаписывается; заводить колонку «ингредиент» значит
    просить заказчика размечать 1 100 строк вручную. Порог по выходу решает обе задачи и
    остаётся нормой, которую видно и можно подвинуть, а не числом в коде.
    """

    max_portion_output_ratio: Decimal = _field(
        Decimal("2.5"),
        "Во сколько раз выход блюда может превышать то, что слоту нужно на одну порцию. "
        "После ответа 1.12 вес слота — это выход блюда, и без потолка балансировщик "
        "добирает граммовку запеканкой в 975 г или сырной тарелкой в 350 г, ставя её "
        "каждому гостю. Такие строки — блюдо на стол, а не порция.",
        v1="не проверялось",
    )
    min_dish_output: Decimal = _field(
        Decimal("5"),
        "Минимальный выход блюда. Строка легче — ингредиент: она портит перцентили пула "
        "и в подбор попадать не должна.",
        unit="г",
        v1="не проверялось",
    )


class RuleSet(BaseModel):
    """Everything that is not composition. One top-level field = one row of `rules`."""

    model_config = {"frozen": True}

    staff: StaffRules = Field(default_factory=StaffRules)
    service: ServiceRules = Field(default_factory=ServiceRules)
    logistics: LogisticsRules = Field(default_factory=LogisticsRules)
    money: MoneyRules = Field(default_factory=MoneyRules)
    weight: WeightRules = Field(default_factory=WeightRules)
    selection: SelectionRules = Field(default_factory=SelectionRules)
    shared_plates: SharedPlateRules = Field(default_factory=SharedPlateRules)
    catalog: CatalogRules = Field(default_factory=CatalogRules)


#: The keys of the `rules` table, in the order `/rules` renders them.
RULE_KEYS: tuple[str, ...] = tuple(RuleSet.model_fields)

#: Human titles of the groups, for the «Нормы и тарифы» tab.
RULE_GROUP_TITLES: dict[str, str] = {
    "staff": "Персонал",
    "service": "Сервировка и напитки",
    "logistics": "Логистика",
    "money": "Деньги и бюджет",
    "weight": "Граммовка",
    "selection": "Подбор",
    "shared_plates": "Блюда в стол",
    "catalog": "Каталог",
}
