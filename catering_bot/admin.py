"""Private HTML viewer for the SQLite dialog journal, hosted by the bot process."""

from __future__ import annotations

import base64
import hmac
import json
import mimetypes
from dataclasses import dataclass
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

from catering_bot.config import Settings
from catering_bot.db import Database
from catering_bot.menu_tags import MenuTagCatalog, TagOverview

PAGE_SIZE = 25


@dataclass(frozen=True)
class DialogSummary:
    dialog_id: str
    chat_id: str
    source: str
    started_at: str
    message_count: int


class DialogArchive:
    """Read model: message text and raw LLM traces are read solely from SQLite."""

    def __init__(self, database: Database, file_root: Path | str):
        self.database = database
        self.file_root = Path(file_root)

    def list(self, page: int, per_page: int = PAGE_SIZE) -> tuple[list[DialogSummary], int]:
        page = max(1, page)
        rows, count = self.database.dialog_page(page, per_page)
        return [DialogSummary(
            row["dialog_id"], str(row["chat_id"]), row["source"], row["started_at"], row["message_count"]
        ) for row in rows], max(1, ceil(count / per_page))

    def detail(self, dialog_id: str) -> tuple[dict, list[dict], list[dict]]:
        dialog, messages, files = self.database.dialog_detail(dialog_id)
        if dialog is None:
            raise KeyError(dialog_id)
        metadata = json.loads(dialog["metadata"])
        metadata.update({key: dialog[key] for key in ("dialog_id", "chat_id", "source", "started_at")})
        return metadata, [
            {**dict(row), "metadata": json.loads(row["metadata"])} for row in messages
        ], [{**dict(row), "metadata": json.loads(row["metadata"])} for row in files]

    def file(self, dialog_id: str, relative_path: str) -> Path:
        _, _, files = self.detail(dialog_id)
        if relative_path not in {item["relative_path"] for item in files}:
            raise KeyError(relative_path)
        path = (self.file_root / dialog_id / relative_path).resolve()
        if not path.is_file() or (self.file_root / dialog_id).resolve() not in path.parents:
            raise KeyError(relative_path)
        return path

    def tags(self) -> TagOverview:
        return MenuTagCatalog(self.database).overview()


def _layout(title: str, body: str) -> bytes:
    return f"""<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\"><meta name=\"viewport\" content=\"width=device-width,initial-scale=1\"><title>{escape(title)}</title>
<style>body{{margin:0 auto;max-width:1100px;padding:24px;font:15px system-ui,sans-serif;background:#f7f7f8;color:#1d1d20}}a{{color:#234ea5}}table{{border-collapse:collapse;width:100%;background:#fff}}th,td{{padding:10px;border-bottom:1px solid #ddd;text-align:left}}.message{{background:#fff;margin:14px 0;padding:16px;border-radius:8px;border-left:5px solid #777}}.received{{border-color:#2463b7}}.sent{{border-color:#27854a}}.system{{border-color:#94651f}}pre{{white-space:pre-wrap;overflow-wrap:anywhere;background:#202124;color:#eef;padding:12px;border-radius:6px}}details{{margin-top:12px}}.meta{{color:#666;font-size:.9em}}.pagination{{display:flex;gap:12px;margin:20px 0}}</style><body>{body}</body></html>""".encode()


def _message(entry: dict) -> str:
    metadata = entry["metadata"]
    raw = ""
    if metadata:
        label = "Полный prompt и сырой ответ LLM" if entry["kind"] == "llm_trace" else "Сырые данные"
        raw = f"<details><summary>{label}</summary><pre>{escape(json.dumps(metadata, ensure_ascii=False, indent=2, default=str))}</pre></details>"
    return f"<article class=\"message {escape(entry['direction'])}\"><div class=meta>{escape(entry['timestamp'])} · {escape(entry['direction'])} · {escape(entry['kind'])}</div><pre>{escape(entry['text'])}</pre>{raw}</article>"


def _snapshot(file: dict) -> str:
    value = file["metadata"].get("value")
    if value is None:
        return ""
    return f'<details><summary>Снимок: {escape(file["relative_path"])}</summary><pre>{escape(json.dumps(value, ensure_ascii=False, indent=2, default=str))}</pre></details>'


