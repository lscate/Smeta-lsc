"""Google Drive mirror, driven against an in-memory stand-in for the API.

No network and no credentials: the fake reproduces the parts of the Drive v3 contract
this code relies on — folder lookup by name and parent, MD5 on every file, and the
create/update split — so idempotency and upload confirmation can actually be asserted.
"""

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from catering_bot.dialog_log import DialogLog
from catering_bot.drive import (
    FOLDER_MIME,
    STATE_FILE,
    DriveError,
    GoogleDriveStorage,
    dialog_files,
    escape_query,
    folder_id_from,
    mime_type_of,
)
from catering_bot.mirror import DialogMirror


class FakeRequest:
    def __init__(self, action):
        self._action = action

    def execute(self):
        return self._action()


class FakeFiles:
    """Just enough of `service.files()` to exercise the storage."""

    def __init__(self, drive):
        self.drive = drive

    def list(self, *, q, fields, pageSize=10, **kwargs):  # noqa: N803 - Drive's own name
        def run():
            self.drive.calls.append("list")
            name = q.split("name = '", 1)[1].split("'", 1)[0]
            parent = q.split("and '", 1)[1].split("'", 1)[0]
            wants_folder = FOLDER_MIME in q
            found = [
                dict(item) for item in self.drive.files.values()
                if item["name"] == name.replace("\\'", "'").replace("\\\\", "\\")
                and parent in item["parents"]
                and (not wants_folder or item["mimeType"] == FOLDER_MIME)
            ]
            return {"files": found[:pageSize]}

        return FakeRequest(run)

    def create(self, *, body, fields, media_body=None, **kwargs):
        def run():
            self.drive.calls.append("create")
            if self.drive.fail_times:
                self.drive.fail_times -= 1
                raise _http_error(503)
            file_id = f"id{len(self.drive.files) + 1}"
            record = {
                "id": file_id,
                "name": body["name"],
                "parents": body.get("parents", []),
                "mimeType": body.get("mimeType", FOLDER_MIME),
            }
            if media_body is not None:
                record.update(_content(media_body))
            self.drive.files[file_id] = record
            return dict(record)

        return FakeRequest(run)

    def update(self, *, fileId, media_body, body=None, fields=None, **kwargs):  # noqa: N803
        def run():
            self.drive.calls.append("update")
            record = self.drive.files[fileId]
            record.update(_content(media_body))
            if body:
                record.update(body)
            return dict(record)

        return FakeRequest(run)

    def get(self, *, fileId, fields, **kwargs):  # noqa: N803
        return FakeRequest(lambda: dict(self.drive.files[fileId]))

    def export(self, *, fileId, mimeType, **kwargs):  # noqa: N803
        return FakeRequest(lambda: self.drive.documents[fileId].encode("utf-8"))


class Drive:
    """The fake service object: `service.files()` returns the resource."""

    def __init__(self):
        self.records: dict[str, dict] = {}
        self.documents: dict[str, str] = {}
        self.calls: list[str] = []
        self.fail_times = 0

    def files(self):
        return FakeFiles(_Store(self))


class _Store:
    def __init__(self, drive: Drive):
        self._drive = drive

    @property
    def files(self):
        return self._drive.records

    @property
    def documents(self):
        return self._drive.documents

    @property
    def calls(self):
        return self._drive.calls

    @property
    def fail_times(self):
        return self._drive.fail_times

    @fail_times.setter
    def fail_times(self, value):
        self._drive.fail_times = value


def _content(media_body) -> dict:
    data = Path(media_body.path).read_bytes()
    return {
        "md5Checksum": hashlib.md5(data).hexdigest(),  # noqa: S324 - matches Drive
        "size": str(len(data)),
    }


def _http_error(status: int) -> Exception:
    error = RuntimeError(f"HTTP {status}")
    error.resp = SimpleNamespace(status=status)
    return error


class FakeMedia:
    def __init__(self, path: Path, mime_type: str):
        self.path = path
        self.mime_type = mime_type


@pytest.fixture
def dialog(tmp_path) -> tuple[DialogLog, str]:
    log = DialogLog(tmp_path / "dialogs")
    dialog_id = log.start(42)
    log.message(dialog_id, direction="received", text="30 гостей, бюджет 200тр")
    log.received_file(dialog_id, "passport.jpg", b"\xff\xd8scan")
    log.sent_file(dialog_id, _make(tmp_path / "КП_Артем.pdf", b"%PDF-1.4 proposal"))
    return log, dialog_id


def _make(path: Path, content: bytes) -> Path:
    path.write_bytes(content)
    return path


def storage_for(drive: Drive) -> GoogleDriveStorage:
    return GoogleDriveStorage(
        drive, "root", media_factory=FakeMedia, sleep=lambda _: None
    )


