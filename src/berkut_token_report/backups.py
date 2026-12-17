"""Daily verified copy of the archive, independent of the shadow check.

Every collector run checks whether today's copy exists and makes it when it does not, so a missed
or skipped shadow task never leaves a calendar day without a copy.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from berkut_token_report.config import Paths, Settings
from berkut_token_report.storage import db


def newest(paths: Paths, settings: Settings) -> Path | None:
    copies = sorted(settings.backup_dir(paths).glob("archive-*.db"), key=lambda p: p.stat().st_mtime)
    return copies[-1] if copies else None


def due(paths: Paths, settings: Settings) -> bool:
    """Today's copy (local calendar date) does not exist yet."""
    return not (settings.backup_dir(paths) / f"archive-{datetime.now().strftime('%Y%m%d')}.db").exists()


def daily_backup(paths: Paths, settings: Settings) -> Path:
    """A verified copy per day in the configured folder; older copies beyond `backup_keep` are removed."""
    folder = settings.backup_dir(paths)
    folder.mkdir(parents=True, exist_ok=True)
    conn = db.connect(paths.db)
    try:
        target = db.backup(conn, folder / f"archive-{datetime.now().strftime('%Y%m%d')}.db")
    finally:
        conn.close()
    keep = max(int(settings.raw.get("backup_keep", 14)), 1)
    daily = sorted(folder.glob("archive-[0-9]*.db"))
    for old in daily[:-keep]:
        old.unlink()
    return target
