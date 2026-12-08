"""Speech-to-text endpoint shared by browser dictation and Telegram clients."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request

from v2.adapters.speechkit import MAX_AUDIO_BYTES, SpeechKitError, recognize
from v2.api.deps import get_settings
from v2.config import Settings

router = APIRouter(prefix="/api/speech", tags=["speech"])
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post("/transcribe")
async def transcribe(
    request: Request,
    settings: SettingsDep,
    audio_format: Literal["oggopus", "lpcm"] = "oggopus",
    sample_rate: int = 16_000,
) -> dict[str, str]:
    if not settings.yandex_api_key:
        raise HTTPException(503, detail={"code": "SPEECHKIT_NOT_CONFIGURED",
                                         "message": "Для распознавания задайте YANDEX_API_KEY"})
    if audio_format == "lpcm" and sample_rate not in {8_000, 16_000, 48_000}:
        raise HTTPException(422, detail={"code": "AUDIO_SAMPLE_RATE_INVALID",
                                         "message": "Частота LPCM должна быть 8000, 16000 или 48000 Гц"})
    audio = await request.body()
    if len(audio) > MAX_AUDIO_BYTES:
        raise HTTPException(413, detail={"code": "AUDIO_TOO_LARGE",
                                         "message": "Размер голосового сообщения ограничен 1 МБ"})
    try:
        text = await recognize(audio, api_key=settings.yandex_api_key,
                               audio_format=audio_format, sample_rate=sample_rate)
    except SpeechKitError as error:
        raise HTTPException(502, detail={"code": "SPEECHKIT_ERROR", "message": str(error)}) from None
    return {"text": text}
