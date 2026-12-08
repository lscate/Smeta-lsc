"""Extract a structured planning brief from a manager's free-form message."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from typing import Any

import httpx
from openai import AsyncOpenAI
from pydantic import ValidationError

from v2.config import Settings
from v2.core.formats import FORMAT_TITLES
from v2.core.planning.brief import Brief


class BriefParseError(RuntimeError):
    pass


def _literal_number(patterns: tuple[str, ...], text: str) -> Decimal | None:
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = re.sub(r"[\s\u00a0]", "", match.group(1)).replace(",", ".")
            try:
                return Decimal(value)
            except Exception:  # noqa: BLE001 - fall through to model extraction
                continue
    return None


def _literal_numbers(text: str) -> dict[str, Decimal]:
    """Prefer explicit numeric labels/units over model interpretation or word order."""
    guests = _literal_number((
        r"(\d[\d\s\u00a0]*(?:[.,]\d+)?)\s*(?:гостей|гостя|человек|чел\.?|участников)",
    ), text)
    budget = _literal_number((
        r"(\d[\d\s\u00a0]*(?:[.,]\d+)?)\s*(?:₽|руб(?:лей|ля|ль)?\.?|р\.)",
        r"бюджет\s*(\d[\d\s\u00a0]*(?:[.,]\d+)?)",
    ), text)
    grams = _literal_number((
        r"(\d[\d\s\u00a0]*(?:[.,]\d+)?)\s*(?:грамм\w*|гр\.?(?![а-яё])|г\.?(?![а-яё]))"
        r"(?:\s*/\s*(?:чел\.?|гост\w*))?",
        r"(?:выход|граммовк\w*)\D{0,24}(\d[\d\s\u00a0]*(?:[.,]\d+)?)",
    ), text)
    return {key: value for key, value in
            (("guests", guests), ("budget_per_guest", budget), ("grams_per_guest", grams))
            if value is not None}


def _normalize_constraints(extracted: dict[str, Any]) -> None:
    """Repair common LLM shape drift before validating the public Brief schema."""
    # Some providers follow the semantic schema but return a scalar for this list field.
    formats = extracted.get("formats")
    if isinstance(formats, str):
        formats = [formats]
    if isinstance(formats, list):
        titles = {title.casefold(): value.value for value, title in FORMAT_TITLES.items()}
        normalized_formats = []
        for value in formats:
            if isinstance(value, str):
                key = value.strip().casefold()
                normalized_formats.append(titles.get(key, key.replace("-", "_")))
            else:
                normalized_formats.append(value)
        extracted["formats"] = normalized_formats

    for field in ("exclusions", "preferences"):
        constraints = extracted.get(field)
        if not isinstance(constraints, list):
            continue
        normalized_constraints = []
        for constraint in constraints:
            if isinstance(constraint, str):
                constraint = {"raw": constraint}
            if not isinstance(constraint, dict):
                normalized_constraints.append(constraint)
                continue
            # Models often use `name` for the exact term even when asked for `raw`.
            raw = (constraint.get("raw") or constraint.get("name") or constraint.get("text")
                   or constraint.get("term") or constraint.get("constraint"))
            if isinstance(raw, str) and raw.strip():
                constraint["raw"] = raw.strip()
            normalized_constraints.append(constraint)
        extracted[field] = normalized_constraints


async def parse_brief(text: str, settings: Settings) -> dict[str, Any]:
    if not settings.effective_llm_api_key:
        raise BriefParseError("Для разбора свободного запроса задайте LLM_API_KEY или YANDEX_API_KEY")

    system = (
        "Извлеки из сообщения менеджера только параметры сметы. Не планируй блюда, "
        "не считай и не преобразуй числа. Формат: buffet, banquet, coffee_break или delivery. "
        "Верни JSON объект, совместимый со структурой Brief: guests, formats, "
        "budget_per_guest либо budget_total, grams_per_guest, city, exclusions, preferences. "
        "city — только если город назван явно, иначе null (по умолчанию будет Москва). "
        "В exclusions каждая отдельная запрещённая категория/позиция — отдельный объект "
        "MenuConstraint; не объединяй слова из списка через «и» в один запрет. "
        "В preferences каждое отдельное пожелание — отдельный объект. Сохраняй исходный "
        "предмет пожелания в raw и добавляй search_variants с формами, встречающимися в "
        "названиях каталога (например, брускетты: кростини/брускетта; шашлычки: шашлычок). "
        "Для точного пожелания «по два/две вида» укажи minimum_positions=2, priority=normal. "
        "Для «больше/побольше» без точного числа укажи priority=more. Если пожелание задаёт "
        "категорию, scope=group; если конкретный ингредиент или блюдо — ingredient или dish. "
        "Фразу направления вроде «шашлычки на горячее» представь одним constraint на "
        "шашлычки с минимумом 1, чтобы планировщик направил его в подходящий слот. "
        "Пример разбора: «50 гостей, фуршет, бюджет 3000 ₽/чел, выход 700 г/чел, "
        "без блинов и гарниров, по две брускетты и канапе, шашлычки на горячее» — "
        "guests=50, budget_per_guest=3000, grams_per_guest=700; exclusions — два "
        "constraint (блины и гарниры); preferences — брускетты с минимумом 2 и "
        "вариантами «кростини/брускетта», канапе с минимумом 2, шашлычки с минимумом 1. "
        "Не выдумывай неупомянутые исключения и пожелания. Неизвестные поля не включай."
    )
    client = AsyncOpenAI(
        api_key=settings.effective_llm_api_key,
        base_url=settings.llm_base_url,
        default_headers={"x-folder-id": settings.yandex_folder_id}
        if settings.yandex_folder_id and "yandex" in settings.llm_base_url else None,
        timeout=settings.llm_timeout_seconds,
    )
    try:
        response = await client.chat.completions.create(
            model=settings.model_id,
            messages=[{"role": "system", "content": system},
                      {"role": "user", "content": text}],
            response_format={"type": "json_object"},
            temperature=0,
        )
        extracted = json.loads(response.choices[0].message.content or "{}")
        if not isinstance(extracted, dict):
            raise ValueError("Ожидался JSON-объект")
        _normalize_constraints(extracted)
        # Clear amounts and units are copied from the text literally; the model only
        # fills values that were not stated in an easily identifiable form.
        extracted.update(_literal_numbers(text))
        brief = Brief.model_validate(extracted)
    except (httpx.HTTPError, json.JSONDecodeError, ValidationError, ValueError) as error:
        raise BriefParseError(f"Не удалось разобрать параметры сметы: {error}") from error
    except Exception as error:  # noqa: BLE001 - normalize provider/client errors for the API
        raise BriefParseError(f"Ошибка языковой модели: {type(error).__name__}") from error
    return brief.model_dump(mode="json", exclude_none=True)