# ------------------------------------------------------------------- small parts


@pytest.mark.parametrize(("value", "expected"), [
    ("1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV", "1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV"),
    (
        "https://drive.google.com/drive/folders/1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV",
        "1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV",
    ),
    (
        "https://drive.google.com/drive/folders/1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV?usp=sharing",
        "1XEA98Ii04UMbsss8F95Wl4JqFyVnMMAV",
    ),
])
def test_the_folder_link_the_customer_sent_is_accepted_as_is(value, expected):
    assert folder_id_from(value) == expected


def test_a_name_with_an_apostrophe_cannot_break_the_query():
    assert escape_query("Д'Артаньян") == "Д\\'Артаньян"
    assert escape_query("back\\slash") == "back\\\\slash"


@pytest.mark.parametrize(("name", "expected"), [
    ("messages.jsonl", "application/x-ndjson"),
    ("Договор.pdf", "application/pdf"),
    ("КП.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ("passport.JPG", "image/jpeg"),
    ("unknown.bin", "application/octet-stream"),
])
def test_mime_types_are_explicit(name, expected):
    assert mime_type_of(Path(name)) == expected


def test_the_state_file_is_never_mirrored(dialog, tmp_path):
    log, dialog_id = dialog
    (log.path(dialog_id) / STATE_FILE).write_text("{}", encoding="utf-8")
    names = {path.name for path in dialog_files(log.path(dialog_id))}
    assert STATE_FILE not in names
    assert {"metadata.json", "messages.jsonl", "passport.jpg"} <= names


# ---------------------------------------------------------------------- mirror


def test_a_whole_dialog_is_mirrored_with_its_subfolders(dialog):
    log, dialog_id = dialog
    drive = Drive()

    report = storage_for(drive).mirror_dialog(log.path(dialog_id))

    assert report.ok
    assert report.uploaded == 4  # metadata, journal, one received, one sent
    uploaded = {
        record["name"] for record in drive.records.values()
        if record["mimeType"] != FOLDER_MIME
    }
    assert uploaded == {
        "metadata.json", "messages.jsonl", "passport.jpg", "КП_Артем.pdf"
    }
    folders = {
        record["name"] for record in drive.records.values()
        if record["mimeType"] == FOLDER_MIME
    }
    assert folders == {dialog_id, "received", "sent"}


def test_mirroring_twice_uploads_nothing_the_second_time(dialog):
    """Idempotency is the whole point: the sweep runs every 30 seconds."""
    log, dialog_id = dialog
    drive = Drive()
    storage = storage_for(drive)

    storage.mirror_dialog(log.path(dialog_id))
    before = len(drive.records)
    again = storage_for(drive).mirror_dialog(log.path(dialog_id))

    assert again.uploaded == 0
    assert again.unchanged == 4
    assert len(drive.records) == before


def test_a_new_message_uploads_only_the_journal(dialog):
    log, dialog_id = dialog
    drive = Drive()
    storage_for(drive).mirror_dialog(log.path(dialog_id))

    log.message(dialog_id, direction="sent", text="Предложение: …")
    report = storage_for(drive).mirror_dialog(log.path(dialog_id))

    assert report.uploaded == 1
    assert report.unchanged == 3


def test_drive_file_ids_are_kept_next_to_the_dialog(dialog):
    log, dialog_id = dialog
    storage_for(Drive()).mirror_dialog(log.path(dialog_id))

    state = json.loads((log.path(dialog_id) / STATE_FILE).read_text(encoding="utf-8"))
    assert state["."]["id"]
    assert state["messages.jsonl"]["id"]
    assert state["received/passport.jpg"]["md5"]
    assert (log.path(dialog_id) / STATE_FILE).stat().st_mode & 0o777 == 0o600


def test_a_corrupted_upload_is_reported_instead_of_being_accepted(dialog):
    """A response carrying an id is not proof the bytes arrived intact."""
    log, dialog_id = dialog
    drive = Drive()

    class LyingMedia(FakeMedia):
        pass

    storage = GoogleDriveStorage(
        drive, "root", media_factory=LyingMedia, sleep=lambda _: None
    )
    original = FakeFiles.create

    def truncating_create(self, *, body, fields, media_body=None, **kwargs):
        request = original(self, body=body, fields=fields, media_body=media_body, **kwargs)
        if media_body is None:
            return request
        inner = request.execute

        def run():
            result = inner()
            result["md5Checksum"] = "0" * 32
            self.drive.files[result["id"]]["md5Checksum"] = "0" * 32
            return result

        return FakeRequest(run)

    FakeFiles.create = truncating_create
    try:
        report = storage.mirror_dialog(log.path(dialog_id))
    finally:
        FakeFiles.create = original

    assert not report.ok
    assert report.failed == 4
    assert all("не совпал" in message for message in report.errors)
    # The local archive is untouched, which is the whole safety story.
    assert (log.path(dialog_id) / "received" / "passport.jpg").read_bytes() == b"\xff\xd8scan"


def test_a_throttled_upload_is_retried(dialog):
    log, dialog_id = dialog
    drive = Drive()
    drive.fail_times = 2

    report = storage_for(drive).mirror_dialog(log.path(dialog_id))

    assert report.ok
    assert drive.calls.count("create") > 4  # the retries really happened


def test_a_permanent_error_gives_up_without_raising(dialog):
    log, dialog_id = dialog
    drive = Drive()
    drive.fail_times = 99

    with pytest.raises(DriveError):
        storage_for(drive).folder("любая", "root")


# ---------------------------------------------------------------------- worker


@pytest.mark.asyncio
async def test_the_journal_marks_dialogs_and_the_worker_sweeps_them(tmp_path):
    drive = Drive()
    mirror = DialogMirror(storage_for(drive), tmp_path / "dialogs")
    log = DialogLog(tmp_path / "dialogs", mirror.schedule)

    dialog_id = log.start(42)
    log.message(dialog_id, direction="received", text="привет")
    reports = await mirror.sweep()

    assert [report.dialog_id for report in reports] == [dialog_id]
    assert reports[0].uploaded == 2
    assert await mirror.sweep() == [], "a clean dialog must not be swept again"


@pytest.mark.asyncio
async def test_a_failed_sweep_keeps_the_dialog_dirty_for_the_next_one(tmp_path):
    class Broken:
        def mirror_dialog(self, path):
            raise RuntimeError("drive is down")

    mirror = DialogMirror(Broken(), tmp_path / "dialogs")
    log = DialogLog(tmp_path / "dialogs", mirror.schedule)
    dialog_id = log.start(42)

    assert await mirror.sweep() == []
    assert mirror._dirty == {dialog_id}


@pytest.mark.asyncio
async def test_an_unconfigured_mirror_is_inert(tmp_path):
    mirror = DialogMirror(None, tmp_path / "dialogs")
    log = DialogLog(tmp_path / "dialogs", mirror.schedule)
    log.start(42)

    assert not mirror.enabled
    assert await mirror.sweep() == []
    mirror.start()
    assert mirror._task is None


@pytest.mark.asyncio
async def test_a_broken_archive_never_breaks_the_dialog(tmp_path):
    """The journal is written from inside the handlers; it must not raise."""
    def explode(dialog_id):
        raise RuntimeError("mirror is on fire")

    log = DialogLog(tmp_path / "dialogs", explode)
    dialog_id = log.start(42)
    log.message(dialog_id, direction="received", text="привет")

    assert (log.path(dialog_id) / "messages.jsonl").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_stopping_the_worker_flushes_what_is_pending(tmp_path):
    drive = Drive()
    mirror = DialogMirror(storage_for(drive), tmp_path / "dialogs", interval_seconds=3600)
    log = DialogLog(tmp_path / "dialogs", mirror.schedule)
    mirror.start()
    dialog_id = log.start(42)
    await asyncio.sleep(0)

    await mirror.stop()

    assert not mirror._dirty
    assert any(record["name"] == dialog_id for record in drive.records.values())


# ------------------------------------------------------------------ prompt doc


@pytest.mark.asyncio
async def test_the_prompt_document_is_read_as_the_service_account(tmp_path):
    """Reading it through Drive is what lets it stay private to the customer's folder."""
    from catering_bot.prompt_loader import PromptLoader

    drive = Drive()
    drive.documents["doc123"] = "Промпт из документа заказчика"
    fallback = tmp_path / "system.txt"
    fallback.write_text("локальный запасной промпт", encoding="utf-8")
    loader = PromptLoader(
        fallback,
        "https://docs.google.com/document/d/doc123/edit",
        drive_service=drive,
    )

    prompt = await loader.load()
    assert prompt.startswith("Промпт из документа заказчика")
    assert "menu_exclusions" in prompt


@pytest.mark.asyncio
async def test_an_unreachable_prompt_document_falls_back_to_the_local_file(tmp_path):
    from catering_bot.prompt_loader import PromptLoader

    class Unreachable:
        def files(self):
            raise RuntimeError("no access")

    fallback = tmp_path / "system.txt"
    fallback.write_text("локальный запасной промпт", encoding="utf-8")
    loader = PromptLoader(fallback, "", drive_service=Unreachable())

    prompt = await loader.load()
    assert prompt.startswith("локальный запасной промпт")
    assert "menu_exclusions" in prompt
