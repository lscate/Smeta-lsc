"""Mirror of the dialog archive into the customer's Google Drive folder.

The archive under `runtime/dialogs/` holds passport scans and contracts, so this module
is written to be dull and verifiable rather than clever:

* it never makes anything public and never touches sharing permissions — the target
  folder has to be shared with the service account by hand, out of band;
* it is idempotent: a file already in Drive with the same MD5 is not uploaded again,
  so running the mirror twice costs listings and nothing else;
* every upload is confirmed by reading `md5Checksum` and `size` back from Drive, and a
  mismatch is an error rather than a silent success;
* it never deletes the local copy. Local storage stays the source of truth until the
  customer has agreed a retention policy (see AGENTS.md).

Credentials come from a service-account JSON file named in `.env` and kept out of Git.
`googleapiclient` is imported lazily so that the bot, the tests and the CLI all keep
working when the integration is not configured.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

FOLDER_MIME = "application/vnd.google-apps.folder"
DOCUMENT_MIME = "application/vnd.google-apps.document"
DEFAULT_MIME = "application/octet-stream"

# Explicit, because Drive guesses badly and a wrong type makes a PDF unopenable.
MIME_TYPES = {
    ".json": "application/json",
    ".jsonl": "application/x-ndjson",
    ".txt": "text/plain",
    ".csv": "text/csv",
    ".html": "text/html",
    ".pdf": "application/pdf",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".heic": "image/heic",
}

# Drive file and folder ids, kept next to the dialog so a re-run is cheap. Never mirrored.
STATE_FILE = ".drive.json"

SCOPES = ("https://www.googleapis.com/auth/drive",)

RETRY_STATUSES = frozenset({403, 429, 500, 502, 503, 504})
MAX_ATTEMPTS = 5


class DriveError(RuntimeError):
    pass


@dataclass
class MirrorReport:
    """What one dialog cost. Deliberately counts only — names may carry client data."""

    dialog_id: str
    folder_id: str | None = None
    uploaded: int = 0
    unchanged: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return self.failed == 0

    def __str__(self) -> str:
        return (
            f"{self.dialog_id}: загружено {self.uploaded}, "
            f"без изменений {self.unchanged}, ошибок {self.failed}"
        )


class DialogStorage(Protocol):
    """What the bot needs from a remote archive. Keeps Drive out of the dialog layer."""

    def mirror_dialog(self, dialog_dir: Path) -> MirrorReport: ...


def md5_of(path: Path) -> str:
    digest = hashlib.md5()  # noqa: S324 - Drive reports MD5; this only compares to it
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def mime_type_of(path: Path) -> str:
    return MIME_TYPES.get(path.suffix.casefold(), DEFAULT_MIME)


def folder_id_from(value: str) -> str:
    """Accept either a bare folder id or the full Drive URL the customer sent."""
    value = value.strip()
    if "/folders/" in value:
        value = value.split("/folders/", 1)[1]
    return value.split("?", 1)[0].split("/", 1)[0]


def escape_query(value: str) -> str:
    """Drive query literals are single-quoted; a client name may contain an apostrophe."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def build_service(credentials_path: Path | str):
    """A Drive v3 client for the service account. Imported lazily and on purpose."""
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
    except ImportError as error:  # pragma: no cover - depends on the environment
        raise DriveError(
            "Не установлены google-api-python-client и google-auth. "
            "Установите зависимости проекта или отключите GOOGLE_DRIVE_FOLDER_ID."
        ) from error
    path = Path(credentials_path)
    if not path.is_file():
        raise DriveError(f"Не найден файл сервисного аккаунта: {path}")
    if path.stat().st_mode & 0o077:
        logger.warning(
            "Файл сервисного аккаунта доступен не только владельцу: %s", path
        )
    credentials = service_account.Credentials.from_service_account_file(
        str(path), scopes=list(SCOPES)
    )
    return build("drive", "v3", credentials=credentials, cache_discovery=False)


def _default_media(path: Path, mime_type: str):  # pragma: no cover - thin wrapper
    from googleapiclient.http import MediaFileUpload

    return MediaFileUpload(str(path), mimetype=mime_type, resumable=path.stat().st_size > 5_000_000)


