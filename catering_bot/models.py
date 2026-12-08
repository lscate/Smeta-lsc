from __future__ import annotations

from datetime import date, time
from decimal import Decimal
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class EventFormat(StrEnum):
    DELIVERY = "доставка"
    BUFFET = "фуршет"
    BANQUET = "банкет"
    COFFEE_BREAK = "кофе-брейк"


class OrderStatus(StrEnum):
    COLLECTING = "collecting"
    READY_FOR_MENU = "ready_for_menu"
    MENU_PROPOSED = "menu_proposed"
    EDIT_PENDING = "edit_pending"
    MENU_APPROVED = "menu_approved"
    AWAITING_PASSPORT = "awaiting_passport"
    PASSPORT_REVIEW = "passport_review"
    CONTRACT_READY = "contract_ready"


SharedPlate = Literal["pickles", "meat", "cheese", "vegetables", "fruit", "bread", "fish"]


MenuEditAction = Literal[
    "replace", "add", "remove", "increase", "decrease", "set_quantity", "cancel", "undo"
]


class MenuEditRequest(BaseModel):
    action: MenuEditAction
    source: str | None = None
    target: str | None = None
    quantity: Decimal | None = Field(default=None, gt=0)
    source_item_id: int | None = None
    target_item_id: int | None = None
    section_hint: str | None = None
    search_variants: list[str] = Field(default_factory=list)


class MenuConstraint(BaseModel):
    """One manager-stated preference or prohibition, with catalog-facing variants."""

    text: str
    search_variants: list[str] = Field(default_factory=list)
    priority: Literal["prefer", "more"] = "prefer"
    minimum_positions: int | None = Field(default=None, gt=0)


class PendingMenuEdit(BaseModel):
    request: MenuEditRequest
    stage: Literal["source", "target", "quantity", "manual"]
    source_candidates: list[int] = Field(default_factory=list)
    target_candidates: list[int] = Field(default_factory=list)
    selected_source_id: int | None = None
    queued: list[MenuEditRequest] = Field(default_factory=list)
    # Initial station selection is provisional until the chosen station is known; the
    # final estimate must be rebuilt with its cost reserved before food is selected.
    budget_station_before_menu: bool = False


class DishWish(BaseModel):
    """A dish explicitly requested in the dialog and its current catalog matches."""

    text: str
    source_message: str | None = None
    search_variants: list[str] = Field(default_factory=list)
    candidate_item_ids: list[int] = Field(default_factory=list)
    match_status: Literal["exact", "substitute", "not_found"] = "not_found"
    format_eligible: bool = False


