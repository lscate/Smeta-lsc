"""Consistent, private snapshots of both v2 SQLite databases on the temporary host."""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKUPS = ROOT / "backups"
DATABASES = ("v2.sqlite3", "v2_bot_state.sqlite3")


def main() -> None:
    BACKUPS.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    for name in DATABASES:
        source_path = ROOT / "runtime" / name
        target_path = BACKUPS / f"{name}.{stamp}"
        source = sqlite3.connect(f"file:{source_path}?mode=ro", uri=True)
        target = sqlite3.connect(target_path)
        try:
            source.backup(target)
            assert target.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        finally:
            target.close()
            source.close()
        target_path.chmod(0o600)
        digest = hashlib.sha256(target_path.read_bytes()).hexdigest()
        checksum_path = target_path.with_name(target_path.name + ".sha256")
        checksum_path.write_text(f"{digest}  {target_path.name}\n")
        checksum_path.chmod(0o600)
        print(target_path)


if __name__ == "__main__":
    main()
