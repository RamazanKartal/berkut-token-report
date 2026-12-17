"""Incremental reading of append-only JSONL files.

A cursor remembers how far a file was read (the byte after the last complete line),
which file it was (file id), and fingerprints of the first and of the last 64 KiB already
consumed. The next scan continues from there, or starts over when the file was truncated,
rewritten in place (same size, new modification time) or changed inside either window.
A change in the middle of a long file that also grows it is not detected here; the daily
shadow comparison (a fresh full scan) catches it. A final line without a newline is never
consumed: it may still be growing. Starting over is always safe: re-reading never changes
a total.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from berkut_token_report.core.normalization import file_identity, head_fingerprint

HEAD_BYTES = 65536


@dataclass(frozen=True)
class JsonlPlan:
    start: int  # byte offset to read from
    reset: bool  # the file is not the one the cursor describes: its state must be rebuilt
    reason: str
    file_id: str
    size: int
    mtime_ns: int


def plan_scan(path: Path, cursor: dict[str, Any] | None, full: bool) -> JsonlPlan | None:
    """Decide where to read from. None means nothing changed since the cursor."""
    file_id, size, mtime_ns = file_identity(path)
    if not cursor or full:
        return JsonlPlan(0, True, "full" if cursor else "new", file_id, size, mtime_ns)
    offset = int(cursor.get("offset", 0))
    if cursor.get("size") == size and cursor.get("mtime_ns") == mtime_ns and cursor.get("file_id") == file_id:
        if offset < size and not cursor.get("tail_final") and time.time() - mtime_ns / 1e9 > STABLE_SECONDS:
            # A last line without a newline in a file that has stopped changing: read it once more.
            return JsonlPlan(offset, False, "stable_tail", file_id, size, mtime_ns)
        return None
    if size < offset:
        return JsonlPlan(0, True, "truncated", file_id, size, mtime_ns)
    if size == cursor.get("size"):
        return JsonlPlan(0, True, "rewritten_same_size", file_id, size, mtime_ns)
    head_len = min(offset, HEAD_BYTES)
    if head_len and head_fingerprint(path, head_len) != cursor.get("head"):
        return JsonlPlan(0, True, "rewritten", file_id, size, mtime_ns)
    if offset > HEAD_BYTES and window_fingerprint(path, offset - HEAD_BYTES, HEAD_BYTES) != cursor.get("tail"):
        return JsonlPlan(0, True, "rewritten", file_id, size, mtime_ns)
    # Same leading bytes: a rename, an archive move or an append. Continue where we stopped.
    return JsonlPlan(offset, False, "append", file_id, size, mtime_ns)


MAX_LINE = 64 * 1024 * 1024  # longer lines are skipped (never a usage record; protects memory)


def bounded_lines(handle: IO[bytes]) -> Iterator[tuple[bytes | None, int, bool]]:
    """(line, bytes it took in the file, ends with a newline) for every line of `handle`.

    An over-long line comes back as None with its real length, its content unread. The length
    travels beside the line, never inside it, so no byte a log file can hold (a NUL left by a
    power cut, for example) can be mistaken for a marker."""
    while True:
        raw = handle.readline(MAX_LINE)
        if not raw:
            return
        if len(raw) == MAX_LINE and not raw.endswith(b"\n"):
            skipped = len(raw)
            more = b""
            while True:
                more = handle.readline(MAX_LINE)
                skipped += len(more)
                if not more or more.endswith(b"\n"):
                    break
            terminated = more.endswith(b"\n")
            yield None, skipped, terminated
            if not terminated:
                return
            continue
        yield raw, len(raw), raw.endswith(b"\n")


STABLE_SECONDS = 3600  # a file untouched this long is finished: a last line without newline is complete


def read_complete_lines(
    path: Path, start: int, *, final: bool = False, on_broken_tail: Callable[[bytes], None] | None = None
) -> Iterator[tuple[bytes | None, int]]:
    """Yield (line without newline, offset after it) for every newline-terminated line.

    An over-long line is yielded as None (skipped unread; the caller counts it). A last line without
    a newline is left for the next scan while the file may still grow. When `final` is set (the file
    has not changed for STABLE_SECONDS), such a line is accepted if it is complete JSON, so a record
    that is never followed by a newline is not lost when the source file later expires. One that is cut off
    goes to `on_broken_tail` instead, so the caller can report it."""
    with path.open("rb") as handle:
        handle.seek(start)
        position = start
        for raw, length, terminated in bounded_lines(handle):
            if not terminated:
                if final and raw is not None:
                    if _is_json(raw):
                        yield raw, position + length
                    elif on_broken_tail:
                        on_broken_tail(raw)
                return
            position += length
            yield (None if raw is None else raw[:-1]), position


def _is_json(raw: bytes) -> bool:
    try:
        json.loads(raw)
    except ValueError:
        return False
    return True


def is_final(plan: JsonlPlan) -> bool:
    return time.time() - plan.mtime_ns / 1e9 > STABLE_SECONDS


def finish_cursor(path: Path, plan: JsonlPlan, offset: int, state: dict[str, Any]) -> dict[str, Any]:
    head_len = min(offset, HEAD_BYTES)
    return {
        "offset": offset,
        "size": plan.size,
        "mtime_ns": plan.mtime_ns,
        "file_id": plan.file_id,
        "head": head_fingerprint(path, head_len) if head_len else "",
        "tail": window_fingerprint(path, offset - HEAD_BYTES, HEAD_BYTES) if offset > HEAD_BYTES else "",
        "tail_final": is_final(plan),  # the unterminated tail (if any) was already judged as final
        "state": state,
    }


def window_fingerprint(path: Path, start: int, length: int) -> str:
    with path.open("rb") as handle:
        handle.seek(start)
        return hashlib.sha256(handle.read(length)).hexdigest()
