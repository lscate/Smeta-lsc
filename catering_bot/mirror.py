"""Background mirroring of dialog directories to the remote archive.

The dialog journal is written from inside the Telegram handlers, so uploading there
would put a network round trip on the event loop and make a Drive outage look like a
broken bot. Instead the journal only marks a dialog as dirty; this worker drains the
marks on its own schedule and uploads in a thread.

Nothing here is required for the bot to work: with no storage configured the mirror is
inert, and an upload failure is logged and retried on the next sweep, never surfaced to
the manager and never allowed to delete the local copy.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from catering_bot.drive import (
    DialogStorage,
    DriveError,
    GoogleDriveStorage,
    MirrorReport,
    build_service,
)

logger = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 30.0


class DialogMirror:
    """Marks dialogs dirty, then sweeps them into the remote archive off the event loop."""

    def __init__(
        self,
        storage: DialogStorage | None,
        dialog_root: Path | str,
        *,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        service: Any = None,
    ):
        self.storage = storage
        self.dialog_root = Path(dialog_root)
        self.interval_seconds = interval_seconds
        # The raw Drive client, shared with the prompt loader so the customer's prompt
        # document can stay private to the folder instead of being link-shared.
        self.service = service
        self._dirty: set[str] = set()
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    @property
    def enabled(self) -> bool:
        return self.storage is not None

    def schedule(self, dialog_id: str) -> None:
        """Called from the journal on every write. Must stay cheap and never raise."""
        if not self.enabled or not dialog_id:
            return
        self._dirty.add(dialog_id)
        self._wake.set()

    async def sweep(self) -> list[MirrorReport]:
        """Mirror everything currently marked dirty. Returns one report per dialog."""
        if not self.enabled or not self._dirty:
            return []
        # Taken before the uploads: anything written meanwhile marks the dialog again.
        pending, self._dirty = sorted(self._dirty), set()
        reports = []
        for dialog_id in pending:
            try:
                report = await asyncio.to_thread(
                    self.storage.mirror_dialog, self.dialog_root / dialog_id
                )
            except Exception as error:  # noqa: BLE001 - a mirror must not kill the bot
                logger.warning(
                    "Зеркалирование диалога %s не удалось: %s", dialog_id, type(error).__name__
                )
                self._dirty.add(dialog_id)
                continue
            if not report.ok:
                # Keep it dirty: the local copy is intact and the next sweep retries.
                self._dirty.add(dialog_id)
            logger.info("Зеркалирование: %s", report)
            reports.append(report)
        return reports

    async def _wait_for_work(self) -> None:
        """Block until something is marked dirty, or the heartbeat is due.

        Deliberately `asyncio.wait` and not `asyncio.wait_for`: the latter reports a
        cancellation of the surrounding task as `TimeoutError`, which a heartbeat loop
        cannot tell from an ordinary tick — so the worker kept going round and could
        never be shut down.
        """
        waiter = asyncio.ensure_future(self._wake.wait())
        try:
            await asyncio.wait({waiter}, timeout=self.interval_seconds)
        finally:
            waiter.cancel()
        self._wake.clear()

    async def run(self) -> None:
        """Sweep whenever something is dirty, and at least every `interval_seconds`."""
        while True:
            await self._wait_for_work()
            await self.sweep()

    def start(self) -> None:
        if self.enabled and self._task is None:
            self._task = asyncio.create_task(self.run())

    async def stop(self) -> None:
        """Flush what is pending before the process goes away."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            # gather() rather than a bare await: shutdown must not depend on how the
            # worker happened to end.
            await asyncio.gather(task, return_exceptions=True)
        await self.sweep()


def build_mirror(settings) -> DialogMirror:
    """The mirror described by the settings, or an inert one.

    A missing or broken credential is not a reason to refuse to start: the bot keeps
    working on local storage and says so once, in the log.
    """
    root = settings.dialog_log_dir
    if not settings.drive_mirror_enabled:
        logger.info(
            "Google Drive не настроен, архив диалогов остаётся только локальным"
        )
        return DialogMirror(None, root)
    try:
        service = build_service(settings.google_service_account_file)
        storage = GoogleDriveStorage(service, settings.google_drive_folder_id)
    except DriveError as error:
        logger.warning("Google Drive недоступен, работаем локально: %s", error)
        return DialogMirror(None, root)
    return DialogMirror(
        storage, root,
        interval_seconds=settings.drive_mirror_interval_seconds,
        service=service,
    )
