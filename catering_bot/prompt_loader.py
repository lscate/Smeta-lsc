from __future__ import annotations

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from catering_bot.drive import export_google_doc

logger = logging.getLogger(__name__)

# This is a data-contract instruction, not editable copy: an externally managed Google
# prompt may add tone and sales guidance, but must not silently remove order constraints.
ORDER_CONSTRAINT_INSTRUCTION = """
Любые запреты и пожелания к составу меню передавай структурированно: в
menu_exclusions — всё, что нельзя включать, в menu_preferences — то, чему нужно отдать
приоритет. Для каждого сохрани исходную формулировку и все необходимые поисковые варианты
названий, категорий или ингредиентов из каталога. Для смысловой категории перечисли все
нужные типы позиций, а не только название категории.
Запрошенный общий выход еды в граммах на гостя передавай в min_food_grams_per_person.
Для просьбы «больше» укажи priority=more, для
названного числа видов — minimum_positions. Запреты обязательны и важнее добора веса и бюджета.
""".strip()


class PromptLoader:
    def __init__(
        self,
        fallback_path: Path | str,
        google_doc_url: str = "",
        *,
        cache_seconds: int = 300,
        drive_service: Any = None,
    ):
        self.fallback_path = Path(fallback_path)
        self.google_doc_url = google_doc_url.strip()
        self.cache_seconds = cache_seconds
        # With a service account the prompt document can stay private to the customer's
        # folder; the anonymous export URL below needs it shared with anyone who has
        # the link, so it is only the fallback.
        self.drive_service = drive_service
        self._cached: str | None = None
        self._cached_at = 0.0

    @staticmethod
    def document_id(url: str) -> str:
        match = re.search(r"/document/d/([^/]+)", url)
        if not match:
            raise ValueError("Ожидалась ссылка на документ Google Docs")
        return match.group(1)

    @classmethod
    def export_url(cls, url: str) -> str:
        parsed = urlparse(url)
        return (
            f"{parsed.scheme or 'https'}://{parsed.netloc or 'docs.google.com'}"
            f"/document/d/{cls.document_id(url)}/export?format=txt"
        )

    async def load(self, *, force_refresh: bool = False) -> str:
        now = time.monotonic()
        if not force_refresh and self._cached and now - self._cached_at < self.cache_seconds:
            return self._cached

        prompt: str | None = None
        if self.google_doc_url and self.drive_service is not None:
            try:
                candidate = (
                    await asyncio.to_thread(
                        export_google_doc,
                        self.drive_service,
                        self.document_id(self.google_doc_url),
                    )
                ).strip()
                if candidate:
                    prompt = candidate
            except Exception as error:  # noqa: BLE001 - fall through to the public export
                logger.warning(
                    "Не удалось прочитать промпт через сервисный аккаунт: %s",
                    type(error).__name__,
                )
        if prompt is None and self.google_doc_url:
            try:
                async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
                    response = await client.get(self.export_url(self.google_doc_url))
                    response.raise_for_status()
                    candidate = response.text.strip()
                    if candidate:
                        prompt = candidate
            except (httpx.HTTPError, ValueError):
                prompt = None
        if prompt is None:
            prompt = self.fallback_path.read_text(encoding="utf-8").strip()
        if "minimum_positions" not in prompt:
            prompt = f"{prompt}\n\n{ORDER_CONSTRAINT_INSTRUCTION}"
        self._cached = prompt
        self._cached_at = now
        return prompt
