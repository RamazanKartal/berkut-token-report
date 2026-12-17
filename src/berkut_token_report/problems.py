"""Turns the known ways a user's files can be broken into a message that says which file and what to do.

Nothing is repaired here: no archive is deleted, created or restored without the user. Any error that is
not recognised stays what it is, so a bug in the program is never reported as a damaged file."""

from __future__ import annotations

import sqlite3
from contextlib import suppress
from datetime import datetime
from pathlib import Path

from berkut_token_report import scheduler
from berkut_token_report.config import Paths, SettingsError, load_settings
from berkut_token_report.i18n import tr
from berkut_token_report.storage import db


def explain(exc: BaseException, paths: Paths) -> str | None:
    """The message for the user (its first line stands alone), or None when the error is not a known one."""
    if isinstance(exc, SettingsError):
        return tr("{0}\n  Correct the file in a text editor and try again. The file was not touched.", exc)
    if isinstance(exc, db.RestoreError):
        return tr("Nothing was restored: {0}\n  The archive was not changed.\n{1}", exc, _way_back(paths))
    if isinstance(exc, db.SchemaTooNew):
        return str(exc)
    if not isinstance(exc, (sqlite3.Error, db.ArchiveEmpty)):
        return None
    if isinstance(exc, sqlite3.Error) and db.error_code(exc) in db.BUSY_CODES:
        return tr("Another process is using the archive now; try again shortly.\n  File: {0}", paths.db)
    # The providers keep SQLite files too, so the archive itself is asked before it is blamed.
    found = db.trouble(paths.db)
    if found is None and isinstance(exc, sqlite3.Error) and db.error_code(exc) == sqlite3.SQLITE_READONLY:
        found = (tr("cannot be written"), str(exc))
    if found is None:
        return None
    return _describe(paths, *found)


def archive_trouble(paths: Paths) -> str | None:
    """The same message without an exception at hand; None when the archive is fine, busy or not there."""
    found = db.trouble(paths.db)
    return _describe(paths, *found) if found else None


def _describe(paths: Paths, kind: str, reason: str) -> str:
    text = tr(
        "Archive {0}: {1}\n  File: {2}\n  Reason: {3}\n  The file was not touched.",
        kind,
        paths.db.name,
        paths.db,
        reason,
    )
    # A file that cannot be opened may be fine: a permission or a disk problem is not solved by a restore.
    return f"{text}\n{_way_back(paths, damaged=True)}" if kind == tr("damaged") else text


def _way_back(paths: Paths, *, damaged: bool = False) -> str:
    folders = [paths.backups]
    with suppress(SettingsError):  # reported on its own; the default folder is still searched
        folders.insert(0, load_settings(paths).backup_dir(paths))
    copy = newest_valid_backup(folders)
    if copy is None:
        text = tr("  No valid backup found. Folder searched: {0}", ", ".join(dict.fromkeys(map(str, folders))))
        if not damaged:
            return text
        return tr(
            "{0}\n  If you have no backup elsewhere either, to start again: move {1} (with the -wal and -shm files\n  beside it, if any) to another folder, do not delete it. Then:\n    {2}\n  Only records that the tools still keep will come back; older usage they deleted will not be in the new archive.",
            text,
            paths.db.name,
            scheduler.command(paths, "collect", "--full"),
        )
    when = datetime.fromtimestamp(copy.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
    return tr(
        "  Newest valid backup ({0}): {1}\n  To restore it (the current archive is kept beside it):\n    {2}",
        when,
        copy,
        scheduler.command(paths, "restore", str(copy)),
    )


def newest_valid_backup(folders: list[Path]) -> Path | None:
    copies = {path for folder in folders for path in folder.glob("archive-*.db")}
    for path in sorted(copies, key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            db.check_copy(path, immutable=True)
        except db.RestoreError, db.SchemaTooNew:
            continue
        return path
    return None
