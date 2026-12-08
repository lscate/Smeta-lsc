import json

from catering_bot.db import Database
from catering_bot.dialog_log import DialogLog


def test_dialog_log_keeps_messages_and_files_in_one_restricted_directory(tmp_path):
    database = Database(tmp_path / "archive.sqlite")
    log = DialogLog(tmp_path / "dialogs", database)
    dialog_id = log.start(123)
    log.message(dialog_id, direction="received", text="Здравствуйте")
    received = log.received_file(dialog_id, "request.txt", b"request")
    sent = log.sent_file(dialog_id, received, metadata={"caption": "reply"})

    dialog_path = log.path(dialog_id)
    entries = [
        json.loads(line)
        for line in (dialog_path / "messages.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert (dialog_path / "metadata.json").exists()
    assert received.parent.name == "received"
    assert sent.parent.name == "sent"
    assert {entry["direction"] for entry in entries} == {"received", "sent"}
    assert dialog_path.stat().st_mode & 0o777 == 0o700
    assert received.stat().st_mode & 0o777 == 0o600
    dialog, stored_messages, stored_files = database.dialog_detail(dialog_id)
    assert dialog and len(stored_messages) == 3 and len(stored_files) == 2
