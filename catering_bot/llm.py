from __future__ import annotations

import base64
import json
import logging
import re
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx
from openai import AsyncOpenAI
from pydantic import ValidationError

from catering_bot.config import Settings
from catering_bot.models import Estimate, Order, OrderUpdate, PassportData

logger = logging.getLogger(__name__)


class LLMError(RuntimeError):
    pass


def validate_order_update(payload: Any) -> OrderUpdate:
    """Parse an extraction, dropping the fields that cannot be used.

    One unusable field may not discard the rest of the message. A provider that answers
    `{"section_quantities": {"Брускетты": null}}` still told us the guests, the format,
    the budget and the exclusions, and the manager gets a calculation instead of
    «не удалось разобрать сообщение».
    """
    try:
        return OrderUpdate.model_validate(payload)
    except ValidationError as error:
        if not isinstance(payload, dict):
            raise
        broken = {
            str(item["loc"][0]) for item in error.errors()
            if item.get("loc") and str(item["loc"][0]) in OrderUpdate.model_fields
        }
        remaining = {key: value for key, value in payload.items() if key not in broken}
        if not broken or not remaining:
            raise
        logger.warning(
            "Order update fields dropped as unusable: %s", ", ".join(sorted(broken))
        )
        return OrderUpdate.model_validate(remaining)


PASSPORT_FIELD_LABELS = {
    "last_name": "фамилия",
    "first_name": "имя",
    "series": "серия паспорта",
    "number": "номер паспорта",
    "issued_by": "кем выдан паспорт",
    "issue_date": "дата выдачи",
    "department_code": "код подразделения",
    "birth_date": "дата рождения",
    "birth_place": "место рождения",
}


def passport_missing_fields(error: ValidationError) -> list[str]:
    """Return user-facing labels for invalid or omitted mandatory passport fields."""
    fields = {
        str(item["loc"][0])
        for item in error.errors()
        if item.get("loc") and str(item["loc"][0]) in PASSPORT_FIELD_LABELS
    }
    return [label for field, label in PASSPORT_FIELD_LABELS.items() if field in fields]


def _normalize_passport_value(field: str, value: Any) -> Any:
    if not isinstance(value, str):
        return value
    value = " ".join(value.strip().split())
    if field in {"issue_date", "birth_date"}:
        match = re.fullmatch(r"(\d{1,2})[./-](\d{1,2})[./-](\d{4})", value)
        if match:
            day, month, year = match.groups()
            return f"{year}-{int(month):02d}-{int(day):02d}"
    if field in {"series", "number"}:
        return "".join(char for char in value if char.isdigit())
    if field == "department_code":
        digits = "".join(char for char in value if char.isdigit())
        return f"{digits[:3]}-{digits[3:]}" if len(digits) == 6 else value
    return value


def normalize_passport_data(value: dict[str, Any]) -> dict[str, Any]:
    """Translate common Russian keys and normalize dates/numbers before validation."""
    aliases = {
        "фамилия": "last_name", "имя": "first_name", "отчество": "patronymic",
        "серия": "series", "номер": "number", "кем выдан": "issued_by",
        "кем_выдан": "issued_by", "орган выдачи": "issued_by",
        "дата выдачи": "issue_date", "дата_выдачи": "issue_date",
        "код подразделения": "department_code", "код_подразделения": "department_code",
        "дата рождения": "birth_date", "дата_рождения": "birth_date",
        "место рождения": "birth_place", "место_рождения": "birth_place",
        "адрес регистрации": "registration_address", "адрес_регистрации": "registration_address",
    }
    normalized: dict[str, Any] = {}
    for key, raw in value.items():
        field = aliases.get(str(key).strip().casefold(), key)
        if field in PassportData.model_fields:
            normalized[field] = _normalize_passport_value(field, raw)
    return normalized


def normalize_passport_text(text: str) -> str:
    """Make pasted text readable to the LLM without inferring any passport fields."""
    return "\n".join(" ".join(line.split()) for line in text.replace("\u00a0", " ").splitlines()).strip()


