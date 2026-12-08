"""HTTP-only client for the shared v2 API."""

from __future__ import annotations

from typing import Any
from urllib.parse import unquote

import httpx

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


class V2Api:
    def __init__(self, base_url: str, service_token: str = "") -> None:
        self.base_url = base_url.rstrip("/")
        self.headers = {"X-Service-Token": service_token} if service_token else {}

    async def request(self, method: str, path: str, *, raw: bool = False, **kwargs: Any) -> Any:
        async with httpx.AsyncClient(base_url=self.base_url, timeout=65,
                                     headers=self.headers) as client:
            response = await client.request(method, path, **kwargs)
        if response.is_error:
            try:
                body = response.json().get("error", {})
                message = body.get("message") or body.get("detail") or response.text
            except ValueError:
                message = response.text
            raise RuntimeError(str(message)[:500])
        if raw:
            return response
        return response.json()

    async def _file(self, method: str, path: str, **kwargs: Any) -> tuple[str, bytes]:
        response = await self.request(method, path, raw=True, **kwargs)
        disposition = response.headers.get("content-disposition", "")
        name = unquote(disposition.split("filename*=UTF-8''", 1)[-1]) if "filename*=" in disposition else "document"
        return name, response.content

    async def export(self, estimate_id: int, kind: str) -> tuple[str, bytes]:
        return await self._file("GET", f"/api/estimates/{estimate_id}/export/{kind}")

    async def contract(self, estimate_id: int, passport: dict[str, Any]) -> tuple[str, bytes]:
        return await self._file("POST", f"/api/estimates/{estimate_id}/contract",
                                json={"passport": passport})

    async def recognize_passport(self, content: bytes, mime_type: str) -> dict[str, Any]:
        return (await self.request("POST", "/api/passport/recognize", content=content,
                                   headers={"Content-Type": mime_type}))["passport"]

    async def parse_passport(self, text: str) -> dict[str, Any]:
        return (await self.request("POST", "/api/passport/parse", json={"text": text}))["passport"]

    async def import_xlsx(self, content: bytes) -> dict[str, Any]:
        return await self.request(
            "POST", "/api/estimates/import", content=content,
            headers={"Content-Type": XLSX_MIME},
        )

    async def create_estimate(self, brief: dict[str, Any]) -> dict[str, Any]:
        return await self.request("POST", "/api/estimates", json={"brief": brief})

    async def presets(self) -> list[dict[str, Any]]:
        return (await self.request("GET", "/api/presets"))["presets"]

    async def instantiate_preset(self, key: str) -> dict[str, Any]:
        return await self.request("POST", f"/api/presets/{key}/instantiate")

    async def parse_brief(self, text: str) -> dict[str, Any]:
        return await self.request("POST", "/api/briefs/parse", json={"text": text})

    async def estimate(self, estimate_id: int) -> dict[str, Any]:
        return await self.request("GET", f"/api/estimates/{estimate_id}")

    async def chat(self, estimate_id: int, message: str,
                   history: list[dict[str, str]]) -> dict[str, Any]:
        return await self.request("POST", f"/api/estimates/{estimate_id}/chat",
                                  json={"message": message, "history": history[-12:]})

    async def apply(self, estimate_id: int, edits: list[dict[str, Any]]) -> dict[str, Any]:
        return await self.request("POST", f"/api/estimates/{estimate_id}/proposals/apply",
                                  json={"edits": edits, "note": "Правка из Telegram v2"})

    async def undo(self, estimate_id: int) -> dict[str, Any]:
        return await self.request("POST", f"/api/estimates/{estimate_id}/undo")

    async def transcribe(self, audio: bytes) -> str:
        result = await self.request(
            "POST", "/api/speech/transcribe", params={"audio_format": "oggopus"},
            headers={"Content-Type": "audio/ogg"}, content=audio,
        )
        return result["text"]
