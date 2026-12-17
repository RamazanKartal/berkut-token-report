"""Shared helpers: timestamps, local days, opaque ids, project labels, file identity."""

from __future__ import annotations

import hashlib
import os
from datetime import UTC, datetime, tzinfo
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import unquote, urlparse

from berkut_token_report.i18n import tr

# Usage of these tools cannot predate 2020 or lie beyond 2100; a value outside is damage, and on
# Windows a pre-1970 value cannot even be turned into a local day.
TS_MIN, TS_MAX = 1_577_836_800.0, 4_102_444_800.0


def plausible_ts(ts: float) -> bool:
    return TS_MIN <= ts < TS_MAX


def parse_ts(value: str) -> float:
    """ISO-8601 timestamp (with Z or an offset) to epoch seconds. Naive or implausible values are rejected."""
    if not isinstance(value, str):
        raise ValueError(tr("time stamp is not text: {0}", type(value).__name__))
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError(tr("time stamp without a time zone: {0!r}", value))
    ts = stamp.timestamp()
    if not plausible_ts(ts):
        raise ValueError(tr("impossible time stamp: {0!r}", value))
    return ts


def local_parts(ts: float, tz: tzinfo | None) -> tuple[str, int, int]:
    """(local day YYYY-MM-DD, local hour, UTC offset in minutes) for an epoch timestamp."""
    stamp = datetime.fromtimestamp(ts, UTC).astimezone(tz)
    offset = stamp.utcoffset()
    return stamp.date().isoformat(), stamp.hour, int(offset.total_seconds() // 60) if offset else 0


def opaque(*parts: str) -> str:
    """Stable 16-hex pseudonym for a session or request id; the original is never stored."""
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:16]


def project_label(location: str | None) -> str | None:
    """Last folder name of a working directory path or file:// URI."""
    if not location:
        return None
    text = location.strip()
    if text.startswith("file:"):
        text = unquote(urlparse(text).path)
    text = text.rstrip("/\\")
    if not text:
        return None
    name = (
        PureWindowsPath(text).name if ("\\" in text or (len(text) > 1 and text[1] == ":")) else PurePosixPath(text).name
    )
    return name or None


def file_identity(path: Path) -> tuple[str, int, int]:
    """(file id, size, mtime in ns). The id survives renames and changes when a file is replaced."""
    info = os.stat(path)
    return f"{info.st_dev}:{info.st_ino}", info.st_size, info.st_mtime_ns


def head_fingerprint(path: Path, length: int) -> str:
    """SHA-256 of the first `length` bytes: detects a file rewritten in place with the same size."""
    with path.open("rb") as handle:
        return hashlib.sha256(handle.read(length)).hexdigest()