class Order(BaseModel):
    chat_id: int
    manager_name: str | None = None
    client_name: str | None = None
    client_name_genitive: str | None = None
    client_phone: str | None = None
    guest_count: int | None = Field(default=None, gt=0, le=100_000)
    event_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    event_format: EventFormat | None = None
    additional_formats: list[EventFormat] = Field(default_factory=list)
    venue_city: str | None = None
    venue_address: str | None = None
    budget_total: Decimal | None = Field(default=None, gt=0)
    # When a manager says «200–250 тысяч», the upper number remains the hard budget
    # and this field carries the promised lower bound for the proposal.
    budget_min_total: Decimal | None = Field(default=None, gt=0)
    budget_per_person: Decimal | None = Field(default=None, gt=0)
    min_food_grams_per_person: Decimal | None = Field(default=None, gt=0)
    # None means the application setting; zero explicitly removes the distributed
    # commission for this estimate.
    commission_percent: Decimal | None = Field(default=None, ge=0, le=100)
    # A manager-set base price for the whole delivery/logistics line.  It replaces the
    # calculated two-way tariff and is then treated like every other price for commission.
    logistics_total: Decimal | None = Field(default=None, ge=0)
    preferences: str | None = None
    alcohol: str | None = None
    needs_service: bool | None = None
    needs_cooks: bool | None = None
    needs_furniture: bool | None = None
    needs_tableware: bool | None = None
    extra_equipment: str | None = None
    venue_details: str | None = None
    occasion: str | None = None
    include_animation: bool = False
    # A manager-selected station is stable across menu rebuilds; None keeps the
    # ordinary automatic animation selection for generic animation requests.
    animation_item_id: int | None = None
    include_desserts: bool | None = None
    include_drinks: bool | None = None
    # Concrete beverage requests (for example «кофе-станция», «чай», «лимонад»).
    # A generic affirmative flag without a named item intentionally adds nothing.
    drink_requests: list[str] = Field(default_factory=list)
    # Empty keeps the format's standard composition.  A non-empty list limits the
    # automatic composition to these catalog sections.
    menu_sections: list[str] = Field(default_factory=list)
    # Exact portions requested for a menu category or subgroup (e.g. «Салат»: 25,
    # «Брускетты»: 25). Keys are canonical Russian labels; values are deterministic.
    section_quantities: dict[str, Decimal] = Field(default_factory=dict)
    menu_exclusions: list[MenuConstraint] = Field(default_factory=list)
    menu_preferences: list[MenuConstraint] = Field(default_factory=list)
    shared_plates: dict[SharedPlate, bool] = Field(default_factory=dict)
    status: OrderStatus = OrderStatus.COLLECTING

    @property
    def all_formats(self) -> list[EventFormat]:
        """Every stage of one event, primary first.

        A wedding is regularly a welcome buffet followed by a banquet: one order, one
        venue, one budget and one crew, but two menus. Rather than a dedicated combined
        branch, the planner runs the ordinary per-format rules once per stage and adds
        the operational lines a single time.
        """
        if not self.event_format:
            return []
        stages = [self.event_format]
        stages.extend(fmt for fmt in self.additional_formats if fmt not in stages)
        return stages

    @property
    def format_label(self) -> str:
        return " + ".join(fmt.value for fmt in self.all_formats) or "—"

    @property
    def effective_budget(self) -> Decimal | None:
        if self.budget_total:
            return self.budget_total
        if self.budget_per_person and self.guest_count:
            return self.budget_per_person * self.guest_count
        return None

    @property
    def target_budget(self) -> Decimal | None:
        """The amount the proposal should reach before the small allowed overrun.

        A range uses its lower bound as the commitment; one stated budget is both target
        and ceiling.  A malformed old session with an inverted range is kept safe by
        clamping the target to the upper bound.
        """
        maximum = self.effective_budget
        if maximum is None:
            return None
        return min(self.budget_min_total or maximum, maximum)

    @property
    def missing_required_fields(self) -> list[str]:
        labels = {
            "client_name": "имя клиента",
            "client_phone": "телефон",
            "guest_count": "количество гостей",
            "event_date": "дата",
            "start_time": "время начала",
            "end_time": "время окончания",
            "event_format": "формат мероприятия",
            "venue_city": "город",
            "venue_address": "место/адрес",
        }
        missing = [label for field, label in labels.items() if getattr(self, field) is None]
        if self.effective_budget is None:
            missing.append("бюджет — общий или на человека")
        return missing

    @property
    def missing_estimate_fields(self) -> list[str]:
        """Only facts without which deterministic menu calculation is impossible."""
        labels = {"guest_count": "количество гостей", "event_format": "формат мероприятия"}
        missing = [label for field, label in labels.items() if getattr(self, field) is None]
        if self.effective_budget is None:
            missing.append("бюджет — общий или на человека")
        return missing

    @property
    def card_client_name(self) -> str:
        """Name for «Гастрономическая карта для …», with a local fallback."""
        if self.client_name_genitive:
            return self.client_name_genitive
        name = (self.client_name or "заказчика").strip()
        if name == "заказчика":
            return name
        last = name.split()[-1]
        if last.endswith("ия"):
            inflected = last[:-1] + "и"
        elif last.endswith(("а", "я")):
            inflected = last[:-1] + ("ы" if last.endswith("а") else "и")
        elif last.endswith(("й", "ь")):
            inflected = last[:-1] + "я"
        elif last[-1:].lower() not in "аеёиоуыэюя":
            inflected = last + "а"
        else:
            inflected = last
        return " ".join([*name.split()[:-1], inflected])

    def refresh_status(self) -> None:
        if self.status == OrderStatus.COLLECTING and not self.missing_estimate_fields:
            self.status = OrderStatus.READY_FOR_MENU


