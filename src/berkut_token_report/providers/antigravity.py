"""Google Antigravity conversations (Desktop, CLI and IDE folders), one SQLite file each.

Decoding, checked against real conversations (docs/ACCOUNTING.md) and pinned by tests:
- The usage message sits at `gen_metadata.data` #1.#4 (per attempt: #1.#17[].#2) and at
  `steps.metadata` #9. Fields: 1 = model enum (always >= 1000, equal to the row's model enum;
  NOT a token count), 2 = input not served from cache, 3 = total output, 5 = cache read,
  9 = thinking, 10 = visible response, 11 = response id. Field 9 + field 10 == field 3 in every
  record, so thinking is never added on top. Cache read exceeds field 2 in most records, so
  the two are disjoint. Field 4 (cache write) did not occur.
- The response id is the identity: the same id in the Desktop and IDE folders is one response.
- A response present in both tables with equal counters is verified; in one table only it is
  single-source; with different counters it is uncertain and logged as a conflict.
- Time comes from the step row, never from the file's modification time.

Source databases are opened read-only and immutable. When a WAL file holds data, the database
and its WAL are copied to a private folder first, so nothing is ever written next to a live
conversation. A read is accepted only if the files did not change while they were read or
copied; otherwise it is retried, and after three attempts the file is reported as an error and
read again in the next run.
"""

from __future__ import annotations

import shutil
import sqlite3
import tempfile
import time
from pathlib import Path
from typing import Any

from berkut_token_report.config import data_home, source_home
from berkut_token_report.core.normalization import opaque, plausible_ts, project_label
from berkut_token_report.i18n import tr
from berkut_token_report.models import SINGLE_SOURCE, TIME_GUESSED, UNCERTAIN, VERIFIED, ScanResult, UsageEvent
from berkut_token_report.providers.discovery import find
from berkut_token_report.providers.protowire import WireError, fields, first_bytes, first_int, first_text

NAME = "antigravity"
FOLDERS = ("antigravity", "antigravity-cli", "antigravity-ide")
READ_ATTEMPTS = 3
Counters = tuple[int, int, int, int, int]  # input, cache read, cache write, output, thinking


def _usage(blob: bytes) -> tuple[Counters, str, int | None]:
    message = fields(blob)
    out = first_int(message, 3) or 0
    counters = (
        first_int(message, 2) or 0,
        first_int(message, 5) or 0,
        first_int(message, 4) or 0,
        out,
        min(first_int(message, 9) or 0, out),
    )
    if any(value >= 2**53 for value in counters):
        raise WireError(tr("impossible counter"))  # counted as a bad record, never stored
    return counters, first_text(message, 11), first_int(message, 1)


def _timestamp(blob: bytes | None) -> float | None:
    if not blob:
        return None
    message = fields(blob)
    seconds = first_int(message, 1)
    if not seconds:
        return None
    ts = seconds + (first_int(message, 2) or 0) / 1e9
    return ts if plausible_ts(ts) else None  # a damaged time is no time: the row falls back or is counted


def _blob(value: object) -> bytes:
    """A column value that must be a BLOB. SQLite does not enforce column types: an integer here would
    make bytes() allocate that many zero bytes, and text would abort the whole file."""
    if isinstance(value, bytes | bytearray | memoryview):
        return bytes(value)
    raise WireError(f"not a blob: {type(value).__name__}")


def _wal_state(path: Path) -> list[int]:
    """Size and time of the write-ahead log, empty without one. Antigravity can remove it at any moment; that
    must not look as if the database itself had vanished."""
    try:
        info = path.with_name(path.name + "-wal").stat()
    except FileNotFoundError:
        return []
    return [info.st_size, info.st_mtime_ns]


