# Доменная модель и схема БД

Все деньги и веса — `Decimal`. `float` в домене запрещён.

---

## 1. Brief — единственный вход планировщика

Заменяет разросшийся `Order` из v1. В `Brief` нет свободного текста, который влияет
на расчёт: всё структурировано на границе с LLM.

```python
class Brief(BaseModel):
    # обязательное
    guests: int
    formats: list[EventFormat]            # [buffet] или [buffet, banquet] — этапы
    budget_total: Decimal | None          # или budget_per_guest
    budget_per_guest: Decimal | None
    budget_min_total: Decimal | None      # нижняя граница диапазона

    # цели
    grams_per_guest: Decimal | None       # цель, не минимум

    # состав
    exclusions: list[MenuConstraint] = [] # жёсткий фильтр
    preferences: list[MenuConstraint] = []# ранжирование, может поднимать count
    fixed_quantities: dict[str, Decimal] = {}  # «Салат»: 25
    shared_plates: dict[str, bool] = {}   # pickles/meat/cheese/vegetables/fruit/bread/fish
    include_desserts: bool | None = None
    drink_requests: list[str] = []
    animation_item_id: int | None = None
    include_animation: bool = False

    # операционные
    needs_service: bool | None = None     # None = норма формата, False = явный отказ
    needs_cooks: bool | None = None
    needs_tableware: bool | None = None
    commission_percent: Decimal | None = None
    logistics_total: Decimal | None = None
    city: str                             # обязателен: тариф Москва/регион

    # воспроизводимость
    seed: int | None = None

class MenuConstraint(BaseModel):
    raw: str                              # исходная формулировка менеджера
    search_variants: list[str]            # 2–5 каталожных вариантов
    scope: Literal["dish", "group", "ingredient", "tag"]
    priority: Literal["normal", "more"] = "normal"
    minimum_positions: int | None = None
```

Реквизиты клиента (`client_name`, телефон, дата, адрес, площадка) в `Brief` **не входят**:
они не участвуют в расчёте и живут в `Deal` (раздел 4).

---

## 2. Каталог

```python
class MenuItem(BaseModel):
    id: int                     # стабильный ID из CSV
    name: str
    price: Decimal              # базовая, без комиссии
    output: Decimal             # выход единицы
    unit: Literal["гр", "мл", ""]
    events: list[EventFormat]   # разобранный список
    submenu1: str; submenu2: str; submenu3: str
    section: str                # Sign
    # производное, считается при импорте
    kind: ItemKind              # food|drink|staff|equipment|logistics|animation|service
    specific_price: Decimal | None   # price/output, только для unit='гр' и output>0
    is_hit: bool
    protein: Protein | None     # MEAT | FISH | VEGAN | None
    auto_selectable: bool       # стоп-лист + ручной тумблер из UI
    auto_block_reason: str | None
```

Правило `kind`: строки `Sign ∈ {Персонал, Логистика, Аренда оборудования, Аренда посуды,
Одноразовая посуда, Декор, Лёд, Доп. Услуги}` → служебные; `Sign ∈ {Безалкогольные
напитки, Алкогольные напитки}` → `drink`; `Sign = Анимация` или `Events = Анимация` →
`animation`; остальное — `food`.

**Только `kind=food` и `unit='гр'` участвуют в весе еды** (инвариант I6).

---

## 3. Слоты, шаблоны и правила

```python
class SlotSpec(BaseModel):
    key: str
    title: str
    kind: Literal["food", "drink", "shared", "service"]
    filters: SlotFilters        # events, sections, submenus, name_query, protein
    count: CountRange           # target/min/max числа видов
    weight_share: Decimal       # доля целевого веса; Σ по постоянным слотам веса = 1.0
    cost_share: Decimal | None  # None = наследует weight_share
    portion: PortionPolicy      # per_guest target/min/max, rounding
    required: bool
    optional_trigger: str | None  # «desserts», «garnish» — включается по брифу
    groups: list[str]             # для kind=shared: именованные группы блюд в стол
    note: str

class FormatTemplate(BaseModel):
    format: EventFormat
    slots: list[SlotSpec]
    default_grams_per_guest: Decimal
    note: str
```

**Вес несут два вида слотов, а не один.** Σ `weight_share` = 1,0 считается по слотам
`kind ∈ {food, shared}`, которые присутствуют всегда (`optional_trigger = None`):

- `shared` — это обычные строки каталога с граммовкой, и держать их вне весового бюджета
  значит получить те самые 435 г/гость блюд в стол поверх меню (01, раздел 4);
- `drink` и `service` веса не несут, и доля у них обязана быть нулевой (инвариант I6);
- опциональный слот хранит собственную долю и входит в общий расчёт пересчётом, когда
  бриф его поднимает. Иначе шаблон с десертами нельзя было бы сохранить ни разу.

Версия у шаблона не своя: `format_templates.version` — это общий номер версии правил.

Остальные правила — плоская версионируемая таблица `rules`, одна строка на группу:
`staff`, `service`, `logistics`, `money`, `weight`, `selection`, `shared_plates`,
`catalog`. Нормы персонала, тарифы сервировки и логистики, комиссия, границы допусков
(`weight_tolerance`, `budget_over`, `budget_min`, `slot_band`, `variation_pool`,
`variation_ratio`, `max_dish_price_share`, `price_spread_ratio`,
`minimum_menu_portion_ratio`, `max_reconcile_steps`, `min_dish_output`).