class OrderUpdate(BaseModel):
    manager_name: str | None = None
    client_name: str | None = None
    client_name_genitive: str | None = Field(
        default=None,
        description="Имя/ФИО клиента в родительном падеже для заголовка «для …».",
    )
    client_phone: str | None = None
    guest_count: int | None = Field(default=None, gt=0)
    event_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    event_format: EventFormat | None = None
    additional_formats: list[EventFormat] | None = Field(
        default=None,
        description="Дополнительные этапы одного мероприятия, если форматов несколько. "
        "Например, welcome-фуршет перед банкетом: event_format=банкет, "
        "additional_formats=[фуршет]. Не заполнять, если формат один.",
    )
    venue_city: str | None = None
    venue_address: str | None = None
    budget_total: Decimal | None = Field(default=None, gt=0)
    budget_min_total: Decimal | None = Field(
        default=None,
        gt=0,
        description="Нижняя граница общего бюджета при диапазоне; budget_total — верхняя.",
    )
    budget_per_person: Decimal | None = Field(default=None, gt=0)
    min_food_grams_per_person: Decimal | None = Field(
        default=None,
        gt=0,
        description="Явно запрошенный минимальный выход еды в граммах на одного гостя. "
        "Не путать с весом одной позиции.",
    )
    commission_percent: Decimal | None = Field(
        default=None,
        ge=0,
        le=100,
        description="Комиссия в процентах для этого расчёта; 0 — убрать комиссию.",
    )
    logistics_total: Decimal | None = Field(
        default=None,
        ge=0,
        description="Согласованная базовая стоимость всей логистики; заменяет тариф доставки.",
    )
    preferences: str | None = None
    alcohol: str | None = None
    needs_service: bool | None = None
    needs_cooks: bool | None = Field(
        default=None,
        description="Нужны ли повара дополнительно. Для фуршета и кофе-брейка true "
        "только при явной просьбе менеджера; обслуживание само по себе поваров не добавляет.",
    )
    needs_furniture: bool | None = None
    needs_tableware: bool | None = None
    extra_equipment: str | None = None
    venue_details: str | None = None
    occasion: str | None = None
    include_animation: bool | None = None
    include_desserts: bool | None = None
    include_drinks: bool | None = Field(
        default=None,
        description="Нужны ли безалкогольные напитки (лимонад, морс, вода). "
        "true только при явной просьбе клиента или менеджера, false при явном отказе.",
    )
    drink_requests: list[str] | None = Field(
        default=None,
        description="Явно запрошенные напитки или барные позиции из каталога. "
        "Например: кофе-станция, чай, лимонад. Не подставлять лимонад вместо чая или кофе.",
    )
    menu_sections: list[str] | None = Field(
        default=None,
        description="Явно запрошенные категории меню. Например: Холодные закуски, Салат, "
        "Горячие закуски, Горячие блюда. Если клиент сказал «только холодные закуски», "
        "верни только эту категорию.",
    )
    section_quantities: dict[str, Decimal] | None = Field(
        default=None,
        description="Точное количество каждой позиции в названной категории. Ключи: "
        "Холодные закуски, Салат, Горячие блюда, Гарниры, Брускетты. "
        "Например, «салаты по 25 шт» → {«Салат»: 25}.",
    )
    menu_exclusions: list[MenuConstraint] | None = Field(
        default=None,
        description="Явные запреты меню. Для каждого запрета сохрани исходный текст и 2–5 "
        "каталожных поисковых вариантов; запрет важнее автоматического подбора.",
    )
    menu_preferences: list[MenuConstraint] | None = Field(
        default=None,
        description="Явные пожелания к составу/приоритетам меню с поисковыми вариантами. "
        "priority=more, если менеджер просит больше таких позиций; при явно названном "
        "числе видов укажи minimum_positions.",
    )
    shared_plates: dict[SharedPlate, bool] | None = Field(
        default=None,
        description="Изменения блюд в стол: false — убрать, true — вернуть. "
        "pickles соленья, meat мясная нарезка, cheese сырная, vegetables овощная, "
        "fruit фруктовая тарелка, bread хлебная корзина, fish рыбная тарелка.",
    )
    menu_actions: list[MenuEditRequest] | None = Field(
        default=None,
        description="Команды редактирования уже составленного меню. Не считать цены и количества.",
    )

    @model_validator(mode="before")
    @classmethod
    def _drop_empty_collection_entries(cls, data: Any) -> Any:
        """A `null` inside a collection means «не назвал», not «сломай весь разбор».

        The provider answers `{"section_quantities": {"Брускетты": null}}` when the
        client mentioned a category without a number. Validating that as a whole threw
        the entire order away — guests, format, budget and exclusions included — and the
        manager saw «не удалось разобрать сообщение» for a perfectly good message.
        """
        if not isinstance(data, dict):
            return data
        cleaned = dict(data)
        for key, value in data.items():
            if isinstance(value, dict):
                cleaned[key] = {
                    name: item for name, item in value.items() if item is not None
                } or None
            elif isinstance(value, list):
                cleaned[key] = [item for item in value if item is not None] or None
        return cleaned

    def apply_to(self, order: Order) -> Order:
        # Keep nested Pydantic values as models: `model_dump()` turns constraints into
        # dictionaries and assignment is intentionally not validation-on-assignment for
        # the persisted Order model.
        for key in type(self).model_fields:
            value = getattr(self, key)
            if value is None:
                continue
            if key == "menu_actions":
                continue
            if key == "shared_plates":
                order.shared_plates.update(value)
                continue
            if key == "section_quantities":
                order.section_quantities.update(value)
                continue
            setattr(order, key, value)
        if self.include_animation is False:
            order.animation_item_id = None
        order.refresh_status()
        return order


