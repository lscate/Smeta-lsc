from __future__ import annotations

import asyncio
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from catering_bot.llm import OpenAICompatibleLLM
from catering_bot.models import PassportData


class PassportService:
    def __init__(self, llm: OpenAICompatibleLLM):
        self.llm = llm

    async def recognize(
        self, content: bytes, mime_type: str,
        trace: Callable[[dict[str, Any]], None] | None = None,
    ) -> PassportData:
        if mime_type == "application/pdf":
            # pdftoppm blocks for seconds; never run it on the event loop.
            content, mime_type = await asyncio.to_thread(self._first_pdf_page, content)
        if mime_type not in {"image/jpeg", "image/png", "image/webp"}:
            raise ValueError("Поддерживаются JPG, PNG, WEBP и PDF")
        return await self.llm.extract_passport(content, mime_type, trace=trace)

    @staticmethod
    def _first_pdf_page(content: bytes) -> tuple[bytes, str]:
        if not shutil.which("pdftoppm"):
            raise ValueError("Для обработки PDF требуется pdftoppm")
        with tempfile.TemporaryDirectory(prefix="catering-passport-") as directory:
            source = Path(directory) / "passport.pdf"
            target = Path(directory) / "page"
            source.write_bytes(content)
            result = subprocess.run(
                ["pdftoppm", "-f", "1", "-singlefile", "-jpeg", "-r", "180", str(source), str(target)],
                capture_output=True,
                timeout=60,
                check=False,
            )
            page = target.with_suffix(".jpg")
            if result.returncode != 0 or not page.exists():
                raise ValueError("Не удалось преобразовать PDF паспорта в изображение")
            return page.read_bytes(), "image/jpeg"
