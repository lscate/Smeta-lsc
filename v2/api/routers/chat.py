"""Free-form estimate chat. The model proposes commands; a client confirms them."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from openai import AsyncOpenAI
from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import Engine

from v2.api.deps import get_engine, get_settings
from v2.api.routers.estimates import _not_found
from v2.config import Settings
from v2.core import text_match
from v2.core.catalog.models import ItemKind
from v2.core.catalog.repository import CatalogFilter, list_items
from v2.core.estimate import repository
from v2.core.estimate.models import OPS_STAFF
from v2.core.formats import FORMAT_TITLES, EventFormat
from v2.core.planning.edits import DEAL_FIELDS, role_by_name, set_deal
from v2.core.rules.models import RuleSet
from v2.core.rules.repository import load_rules

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/estimates", tags=["estimate-chat"])
EngineDep = Annotated[Engine, Depends(get_engine)]
SettingsDep = Annotated[Settings, Depends(get_settings)]


class ChatMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    history: list[ChatMessage] = Field(default_factory=list, max_length=20)


class ProposedEdit(BaseModel):
    action: Literal["add", "update", "replace", "delete", "set_guests", "set_staff", "set_address",
                    "set_deal"]
    line_id: int | None = None
    item_id: int | None = None
    slot_key: str | None = None
    stage: str | None = None
    section: str | None = None
    name: str | None = None
    output: str | None = None
    unit: str | None = None
    quantity: str | None = None
    base_price: str | None = None
    unit_price: str | None = None
    guests: int | None = None
    role: Literal["waiter", "cook"] | None = None
    address: str | None = None
    city: str | None = None
    deal: dict[str, str] | None = None


ACTIONS = {"add", "update", "replace", "delete", "set_guests", "set_staff", "set_address",
           "set_deal"}
_ROLES = {"waiter": "waiter", "официант": "waiter", "официанты": "waiter",
          "cook": "cook", "повар": "cook", "повара": "cook"}


class ChatIntentOperation(BaseModel):
    #: Free string: an unknown action becomes a question to the manager, not a 502.
    action: str
    target_line_id: int | None = None
    dish_name: str | None = None
    search_variants: list[str] = Field(default_factory=list)
    manual: bool = False
    quantity: Decimal | None = None
    #: Relative changes are resolved here, not by the model: «ещё 10», «вдвое больше».
    quantity_delta: Decimal | None = None
    quantity_factor: Decimal | None = None
    output: Decimal | None = None
    unit: str | None = None
    base_price: Decimal | None = None
    unit_price: Decimal | None = None
    guests: int | None = None
    guests_delta: int | None = None
    role: str | None = None
    address: str | None = None
    city: str | None = None
    # set_deal: flat fields, or nested under `deal` as the model sometimes answers
    deal: dict[str, str | None] | None = None
    client_name: str | None = None
    client_name_genitive: str | None = None
    client_phone: str | None = None
    event_date: str | None = None
    start_time: str | None = None
    end_time: str | None = None
    manager_name: str | None = None


class ChatIntent(BaseModel):
    reply: str = ""
    operations: list[ChatIntentOperation] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _repair(cls, data: Any) -> Any:
        """The model sometimes flattens operations into [".set_guests", {"guests": 80}]
        or names the action `operation`/`type`; bring those back to one object each."""
        if not isinstance(data, dict):
            return data
        raw = data.get("operations") or []
        if isinstance(raw, dict):
            raw = [raw]
        operations: list[dict[str, Any]] = []
        pending: str | None = None
        for item in raw if isinstance(raw, list) else []:
            if isinstance(item, str):
                pending = item
                continue
            if not isinstance(item, dict):
                continue
            item = dict(item)
            for alias in ("operation", "type", "op", "command"):
                if "action" not in item and alias in item:
                    item["action"] = item.pop(alias)
            if "action" not in item and pending:
                item["action"] = pending
            pending = None
            if isinstance(item.get("action"), str):
                item["action"] = item["action"].strip().lstrip(".").strip().casefold()
            operations.append(item)
        return {**data, "operations": operations}


def _number_text(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _changed(current: Decimal, operation: ChatIntentOperation) -> Decimal | None:
    """Absolute quantity from an absolute, relative or multiplied request."""
    if operation.quantity is not None:
        return operation.quantity
    if operation.quantity_delta is None and operation.quantity_factor is None:
        return None
    value = current
    if operation.quantity_factor is not None:
        value *= operation.quantity_factor
    if operation.quantity_delta is not None:
        value += operation.quantity_delta
    if current == current.to_integral_value():
        value = value.to_integral_value(ROUND_HALF_UP)
    return max(value, Decimal(0))


_SYSTEM = (
    "Ты разбираешь команды менеджера кейтеринга по уже собранной смете. Учитывай историю "
    "диалога, строки сметы (lines, у каждой id), гостей, адрес и персонал (staff). "
    "Верни JSON {reply, operations}. reply — одна короткая фраза, что будет сделано. "
    "Одна операция — одно изменение; если менеджер просит сразу несколько изменений "
    "(«канапе по 30, а брускетты убрать», «все салаты по 20»), верни операцию на каждую "
    "затронутую строку. Действия:\n"
    "• add — добавить блюдо: dish_name и 2–5 коротких search_variants для поиска по каталогу "
    "(синонимы, формы слов, категория, ингредиенты); среди вариантов обязательно 1–2 "
    "однословных: главный ингредиент или вид блюда («говядина», «тарталетка»). Если "
    "менеджер просит расплывчато («что-нибудь с говядиной»), не придумывай название: "
    "dish_name — как сказано, варианты — ключевые слова. quantity — только если число "
    "названо явно, иначе не указывай (система поставит его сама). manual=true "
    "только если менеджер явно говорит, что блюда нет в меню/каталоге, или просит своё "
    "произвольное блюдо; тогда dish_name, output (выход, число), unit (гр/шт/мл), quantity, "
    "base_price — только названные значения. Пример: «Оливье в яйце, 50 г, 50 шт, 250 ₽» → "
    "dish_name=Оливье в яйце, output=50, unit=гр, quantity=50, base_price=250.\n"
    "• replace — заменить строку target_line_id на блюдо dish_name (+search_variants).\n"
    "• delete — удалить строку target_line_id (любую, в том числе ручную позицию).\n"
    "• update — изменить строку target_line_id: quantity (новое количество), либо "
    "quantity_delta («ещё 10» → 10, «на 5 меньше» → -5), либо quantity_factor («вдвое "
    "больше» → 2, «в полтора раза меньше» → 0.6667); output, unit, base_price, unit_price — "
    "только названные. Не пересчитывай числа сам.\n"
    "• set_guests — число гостей: guests (новое) или guests_delta. Меню сохраняется, "
    "количества пересчитает система.\n"
    "• set_staff — персонал: role=waiter (официанты) или cook (повара); quantity — новое "
    "число (0 — убрать), либо quantity_delta. Для официантов и поваров всегда используй "
    "set_staff, а не update.\n"
    "• set_address — адрес мероприятия: address полностью как сказано и city — город или "
    "населённый пункт из адреса.\n"
    "• set_deal — клиент и время мероприятия, только названные поля: client_name (как "
    "сказано), client_name_genitive (то же в родительном падеже: «для Анны Ивановой»), "
    "client_phone, event_date (YYYY-MM-DD; сегодня дано в today, год не назван — ближайшая "
    "будущая дата), start_time и end_time (HH:MM), manager_name.\n"
    "Если действие или строка неясны, верни operations=[] и задай уточняющий вопрос в reply.\n"
    "Формат строго такой, каждая операция — отдельный объект с полем action:\n"
    '{"reply": "Ставлю 80 гостей и 5 официантов, убираю брускетту.", "operations": ['
    '{"action": "set_guests", "guests": 80}, {"action": "set_staff", "role": "waiter", '
    '"quantity": 5}, {"action": "delete", "target_line_id": 3}, {"action": "update", '
    '"target_line_id": 0, "quantity_delta": 10}, {"action": "add", "dish_name": "Цезарь с '
    'креветками", "search_variants": ["цезарь креветки", "салат цезарь"], "quantity": 20}]}'
)


def _context_json(estimate: dict[str, Any], staff: dict[str, dict[str, Any]]) -> str:
    result = estimate["result"]
    titles = {slot["key"]: slot["title"] for slot in result.get("slots", [])}
    lines = [
        {"id": line["id"], "name": line["name"],
         "category": titles.get(line["slot_key"]) or line.get("section"),
         "quantity": line["quantity"], "output": line["output"], "unit": line["unit"],
         "price": line["unit_price"], "reserve": line.get("is_reserve", False)}
        for line in result.get("lines", [])
    ]
    return json.dumps({
        "today": date.today().isoformat(),
        "deal": result.get("deal") or {},
        "guests": result.get("guests") or estimate["brief"].get("guests"),
        "formats": estimate["brief"].get("formats", []),
        "city": (result.get("brief") or estimate["brief"]).get("city"),
        "address": result.get("address"),
        "staff": {role: str(value["quantity"]) for role, value in staff.items()},
        "lines": lines,
    }, ensure_ascii=False)


@router.post("/{estimate_id}/chat")
async def chat(estimate_id: int, payload: ChatIn, engine: EngineDep,
               settings: SettingsDep) -> dict[str, Any]:
    estimate = repository.get(engine, estimate_id)
    if estimate is None:
        raise _not_found(estimate_id)
    if not settings.effective_llm_api_key:
        raise HTTPException(503, detail={"code": "LLM_NOT_CONFIGURED",
                                         "message": "Для диалога задайте LLM_API_KEY или YANDEX_API_KEY"})

    rules = load_rules(engine, estimate.get("rules_version") or None)
    staff = _staff(estimate["result"].get("lines", []), rules)
    client = AsyncOpenAI(api_key=settings.effective_llm_api_key,
                         base_url=settings.llm_base_url,
                         default_headers={"x-folder-id": settings.yandex_folder_id}
                         if settings.yandex_folder_id and "yandex" in settings.llm_base_url
                         else None,
                         timeout=settings.llm_timeout_seconds)
    messages = [
        {"role": "system", "content": _SYSTEM},
        *[message.model_dump() for message in payload.history],
        {"role": "user", "content": f"Смета:\n{_context_json(estimate, staff)}\n\n"
                                       f"Последнее сообщение:\n{payload.message}"},
    ]
    try:
        response = await client.chat.completions.create(
            model=settings.model_id, messages=messages,
            response_format={"type": "json_object"}, temperature=0,
        )
        intent = ChatIntent.model_validate(json.loads(response.choices[0].message.content or "{}"))
    except (json.JSONDecodeError, ValidationError, ValueError) as error:
        raise HTTPException(502, detail={"code": "CHAT_BAD_RESPONSE",
                                         "message": f"Не удалось разобрать ответ диалога: {error}"}) from None
    except Exception as error:
        raise HTTPException(502, detail={"code": "CHAT_PROVIDER_ERROR",
                                         "message": f"Ошибка диалога: {error}"}) from None

    edits: list[dict[str, Any]] = []
    problems: list[str] = []
    for operation in intent.operations:
        try:
            edit = _resolve(operation, estimate, staff, engine)
        except _Unresolved as problem:
            problems.append(str(problem))
            continue
        edits.append(edit)
    picks = [edit for edit in edits if "_pick" in edit]
    if picks:
        try:
            choices = await _pick_items(client, settings, payload.message,
                                        [edit["_pick"] for edit in picks])
        except Exception as error:
            raise HTTPException(502, detail={"code": "CHAT_PROVIDER_ERROR",
                                             "message": f"Ошибка выбора блюда: {error}"}) from None
        for index, edit in enumerate(picks):
            pick = edit.pop("_pick")
            if choices.get(index) is None:
                near = "; ".join(candidate["name"] for candidate in pick["candidates"][:3])
                problems.append(f"В каталоге нет «{pick['dish']}». Похожие: {near}. Уточните "
                                "название или скажите «добавь вне меню» с выходом и ценой.")
                edit["_drop"] = True
            else:
                edit["item_id"] = choices[index]
    edits = [ProposedEdit.model_validate(edit).model_dump(exclude_none=True)
             for edit in edits if not edit.get("_drop")]
    reply = " ".join(part for part in (intent.reply if edits or not problems else "", *problems) if part)
    return {"reply": reply, "edits": edits, "problems": problems}


class _Unresolved(ValueError):
    """One operation that cannot be turned into a command; the others still can."""


def _staff(lines: list[dict[str, Any]], rules: RuleSet) -> dict[str, dict[str, Any]]:
    staff: dict[str, dict[str, Any]] = {}
    for line in lines:
        if line.get("slot_key") == OPS_STAFF and line.get("kind") == ItemKind.STAFF.value:
            role = role_by_name(line.get("name", ""), rules)
            if role and role not in staff:
                staff[role] = {"line_id": line["id"], "quantity": Decimal(str(line["quantity"]))}
    return staff


def _resolve(operation: ChatIntentOperation, estimate: dict[str, Any],
             staff: dict[str, dict[str, Any]], engine: Engine) -> dict[str, Any]:
    lines = {line["id"]: line for line in estimate["result"].get("lines", [])}
    action = operation.action
    if action not in ACTIONS:
        raise _Unresolved(f"Не понял действие «{action}». Переформулируйте, пожалуйста.")
    if action == "set_guests":
        current = int(estimate["result"].get("guests") or estimate["brief"].get("guests") or 0)
        guests = operation.guests if operation.guests is not None else (
            current + operation.guests_delta if operation.guests_delta is not None else None)
        if not guests or guests <= 0:
            raise _Unresolved("Уточните, сколько будет гостей.")
        return {"action": action, "guests": guests}
    if action == "set_deal":
        fields = {key: getattr(operation, key) for key in DEAL_FIELDS
                  if getattr(operation, key) is not None}
        if operation.deal:
            fields.update({key: value for key, value in operation.deal.items()
                           if key in DEAL_FIELDS and value is not None})
        try:
            set_deal({}, fields)
        except ValueError:
            raise _Unresolved("Не понял дату или время. Скажите, например: «25 октября с 18:00 до 23:00».") from None
        if not fields:
            raise _Unresolved("Уточните данные клиента или мероприятия.")
        return {"action": action, "deal": fields}
    if action == "set_address":
        if not (operation.address or operation.city):
            raise _Unresolved("Уточните адрес мероприятия.")
        return {"action": action, "address": operation.address or operation.city,
                "city": operation.city}

    target = lines.get(operation.target_line_id) if operation.target_line_id is not None else None
    role = _ROLES.get((operation.role or "").strip().casefold())
    if action == "update" and target is not None and role is None:
        # Waiters and cooks go through set_staff so that staff meals follow them.
        role = next((name for name, value in staff.items()
                     if value["line_id"] == target["id"]), None)
        if role is not None:
            action = "set_staff"
    if action == "set_staff":
        if role is None:
            raise _Unresolved("Уточните, кого из персонала изменить: официантов или поваров.")
        current = staff.get(role, {}).get("quantity", Decimal(0))
        quantity = _changed(current, operation)
        if quantity is None:
            raise _Unresolved("Уточните, сколько нужно персонала.")
        return {"action": action, "role": role, "quantity": _number_text(quantity.to_integral_value())}

    if action in {"delete", "update", "replace"} and target is None:
        raise _Unresolved("Не удалось однозначно определить строку сметы. Уточните её название.")
    if action == "delete":
        return {"action": action, "line_id": target["id"]}
    if action == "update":
        quantity = _changed(Decimal(str(target["quantity"])), operation)
        if quantity is not None and quantity <= 0:
            return {"action": "delete", "line_id": target["id"]}
        edit: dict[str, Any] = {"action": action, "line_id": target["id"]}
        if quantity is not None:
            edit["quantity"] = _number_text(quantity)
        for field in ("output", "unit", "base_price", "unit_price"):
            value = getattr(operation, field)
            if value is not None:
                edit[field] = value if field == "unit" else _number_text(value)
        if len(edit) == 2:
            raise _Unresolved(f"Уточните, что изменить у позиции «{target['name']}».")
        return edit

    # add / replace
    if not operation.dish_name:
        raise _Unresolved("Уточните, какое блюдо добавить или на что заменить.")
    edit = {"action": action}
    if target is not None and action == "replace":
        edit["line_id"] = target["id"]
    if operation.manual:
        edit["name"] = operation.dish_name
        for field in ("quantity", "output", "unit", "base_price"):
            value = getattr(operation, field)
            if value is not None:
                edit[field] = value if field == "unit" else _number_text(value)
        if action == "add" and operation.quantity is None:
            edit["quantity"] = _default_quantity(estimate)
        return edit
    events = [FORMAT_TITLES[EventFormat(value)] for value in estimate["brief"].get("formats", [])]
    candidates = _candidates(engine, operation, events)
    if not candidates:
        raise _Unresolved(f"Не нашёл «{operation.dish_name}» в каталоге. Уточните название "
                          "или скажите «добавь вне меню» с выходом и ценой.")
    # Which row is meant is decided by the model in `_pick_items`, not by word overlap.
    edit["_pick"] = {"dish": operation.dish_name, "candidates": candidates}
    if operation.quantity is not None:
        edit["quantity"] = _number_text(operation.quantity)
    elif action == "add":
        edit["quantity"] = _default_quantity(estimate)
    return edit


def _default_quantity(estimate: dict[str, Any]) -> str:
    """Количество не названо — блюдо добавляется по числу гостей (решение менеджера
    2026-09-24), а не одной штукой."""
    return str(int(estimate["result"].get("guests") or estimate["brief"].get("guests") or 1))


def _candidates(engine: Engine, operation: ChatIntentOperation,
                events: list[str]) -> list[dict[str, Any]]:
    """Catalog rows found by the model's own search variants: first this estimate's
    formats, then the rest of the catalog (a dish from another format's menu is allowed).
    The text score only orders and trims the list; it chooses nothing. A row found by
    several variants outranks one found by a single broad word («салат»)."""
    found: dict[int, tuple[bool, float, Any]] = {}
    for scope in (events, []):
        for variant in [operation.dish_name or "", *operation.search_variants[:5]]:
            terms = text_match.search_terms(variant)
            if not terms:
                continue
            page = list_items(engine, CatalogFilter(q=variant, events=scope, kind=ItemKind.FOOD),
                              page=1, per_page=50, sort="id", order="asc")
            for item in page.items:
                searchable = " ".join((item.name, item.section, item.submenu1, item.submenu2, item.submenu3))
                relevance = text_match.score(searchable, terms)
                previous = found.get(item.id)
                if previous is None:
                    found[item.id] = (bool(scope), relevance, item)
                elif scope or not previous[0]:
                    # The second pass (whole catalog) repeats the rows of the first.
                    found[item.id] = (previous[0], previous[1] + relevance, item)
    ranked = sorted(found.values(), key=lambda value: (not value[0], -value[1], value[2].id))
    return [{"item_id": item.id, "name": item.name, "section": item.section,
             "output": f"{item.output} {item.unit}", "in_estimate_formats": in_menu}
            for in_menu, _, item in ranked[:PICK_LIMIT]]


PICK_LIMIT = 15
_PICK_SYSTEM = (
    "Менеджер кейтеринга просит добавить или заменить блюдо dish. Выбери "
    "из кандидатов каталога ту позицию, которая действительно соответствует запрошенному "
    "блюду по смыслу (вид блюда и ключевые ингредиенты должны совпадать). Позиции из меню "
    "форматов этой сметы (in_estimate_formats=true) предпочтительнее при равном смысле. "
    "Если подходящей позиции нет — item_id=null, не подбирай похожее по одному слову. "
    "Если просьба расплывчатая («что-нибудь с говядиной»), подходит любая позиция с этим "
    "ингредиентом; выбери наиболее уместную для этой сметы. "
    'Верни JSON {"item_id": <id или null>}.'
)


async def _pick_items(client: AsyncOpenAI, settings: Settings, message: str,
                      picks: list[dict[str, Any]]) -> dict[int, int | None]:
    """One model call per dish, in parallel: a single question is answered reliably,
    several in one request got their numbers mixed up."""
    answers = await asyncio.gather(*(_pick_one(client, settings, message, pick) for pick in picks))
    return dict(enumerate(answers))


async def _pick_one(client: AsyncOpenAI, settings: Settings, message: str,
                    pick: dict[str, Any]) -> int | None:
    response = await client.chat.completions.create(
        model=settings.model_id, temperature=0, response_format={"type": "json_object"},
        messages=[{"role": "system", "content": _PICK_SYSTEM},
                  {"role": "user", "content": f"Сообщение менеджера: {message}\n\n"
                   + json.dumps({"dish": pick["dish"], "candidates": pick["candidates"]},
                                ensure_ascii=False)}],
    )
    content = response.choices[0].message.content or "{}"
    logger.info("Catalog pick for %s: %s", pick["dish"], content)
    data = json.loads(content)
    value = data.get("item_id") if isinstance(data, dict) else None
    allowed = {candidate["item_id"] for candidate in pick["candidates"]}
    try:
        return int(value) if value is not None and int(value) in allowed else None
    except (TypeError, ValueError):
        return None
