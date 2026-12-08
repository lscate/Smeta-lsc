"""Documents of a saved estimate — the finished generators of v1, not a port.

КП (PDF с фото и без), смета XLSX по шаблону и договор делает v1 (`catering_bot.exporters`,
`client_pdf`, `contract`); распознавание паспорта — тоже v1 (`passport`, `llm`). Здесь
только перевод сметы v2 в модели v1 (`Order`, `Estimate`), которые эти генераторы едят.
Решение пользователя 2026-09-24: «там всё готово, не надо заново делать».

Nothing is kept: documents are rendered into a temporary directory and returned as bytes;
a passport is recognized and returned, never written to the database or to disk.
"""

from __future__ import annotations

import tempfile
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from catering_bot.contract import ContractRenderer
from catering_bot.exporters import EstimateExporter
from catering_bot.llm import OpenAICompatibleLLM
from catering_bot.models import Estimate, EstimateLine, EventFormat, Order, PassportData
from catering_bot.passport import PassportService
from v2.adapters import xlsx_roundtrip
from v2.config import ROOT, Settings

CONTRACT_TEMPLATE = ROOT / "data/doc/LSC.html"
DISH_IMAGES = ROOT / "data/kp/dishes"
EXPORT_KINDS = {
    "xlsx": ("Смета для правок", ".xlsx"),
    "kp_photo": ("Коммерческое предложение — с фотографиями", "_С_ФОТО.pdf"),
    "kp_plain": ("Коммерческое предложение — без фотографий", "_БЕЗ_ФОТО.pdf"),
}


def _v1_kind(line: dict[str, Any]) -> str:
    """v2 kinds → the five blocks v1 documents sum by (menu, drink, staff, equipment,
    logistics). Staff meals are staff; serving and rented items are equipment."""
    kind = line.get("kind")
    if kind in ("food", "animation"):
        return "menu"
    if kind == "drink":
        return "drink"
    if kind == "staff" or (kind == "service" and line.get("slot_key") == "@staff"):
        return "staff"
    if kind == "logistics":
        return "logistics"
    return "equipment"


def _order(estimate: dict[str, Any]) -> Order:
    result, brief = estimate["result"], estimate["brief"]
    deal = result.get("deal") or {}
    formats = [EventFormat[value.upper()] for value in (result.get("brief") or brief).get("formats", [])]
    return Order(
        chat_id=0,
        manager_name=deal.get("manager_name"),
        client_name=deal.get("client_name"),
        client_name_genitive=deal.get("client_name_genitive"),
        client_phone=deal.get("client_phone"),
        guest_count=result.get("guests") or brief.get("guests"),
        event_date=date.fromisoformat(deal["event_date"]) if deal.get("event_date") else None,
        start_time=time.fromisoformat(deal["start_time"]) if deal.get("start_time") else None,
        end_time=time.fromisoformat(deal["end_time"]) if deal.get("end_time") else None,
        event_format=formats[0] if formats else None,
        additional_formats=formats[1:],
        venue_city=(result.get("brief") or brief).get("city"),
        venue_address=result.get("address"),
    )


def _v1_lines(estimate: dict[str, Any]) -> list[tuple[int, EstimateLine]]:
    """v1 lines with the index of the v2 line each stands for; zero rows are not shown."""
    return [
        (index, EstimateLine(
            item_id=line.get("item_id"), section=line.get("section") or "Позиции",
            name=line["name"], output=Decimal(line.get("output") or 0),
            quantity=Decimal(line["quantity"]), unit_price=Decimal(line["unit_price"]),
            unit=line.get("unit") or "", kind=_v1_kind(line),
        ))
        for index, line in enumerate(estimate["result"].get("lines", []))
        if Decimal(line["quantity"]) > 0
    ]


def v1_estimate(estimate: dict[str, Any]) -> Estimate:
    return Estimate(order=_order(estimate), lines=[line for _, line in _v1_lines(estimate)])


class _RoundtripExporter(EstimateExporter):
    """v1 exporter whose workbook can be uploaded back (`xlsx_roundtrip`)."""

    def __init__(self, *args: Any, keys: dict[int, int], meta: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._keys = keys
        self._meta = meta

    def _write_xlsx_totals(self, ws, placed, estimate: Estimate, shift: int) -> None:  # type: ignore[override]
        EstimateExporter._write_xlsx_totals(ws, placed, estimate, shift)
        xlsx_roundtrip.tag(ws, [(row, self._keys[id(line)]) for row, line in placed], self._meta)


def export(estimate: dict[str, Any], kind: str) -> tuple[str, bytes]:
    """(file name, content) of one v1 document: xlsx, kp_photo or kp_plain."""
    if kind not in EXPORT_KINDS:
        raise ValueError(f"Неизвестный документ: {kind}")
    pairs = _v1_lines(estimate)
    source = Estimate(order=_order(estimate), lines=[line for _, line in pairs])
    meta = {
        "estimate_id": estimate.get("id"),
        "brief": estimate["brief"],
        "edits": estimate.get("edits", []),
        "rules_version": estimate.get("rules_version", ""),
        "lines": {str(index): {key: estimate["result"]["lines"][index].get(key)
                               for key in ("item_id", "slot_key", "name")}
                  for index, _ in pairs},
    }
    with tempfile.TemporaryDirectory(prefix="catering-v2-docs-") as directory:
        exporter = _RoundtripExporter(directory, DISH_IMAGES,
                                      keys={id(line): index for index, line in pairs}, meta=meta)
        xlsx, photo, plain = exporter.export_variants(source)
        path = {"xlsx": xlsx, "kp_photo": photo, "kp_plain": plain}[kind]
        return path.name, path.read_bytes()


def contract(estimate: dict[str, Any], passport: PassportData, settings: Settings) -> tuple[str, bytes]:
    source = v1_estimate(estimate)
    with tempfile.TemporaryDirectory(prefix="catering-v2-contract-") as directory:
        renderer = ContractRenderer(
            CONTRACT_TEMPLATE, directory,
            signature_path=settings.contract_signature_path or None,
            stamp_path=settings.contract_stamp_path or None,
        )
        path = Path(renderer.render(source, passport))
        return path.name, path.read_bytes()


def _llm(settings: Settings) -> OpenAICompatibleLLM:
    # v2 Settings carries every attribute the v1 client reads (key, base URL, folder,
    # timeout, model_id), so the v1 class is used as is.
    return OpenAICompatibleLLM(settings)  # type: ignore[arg-type]


async def passport_from_image(content: bytes, mime_type: str, settings: Settings) -> PassportData:
    vision = settings.model_copy(update={"llm_model": settings.llm_vision_model})
    return await PassportService(_llm(vision)).recognize(content, mime_type)


async def passport_from_text(text: str, settings: Settings) -> PassportData:
    return await _llm(settings).extract_passport_text(text)
