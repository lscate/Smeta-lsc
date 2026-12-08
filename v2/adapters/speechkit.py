"""Yandex SpeechKit synchronous speech-to-text adapter for short voice notes."""

from __future__ import annotations

import httpx

SPEECHKIT_URL = "https://stt.api.cloud.yandex.net/speech/v1/stt:recognize"
MAX_AUDIO_BYTES = 1_000_000


class SpeechKitError(RuntimeError):
    pass


async def recognize(
    audio: bytes,
    *,
    api_key: str,
    audio_format: str,
    sample_rate: int = 16_000,
) -> str:
    """Recognize OggOpus (Telegram) or raw mono LPCM (browser) audio in Russian."""
    if not audio:
        raise SpeechKitError("Аудиозапись пустая")
    if len(audio) > MAX_AUDIO_BYTES:
        raise SpeechKitError("Запись больше лимита SpeechKit: 1 МБ")
    if audio_format not in {"oggopus", "lpcm"}:
        raise SpeechKitError("Поддерживаются только OggOpus и LPCM")
    params = {"lang": "ru-RU", "topic": "general", "format": audio_format}
    headers = {
        "Authorization": f"Api-Key {api_key}",
        "Content-Type": "audio/ogg" if audio_format == "oggopus" else "application/octet-stream",
    }
    if audio_format == "lpcm":
        params["sampleRateHertz"] = str(sample_rate)
    try:
        async with httpx.AsyncClient(timeout=35) as client:
            response = await client.post(SPEECHKIT_URL, params=params, headers=headers, content=audio)
        response.raise_for_status()
        text = response.json().get("result", "").strip()
    except (httpx.HTTPError, ValueError) as error:
        raise SpeechKitError("Yandex SpeechKit не распознал аудио") from error
    if not text:
        raise SpeechKitError("В записи не удалось распознать речь")
    return text
