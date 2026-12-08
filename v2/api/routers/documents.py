"""КП, смета XLSX, договор и распознавание паспорта — генераторы v1 (`adapters.documents`).

Nothing personal is stored: the passport comes back to the client for confirmation and is
sent again only to render the contract; the files are built in a temporary directory.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import Engine

from catering_bot.contract import ContractError
from catering_bot.llm import LLMError
from catering_bot.models import PassportData
from v2.adapters import documents, xlsx_roundtrip
from v2.api.deps import get_engine, get_settings
from v2.api.routers.estimates import _not_found, _rebuild
from v2.config import Settings
from v2.core.catalog import repository as catalog_repository
from v2.core.estimate import reimport, repository

router = APIRouter(tags=["documents"])
EngineDep = Annotated[Engine, Depends(get_engine)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
MEDIA = {".pdf": "application/pdf",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
XLSX_LIMIT = 5_000_000
PASSPORT_TYPES = {"image/jpeg", "image/png", "image/webp", "application/pdf"}


class PassportText(BaseModel):
    text: str = Field(min_length=10, max_length=4000)


class ContractIn(BaseModel):
    passport: PassportData


def _file(name: str, content: bytes) -> Response:
    media = next((value for suffix, value in MEDIA.items() if name.endswith(suffix)),
                 "application/octet-stream")
    return Response(content, media_type=media, headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


def _estimate(engine: Engine, estimate_id: int) -> dict[str, Any]:
    value = repository.get(engine, estimate_id)
    if value is None:
        raise _not_found(estimate_id)
    return value


@router.get("/api/estimates/{estimate_id}/export/{kind}")
def export(estimate_id: int, kind: str, engine: EngineDep) -> Response:
    if kind not in documents.EXPORT_KINDS:
        raise HTTPException(404, detail={"code": "EXPORT_UNKNOWN",
                                         "message": f"Нет документа «{kind}»"})
    try:
        return _file(*documents.export(_estimate(engine, estimate_id), kind))
    except (ValueError, FileNotFoundError) as error:
        raise HTTPException(422, detail={"code": "EXPORT_FAILED", "message": str(error)}) from None


@router.post("/api/estimates/import")
async def import_xlsx(request: Request, engine: EngineDep) -> dict[str, Any]:
    """A new estimate from an exported XLSX edited by hand (`core.estimate.reimport`).

    The file rebuilds the estimate it was exported from; the manager's changes become one
    revision of ordinary commands on top, so «undo» returns to the exported state. The
    original estimate is not touched.
    """
    content = await request.body()
    if not content or len(content) > XLSX_LIMIT:
        raise HTTPException(413, detail={"code": "XLSX_SIZE", "message": "Файл пустой или больше 5 МБ"})
    try:
        sheet = xlsx_roundtrip.read(content)
    except xlsx_roundtrip.SheetError as error:
        raise HTTPException(422, detail={"code": "XLSX_UNREADABLE", "message": str(error)}) from None
    meta = sheet.meta
    brief, edits, rules_version = meta["brief"], list(meta.get("edits", [])), meta.get("rules_version", "")
    base = _rebuild(engine, brief, edits, rules_version)
    report = reimport.ImportReport()
    try:
        commands = reimport.header_edits(sheet, base["brief"].get("city") or brief.get("city") or "",
                                         report)
        middle = _rebuild(engine, brief, edits + commands, rules_version) if commands else base
        commands += reimport.line_edits(middle["lines"], sheet,
                                        lambda name: catalog_repository.find_by_name(engine, name),
                                        report)
    except reimport.ReimportError as error:
        raise HTTPException(422, detail={"code": "XLSX_INVALID", "message": str(error)}) from None
    source = meta.get("estimate_id")
    estimate_id = repository.create(engine, brief, base, rules_version, edits=edits,
                                    reason=f"from xlsx of {source}")
    result = base
    if commands:
        result = _rebuild(engine, brief, edits + commands, rules_version)
        repository.add_revision(engine, estimate_id, brief, edits + commands, result,
                                "Импорт XLSX", rules_version)
    total = Decimal(str(result["totals"]["cost"]))
    if sheet.cached_total is not None and abs(sheet.cached_total - total) >= 1:
        # The file's own «Итого» is only what Excel last calculated; the server's sum is
        # the one that counts, but a gap means a row was not understood.
        report.notes.append(f"итог в файле {sheet.cached_total:,.0f} ₽, в смете "
                            f"{total:,.0f} ₽ — проверьте строки".replace(",", " "))
    return {"id": estimate_id, "brief": brief, "result": result, "source_estimate_id": source,
            "report": report.summary(), "cached_total": sheet.cached_total}


@router.post("/api/estimates/{estimate_id}/contract")
def contract(estimate_id: int, payload: ContractIn, engine: EngineDep,
             settings: SettingsDep) -> Response:
    try:
        return _file(*documents.contract(_estimate(engine, estimate_id), payload.passport, settings))
    except ContractError as error:
        raise HTTPException(422, detail={"code": "CONTRACT_FAILED", "message": str(error)}) from None


@router.post("/api/passport/recognize")
async def recognize(request: Request, settings: SettingsDep) -> dict[str, Any]:
    mime = request.headers.get("content-type", "").split(";")[0].strip()
    if mime not in PASSPORT_TYPES:
        raise HTTPException(415, detail={"code": "PASSPORT_TYPE",
                                         "message": "Поддерживаются JPG, PNG, WEBP и PDF"})
    content = await request.body()
    if not content or len(content) > 10_000_000:
        raise HTTPException(413, detail={"code": "PASSPORT_SIZE", "message": "Файл пустой или больше 10 МБ"})
    try:
        passport = await documents.passport_from_image(content, mime, settings)
    except (LLMError, ValueError) as error:
        raise HTTPException(422, detail={"code": "PASSPORT_UNREADABLE", "message": str(error)}) from None
    return {"passport": passport.model_dump(mode="json")}


@router.post("/api/passport/parse")
async def parse(payload: PassportText, settings: SettingsDep) -> dict[str, Any]:
    try:
        passport = await documents.passport_from_text(payload.text, settings)
    except LLMError as error:
        raise HTTPException(422, detail={"code": "PASSPORT_INCOMPLETE", "message": str(error)}) from None
    return {"passport": passport.model_dump(mode="json")}