def _extract_json(content: str) -> dict[str, Any]:
    text = content.strip()
    if text.startswith("```"):
        text = text.removeprefix("```json").removeprefix("```")
        text = text.removesuffix("```").strip()
    try:
        value = json.loads(text)
    except json.JSONDecodeError as error:
        raise LLMError("Модель вернула некорректный JSON") from error
    if not isinstance(value, dict):
        raise LLMError("Модель вернула JSON не в виде объекта")
    return value


class OpenAICompatibleLLM:
    """Provider boundary for Yandex or another OpenAI-compatible endpoint."""

    def __init__(self, settings: Settings):
        if not settings.effective_llm_api_key:
            raise LLMError("Не задан LLM_API_KEY или YANDEX_API_KEY")
        headers = {}
        if settings.yandex_folder_id and "yandex" in settings.llm_base_url:
            headers["x-folder-id"] = settings.yandex_folder_id
        self.client = AsyncOpenAI(
            api_key=settings.effective_llm_api_key,
            base_url=settings.llm_base_url,
            default_headers=headers,
            # The SDK default is 600 s, which in a chat means a silent ten-minute wait.
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=10.0),
            max_retries=2,
        )
        self.model = settings.model_id

    async def extract_order_update(
        self, text: str, current: Order, system_prompt: str,
        current_estimate: Estimate | None = None,
        trace: Callable[[dict[str, Any]], None] | None = None,
    ) -> OrderUpdate:
        schema = OrderUpdate.model_json_schema()
        current_menu = "\n".join(
            f"item_id={line.item_id}: {line.name}; количество={line.quantity:g}; раздел={line.section}"
            for line in (current_estimate.lines if current_estimate else [])
            if line.item_id and line.kind in {"menu", "drink"}
        )
        messages = [
            {
                "role": "system",
                "content": (
                    system_prompt
                    + "\n\nИзвлекай только явно сообщённые клиентом данные. Не выдумывай. "
                    "Верни только JSON. Даты — YYYY-MM-DD, время — HH:MM, суммы — числа. "
                    "Отказы и возврат блюд в стол передавай в shared_plates только для "
                    "упомянутых групп. Десерты только по запросу: include_desserts=true; "
                    "при отказе false. Фруктовая тарелка не десерт. Плов в казане — "
                    "анимация: при запросе include_animation=true, при отказе false. "
                    "В preferences сохраняй актуальные предыдущие пожелания и ограничения. "
                    "Напитки по умолчанию не включаются. При явной просьбе перечисли точные "
                    "позиции в drink_requests (например, кофе-станция, чай, лимонад), а не "
                    "подменяй чай или кофе лимонадом. include_drinks=true без названия ставь "
                    "только при действительно неопределённой просьбе о напитках. "
                    "Если менеджер назвал только категории меню, верни их в menu_sections; "
                    "«только холодные закуски» означает ровно [«Холодные закуски»]. "
                    "Явные количества по категориям («салаты по 25 шт», «брускетты по 25 шт») "
                    "всегда сохраняй в section_quantities с каноническим ключом; не теряй их "
                    "в preferences или menu_actions. "
                    "Каждая отдельная группа меню — отдельный объект menu_preferences или "
                    "menu_exclusions: не объединяй канапе с шашлычками, брускетты с канапе "
                    "или несколько отказов. search_variants каждого объекта должны относиться "
                    "только к этой группе; не дублируй одну группу отдельным объектом. "
                    "Комиссию извлекай в commission_percent; «убрать комиссию» — 0. "
                    "Согласованную сумму логистики извлекай в logistics_total. Для диапазона "
                    "общего бюджета нижнюю границу верни в budget_min_total, верхнюю — в budget_total. "
                    "Каждое конкретно названное клиентом блюдо передавай отдельным действием "
                    "menu_actions с action=add, даже пока обязательные данные заказа не собраны "
                    "и меню ещё не построено; не своди список названий к общему preferences. "
                    "Изменения уже составленного меню также передавай в menu_actions: replace, add, "
                    "remove, increase, decrease, set_quantity, cancel или undo. Если строка "
                    "однозначна по текущему меню, укажи source_item_id. Фразы «что-нибудь "
                    "другое» сохраняй как target буквально: варианты выберет приложение. "
                    "section_hint=\"Блюда в стол\" указывай только если прямо сказано «в стол», "
                    "«на общий стол» или «в общую тарелку». Фразы «блюда на 30 человек» и "
                    "просто список блюд этого не означают. "
                    "Для каждого явно названного блюда в add/target сохрани исходное название, "
                    "а в search_variants перечисли 2–5 кратких поисковых формулировок-синонимов "
                    "и близких названий из той же категории (например, «пирог» → «мини-пирожок», "
                    "«люля-кебаб» → «шашлычок на шпажке»). Не добавляй новые пожелания, ингредиенты "
                    "или мясо, которых не было в сообщении. Приложение само проверит варианты "
                    "по каталогу и формату; не утверждай совпадение и не выбирай позицию за человека. "
                    "Для совместимости допустим menu_replacements, но предпочитай menu_actions. "
                    f"Сегодня: {date.today().isoformat()}. JSON Schema: "
                    + json.dumps(schema, ensure_ascii=False)
                ),
            },
            {
                "role": "user",
                "content": (
                    "Текущие данные заказа:\n"
                    + current.model_dump_json(exclude={"chat_id"})
                    + "\n\nТекущее выбранное меню (не полный каталог):\n"
                    + (current_menu or "ещё не составлено")
                    + "\n\nНовое сообщение:\n"
                    + text
                ),
            },
        ]
        try:
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
            )
            content = response.choices[0].message.content or "{}"
            if trace:
                trace({"operation": "order_update", "model": self.model,
                       "request": messages, "raw_response": content})
            return validate_order_update(_extract_json(content))
        except ValidationError as error:
            raise LLMError(f"Модель вернула данные неверного формата: {error}") from error
        except LLMError:
            raise
        except Exception as error:
            raise LLMError(f"Ошибка обращения к языковой модели: {error}") from error

    async def extract_passport(
        self, image_bytes: bytes, mime_type: str,
        trace: Callable[[dict[str, Any]], None] | None = None,
    ) -> PassportData:
        encoded = base64.b64encode(image_bytes).decode("ascii")
        schema = PassportData.model_json_schema()
        image_content = {
            "type": "image_url",
            "image_url": {"url": f"data:{mime_type};base64,{encoded}"},
        }
        try:
            messages = [
                {
                    "role": "system",
                    "content": (
                        "Извлеки поля паспорта РФ. Не додумывай неразборчивые значения. "
                        "Верни только JSON по схеме: " + json.dumps(schema, ensure_ascii=False)
                    ),
                },
                {"role": "user", "content": [{"type": "text", "text": "Распознай этот документ."}, image_content]},
            ]
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
            )
            content = response.choices[0].message.content or "{}"
            if trace:
                trace({"operation": "passport_image", "model": self.model,
                       "request": self._safe_image_request(messages), "raw_response": content})
            try:
                return PassportData.model_validate(_extract_json(content))
            except (ValidationError, LLMError):
                # Some Yandex multimodal models return an empty object for a long JSON Schema,
                # while reliably handling the compact Russian shape used by the original OCR.
                retry = await self.client.chat.completions.create(
                    model=self.model,
                    messages=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": (
                                        "Извлеки поля паспорта РФ с изображения. Верни строго "
                                        "JSON без пояснений: "
                                        '{"фамилия":"","имя":"","отчество":"",'
                                        '"серия":"","номер":"","кем_выдан":"",'
                                        '"дата_выдачи":"YYYY-MM-DD",'
                                        '"код_подразделения":"","дата_рождения":"YYYY-MM-DD",'
                                        '"место_рождения":"","адрес_регистрации":null}. '
                                        "Если адрес регистрации отсутствует на странице, оставь null."
                                    ),
                                },
                                image_content,
                            ],
                        }
                    ],
                    temperature=0,
                )
                raw = _extract_json(retry.choices[0].message.content or "{}")
                translated = {
                    "last_name": raw.get("фамилия") or raw.get("last_name"),
                    "first_name": raw.get("имя") or raw.get("first_name"),
                    "patronymic": raw.get("отчество") or raw.get("patronymic"),
                    "series": raw.get("серия") or raw.get("series"),
                    "number": raw.get("номер") or raw.get("number"),
                    "issued_by": raw.get("кем_выдан") or raw.get("issued_by"),
                    "issue_date": raw.get("дата_выдачи") or raw.get("issue_date"),
                    "department_code": raw.get("код_подразделения")
                    or raw.get("department_code"),
                    "birth_date": raw.get("дата_рождения") or raw.get("birth_date"),
                    "birth_place": raw.get("место_рождения") or raw.get("birth_place"),
                    "registration_address": raw.get("адрес_регистрации")
                    or raw.get("registration_address"),
                }
                return PassportData.model_validate(translated)
        except ValidationError as error:
            raise LLMError(f"Паспорт распознан не полностью: {error}") from error
        except LLMError:
            raise
        except Exception as error:
            raise LLMError(f"Ошибка распознавания паспорта: {error}") from error

    @staticmethod
    def _safe_image_request(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Archive the prompt, not a duplicate base64 passport image; the file is adjacent."""
        safe = json.loads(json.dumps(messages))
        for message in safe:
            if isinstance(message.get("content"), list):
                for part in message["content"]:
                    if part.get("type") == "image_url":
                        part["image_url"]["url"] = "<см. исходный файл в received/>"
        return safe

    async def extract_passport_text(
        self, text: str, trace: Callable[[dict[str, Any]], None] | None = None
    ) -> PassportData:
        schema = PassportData.model_json_schema()
        normalized_text = normalize_passport_text(text)
        try:
            messages = [
                {
                    "role": "system",
                    "content": (
                        "Структурируй реквизиты паспорта РФ из текста. Не додумывай. "
                        "Верни только JSON по схеме: "
                        + json.dumps(schema, ensure_ascii=False)
                    ),
                },
                {
                    "role": "user",
                    "content": (
                        "Структурируй все реквизиты из этого текста. Значения полей не "
                        "выводи догадками; даты можешь принять в DD.MM.YYYY и верни как "
                        "YYYY-MM-DD. Адрес регистрации необязателен.\n\nТекст:\n"
                        + normalized_text
                    ),
                },
            ]
            response = await self.client.chat.completions.create(
                model=self.model,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0,
            )
            content = response.choices[0].message.content or "{}"
            if trace:
                trace({"operation": "passport_text", "model": self.model,
                       "request": messages, "raw_response": content})
            try:
                return PassportData.model_validate(normalize_passport_data(_extract_json(content)))
            except (ValidationError, LLMError):
                # Alice AI answers a long JSON Schema by echoing the schema back; the
                # compact Russian shape of the image retry works for text as well.
                retry = [{"role": "user", "content": (
                    "Извлеки реквизиты паспорта РФ из текста. Не додумывай. Верни строго "
                    'JSON без пояснений: {"фамилия":"","имя":"","отчество":"",'
                    '"серия":"","номер":"","кем_выдан":"","дата_выдачи":"YYYY-MM-DD",'
                    '"код_подразделения":"","дата_рождения":"YYYY-MM-DD",'
                    '"место_рождения":"","адрес_регистрации":null}. Если адреса '
                    "регистрации нет, оставь null.\n\nТекст:\n" + normalized_text)}]
                response = await self.client.chat.completions.create(
                    model=self.model, messages=retry,
                    response_format={"type": "json_object"}, temperature=0,
                )
                content = response.choices[0].message.content or "{}"
                if trace:
                    trace({"operation": "passport_text_retry", "model": self.model,
                           "request": retry, "raw_response": content})
                return PassportData.model_validate(normalize_passport_data(_extract_json(content)))
        except ValidationError as error:
            missing = passport_missing_fields(error)
            detail = ", ".join(missing) if missing else "значения полей"
            raise LLMError(f"Паспортные реквизиты указаны не полностью: {detail}") from error
        except LLMError:
            raise
        except Exception as error:
            raise LLMError(f"Ошибка обработки паспортных реквизитов: {error}") from error
