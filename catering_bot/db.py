from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from pydantic import ValidationError

from catering_bot.models import Order, StoredSession

logger = logging.getLogger(__name__)


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.initialize()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.create_function("casefold", 1, str.casefold, deterministic=True)
        connection.execute("PRAGMA foreign_keys=ON")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    def initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS sessions (
                    chat_id INTEGER PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS broken_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    error TEXT NOT NULL,
                    stored_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS menu_items (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL,
                    price TEXT NOT NULL,
                    output TEXT NOT NULL DEFAULT '0',
                    unit TEXT NOT NULL DEFAULT '',
                    event TEXT NOT NULL DEFAULT '',
                    submenu1 TEXT NOT NULL DEFAULT '',
                    submenu2 TEXT NOT NULL DEFAULT '',
                    submenu3 TEXT NOT NULL DEFAULT '',
                    section TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_menu_event ON menu_items(event);
                CREATE INDEX IF NOT EXISTS idx_menu_section ON menu_items(section);
                CREATE INDEX IF NOT EXISTS idx_menu_submenu1 ON menu_items(submenu1);
                CREATE TABLE IF NOT EXISTS menu_tag_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    is_sensitive INTEGER NOT NULL DEFAULT 0 CHECK(is_sensitive IN (0, 1)),
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1))
                );
                CREATE TABLE IF NOT EXISTS menu_tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    category_id INTEGER NOT NULL REFERENCES menu_tag_categories(id),
                    parent_id INTEGER REFERENCES menu_tags(id),
                    code TEXT NOT NULL UNIQUE,
                    name TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0, 1)),
                    UNIQUE(category_id, name)
                );
                CREATE INDEX IF NOT EXISTS idx_menu_tags_category
                    ON menu_tags(category_id, sort_order, name);
                CREATE TABLE IF NOT EXISTS menu_item_tags (
                    menu_item_id INTEGER NOT NULL REFERENCES menu_items(id) ON DELETE CASCADE,
                    tag_id INTEGER NOT NULL REFERENCES menu_tags(id),
                    source TEXT NOT NULL DEFAULT 'manual',
                    confidence REAL NOT NULL DEFAULT 1.0
                        CHECK(confidence >= 0.0 AND confidence <= 1.0),
                    reviewed INTEGER NOT NULL DEFAULT 0 CHECK(reviewed IN (0, 1)),
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY(menu_item_id, tag_id)
                );
                CREATE INDEX IF NOT EXISTS idx_menu_item_tags_tag
                    ON menu_item_tags(tag_id, menu_item_id);
                CREATE TABLE IF NOT EXISTS menu_tagging_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    model TEXT NOT NULL,
                    taxonomy_version INTEGER NOT NULL,
                    event_filter TEXT NOT NULL DEFAULT '',
                    batch_size INTEGER NOT NULL,
                    planned_items INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT
                );
                CREATE TABLE IF NOT EXISTS menu_tagging_batches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id INTEGER NOT NULL REFERENCES menu_tagging_runs(id),
                    batch_number INTEGER NOT NULL,
                    item_ids TEXT NOT NULL,
                    response_id TEXT,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_rub TEXT,
                    status TEXT NOT NULL,
                    error TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    finished_at TEXT,
                    UNIQUE(run_id, batch_number)
                );
                CREATE INDEX IF NOT EXISTS idx_menu_tagging_batches_run
                    ON menu_tagging_batches(run_id, batch_number);
                CREATE TABLE IF NOT EXISTS dialogs (
                    dialog_id TEXT PRIMARY KEY,
                    chat_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}'
                );
                CREATE TABLE IF NOT EXISTS dialog_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    dialog_id TEXT NOT NULL REFERENCES dialogs(dialog_id),
                    timestamp TEXT NOT NULL,
                    direction TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    text TEXT NOT NULL,
                    telegram_message_id INTEGER,
                    metadata TEXT NOT NULL DEFAULT '{}'
                );
                CREATE INDEX IF NOT EXISTS idx_dialog_messages_dialog
                    ON dialog_messages(dialog_id, id);
                CREATE TABLE IF NOT EXISTS dialog_files (
                    dialog_id TEXT NOT NULL REFERENCES dialogs(dialog_id),
                    relative_path TEXT NOT NULL,
                    metadata TEXT NOT NULL DEFAULT '{}',
                    PRIMARY KEY(dialog_id, relative_path)
                );
                """
            )

    def create_dialog(self, dialog_id: str, chat_id: int, source: str, started_at: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO dialogs(dialog_id, chat_id, source, started_at) VALUES (?, ?, ?, ?)",
                (dialog_id, chat_id, source, started_at),
            )

    def add_dialog_message(self, dialog_id: str, entry: dict) -> None:
        with self.connect() as connection:
            connection.execute(
                """INSERT INTO dialog_messages
                (dialog_id, timestamp, direction, kind, text, telegram_message_id, metadata)
                VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (dialog_id, entry["timestamp"], entry["direction"], entry["kind"], entry["text"],
                 entry.get("telegram_message_id"), json.dumps(entry.get("metadata") or {}, ensure_ascii=False, default=str)),
            )

    def add_dialog_file(self, dialog_id: str, relative_path: str, metadata: dict | None = None) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO dialog_files(dialog_id, relative_path, metadata) VALUES (?, ?, ?)",
                (dialog_id, relative_path, json.dumps(metadata or {}, ensure_ascii=False, default=str)),
            )

    def dialog_page(self, page: int, per_page: int) -> tuple[list[sqlite3.Row], int]:
        with self.connect() as connection:
            count = connection.execute("SELECT COUNT(*) FROM dialogs").fetchone()[0]
            rows = connection.execute(
                """SELECT d.*, COUNT(m.id) AS message_count FROM dialogs d
                LEFT JOIN dialog_messages m ON m.dialog_id = d.dialog_id
                GROUP BY d.dialog_id ORDER BY d.started_at DESC LIMIT ? OFFSET ?""",
                (per_page, (page - 1) * per_page),
            ).fetchall()
        return rows, count

    def dialog_detail(self, dialog_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row], list[sqlite3.Row]]:
        with self.connect() as connection:
            dialog = connection.execute("SELECT * FROM dialogs WHERE dialog_id = ?", (dialog_id,)).fetchone()
            messages = connection.execute(
                "SELECT * FROM dialog_messages WHERE dialog_id = ? ORDER BY id", (dialog_id,)
            ).fetchall()
            files = connection.execute(
                "SELECT * FROM dialog_files WHERE dialog_id = ? ORDER BY relative_path", (dialog_id,)
            ).fetchall()
        return dialog, messages, files

    def get_session(self, chat_id: int) -> StoredSession:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT payload FROM sessions WHERE chat_id = ?", (chat_id,)
            ).fetchone()
        if row is None:
            return StoredSession(order=Order(chat_id=chat_id))
        try:
            return StoredSession.model_validate_json(row["payload"])
        except ValidationError as error:
            # A payload written by an older or newer schema must never brick a chat:
            # keep it for recovery and let the manager start over.
            logger.error("Session payload for chat %s is unreadable: %s", chat_id, error)
            self._archive_broken(chat_id, row["payload"], str(error))
            return self.reset_session(chat_id)

    def _archive_broken(self, chat_id: int, payload: str, error: str) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT INTO broken_sessions(chat_id, payload, error) VALUES (?, ?, ?)",
                (chat_id, payload, error),
            )

    def save_session(self, session: StoredSession) -> None:
        payload = session.model_dump_json()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO sessions(chat_id, payload, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(chat_id) DO UPDATE SET
                    payload = excluded.payload,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (session.order.chat_id, payload),
            )

    def reset_session(self, chat_id: int) -> StoredSession:
        session = StoredSession(order=Order(chat_id=chat_id))
        self.save_session(session)
        return session