def _tag_directory(overview: TagOverview) -> str:
    sections: list[str] = []
    for category in overview.categories:
        warning = " · требует подтвержденного состава" if category.sensitive else ""
        rows = "".join(
            "<tr>"
            f"<td>{escape(tag.name)}</td>"
            f"<td><code>{escape(tag.code)}</code></td>"
            f"<td>{escape(tag.parent_name or '—')}</td>"
            f"<td>{tag.item_count}</td>"
            f"<td>{tag.reviewed_count}</td>"
            f"<td>{escape(tag.description)}</td>"
            "</tr>"
            for tag in category.tags
        )
        sections.append(
            f"<h2>{escape(category.name)}</h2>"
            f'<p class="meta">{escape(category.description)}{escape(warning)}</p>'
            "<table><tr><th>Тег</th><th>Код</th><th>Родитель</th>"
            f"<th>Блюд</th><th>Проверено</th><th>Описание</th></tr>{rows}</table>"
        )
    return (
        '<p><a href="/">← Все диалоги</a></p><h1>Теги меню</h1>'
        f"<p>Позиций меню: {overview.total_items}, из них подбираются по вкусу: "
        f"{overview.food_items}. Размечено: {overview.tagged_items} "
        f"({overview.coverage_percent}%). Связей блюдо–тег: {overview.association_count}.</p>"
        '<p class="meta">Персонал, логистика, аренда, напитки и анимация не размечаются: '
        "планировщик подбирает их не по вкусу. Разметка машинная и не проверена — "
        "она ранжирует подбор и снимает прямые отказы, но не заменяет состав блюда.</p>"
        + "".join(sections)
    )


def build_handler(archive: DialogArchive, password: str):
    class AdminHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def _authorized(self) -> bool:
            try:
                decoded = base64.b64decode(self.headers.get("Authorization", "").removeprefix("Basic ")).decode()
                _, supplied = decoded.split(":", 1)
            except (ValueError, UnicodeDecodeError):
                supplied = ""
            return hmac.compare_digest(supplied, password)

        def _send(self, status: HTTPStatus, content: bytes, content_type: str = "text/html; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):  # noqa: N802
            if not self._authorized():
                self.send_response(HTTPStatus.UNAUTHORIZED)
                self.send_header("WWW-Authenticate", 'Basic realm="AI Catering archive"')
                self.end_headers()
                return
            parsed = urlparse(self.path)
            try:
                if parsed.path == "/":
                    page = int(parse_qs(parsed.query).get("page", ["1"])[0])
                    dialogs, total = archive.list(page)
                    rows = "".join(f'<tr><td><a href="/dialogs/{quote(item.dialog_id)}">{escape(item.dialog_id)}</a></td><td>{escape(item.chat_id)}</td><td>{escape(item.source)}</td><td>{escape(item.started_at)}</td><td>{item.message_count}</td></tr>' for item in dialogs)
                    links = "".join(f'<a href="/?page={number}">{number}</a>' for number in range(1, total + 1))
                    self._send(HTTPStatus.OK, _layout("Диалоги", f'<p><a href="/tags">Теги меню →</a></p><h1>Диалоги</h1><table><tr><th>ID</th><th>Чат</th><th>Источник</th><th>Начат</th><th>Записей</th></tr>{rows}</table><nav class="pagination">{links}</nav>'))
                    return
                if parsed.path == "/tags":
                    self._send(
                        HTTPStatus.OK,
                        _layout("Теги меню", _tag_directory(archive.tags())),
                    )
                    return
                parts = parsed.path.strip("/").split("/")
                if len(parts) == 2 and parts[0] == "dialogs":
                    metadata, messages, files = archive.detail(parts[1])
                    links = "".join(f'<li><a href="/files/{quote(parts[1])}/{quote(item["relative_path"])}">{escape(item["relative_path"])}</a></li>' for item in files)
                    body = f'<p><a href="/">← Все диалоги</a></p><h1>{escape(parts[1])}</h1><details><summary>Метаданные</summary><pre>{escape(json.dumps(metadata, ensure_ascii=False, indent=2))}</pre></details><h2>Сообщения и системные записи</h2>{"".join(_message(item) for item in messages)}<h2>Снимки</h2>{"".join(_snapshot(item) for item in files)}<h2>Файлы</h2><ul>{links or "<li>Нет</li>"}</ul>'
                    self._send(HTTPStatus.OK, _layout(parts[1], body))
                    return
                if len(parts) >= 3 and parts[0] == "files":
                    source = archive.file(parts[1], "/".join(parts[2:]))
                    self._send(HTTPStatus.OK, source.read_bytes(), mimetypes.guess_type(source.name)[0] or "application/octet-stream")
                    return
            except (KeyError, ValueError):
                pass
            self._send(HTTPStatus.NOT_FOUND, _layout("Не найдено", "<h1>Не найдено</h1>"))
    return AdminHandler


def start(settings: Settings, database: Database) -> ThreadingHTTPServer | None:
    """Start alongside polling; blank ADMIN_PASSWORD leaves the private UI disabled."""
    if not settings.admin_password:
        return None
    server = ThreadingHTTPServer(
        (settings.admin_host, settings.admin_port),
        build_handler(DialogArchive(database, settings.dialog_log_dir), settings.admin_password),
    )
    server.daemon_threads = True
    return server