Пояснение к норме и её значение в v1 объявлены прямо в модели (`Field(description=…)`),
и страница `/rules` читает их оттуда: второй таблицы подписей, которую надо держать в
синхроне, не существует.

Любое изменение шаблона или правила создаёт новую версию. Смета хранит `rules_version`
и `catalog_version`, которыми была собрана, — иначе воспроизвести её через месяц нельзя.

**Счётчик версий один на обе таблицы.** Смета хранит ровно один `rules_version`, и
воспроизвести её через месяц надо вместе с составом, а не только с нормами. Обе таблицы
дописываются разреженно: сохранение пишет только изменившиеся строки, а чтение версии
`V` берёт по каждому ключу самую свежую строку с версией ≤ `V`. Поэтому `v0007` — полный
набор правил, даже если физически в нём одна строка. Сохранение, которое ничего не
поменяло, версию не создаёт — то же правило, что у импорта каталога.

---

## 4. Смета и сделка

```python
class EstimateLine(BaseModel):
    item_id: int | None         # None для полностью ручной строки
    slot_key: str | None        # какой слот породил строку (инвариант I9)
    section: str
    name: str
    output: Decimal
    unit: str
    quantity: Decimal
    unit_price: Decimal         # уже с комиссией
    kind: ItemKind
    origin: Literal["auto", "manual", "edited"]

class Estimate(BaseModel):
    id: str
    deal_id: str | None
    brief: Brief
    lines: list[EstimateLine]
    diagnostics: list[Diagnostic]
    trace_id: str
    catalog_version: str
    rules_version: str
    seed: int
    created_at: datetime
    status: Literal["draft", "approved", "rejected"]
```

`Deal` — контейнер вокруг сметы: клиент, контакты, дата и адрес мероприятия, площадка,
паспорт, договор, ссылка на диалог Telegram. Из расчёта не участвует ничем.

---

## 5. Схема БД (SQLite)

```sql
-- каталог
menu_items(id PK, name, price, output, unit, events_json, submenu1, submenu2,
           submenu3, section, kind, specific_price, is_hit, protein,
           auto_selectable, auto_block_code, auto_block_reason,
           manual_auto_selectable, on_request_json, catalog_version, updated_at)
catalog_versions(version PK, imported_at, source_hash, rows_total, rows_changed,
                 rows_added, rows_updated, rows_removed, note)

-- теги (переносится из v1)
tags(code PK, category, parent_code, title, sensitive, synonyms_json)
item_tags(item_id, tag_code, source, confidence, reviewed, PRIMARY KEY(item_id, tag_code))
tagging_runs(id PK, model, taxonomy_version, started_at, status, cost)
tagging_batches(run_id, item_ids_json, tokens_in, tokens_out, cost, error)

-- правила (общий счётчик версий на обе таблицы, дописываются разреженно)
format_templates(format, version, slots_json, default_grams, note, created_at,
                 PRIMARY KEY(format, version))
rules(key, version, value_json, created_at, PRIMARY KEY(key, version))
rules_versions(version PK, created_at, author, note)

-- сметы
estimates(id PK, brief_json, result_json, rules_version, created_at, updated_at)
estimate_revisions(id PK, estimate_id, result_json, reason, created_at)  -- undo, до 10

-- сделки и документы
deals(id PK, chat_id, client_name, client_name_genitive, phone, event_date,
      start_time, end_time, city, address, venue_json, status, created_at)
passports(deal_id PK, data_json, confirmed, created_at)
documents(id PK, deal_id, kind, path, created_at)   -- xlsx | kp_photo | kp_plain | contract

-- диалоги (переносится из v1)
dialogs(...), dialog_messages(...), dialog_files(...)
```

Версии и каталога, и правил помечены как `v0001` и упорядочиваются по номеру, а не по
времени: два сохранения в одну секунду — норма, а ничья по времени сделала бы «текущую
версию» недетерминированной. Правило живёт одно, в `db/schema.py` (`version_label`,
`version_seq`), и оба хранилища зовут его.

`auto_selectable` — эффективный флаг; `manual_auto_selectable` (NULL = «следовать
стоп-листу») хранит решение менеджера отдельно, чтобы переимпорт CSV и правка
`menu_exclusions.json` его не перетирали. `on_request_json` — группы стоп-листа,
которые не блокируют строку, а ждут запроса («гарнир», «вегетарианское»).
Все три считаются одной функцией `resolve_auto_state()`; копий этого правила быть
не должно. `price` и `output` — TEXT (точный `Decimal` на чтении), `specific_price` —
REAL: он нужен сортировке и диапазонному фильтру в SQL, а точное значение
пересчитывается из `price/output`.

Индексы, которые реально нужны подбору:
`menu_items(kind, section, specific_price)`, `menu_items(kind, submenu1)`,
`item_tags(tag_code)`, `estimates(deal_id, created_at)`.

---

## 6. Совместимость с v1

Общий каталог CSV, общие `data/menu_tags.json`, `menu_tag_overrides.json`,
`menu_exclusions.json`. БД **отдельная** (`runtime/v2.sqlite3`): сессии v1 хранят
сериализованный `Order`, который в v2 не существует. Миграция диалогов и сделок —
отдельная задача этапа 6 (см. 08-roadmap.md), не блокирует разработку.
