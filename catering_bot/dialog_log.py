from __future__ import annotations

import json
import os
import shutil
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from catering_bot.db import Database
from catering_bot.exporters import safe_filename


class DialogLog:
    """One restricted directory per dialog with messages and transferred files."""

    def __init__(
        self, root: Path | str, database: Database | None = None,
        on_change: Callable[[str], None] | None = None,
    ):
        # Kept for callers from the pre-SQLite journal API: DialogLog(root, callback).
        if callable(database) and on_change is None:
            on_change = database
            database = None
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self.database = database
        # Set by the caller when a remote archive is configured. The journal itself knows
        # nothing about Drive: it only says which dialog moved.
        self.on_change = on_change

    def _changed(self, dialog_id: str) -> None:
        if self.on_change is None:
            return
        # Archiving must never break the dialog it is archiving.
        with suppress(Exception):
            self.on_change(dialog_id)

    def start(self, chat_id: int, *, source: str = "telegram") -> str:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        dialog_id = f"{stamp}_{chat_id}_{uuid.uuid4().hex[:8]}"
        path = self.path(dialog_id)
        path.mkdir(parents=True, mode=0o700)
        path.chmod(0o700)
        (path / "received").mkdir(mode=0o700)
        (path / "sent").mkdir(mode=0o700)
        metadata = {
            "dialog_id": dialog_id,
            "chat_id": chat_id,
            "source": source,
            "started_at": datetime.now(UTC).isoformat(),
        }
        self._write_json(
            path / "metadata.json",
            metadata,
        )
        if self.database:
            self.database.create_dialog(dialog_id, chat_id, source, metadata["started_at"])
        self._changed(dialog_id)
        return dialog_id

    def path(self, dialog_id: str) -> Path:
        return self.root / dialog_id

    def message(
        self,
        dialog_id: str,
        *,
        direction: str,
        text: str,
        kind: str = "text",
        telegram_message_id: int | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        entry = {
            "timestamp": datetime.now(UTC).isoformat(),
            "direction": direction,
            "kind": kind,
            "text": text,
            "telegram_message_id": telegram_message_id,
            "metadata": metadata or {},
        }
        target = self.path(dialog_id) / "messages.jsonl"
        with target.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, ensure_ascii=False, default=str) + "\n")
        target.chmod(0o600)
        if self.database:
            self.database.add_dialog_message(dialog_id, entry)
        self._changed(dialog_id)

    def received_file(
        self, dialog_id: str, filename: str, content: bytes, *, metadata: dict[str, Any] | None = None
    ) -> Path:
        target = self._unique_path(self.path(dialog_id) / "received", filename)
        target.write_bytes(content)
        target.chmod(0o600)
        if self.database:
            self.database.add_dialog_file(
                dialog_id, str(target.relative_to(self.path(dialog_id))),
                {"size": len(content), **(metadata or {})},
            )
        self.message(
            dialog_id,
            direction="received",
            kind="file",
            text=target.name,
            metadata={"size": len(content), **(metadata or {})},
        )
        return target

    def sent_file(
        self, dialog_id: str, source: Path | str, *, metadata: dict[str, Any] | None = None
    ) -> Path:
        source = Path(source)
        target = self._unique_path(self.path(dialog_id) / "sent", source.name)
        shutil.copy2(source, target)
        target.chmod(0o600)
        if self.database:
            self.database.add_dialog_file(
                dialog_id, str(target.relative_to(self.path(dialog_id))),
                {"size": target.stat().st_size, **(metadata or {})},
            )
        self.message(
            dialog_id,
            direction="sent",
            kind="file",
            text=target.name,
            metadata={"size": target.stat().st_size, **(metadata or {})},
        )
        return target

    def snapshot(self, dialog_id: str, filename: str, value: Any) -> Path:
        target = self._unique_path(self.path(dialog_id), filename)
        self._write_json(target, value)
        if self.database:
            self.database.add_dialog_file(
                dialog_id, target.name, {"kind": "snapshot", "value": value},
            )
        return target

    @staticmethod
    def _unique_path(directory: Path, filename: str) -> Path:
        source = Path(filename)
        stem = safe_filename(source.stem)
        suffix = source.suffix.lower()
        target = directory / f"{stem}{suffix}"
        counter = 2
        while target.exists():
            target = directory / f"{stem}_{counter}{suffix}"
            counter += 1
        return target

    @staticmethod
    def _write_json(path: Path, value: Any) -> None:
        path.write_text(
            json.dumps(value, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
        )
        os.chmod(path, 0o600)