class AntigravityProvider:
    name = NAME

    def __init__(self, roots: list[Path] | None = None, scratch: Path | None = None) -> None:
        base = source_home() / ".gemini"
        self.roots = roots or [base / folder / "conversations" for folder in FOLDERS]
        self.unreadable_dirs: list[Path] = []
        self.model_names: dict[int, str] = {}  # enum -> name, filled by the collector from the archive
        # Private folder for WAL snapshots (inside the data home, emptied at the start of every run),
        # so a killed run never leaves a conversation copy in the shared temp folder.
        self.scratch = scratch or data_home() / "tmp"  # never the shared system temp folder

    def source_roots(self) -> list[Path]:
        return list(self.roots)

    def discover(self) -> list[Path]:
        found: list[Path] = []
        self.unreadable_dirs = []
        for root in self.roots:
            files, unreadable = find(root, "*.db", recursive=False)
            found.extend(files)
            self.unreadable_dirs.extend(unreadable)
        return sorted(found)

    def scan(self, path: Path, cursor: dict[str, Any] | None, full: bool) -> ScanResult | None:
        stamp = self._stamp(path)
        if cursor and not full and cursor.get("stamp") == stamp:
            return None
        for _attempt in range(READ_ATTEMPTS):
            result = ScanResult()
            if self._has_wal(path):
                # Copy the database and its WAL, then check that neither changed during the copy:
                # the copy is a consistent snapshot and can be read at leisure.
                self.scratch.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryDirectory(prefix="agy-", dir=self.scratch) as folder:
                    shutil.copy2(path, Path(folder) / path.name)
                    try:
                        shutil.copy2(path.with_name(path.name + "-wal"), Path(folder) / (path.name + "-wal"))
                    except FileNotFoundError:
                        # Checkpointed and removed after the check: try again (now without a WAL). A missing
                        # database itself still raises, from copy2(path) above or from _stamp below.
                        stamp = self._stamp(path)
                        continue
                    if self._stamp(path) != stamp:
                        stamp = self._stamp(path)
                        continue
                    result.stats["wal_snapshots"] += 1
                    conn = sqlite3.connect(Path(folder) / path.name)
                    try:
                        self._read(conn, path, result)
                    finally:
                        conn.close()
            else:
                # as_uri() percent-encodes '#', '%' and '?': a crafted file name cannot drop the read-only flags.
                conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
                try:
                    self._read(conn, path, result)
                finally:
                    conn.close()
                if self._stamp(path) != stamp:
                    # Written while we read it without a lock: the read may be torn. Discard it.
                    stamp = self._stamp(path)
                    continue
            result.cursor = {"stamp": stamp}
            if result.extra.get("superseded_keys"):
                # Kept with the source, so a copy of the same conversation read later (another folder, another
                # run) cannot bring the whole-generation row back (collector._store_batch).
                result.cursor["superseded_keys"] = sorted(set(result.extra["superseded_keys"]))
            return result
        raise OSError(
            tr("{0} changed {1} times while it was read; the next run will try again", path.name, READ_ATTEMPTS)
        )

    @staticmethod
    def _has_wal(path: Path) -> bool:
        return _wal_state(path)[:1] not in ([], [0])

    @staticmethod
    def _stamp(path: Path) -> list[int]:
        info = path.stat()
        return [info.st_size, info.st_mtime_ns, *_wal_state(path)]

    def _read(self, conn: sqlite3.Connection, path: Path, result: ScanResult) -> None:
        _guard(conn)
        conversation = path.stem
        project, created, agent = None, None, None
        for (blob,) in conn.execute("SELECT data FROM trajectory_metadata_blob WHERE data IS NOT NULL"):
            try:  # every nested message is decoded inside: one damaged blob never stops the file
                top = fields(_blob(blob))
                created = created or _timestamp(first_bytes(top, 2))
                workspace = first_bytes(top, 1)
                if workspace and project is None:
                    project = project_label(first_text(fields(workspace), 1))
                if project is None and top.get(7):
                    project = project_label(first_text(top, 7))
                spec = first_bytes(top, 8)
                if spec:
                    agent = first_text(fields(spec), 1)[:40] or "subagent"  # a role label such as "research"
            except WireError:
                result.stats["bad_records"] += 1
                continue
        gen: dict[str, tuple[Counters, str, float | None, int | None]] = {}
        # A generation split into its model calls: the steps table may still hold the whole generation
        # under the primary response id. That entry is the same usage, not another call.
        split_primary: dict[str, Counters] = {}
        replacing: set[str] = set()
        learned: dict[int, str] = {}
        for idx, blob in conn.execute("SELECT idx, data FROM gen_metadata WHERE data IS NOT NULL ORDER BY idx"):
            result.stats["gen_rows"] += 1
            try:
                inner_raw = first_bytes(fields(_blob(blob)), 1)
                inner = fields(inner_raw) if inner_raw else {}
                primary_raw = first_bytes(inner, 4)
                if not primary_raw:
                    continue
                primary, primary_rid, enum = _usage(primary_raw)
                name = first_text(inner, 19)
                timing = first_bytes(inner, 9)
                ts = _timestamp(first_bytes(fields(timing), 4)) if timing else None
                attempts = []
                for wrapped in inner.get(17, []):
                    raw = first_bytes(fields(wrapped), 2) if isinstance(wrapped, bytes) else None
                    if raw:
                        attempts.append(_usage(raw))
            except WireError:
                result.stats["bad_records"] += 1
                continue
            if enum is not None and name:
                learned[enum] = name
            distinct = {rid: counters for counters, rid, _enum in attempts if rid}
            summed = tuple(sum(c[i] for c in distinct.values()) for i in range(5))
            if len(distinct) > 1 and summed == primary:
                for rid, counters in distinct.items():  # one generation, several model calls
                    gen[rid] = (counters, name, ts, enum)
                    if rid == primary_rid:
                        replacing.add(rid)  # an earlier scan may hold the whole generation under this id
                if primary_rid:
                    split_primary[primary_rid] = primary
                    if primary_rid not in distinct:
                        # An earlier scan may have stored the whole generation under its primary id
                        # before the per-call records existed: that row is now superseded.
                        result.extra.setdefault("superseded_keys", []).append(opaque(NAME, primary_rid))
                result.stats["multi_attempt_rows"] += 1
            elif primary_rid:
                gen[primary_rid] = (primary, name, ts, enum)
            elif any(primary) and (ts or created) is None:
                result.stats["no_timestamp"] += 1
            elif any(primary):
                # A call that left counters but no response id (it did not complete).
                result.events.append(
                    self._event(opaque(NAME, conversation, "gen", str(idx)), primary, name, enum, ts or created, conversation,
                                project, agent, UNCERTAIN, "agy_gen", "no_response_id", result)
                )  # fmt: skip
        steps: dict[str, tuple[Counters, float | None, int | None]] = {}
        for (blob,) in conn.execute("SELECT metadata FROM steps WHERE metadata IS NOT NULL ORDER BY idx"):
            result.stats["step_rows"] += 1
            try:
                top = fields(_blob(blob))
                raw = first_bytes(top, 9)
                if not raw:
                    continue
                counters, rid, enum = _usage(raw)
                ts = _timestamp(first_bytes(top, 8)) or _timestamp(first_bytes(top, 1))
            except WireError:
                result.stats["bad_records"] += 1
                continue
            if rid:
                steps.setdefault(rid, (counters, ts, enum))
        for rid in gen.keys() | steps.keys():
            in_gen, in_step = gen.get(rid), steps.get(rid)
            note = None
            if in_step and not in_gen and split_primary.get(rid) == in_step[0]:
                result.stats["split_generation_steps"] += 1  # already counted call by call
                continue
            if in_gen and in_step:
                counters, name, ts, enum = in_gen[0], in_gen[1], in_step[1] or in_gen[2], in_gen[3]
                if in_gen[0] == in_step[0] or split_primary.get(rid) == in_step[0]:
                    confidence, source = VERIFIED, "agy_gen+steps"
                else:
                    confidence, source, note = UNCERTAIN, "agy_gen+steps", f"tables_disagree steps={list(in_step[0])}"
                    result.stats["table_conflicts"] += 1
            elif in_gen:
                counters, name, ts, enum = in_gen
                confidence, source = SINGLE_SOURCE, "agy_gen"
            else:
                assert in_step is not None
                counters, ts, enum = in_step
                name, confidence, source = "", SINGLE_SOURCE, "agy_steps"
            if ts is None:
                ts, note = created, (note + "; " if note else "") + TIME_GUESSED
                if confidence == VERIFIED:
                    confidence = SINGLE_SOURCE  # the counters are checked, the day is a guess: an estimate
            if ts is None:
                result.stats["no_timestamp"] += 1
                continue
            if rid in replacing:
                # Authoritative over an earlier whole-generation row (replaces=True), but only as sure as
                # the cross-check above found it: a missing or disagreeing steps entry stays visible.
                source = "agy_gen_split"
            result.events.append(
                self._event(
                    opaque(NAME, rid),
                    counters,
                    name,
                    enum,
                    ts,
                    conversation,
                    project,
                    agent,
                    confidence,
                    source,
                    note,
                    result,
                )
            )
        for event in result.events:
            if event.data_source == "agy_gen_split":
                event.replaces = True
        result.stats["records"] += len(result.events)
        if learned:
            result.extra["agy_models"] = learned

    def _event(
        self, key: str, counters: Counters, name: str, enum: int | None, ts: float | None, conversation: str,
        project: str | None, agent: str | None, confidence: str, source: str, note: str | None, result: ScanResult,
    ) -> UsageEvent:  # fmt: skip
        if name:
            model, model_source = name, "record"
        elif enum is not None and enum in self.model_names:
            model, model_source = self.model_names[enum], "enum_map"
        elif enum is not None:
            model, model_source = f"agy-enum-{enum}", "enum"
        else:
            model, model_source = "unknown", "unknown"
        return UsageEvent(
            provider=NAME,
            event_key=key,
            ts=ts or 0.0,
            model=model,
            model_source=model_source,
            session_key=opaque(NAME, conversation),
            input_tokens=counters[0],
            cache_read_tokens=counters[1],
            cache_write_5m_tokens=counters[2],
            output_tokens=counters[3],
            thinking_tokens=counters[4],
            confidence=confidence,
            data_source=source,
            note=note,
            project=project,
            agent=agent,
            is_subagent=agent is not None,
        )


REQUIRED_TABLES = ("trajectory_metadata_blob", "gen_metadata", "steps")
READ_SECONDS = 120


def _guard(conn: sqlite3.Connection) -> None:
    """Refuse a database that is not shaped like an Antigravity conversation (views, triggers or
    missing tables), and stop any single file from running longer than READ_SECONDS."""
    conn.execute("PRAGMA trusted_schema=OFF")
    kinds = dict(conn.execute("SELECT name, type FROM sqlite_master WHERE name IN (?,?,?)", REQUIRED_TABLES).fetchall())
    missing = [name for name in REQUIRED_TABLES if kinds.get(name) != "table"]
    if missing:
        raise ValueError(tr("expected table missing or not a table: {0}", ", ".join(missing)))
    deadline = time.monotonic() + READ_SECONDS
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
