"""Natural-language brief extraction for thin clients such as Telegram."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from v2.adapters.brief_parser import BriefParseError, parse_brief
from v2.api.deps import get_settings
from v2.config import Settings

router = APIRouter(prefix="/api/briefs", tags=["briefs"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


class BriefParseIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


@router.post("/parse")
async def parse(payload: BriefParseIn, settings: SettingsDep) -> dict[str, dict]:
    try:
        return {"brief": await parse_brief(payload.text, settings)}
    except BriefParseError as error:
        raise HTTPException(502, detail={"code": "BRIEF_PARSE_FAILED", "message": str(error)}) from None
