"""Controlled menu-tag taxonomy and SQLite-backed read model.

The taxonomy is deliberately separate from the source menu CSV: refreshing prices and
descriptions must not erase reviewed semantic metadata. This module owns the vocabulary,
the LLM tagging run and the coverage view of the admin UI; the planner reads the result
through `tag_profile.MenuTagIndex` and uses it to rank and to refuse (`SPEC.md` 12.0).

Tags are not the place for a rule the CSV already states: the groups the automatic
composition must not propose live in `menu_exclusions.py` and are matched by column.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field, model_validator

from catering_bot import text_match
from catering_bot.db import Database
from catering_bot.models import MenuItem

if TYPE_CHECKING:  # pragma: no cover - the planner must not pull in the LLM client
    from catering_bot.llm import OpenAICompatibleLLM

CODE_PATTERN = r"^[a-z][a-z0-9_]*$"

# Fallback location of the controlled vocabulary for callers without a `Settings`.
DEFAULT_TAXONOMY_PATH = Path(__file__).resolve().parents[1] / "data" / "menu_tags.json"

# Rows of the catalog that are not food a guest chooses by taste. Staff, delivery, rent
# and decor have no cuisine; drinks and animation stations are picked by their own rules
# and never ranked by tags. Paying an LLM to tag them would buy noise.
NON_FOOD_SECTIONS: tuple[str, ...] = (
    "Персонал", "Аренда оборудования", "Аренда посуды", "Логистика", "Лед",
    "Доп. Услуги", "Декор", "Одноразовая посуда", "Анимация",
    "Алкогольные напитки", "Безалкогольные напитки",
)
NON_FOOD_EVENTS: tuple[str, ...] = ("Дополнительные расходы", "Анимация")

# Tags a dish name has to earn. Two words of the menu collide with the vocabulary and
# every model tested falls for both: «каперсы» is read as caviar and «антипаста» as
# pasta. The rule is deliberately narrow — a tag listed here survives only when one of
# its stems is actually in the name — because it silently overrides the model.
NAME_REQUIRED_TAGS: dict[str, tuple[str, ...]] = {
    "caviar": ("икр",),
    "pasta": ("паст", "лапш", "макарон", "спагетт", "тальятелл", "равиол", "феттучин"),
}

# How many tags of one category one dish may receive. Asking for one flat list of 86
# codes is what made the first pilot answer with protein tags for a chocolate sauce.
TAG_AXIS_LIMITS: dict[str, tuple[int, int]] = {
    "cuisine": (1, 2),
    "protein": (1, 2),
    "ingredient": (0, 4),
    "character": (1, 3),
    "cooking": (0, 2),
}


class TagSeed(BaseModel):
    code: str = Field(pattern=CODE_PATTERN)
    name: str = Field(min_length=1)
    description: str = ""
    parent: str | None = Field(default=None, pattern=CODE_PATTERN)
    # Russian phrases a manager may actually type. They are the only bridge between free
    # text and this vocabulary, so they live next to the tag instead of in the planner.
    synonyms: list[str] = Field(default_factory=list)


class TagCategorySeed(BaseModel):
    code: str = Field(pattern=CODE_PATTERN)
    name: str = Field(min_length=1)
    description: str = ""
    sensitive: bool = False
    tags: list[TagSeed] = Field(min_length=1)


class MenuTagTaxonomy(BaseModel):
    version: int = Field(ge=1)
    categories: list[TagCategorySeed] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_codes_and_parents(self) -> MenuTagTaxonomy:
        category_codes = [category.code for category in self.categories]
        if len(category_codes) != len(set(category_codes)):
            raise ValueError("Коды категорий тегов должны быть уникальными")

        owners: dict[str, str] = {}
        parents: dict[str, str | None] = {}
        for category in self.categories:
            for tag in category.tags:
                if tag.code in owners:
                    raise ValueError(f"Код тега {tag.code!r} повторяется")
                owners[tag.code] = category.code
                parents[tag.code] = tag.parent

        for code, parent in parents.items():
            if parent is None:
                continue
            if parent not in owners:
                raise ValueError(f"У тега {code!r} неизвестный родитель {parent!r}")
            if owners[parent] != owners[code]:
                raise ValueError(f"Тег {code!r} и его родитель должны быть в одной категории")

        for start in parents:
            seen: set[str] = set()
            current: str | None = start
            while current is not None:
                if current in seen:
                    raise ValueError(f"Цикл в иерархии тегов около {start!r}")
                seen.add(current)
                current = parents[current]
        return self

    @classmethod
    def from_path(cls, path: Path | str) -> MenuTagTaxonomy:
        return cls.model_validate(json.loads(Path(path).read_text(encoding="utf-8")))


class TaggingDecision(BaseModel):
    item_id: int
    # Five axes with their own limits add up to at most thirteen codes; the cap only
    # guards against a model answering with the whole dictionary.
    tags: list[str] = Field(min_length=1, max_length=16)


class TaggingResponse(BaseModel):
    items: list[TaggingDecision]


class AxisTaggingDecision(BaseModel):
    """One dish answered axis by axis, which is how the model is actually asked."""

    item_id: int
    cuisine: list[str] = Field(default_factory=list)
    protein: list[str] = Field(default_factory=list)
    ingredient: list[str] = Field(default_factory=list)
    character: list[str] = Field(default_factory=list)
    cooking: list[str] = Field(default_factory=list)

    def flatten(self) -> TaggingDecision:
        codes = [
            *self.cuisine, *self.protein, *self.ingredient, *self.character, *self.cooking
        ]
        return TaggingDecision(item_id=self.item_id, tags=list(dict.fromkeys(codes))[:16])


class AxisTaggingResponse(BaseModel):
    items: list[AxisTaggingDecision]

    def flatten(self) -> TaggingResponse:
        return TaggingResponse(items=[decision.flatten() for decision in self.items])


@dataclass(frozen=True)
class TagSummary:
    code: str
    name: str
    description: str
    parent_code: str | None
    parent_name: str | None
    item_count: int
    reviewed_count: int


@dataclass(frozen=True)
class TagCategorySummary:
    code: str
    name: str
    description: str
    sensitive: bool
    tags: list[TagSummary] = field(default_factory=list)


@dataclass(frozen=True)
class TagOverview:
    total_items: int
    tagged_items: int
    association_count: int
    categories: list[TagCategorySummary]
    # Rows the planner never ranks by taste — staff, logistics, drinks, animation. They
    # are deliberately left unmarked, so coverage has to be read against food only.
    food_items: int = 0

    @property
    def coverage_percent(self) -> int:
        return round(100 * self.tagged_items / self.food_items) if self.food_items else 0


@dataclass(frozen=True)
class TaggingBatchResult:
    run_id: int
    batch_number: int
    decisions: list[TaggingDecision]
    prompt_tokens: int
    cached_tokens: int
    completion_tokens: int
    reasoning_tokens: int
    cost_rub: Decimal | None
    dropped_tags: tuple[str, ...] = ()
    corrected_tags: tuple[str, ...] = ()


class MenuTagCatalog:
    def __init__(self, database: Database):
        self.database = database

    def seed(self, path: Path | str) -> tuple[int, int]:
        """Idempotently insert or update the controlled taxonomy from JSON.

        Definitions missing from a later file are retained. Removing a live tag can orphan
        reviewed work, so retirement will be a separate explicit operation when needed.
        """
        taxonomy = MenuTagTaxonomy.from_path(path)
        with self.database.connect() as connection:
            for category_order, category in enumerate(taxonomy.categories):
                connection.execute(
                    """
                    INSERT INTO menu_tag_categories(
                        code, name, description, is_sensitive, sort_order, is_active
                    ) VALUES (?, ?, ?, ?, ?, 1)
                    ON CONFLICT(code) DO UPDATE SET
                        name = excluded.name,
                        description = excluded.description,
                        is_sensitive = excluded.is_sensitive,
                        sort_order = excluded.sort_order,
                        is_active = 1
                    """,
                    (
                        category.code,
                        category.name,
                        category.description,
                        int(category.sensitive),
                        category_order,
                    ),
                )

            category_ids = {
                row["code"]: row["id"]
                for row in connection.execute(
                    "SELECT id, code FROM menu_tag_categories"
                ).fetchall()
            }
            for category in taxonomy.categories:
                for tag_order, tag in enumerate(category.tags):
                    connection.execute(
                        """
                        INSERT INTO menu_tags(
                            category_id, code, name, description, sort_order, is_active
                        ) VALUES (?, ?, ?, ?, ?, 1)
                        ON CONFLICT(code) DO UPDATE SET
                            category_id = excluded.category_id,
                            name = excluded.name,
                            description = excluded.description,
                            sort_order = excluded.sort_order,
                            is_active = 1
                        """,
                        (
                            category_ids[category.code],
                            tag.code,
                            tag.name,
                            tag.description,
                            tag_order,
                        ),
                    )

            tag_ids = {
                row["code"]: row["id"]
                for row in connection.execute("SELECT id, code FROM menu_tags").fetchall()
            }
            for category in taxonomy.categories:
                for tag in category.tags:
                    connection.execute(
                        "UPDATE menu_tags SET parent_id = ? WHERE code = ?",
                        (tag_ids.get(tag.parent), tag.code),
                    )

        return len(taxonomy.categories), sum(
            len(category.tags) for category in taxonomy.categories
        )

    def apply_overrides(self, path: Path | str) -> int:
        """Apply curated item→tag links without spending an LLM call.

        These links are source-controlled business metadata. They are marked reviewed
        so a later machine tagging run cannot replace them as unreviewed guesses.
        """
        overrides = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(overrides, dict):
            raise ValueError("Файл ручных тегов меню должен содержать JSON-объект")
        with self.database.connect() as connection:
            tag_ids = {
                row["code"]: row["id"]
                for row in connection.execute("SELECT id, code FROM menu_tags").fetchall()
            }
            applied = 0
            for raw_item_id, codes in overrides.items():
                item_id = int(raw_item_id)
                if connection.execute(
                    "SELECT 1 FROM menu_items WHERE id = ?", (item_id,)
                ).fetchone() is None:
                    raise ValueError(f"Ручные теги ссылаются на отсутствующее блюдо {item_id}")
                for code in codes:
                    if code not in tag_ids:
                        raise ValueError(f"Неизвестный тег {code!r} для блюда {item_id}")
                    connection.execute(
                        """
                        INSERT INTO menu_item_tags(
                            menu_item_id, tag_id, source, confidence, reviewed
                        ) VALUES (?, ?, 'manual:catalog', 1.0, 1)
                        ON CONFLICT(menu_item_id, tag_id) DO UPDATE SET
                            source = excluded.source,
                            confidence = excluded.confidence,
                            reviewed = excluded.reviewed,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (item_id, tag_ids[code]),
                    )
                    applied += 1
        return applied

    def overview(self) -> TagOverview:
        food_where, food_params = self._food_scope(None)
        with self.database.connect() as connection:
            total_items = connection.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
            food_items = connection.execute(
                f"SELECT COUNT(*) FROM menu_items m WHERE {food_where}", food_params
            ).fetchone()[0]
            tagged_items = connection.execute(
                "SELECT COUNT(DISTINCT menu_item_id) FROM menu_item_tags"
            ).fetchone()[0]
            association_count = connection.execute(
                "SELECT COUNT(*) FROM menu_item_tags"
            ).fetchone()[0]
            rows = connection.execute(
                """
                SELECT c.code AS category_code, c.name AS category_name,
                       c.description AS category_description,
                       c.is_sensitive, t.code, t.name, t.description,
                       parent.code AS parent_code, parent.name AS parent_name,
                       COUNT(link.menu_item_id) AS item_count,
                       COALESCE(SUM(link.reviewed), 0) AS reviewed_count
                FROM menu_tag_categories c
                JOIN menu_tags t ON t.category_id = c.id AND t.is_active = 1
                LEFT JOIN menu_tags parent ON parent.id = t.parent_id
                LEFT JOIN menu_item_tags link ON link.tag_id = t.id
                WHERE c.is_active = 1
                GROUP BY c.id, t.id
                ORDER BY c.sort_order, c.name, t.sort_order, t.name
                """
            ).fetchall()

        categories: list[TagCategorySummary] = []
        by_code: dict[str, TagCategorySummary] = {}
        for row in rows:
            category = by_code.get(row["category_code"])
            if category is None:
                category = TagCategorySummary(
                    code=row["category_code"],
                    name=row["category_name"],
                    description=row["category_description"],
                    sensitive=bool(row["is_sensitive"]),
                )
                categories.append(category)
                by_code[category.code] = category
            category.tags.append(TagSummary(
                code=row["code"],
                name=row["name"],
                description=row["description"],
                parent_code=row["parent_code"],
                parent_name=row["parent_name"],
                item_count=row["item_count"],
                reviewed_count=row["reviewed_count"],
            ))
        return TagOverview(
            total_items, tagged_items, association_count, categories, food_items
        )

    @staticmethod
    def _food_scope(event: str | None) -> tuple[str, list[object]]:
        sections = ", ".join("?" * len(NON_FOOD_SECTIONS))
        events = ", ".join("?" * len(NON_FOOD_EVENTS))
        where = f"m.section NOT IN ({sections}) AND m.event NOT IN ({events})"
        params: list[object] = [*NON_FOOD_SECTIONS, *NON_FOOD_EVENTS]
        if event:
            where += " AND casefold(m.event) LIKE ?"
            params.append(f"%{event.casefold()}%")
        return where, params

    def pending_count(self, *, event: str | None = None) -> tuple[int, int]:
        """Food rows still without tags, and how many rows the scope leaves out."""
        where, params = self._food_scope(event)
        with self.database.connect() as connection:
            pending = connection.execute(
                f"""
                SELECT COUNT(*) FROM menu_items m WHERE {where}
                AND NOT EXISTS (
                    SELECT 1 FROM menu_item_tags link WHERE link.menu_item_id = m.id
                )
                """,
                params,
            ).fetchone()[0]
            total = connection.execute("SELECT COUNT(*) FROM menu_items").fetchone()[0]
            food_where, food_params = self._food_scope(None)
            in_scope = connection.execute(
                f"SELECT COUNT(*) FROM menu_items m WHERE {food_where}", food_params
            ).fetchone()[0]
        return pending, total - in_scope

    def forget_unreviewed(self, *, event: str | None = None) -> int:
        """Drop machine tags nobody has reviewed, so a better pass can replace them.

        Reviewed links are never touched: they are the manager's work, not the model's.
        """
        where, params = self._food_scope(event)
        with self.database.connect() as connection:
            cursor = connection.execute(
                f"""
                DELETE FROM menu_item_tags WHERE reviewed = 0 AND menu_item_id IN (
                    SELECT m.id FROM menu_items m WHERE {where}
                )
                """,
                params,
            )
        return cursor.rowcount

    def untagged_items(self, *, event: str | None, limit: int) -> list[MenuItem]:
        scope, params = self._food_scope(event)
        where = (
            "NOT EXISTS (SELECT 1 FROM menu_item_tags link WHERE link.menu_item_id = m.id)"
            f" AND {scope}"
        )
        params.append(limit)
        with self.database.connect() as connection:
            rows = connection.execute(
                f"SELECT m.* FROM menu_items m WHERE {where} ORDER BY m.id LIMIT ?", params
            ).fetchall()
        return [MenuItem(
            id=row["id"], name=row["name"], price=Decimal(row["price"]),
            output=Decimal(row["output"]), unit=row["unit"], event=row["event"],
            submenu1=row["submenu1"], submenu2=row["submenu2"], submenu3=row["submenu3"],
            section=row["section"],
        ) for row in rows]