class GoogleDriveStorage:
    """Idempotent mirror of `runtime/dialogs/<dialog_id>/` into one Drive folder."""

    def __init__(
        self,
        service: Any,
        root_folder_id: str,
        *,
        media_factory: Callable[[Path, str], Any] = _default_media,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.service = service
        self.root_folder_id = folder_id_from(root_folder_id)
        self.media_factory = media_factory
        self.sleep = sleep
        self._folders: dict[tuple[str, str], str] = {}

    # ----------------------------------------------------------------- transport

    def _execute(self, request: Any) -> Any:
        """Run one API call, retrying the statuses Drive uses for backpressure."""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                return request.execute()
            except Exception as error:  # noqa: BLE001 - googleapiclient raises HttpError
                status = getattr(getattr(error, "resp", None), "status", None)
                if status not in RETRY_STATUSES or attempt == MAX_ATTEMPTS:
                    raise DriveError(f"Google Drive вернул ошибку: {error}") from error
                delay = min(2.0 ** attempt, 30.0)
                logger.warning(
                    "Google Drive %s, повтор %d/%d через %.0f с", status, attempt,
                    MAX_ATTEMPTS, delay,
                )
                self.sleep(delay)
        raise DriveError("Google Drive недоступен")  # pragma: no cover - unreachable

    def _find(self, name: str, parent_id: str, *, folder: bool = False) -> dict | None:
        query = (
            f"name = '{escape_query(name)}' and '{escape_query(parent_id)}' in parents "
            "and trashed = false"
        )
        if folder:
            query += f" and mimeType = '{FOLDER_MIME}'"
        response = self._execute(
            self.service.files().list(
                q=query,
                fields="files(id, name, md5Checksum, size, mimeType)",
                pageSize=10,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
        )
        files = response.get("files") or []
        return files[0] if files else None

    def folder(self, name: str, parent_id: str) -> str:
        """Find or create one subfolder. Cached, so a re-run does not re-list it."""
        key = (parent_id, name)
        if key in self._folders:
            return self._folders[key]
        found = self._find(name, parent_id, folder=True)
        if found:
            self._folders[key] = found["id"]
            return found["id"]
        created = self._execute(
            self.service.files().create(
                body={"name": name, "mimeType": FOLDER_MIME, "parents": [parent_id]},
                fields="id",
                supportsAllDrives=True,
            )
        )
        self._folders[key] = created["id"]
        return created["id"]

    # -------------------------------------------------------------------- upload

    def upload(self, path: Path, parent_id: str, *, known_md5: str | None = None) -> str:
        """Create or update one file and confirm what Drive actually stored."""
        local_md5 = md5_of(path)
        mime_type = mime_type_of(path)
        existing = self._find(path.name, parent_id)
        if existing and (existing.get("md5Checksum") or known_md5) == local_md5:
            return existing["id"]

        media = self.media_factory(path, mime_type)
        if existing:
            result = self._execute(
                self.service.files().update(
                    fileId=existing["id"],
                    media_body=media,
                    body={"mimeType": mime_type},
                    fields="id, md5Checksum, size",
                    supportsAllDrives=True,
                )
            )
        else:
            result = self._execute(
                self.service.files().create(
                    body={"name": path.name, "parents": [parent_id], "mimeType": mime_type},
                    media_body=media,
                    fields="id, md5Checksum, size",
                    supportsAllDrives=True,
                )
            )
        self._confirm(path, local_md5, result)
        return result["id"]

    def _confirm(self, path: Path, local_md5: str, result: dict) -> None:
        """A response with an id is not proof the bytes arrived."""
        remote_md5 = result.get("md5Checksum")
        remote_size = result.get("size")
        if remote_md5 is None or remote_size is None:
            result = self._execute(
                self.service.files().get(
                    fileId=result["id"], fields="id, md5Checksum, size",
                    supportsAllDrives=True,
                )
            )
            remote_md5 = result.get("md5Checksum")
            remote_size = result.get("size")
        if remote_md5 != local_md5 or int(remote_size or -1) != path.stat().st_size:
            raise DriveError(
                f"Загруженный файл не совпал с локальным (id {result.get('id')}). "
                "Локальная копия сохранена, повторите загрузку."
            )

    # -------------------------------------------------------------------- mirror

    def mirror_dialog(self, dialog_dir: Path) -> MirrorReport:
        """Mirror one dialog directory whole: metadata, journal, received and sent files."""
        dialog_dir = Path(dialog_dir)
        report = MirrorReport(dialog_id=dialog_dir.name)
        if not dialog_dir.is_dir():
            report.failed += 1
            report.errors.append("каталог диалога не найден")
            return report

        state = self._read_state(dialog_dir)
        report.folder_id = self.folder(dialog_dir.name, self.root_folder_id)
        parents = {".": report.folder_id}
        for path in dialog_files(dialog_dir):
            relative = path.relative_to(dialog_dir).as_posix()
            parent_key = path.parent.relative_to(dialog_dir).as_posix() or "."
            if parent_key not in parents:
                parents[parent_key] = self.folder(parent_key, report.folder_id)
            known = state.get(relative, {})
            local_md5 = md5_of(path)
            if known.get("md5") == local_md5 and known.get("id"):
                report.unchanged += 1
                continue
            try:
                file_id = self.upload(path, parents[parent_key], known_md5=known.get("md5"))
            except DriveError as error:
                report.failed += 1
                # The path, not the name: a document is named after the client.
                report.errors.append(f"{relative}: {error}")
                logger.warning("Не удалось зеркалировать %s/%s", dialog_dir.name, relative)
                continue
            state[relative] = {"id": file_id, "md5": local_md5, "size": path.stat().st_size}
            report.uploaded += 1
        state["."] = {"id": report.folder_id, "md5": "", "size": 0}
        self._write_state(dialog_dir, state)
        return report

    @staticmethod
    def _read_state(dialog_dir: Path) -> dict[str, dict]:
        path = dialog_dir / STATE_FILE
        if not path.is_file():
            return {}
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            logger.warning("Повреждён %s, зеркалирование начнётся заново", STATE_FILE)
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _write_state(dialog_dir: Path, state: dict[str, dict]) -> None:
        path = dialog_dir / STATE_FILE
        path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        os.chmod(path, 0o600)


def dialog_files(dialog_dir: Path) -> Iterator[Path]:
    """Every file of a dialog worth mirroring, in a stable order."""
    for path in sorted(dialog_dir.rglob("*")):
        if path.is_file() and path.name != STATE_FILE:
            yield path


def export_google_doc(service: Any, document_id: str) -> str:
    """Plain text of a Google Doc read as the service account.

    Lets the prompt document stay private to the customer's folder instead of being
    shared with anyone who has the link, which the anonymous `?export=txt` URL requires.
    """
    content = service.files().export(fileId=document_id, mimeType="text/plain").execute()
    return content.decode("utf-8") if isinstance(content, bytes) else str(content)
