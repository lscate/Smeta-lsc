from pathlib import Path

import pytest

from catering_bot.admin import DialogArchive, _tag_directory, build_handler, start
from catering_bot.config import Settings
from catering_bot.db import Database
from catering_bot.menu_tags import MenuTagCatalog

ROOT = Path(__file__).parents[1]


def make_dialog(database, dialog_id, chat_id, started_at="2026-09-10T00:00:00+00:00"):
    database.create_dialog(dialog_id, chat_id, "telegram", started_at)
    database.add_dialog_message(dialog_id, {
        "timestamp": "2026-09-10T00:00:01+00:00", "direction": "received",
        "kind": "text", "text": "Привет", "metadata": {},
    })


def test_archive_lists_newest_dialogs_by_pages_and_exposes_full_trace(tmp_path):
    database = Database(tmp_path / "archive.sqlite")
    for number in range(26):
        make_dialog(database, f"20260910_{number:02}", number)
    make_dialog(database, "20260911_trace", 99, "2026-09-11T00:00:00+00:00")
    database.add_dialog_message("20260911_trace", {
        "timestamp": "2026-09-11T00:00:02+00:00", "direction": "system",
        "kind": "llm_trace", "text": "LLM: order_update",
        "metadata": {"request": [{"role": "system", "content": "prompt"}],
                     "raw_response": "{\\\"client_name\\\": \\\"Анна\\\"}"},
    })
    archive = DialogArchive(database, tmp_path / "dialogs")

    first, pages = archive.list(1)
    metadata, messages, files = archive.detail("20260911_trace")

    assert len(first) == 25 and pages == 2
    assert first[0].dialog_id == "20260911_trace"
    assert metadata["chat_id"] == 99
    assert messages[-1]["metadata"]["raw_response"]
    assert files == []
    with pytest.raises(KeyError):
        archive.detail("../secret")


def test_admin_settings_are_private_by_default_and_password_is_required(tmp_path):
    # `Settings` reads the developer's own `.env`, so the password has to be blanked
    # explicitly. Without it this test started a real server on the configured port and
    # failed with «Address already in use» whenever the bot was running locally.
    settings = Settings(database_path=tmp_path / "db.sqlite", output_dir=tmp_path / "out",
                        dialog_log_dir=tmp_path / "dialogs", admin_password="")
    assert settings.admin_host == "127.0.0.1"
    assert start(settings, Database(settings.database_path)) is None


def test_handler_rejects_traversal_in_file_paths(tmp_path):
    database = Database(tmp_path / "archive.sqlite")
    make_dialog(database, "safe", 1)
    archive = DialogArchive(database, tmp_path / "dialogs")
    assert build_handler(archive, "secret")
    with pytest.raises(KeyError):
        archive.file("safe", "../outside")


def test_admin_renders_tag_directory_and_coverage(tmp_path):
    database = Database(tmp_path / "archive.sqlite")
    MenuTagCatalog(database).seed(ROOT / "data/menu_tags.json")

    html = _tag_directory(DialogArchive(database, tmp_path / "dialogs").tags())

    assert "Теги меню" in html
    assert "Средиземноморская" in html
    assert "требует подтвержденного состава" in html