class MenuItem(BaseModel):
    id: int
    name: str
    price: Decimal
    output: Decimal = Decimal("0")
    unit: str = ""
    event: str = ""
    submenu1: str = ""
    submenu2: str = ""
    submenu3: str = ""
    section: str = ""

    @property
    def is_hit(self) -> bool:
        """The catalog marks its best sellers with «Хит» in the third submenu column."""
        return "хит" in self.submenu3.casefold()

    @property
    def protein(self) -> str:
        """Normalized protein family from the second submenu column.

        The column is hand-written: «Мясо», «мясо» and «Мясо\\» all occur.
        """
        return self.submenu2.casefold().replace("\\", "").replace("ё", "е").strip()


class EstimateLine(BaseModel):
    item_id: int | None = None
    section: str
    name: str
    output: Decimal = Decimal("0")
    quantity: Decimal = Decimal("1")
    unit_price: Decimal
    unit: str = ""
    kind: str = "menu"

    @property
    def total(self) -> Decimal:
        return (self.quantity * self.unit_price).quantize(Decimal("0.01"))


class Estimate(BaseModel):
    order: Order
    lines: list[EstimateLine]
    warnings: list[str] = Field(default_factory=list)
    commission_percent: Decimal = Decimal("0")

    @property
    def total(self) -> Decimal:
        return sum((line.total for line in self.lines), Decimal("0"))

    @property
    def per_person(self) -> Decimal:
        return self.total / max(self.order.guest_count or 1, 1)

    def subtotal(self, kind: str) -> Decimal:
        return sum((line.total for line in self.lines if line.kind == kind), Decimal("0"))


class PassportData(BaseModel):
    last_name: str
    first_name: str
    patronymic: str | None = None
    series: str
    number: str
    issued_by: str
    issue_date: date
    department_code: str
    birth_date: date
    birth_place: str
    registration_address: str | None = None

    @model_validator(mode="after")
    def normalize_numbers(self) -> PassportData:
        self.series = "".join(ch for ch in self.series if ch.isdigit())
        self.number = "".join(ch for ch in self.number if ch.isdigit())
        return self

    @property
    def full_name(self) -> str:
        return " ".join(filter(None, (self.last_name, self.first_name, self.patronymic)))

    @property
    def initials(self) -> str:
        names = "".join(f"{part[0]}." for part in (self.first_name, self.patronymic) if part)
        return f"{self.last_name} {names}"


class StoredSession(BaseModel):
    order: Order
    estimate: Estimate | None = None
    passport: PassportData | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)
    dialog_id: str | None = None
    pending_menu_edit: PendingMenuEdit | None = None
    # Initial dish requests can arrive before required order details. Keep them in the
    # SQLite session until the order is complete and the editor can resolve them.
    pending_menu_actions: list[MenuEditRequest] = Field(default_factory=list)
    # Keep every explicit dish request for the lifetime of this dialog, even after
    # menu actions have been applied or the order is rebuilt.
    dish_wishes: list[DishWish] = Field(default_factory=list)
    estimate_history: list[Estimate] = Field(default_factory=list)