class MenuTagger:
    """One controlled LLM pass over a small batch of menu positions."""

    MODEL_RATES_RUB_PER_1K = {
        "aliceai-llm": (Decimal("0.50"), Decimal("0.50"), Decimal("1.20")),
        "aliceai-llm-flash": (Decimal("0.10"), Decimal("0.025"), Decimal("0.20")),
        "qwen3.6-35b-a3b": (Decimal("0.20"), Decimal("0.05"), Decimal("0.30")),
    }

    def __init__(self, database: Database, llm: OpenAICompatibleLLM, taxonomy_path: Path | str):
        self.database = database
        self.llm = llm
        self.taxonomy = MenuTagTaxonomy.from_path(taxonomy_path)

    @property
    def allowed_tags(self) -> dict[str, str]:
        return {
            tag.code: tag.name
            for category in self.taxonomy.categories
            if not category.sensitive
            for tag in category.tags
        }

    @property
    def axes(self) -> dict[str, dict[str, str]]:
        """The vocabulary split by category, in the order the model is asked about it.

        Sensitive categories are absent by construction: diet and allergens may only be
        entered from a technological card, never guessed from a dish name.
        """
        return {
            category.code: {tag.code: tag.name for tag in category.tags}
            for category in self.taxonomy.categories
            if not category.sensitive and category.code in TAG_AXIS_LIMITS
        }

    def start_run(self, *, event: str | None, batch_size: int, planned_items: int) -> int:
        with self.database.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO menu_tagging_runs(
                    model, taxonomy_version, event_filter, batch_size, planned_items, status
                ) VALUES (?, ?, ?, ?, ?, 'running')
                """,
                (self.llm.model, self.taxonomy.version, event or "", batch_size, planned_items),
            )
        return int(cursor.lastrowid)

    @staticmethod
    def _item_text(item: MenuItem) -> str:
        return (
            f"{item.id} | {item.name} | format={item.event} | section={item.section} | "
            f"submenu={item.submenu1} / {item.submenu2} / {item.submenu3}"
        )

    def _response_schema(self, items: list[MenuItem]) -> dict[str, object]:
        """One property per axis, each with its own closed enum and its own limits.

        A single list of every code let the model answer «шоколадный соус: белок,
        морепродукты»: it filled the quota from the whole dictionary. Asked separately,
        it answers «какой здесь белок» and can answer «никакого».
        """
        axes = self.axes
        properties: dict[str, object] = {
            "item_id": {"type": "integer", "enum": [item.id for item in items]},
        }
        for code, tags in axes.items():
            minimum, maximum = TAG_AXIS_LIMITS[code]
            properties[code] = {
                "type": "array",
                "minItems": minimum,
                "maxItems": maximum,
                "items": {"type": "string", "enum": sorted(tags)},
            }
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["items"],
            "properties": {
                "items": {
                    "type": "array",
                    "minItems": len(items),
                    "maxItems": len(items),
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["item_id", *axes],
                        "properties": properties,
                    },
                },
            },
        }

    AXIS_INSTRUCTIONS: dict[str, str] = {
        "cuisine": (
            "cuisine — направление кухни по узнаваемому блюду: блины, икра, соленья и "
            "холодец — russian; брускетта, паста, ризотто, песто — italian; тартар, "
            "профитроли, киш — french; хумус, фалафель — middle_eastern; том-ям — thai; "
            "суши и роллы — japanese; хачапури и сациви — georgian. Оливковое масло, "
            "феta, овощи и морепродукты в южном прочтении — mediterranean, а если страна "
            "очевидна, ставь её вторым тегом. international — только когда направление "
            "действительно не читается."
        ),
        "protein": (
            "protein — только доминирующий животный белок из названия. Если белка нет "
            "(десерт, овощи, соус, выпечка), ставь no_animal_protein. Не угадывай."
        ),
        "ingredient": (
            "ingredient — до четырёх ингредиентов, прямо названных в блюде. Пусто, если "
            "название их не называет. caviar — только рыбная икра, не каперсы и не "
            "икра овощная."
        ),
        "character": "character — как блюдо воспринимается гостем: лёгкое, сытное, острое.",
        "cooking": "cooking — способ приготовления, если он назван или очевиден.",
    }

    def _messages(self, items: list[MenuItem]) -> list[dict[str, str]]:
        axes = self.axes
        vocabulary = "\n".join(
            f"{code}: " + ", ".join(f"{tag}={name}" for tag, name in tags.items())
            for code, tags in axes.items()
        )
        rules = "\n".join(self.AXIS_INSTRUCTIONS[code] for code in axes)
        return [
            {
                "role": "system",
                "content": (
                    "Ты размечаешь блюда ресторанного кейтеринга по закрытому словарю. "
                    "Верни только JSON по схеме. Для каждого блюда заполни каждую ось "
                    "отдельно и только теми кодами, которые подтверждаются названием и "
                    "рубриками блюда. Состав не выдумывай, объяснений не давай, "
                    "диетические свойства и аллергены не указывай.\n"
                    f"{rules}\n"
                    "Коды — только значения enum соответствующей оси.\n"
                    f"Словарь по осям:\n{vocabulary}"
                ),
            },
            {
                "role": "user",
                "content": "Блюда:\n" + "\n".join(self._item_text(item) for item in items),
            },
        ]

    def _validate(self, response: TaggingResponse, expected_ids: set[int]) -> list[TaggingDecision]:
        actual_ids = [decision.item_id for decision in response.items]
        if len(actual_ids) != len(set(actual_ids)) or set(actual_ids) != expected_ids:
            raise ValueError("Модель вернула не тот набор item_id")
        unknown = {
            tag for decision in response.items for tag in decision.tags if tag not in self.allowed_tags
        }
        if unknown:
            raise ValueError(f"Модель вернула неизвестные теги: {', '.join(sorted(unknown))}")
        return response.items

    def _drop_unknown_tags(self, response: TaggingResponse) -> tuple[TaggingResponse, tuple[str, ...]]:
        """Keep a valid partial decision; never invent a replacement for an unknown tag."""
        dropped = tuple(sorted({
            tag for decision in response.items for tag in decision.tags if tag not in self.allowed_tags
        }))
        if not dropped:
            return response, ()
        cleaned = TaggingResponse(items=[
            TaggingDecision(
                item_id=decision.item_id,
                tags=list(dict.fromkeys(tag for tag in decision.tags if tag in self.allowed_tags)),
            )
            for decision in response.items
        ])
        return cleaned, dropped

    def _correct_by_name(
        self, response: TaggingResponse, items: list[MenuItem]
    ) -> tuple[TaggingResponse, tuple[str, ...]]:
        """Drop the few tags a dish name provably does not support.

        Every model tested tags «Вителло Тоннато с каперсами» with caviar. The word is
        simply close enough, and no amount of prompting has moved it, so the collision is
        resolved deterministically here instead of being reviewed by hand 900 times.
        """
        names = {item.id: text_match.normalize(item.name) for item in items}
        corrected: set[str] = set()
        cleaned: list[TaggingDecision] = []
        for decision in response.items:
            name = names.get(decision.item_id, "")
            kept = []
            for tag in decision.tags:
                stems = NAME_REQUIRED_TAGS.get(tag)
                if stems and not any(stem in name for stem in stems):
                    corrected.add(tag)
                    continue
                kept.append(tag)
            cleaned.append(TaggingDecision(item_id=decision.item_id, tags=kept or decision.tags))
        return TaggingResponse(items=cleaned), tuple(sorted(corrected))

    def _cost(self, *, prompt: int, cached: int, completion: int) -> Decimal:
        input_rate, cached_rate, output_rate = self._rates()
        amount = (
            Decimal(max(prompt - cached, 0)) * input_rate
            + Decimal(cached) * cached_rate
            + Decimal(completion) * output_rate
        ) / Decimal("1000")
        return amount.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

    def _rates(self) -> tuple[Decimal, Decimal, Decimal]:
        model = self.llm.model.casefold()
        for marker, rates in self.MODEL_RATES_RUB_PER_1K.items():
            if marker in model:
                return rates
        raise ValueError(
            f"Нет тарифа для модели {self.llm.model!r}; задайте его явно перед разметкой"
        )

    async def tag_batch(
        self, *, run_id: int, batch_number: int, items: list[MenuItem]
    ) -> TaggingBatchResult:
        from catering_bot.llm import _extract_json

        if not items:
            raise ValueError("Пустой батч разметки")
        item_ids = [item.id for item in items]
        with self.database.connect() as connection:
            batch = connection.execute(
                """
                INSERT INTO menu_tagging_batches(run_id, batch_number, item_ids, status)
                VALUES (?, ?, ?, 'running')
                """,
                (run_id, batch_number, json.dumps(item_ids)),
            )
        batch_id = int(batch.lastrowid)
        response: Any | None = None
        prompt_tokens = cached_tokens = completion_tokens = reasoning_tokens = 0
        cost: Decimal | None = None
        try:
            response = await self.llm.client.chat.completions.create(
                model=self.llm.model,
                messages=self._messages(items),
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "menu_tag_assignments",
                        "strict": True,
                        "schema": self._response_schema(items),
                    },
                },
                temperature=0,
                reasoning_effort="none",
                max_tokens=2600,
            )
            usage = response.usage
            prompt_tokens = usage.prompt_tokens if usage else 0
            completion_tokens = usage.completion_tokens if usage else 0
            cached_tokens = (
                usage.prompt_tokens_details.cached_tokens
                if usage and usage.prompt_tokens_details and usage.prompt_tokens_details.cached_tokens
                else 0
            )
            reasoning_tokens = (
                usage.completion_tokens_details.reasoning_tokens
                if usage and usage.completion_tokens_details
                and usage.completion_tokens_details.reasoning_tokens
                else 0
            )
            cost = self._cost(
                prompt=prompt_tokens, cached=cached_tokens, completion=completion_tokens
            )
            parsed = AxisTaggingResponse.model_validate(_extract_json(
                response.choices[0].message.content or "{}"
            )).flatten()
            cleaned, dropped_tags = self._drop_unknown_tags(parsed)
            cleaned, corrected_tags = self._correct_by_name(cleaned, items)
            decisions = self._validate(cleaned, set(item_ids))
            with self.database.connect() as connection:
                tag_ids = {
                    row["code"]: row["id"]
                    for row in connection.execute("SELECT id, code FROM menu_tags").fetchall()
                }
                connection.executemany(
                    """
                    INSERT INTO menu_item_tags(menu_item_id, tag_id, source, confidence, reviewed)
                    VALUES (?, ?, ?, 1.0, 0)
                    ON CONFLICT(menu_item_id, tag_id) DO UPDATE SET
                        source = excluded.source,
                        confidence = excluded.confidence,
                        reviewed = excluded.reviewed,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    [
                        (decision.item_id, tag_ids[tag], f"llm:run:{run_id}:batch:{batch_number}")
                        for decision in decisions for tag in dict.fromkeys(decision.tags)
                    ],
                )
                connection.execute(
                    """
                    UPDATE menu_tagging_batches
                    SET response_id = ?, prompt_tokens = ?, cached_tokens = ?,
                        completion_tokens = ?, reasoning_tokens = ?, cost_rub = ?,
                        status = 'complete', error = ?, finished_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        response.id, prompt_tokens, cached_tokens, completion_tokens,
                        reasoning_tokens, str(cost),
                        "; ".join(filter(None, (
                            f"Отброшены неизвестные теги: {', '.join(dropped_tags)}"
                            if dropped_tags else "",
                            f"Сняты не подтверждённые названием теги: {', '.join(corrected_tags)}"
                            if corrected_tags else "",
                        ))),
                        batch_id,
                    ),
                )
            return TaggingBatchResult(
                run_id, batch_number, decisions, prompt_tokens, cached_tokens,
                completion_tokens, reasoning_tokens, cost, dropped_tags, corrected_tags,
            )
        except Exception as error:
            with self.database.connect() as connection:
                connection.execute(
                    """
                    UPDATE menu_tagging_batches
                    SET response_id = ?, prompt_tokens = ?, cached_tokens = ?,
                        completion_tokens = ?, reasoning_tokens = ?, cost_rub = ?,
                        status = 'failed', error = ?, finished_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                    """,
                    (
                        response.id if response else None, prompt_tokens, cached_tokens,
                        completion_tokens, reasoning_tokens, str(cost) if cost is not None else None,
                        str(error), batch_id,
                    ),
                )
            raise

    def finish_run(self, run_id: int, *, status: str = "complete") -> None:
        """Close the run. The caller decides: one failed batch of forty is not a failure."""
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE menu_tagging_runs SET status = ?, finished_at = CURRENT_TIMESTAMP "
                "WHERE id = ?",
                (status, run_id),
            )
