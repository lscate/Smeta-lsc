"""Small durable per-chat state for the v2 Telegram control panel."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any


class BotStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with self._connect() as connection:
            connection.execute("""
                CREATE TABLE IF NOT EXISTS bot_sessions (
                    chat_id INTEGER PRIMARY KEY,
                    estimate_id INTEGER,
                    panel_message_id INTEGER,
                    mode TEXT NOT NULL DEFAULT 'view',
                    pending_json TEXT NOT NULL DEFAULT '[]',
                    history_json TEXT NOT NULL DEFAULT '[]',
                    last_reply TEXT NOT NULL DEFAULT '',
                    keyboard_message_id INTEGER,
                    passport_json TEXT
                )
            """)
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(bot_sessions)")}
            if "keyboard_message_id" not in columns:
                connection.execute("ALTER TABLE bot_sessions ADD COLUMN keyboard_message_id INTEGER")
            if "passport_json" not in columns:
                # Recognized passport awaiting confirmation; cleared once the contract is
                # made or the flow is cancelled.
                connection.execute("ALTER TABLE bot_sessions ADD COLUMN passport_json TEXT")
        if str(path) != ":memory:":
            path.chmod(0o600)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def get(self, chat_id: int) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM bot_sessions WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        if row is None:
            return {"chat_id": chat_id, "estimate_id": None, "panel_message_id": None,
                    "mode": "view", "pending": [], "history": [], "last_reply": "",
                    "keyboard_message_id": None, "passport": None}
        value = dict(row)
        value["pending"] = json.loads(value.pop("pending_json"))
        value["history"] = json.loads(value.pop("history_json"))
        passport = value.pop("passport_json", None)
        value["passport"] = json.loads(passport) if passport else None
        return value

    def save(self, chat_id: int, **values: Any) -> None:
        current = self.get(chat_id)
        current.update(values)
        with self._connect() as connection:
            connection.execute("""
                INSERT INTO bot_sessions
                    (chat_id, estimate_id, panel_message_id, mode, pending_json,
                     history_json, last_reply, keyboard_message_id, passport_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_id) DO UPDATE SET
                    estimate_id=excluded.estimate_id,
                    panel_message_id=excluded.panel_message_id,
                    mode=excluded.mode,
                    pending_json=excluded.pending_json,
                    history_json=excluded.history_json,
                    last_reply=excluded.last_reply,
                    keyboard_message_id=excluded.keyboard_message_id,
                    passport_json=excluded.passport_json
            """, (chat_id, current["estimate_id"], current["panel_message_id"],
                  current["mode"], json.dumps(current["pending"], ensure_ascii=False),
                  json.dumps(current["history"], ensure_ascii=False), current["last_reply"],
                  current["keyboard_message_id"],
                  json.dumps(current["passport"], ensure_ascii=False) if current["passport"] else None))
