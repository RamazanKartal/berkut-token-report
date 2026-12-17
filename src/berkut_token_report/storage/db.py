"""The permanent local archive: schema, migrations, event upsert, backup and restore.

Only numbers, model names, pseudonymous ids and project folder names are stored.
Prompts, replies, tool output and credentials never reach this file.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import time
from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from contextlib import contextmanager, suppress
from datetime import tzinfo
from pathlib import Path
from typing import Any

from berkut_token_report import SCHEMA_VERSION, __version__
from berkut_token_report.core.normalization import local_parts
from berkut_token_report.i18n import tr
from berkut_token_report.models import (
    CONFIDENCES,
    MERGE_MAX,
    TIME_GUESSED,
    UNCERTAIN,
    USAGE_RECORD,
    VERIFIED,
    UsageEvent,
    model_rank,
)

log = logging.getLogger("berkut_token_report")

MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE runs(id INTEGER PRIMARY KEY, started REAL NOT NULL, finished REAL, mode TEXT NOT NULL,
        status TEXT NOT NULL, duration_ms INTEGER, stats TEXT, error TEXT, version TEXT);
    CREATE TABLE sources(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, path TEXT NOT NULL UNIQUE,
        cursor TEXT, stats TEXT, first_seen REAL NOT NULL, last_scan REAL, missing_since REAL, error TEXT);
    CREATE TABLE provider_status(provider TEXT PRIMARY KEY, last_scan REAL, last_ok REAL,
        last_event_ts REAL, error TEXT, stats TEXT);
    CREATE TABLE events(
        id INTEGER PRIMARY KEY, provider TEXT NOT NULL, event_key TEXT NOT NULL,
        ts REAL NOT NULL, local_day TEXT NOT NULL, local_hour INTEGER NOT NULL, tz_offset_min INTEGER NOT NULL,
        model TEXT NOT NULL, model_source TEXT NOT NULL, session_key TEXT NOT NULL,
        project TEXT, agent TEXT, is_subagent INTEGER NOT NULL DEFAULT 0,
        input_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
        cache_write_5m_tokens INTEGER NOT NULL, cache_write_1h_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL, thinking_tokens INTEGER, unsplit_tokens INTEGER NOT NULL DEFAULT 0,
        speed TEXT, confidence TEXT NOT NULL, data_source TEXT NOT NULL, note TEXT,
        sig TEXT, fork_burst INTEGER NOT NULL DEFAULT 0, excluded TEXT,
        cost_usd REAL, price_id TEXT, price_ver TEXT, source_id INTEGER,
        first_run INTEGER, last_run INTEGER, collector_version TEXT, schema_version INTEGER,
        UNIQUE(provider, event_key));
    CREATE INDEX events_day ON events(local_day, provider);
    CREATE INDEX events_session ON events(provider, session_key);
    CREATE INDEX events_sig ON events(provider, sig) WHERE sig IS NOT NULL;
    CREATE TABLE codex_sessions(session_key TEXT PRIMARY KEY, parent_key TEXT, root_key TEXT);
    CREATE TABLE agy_models(enum INTEGER PRIMARY KEY, name TEXT NOT NULL);
    CREATE TABLE conflicts(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, event_key TEXT NOT NULL,
        detail TEXT NOT NULL, run_id INTEGER, ts REAL NOT NULL);
    CREATE TABLE legacy_reports(id INTEGER PRIMARY KEY, sha256 TEXT NOT NULL UNIQUE, label TEXT NOT NULL,
        generated TEXT, days TEXT NOT NULL, imported REAL NOT NULL);
    CREATE TABLE legacy_aggregates(id INTEGER PRIMARY KEY, label TEXT NOT NULL UNIQUE, period TEXT,
        detail TEXT NOT NULL, imported REAL NOT NULL);
    CREATE TABLE adjustments(provider TEXT NOT NULL, local_day TEXT NOT NULL, model TEXT NOT NULL,
        kind TEXT NOT NULL, requests INTEGER NOT NULL, input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL,
        source_ref TEXT, computed REAL NOT NULL);
    CREATE TABLE quota_snapshots(id INTEGER PRIMARY KEY, provider TEXT NOT NULL, ts REAL NOT NULL,
        detail TEXT NOT NULL, UNIQUE(provider, ts));
    """,
    # Codex responses that have a token_count: their usage record is never an event of its own.
    2: "CREATE TABLE codex_paired(response_key TEXT PRIMARY KEY) WITHOUT ROWID;",
}
# Statements with a body (triggers) cannot be split on ';' and are run whole.
MIGRATION_BLOCKS: dict[int, list[str]] = {
    1: [
        "INSERT INTO meta(key, value) VALUES('events_rev', '0')",
        # Every change to an event bumps a counter; the dashboard cache is keyed on it.
        """CREATE TRIGGER events_rev_ins AFTER INSERT ON events BEGIN
           UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'events_rev'; END""",
        """CREATE TRIGGER events_rev_upd AFTER UPDATE ON events BEGIN
           UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'events_rev'; END""",
        """CREATE TRIGGER events_rev_del AFTER DELETE ON events BEGIN
           UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'events_rev'; END""",
    ],
}
assert max(MIGRATIONS) == SCHEMA_VERSION

_RANK = {name: rank for rank, name in enumerate(reversed(CONFIDENCES))}  # verified is highest
TTL_UNKNOWN = "cache_ttl_unknown"
# A copy whose line names the session that made the request (Claude `requestSessionId`): its session is
# known, not guessed, so it decides the session of the request (merge_max_into). Kept on the row, so a
# later run still knows the stored session came from such a copy.
REQUEST_SESSION = "request_session"
PARTIAL_COPY = "partial_copy"  # a MERGE_MAX copy with some counters zeroed; a fuller copy lifts it
SPLIT_SOURCE = "agy_gen_split"  # data_source of an authoritative per-call record (UsageEvent.replaces)
_COUNTERS = (
    "input_tokens",
    "cache_read_tokens",
    "cache_write_5m_tokens",
    "cache_write_1h_tokens",
    "output_tokens",
    "unsplit_tokens",
)


class SchemaTooNew(RuntimeError):
    pass


class ArchiveEmpty(RuntimeError):
    """The archive file is there with 0 bytes. SQLite would take it for a new database."""


class RestoreError(RuntimeError):
    """The restore was refused; the archive is as it was."""


BUSY_CODES = (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
DAMAGED_CODES = (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)


def error_code(exc: sqlite3.Error) -> int | None:
    """The primary SQLite result code; None for an error that did not come from SQLite itself."""
    code: int | None = getattr(exc, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF


def trouble(path: Path) -> tuple[str, str] | None:
    """(what, why) when the archive at `path` is damaged or cannot be opened. None when it is fine, busy
    or not there."""
    if not path.exists():
        return None
    try:
        conn = connect(path, readonly=True)
        try:
            verdict = str(conn.execute("PRAGMA integrity_check(1)").fetchone()[0])
        finally:
            conn.close()
    except ArchiveEmpty as exc:
        return tr("damaged"), str(exc)
    except sqlite3.Error as exc:
        code = error_code(exc)
        if code is None or code in BUSY_CODES:
            return None
        return tr("damaged") if code in DAMAGED_CODES else tr("cannot be opened"), str(exc)
    return None if verdict == "ok" else (tr("damaged"), verdict)


def connect(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    if path.is_file() and path.stat().st_size == 0:
        raise ArchiveEmpty(tr("the file is empty (0 bytes)"))
    if readonly:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    else:
        conn = sqlite3.connect(path, timeout=30, isolation_level=None)  # explicit transactions only
    try:
        if not readonly:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")  # a power cut must not lose a committed run
        conn.execute(f"PRAGMA busy_timeout={int(os.environ.get('BERKUT_TOKEN_REPORT_BUSY_MS', '30000'))}")
        conn.execute("PRAGMA foreign_keys=ON")
    except BaseException:
        conn.close()  # an open handle keeps a damaged file from being moved away on Windows
        raise
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """BEGIN IMMEDIATE ... COMMIT; any exception rolls the whole unit back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        # SQLite may already have rolled back (disk full, busy); the original error is re-raised below.
        with suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate(conn: sqlite3.Connection, backup_dir: Path | None = None) -> int:
    """Bring the schema to SCHEMA_VERSION, one transaction per step. Returns the version reached."""
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > SCHEMA_VERSION:
        raise SchemaTooNew(
            tr("archive schema version {0}, this program knows {1}; update the program", current, SCHEMA_VERSION)
        )
    if 0 < current < SCHEMA_VERSION and backup_dir is not None:
        db_path = Path(conn.execute("PRAGMA database_list").fetchone()[2])
        backup(conn, backup_dir / f"{db_path.stem}-schema{current}-{time.strftime('%Y%m%d-%H%M%S')}.db")
    for version in range(current + 1, SCHEMA_VERSION + 1):
        with transaction(conn):
            for statement in MIGRATIONS[version].split(";"):
                if statement.strip():
                    conn.execute(statement)
            for block in MIGRATION_BLOCKS.get(version, []):
                conn.execute(block)
            conn.execute(f"PRAGMA user_version={version}")
    return SCHEMA_VERSION


def meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value)
    )


def chunks(items: list[Any], size: int = 400) -> Iterator[list[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def upsert_events(
    conn: sqlite3.Connection,
    events: Iterable[UsageEvent],
    run_id: int,
    tz: tzinfo | None,
    *,
    relabel_sources: Collection[int] | None = None,
    gone_sources: Collection[int] = frozenset(),
) -> Counter[str]:
    """Insert new events and merge re-observed ones. Re-running on the same input changes nothing.

    MERGE_MAX events (several partial copies of one request) keep the per-field maximum and the
    earliest timestamp. MERGE_STRICT events are immutable: an identical copy is ignored, a copy
    with different counters is recorded as a conflict and the stored row is marked uncertain.

    relabel_sources (a full run, which re-reads every source: the ids of the files it found): a MERGE_MAX
    row takes its session and project from the copies read in this run, not from what an earlier run (or
    older code) stored, so a full run over the archive gives the labels a fresh scan gives. A row whose
    labels came from a file not in the set (deleted since) keeps them. Counters still never go down.

    gone_sources (ids of files known to be deleted): a row whose source_id is one of them moves to the
    file of a copy read now, if that copy gives the same labels (MERGE_MAX) or the same record
    (MERGE_STRICT), so a deleted file is not taken for the only evidence of a row another file still holds.
    """
    out: Counter[str] = Counter()
    merged: dict[tuple[str, str], UsageEvent] = {}
    # key -> (counters of the other copy, the better of the two copies' own confidence)
    pending_conflicts: dict[tuple[str, str], tuple[tuple[int, ...], str]] = {}
    for event in events:
        key = (event.provider, event.event_key)
        known = merged.get(key)
        if known is None:
            merged[key] = event
        elif event.merge == MERGE_MAX:
            merge_max_into(known, event)
        elif _counters(known) != _counters(event):
            # The same rules as against the archive (_update_strict), so one batch and two runs agree.
            # A replayed (fork_burst) copy is never replaced, as in _update_strict; it can still conflict.
            if event.replaces and not known.replaces and not known.fork_burst:
                merged[key] = event
                pending_conflicts.pop(key, None)  # the copies that disagreed are both replaced
            elif known.replaces and not event.replaces:
                pass  # a per-call record is never undone by an older whole-generation copy
            elif _supersedes(event.confidence, known.confidence) and not known.fork_burst:
                merged[key] = event
                pending_conflicts.pop(key, None)  # as in _update_strict: a cross-checked value ends the dispute
            elif not _supersedes(known.confidence, event.confidence) and not _has_conflict(known.note):
                best = max(event.confidence, known.confidence, key=lambda name: _RANK[name])
                pending_conflicts[key] = (_counters(event), best)  # logged below unless the archive settles it
                known.confidence = UNCERTAIN
                known.note = _add_note(known.note, "conflict")
        else:
            keep, spare = (event, known) if _RANK[event.confidence] > _RANK[known.confidence] else (known, event)
            if _better_place(spare, keep.data_source, keep.note, keep.ts):
                keep, spare = spare, keep
            if model_rank(spare.model_source) > model_rank(keep.model_source):
                keep.model, keep.model_source = spare.model, spare.model_source  # as _update_strict fills it
            if spare.replaces and not keep.replaces and not keep.fork_burst:
                # The same value, now known to be a per-call record: keep that label (as _update_strict relabels),
                # it is what protects the row from a later whole-generation copy.
                keep.replaces, keep.data_source = True, spare.data_source
            merged[key] = keep
    by_provider: dict[str, list[UsageEvent]] = {}
    for event in merged.values():
        by_provider.setdefault(event.provider, []).append(event)
    for provider, batch in by_provider.items():
        for chunk in chunks(batch):
            marks = ",".join("?" * len(chunk))
            rows = conn.execute(
                f"SELECT * FROM events WHERE provider=? AND event_key IN ({marks})",
                (provider, *[e.event_key for e in chunk]),
            ).fetchall()
            existing = {row["event_key"]: row for row in rows}
            for event in chunk:
                row = existing.get(event.event_key)
                pending = pending_conflicts.get((provider, event.event_key))
                if pending is not None:
                    other, best = pending
                    if row is not None and (
                        row["data_source"] == SPLIT_SOURCE or row["fork_burst"] or _has_conflict(row["note"])
                        or _supersedes(row["confidence"], best)
                    ):  # fmt: skip
                        # The stored row wins exactly as it would against each copy on its own (_update_strict):
                        # a per-call record, a replay, a recorded disagreement or a cross-checked value.
                        out["unchanged"] += 1
                        continue
                    out["conflicts"] += _record_conflict(conn, event, other, run_id)
                    if row is not None:
                        conn.execute(
                            "UPDATE events SET confidence=?, note=?, last_run=? WHERE id=?",
                            (UNCERTAIN, _add_note(row["note"], "conflict"), run_id, row["id"]),
                        )
                        out["conflicts_marked"] += 1
                        continue
                if row is None:
                    _insert(conn, event, run_id, tz)
                    out["inserted"] += 1
                elif event.merge == MERGE_MAX:
                    changed = _update_max(conn, row, event, run_id, tz, relabel_sources, gone_sources)
                    out["updated" if changed else "unchanged"] += 1
                else:
                    out[_update_strict(conn, row, event, run_id, gone_sources, tz)] += 1
    return out


def _counters(event: UsageEvent) -> tuple[int, ...]:
    return tuple(getattr(event, name) for name in _COUNTERS)


def _supersedes(new: str, old: str) -> bool:
    """A cross-checked observation replaces a provisional one (single table, recovered copy)."""
    return new == VERIFIED and _RANK[new] > _RANK[old]


def _ttl_unknown(note: str | None) -> bool:
    return bool(note) and TTL_UNKNOWN in str(note)


def _cache_writes(a: tuple[int, int, str | None], b: tuple[int, int, str | None]) -> tuple[int, int, str | None]:
    """Merge (5m, 1h, note) of two copies of one request without ever adding them up.

    Copies of one request describe the same cache writes, so one observation is chosen, not a
    per-field maximum (which could count the same tokens once as 5-minute and once as 1-hour
    writes). The copy with the larger total wins: a copy without cache metadata never erases one
    that has it. With equal totals, a copy that states the TTL beats one that does not; between two that
    agree on that, the larger 1-hour part, so the choice never depends on which copy was read first."""
    total_a, total_b = a[0] + a[1], b[0] + b[1]
    if total_b > total_a:
        return b
    if total_a > total_b:
        return a
    if _ttl_unknown(a[2]) != _ttl_unknown(b[2]):
        return b if _ttl_unknown(a[2]) else a
    return a if a[1] >= b[1] else b  # equal totals and equal 1-hour parts: the same split


def _has_conflict(note: str | None) -> bool:
    return bool(note) and "conflict" in str(note)


def _add_note(note: str | None, text: str) -> str:
    return text if not note else note if text in note else f"{note}; {text}"


def merge_max_into(known: UsageEvent, event: UsageEvent) -> None:
    """Fold another partial copy of the same request into `known`. The single merge rule used inside
    a scan and against the archive, so an incremental archive equals a fresh full scan."""
    known_marked, event_marked = _request_session(known), _request_session(event)
    writes = _cache_writes(
        (known.cache_write_5m_tokens, known.cache_write_1h_tokens, known.note),
        (event.cache_write_5m_tokens, event.cache_write_1h_tokens, event.note),
    )
    for name in _COUNTERS:
        setattr(known, name, max(getattr(known, name), getattr(event, name)))
    known.cache_write_5m_tokens, known.cache_write_1h_tokens = writes[0], writes[1]
    # A partial copy is provisional: any copy that is not partial settles the request's confidence.
    lifted = PARTIAL_COPY in (known.note or "") and PARTIAL_COPY not in (event.note or "")
    if lifted:
        known.confidence = event.confidence
    # Only the TTL marker follows the chosen copy; every other note (a conflict, missing ids) is kept.
    dropped = {TTL_UNKNOWN, PARTIAL_COPY} if lifted else {TTL_UNKNOWN}
    others = [part for part in (known.note or "").split("; ") if part and part not in dropped]
    if _ttl_unknown(writes[2]):
        others.append(TTL_UNKNOWN)
    if event_marked and not known_marked:
        others.append(REQUEST_SESSION)
    known.note = "; ".join(others) or None
    if event.thinking_tokens is not None:
        known.thinking_tokens = max(known.thinking_tokens or 0, event.thinking_tokens)
    # Session and project come from one copy, chosen by a fixed order and never by which copy was read
    # first: a resumed or forked file holds old requests under its own labels, and no field says which
    # file is the original, so first-seen would make the archive depend on reading order (a fresh scan
    # reads files in path order, the scheduled scans in the order they appeared). A copy that states a
    # project wins over one that does not; between two, the smaller labels. A copy that names the session
    # of the request (REQUEST_SESSION) outranks that: only copies under that session can then give the
    # labels (its own project is unknown, the original's folder fills it). The file the labels came from
    # goes with them (source_id), so a label whose file is gone is recognised (shadow, a full run).
    if event_marked != known_marked and event.session_key != known.session_key:
        take = event_marked
    else:
        take = _label_rank(event) < _label_rank(known)
    if take:
        known.session_key, known.project, known.source_id = event.session_key, event.project, event.source_id
    known.ts = min(known.ts, event.ts)
    if known.speed is None or (event.speed is not None and event.speed > known.speed):
        known.speed = event.speed  # order independent: the same value whichever copy came first
    if model_rank(event.model_source) > model_rank(known.model_source):
        known.model, known.model_source = event.model, event.model_source
    # A copy in the main transcript describes the request better than a side-chain copy.
    if known.is_subagent and not event.is_subagent:
        known.is_subagent, known.agent = False, event.agent
    elif known.is_subagent == event.is_subagent and (known.agent or "") < (event.agent or ""):
        known.agent = event.agent


def _label_rank(event: UsageEvent) -> tuple[bool, str, str]:
    return (event.project is None, event.project or "", event.session_key or "")


def _request_session(event: UsageEvent) -> bool:
    return REQUEST_SESSION in (event.note or "").split("; ")


def clean_text(value: str | None, limit: int = 200) -> str | None:
    """Valid UTF-8, bounded length: one odd record must not be able to break an insert."""
    if value is None:
        return None
    return value.encode("utf-8", "replace").decode("utf-8")[:limit]


_TEXT_FIELDS = ("model", "model_source", "project", "agent", "speed", "data_source", "note")
_MAX_COUNTER = 2**53


def _validate(e: UsageEvent) -> None:
    for name in _TEXT_FIELDS:
        setattr(e, name, clean_text(getattr(e, name)))
    for name in (*_COUNTERS, "thinking_tokens"):
        value = getattr(e, name)
        if value is not None and not (0 <= value < _MAX_COUNTER):
            raise ValueError(tr("invalid counter {0}={1}", name, value))


def _insert(conn: sqlite3.Connection, e: UsageEvent, run_id: int, tz: tzinfo | None) -> None:
    _validate(e)
    day, hour, offset = local_parts(e.ts, tz)
    conn.execute(
        """INSERT INTO events(provider,event_key,ts,local_day,local_hour,tz_offset_min,model,model_source,session_key,
           project,agent,is_subagent,input_tokens,cache_read_tokens,cache_write_5m_tokens,cache_write_1h_tokens,
           output_tokens,thinking_tokens,unsplit_tokens,speed,confidence,data_source,note,sig,fork_burst,
           first_run,last_run,collector_version,schema_version,source_id)
           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            e.provider, e.event_key, e.ts, day, hour, offset, e.model, e.model_source, e.session_key,
            e.project, e.agent, int(e.is_subagent), e.input_tokens, e.cache_read_tokens, e.cache_write_5m_tokens,
            e.cache_write_1h_tokens, e.output_tokens, e.thinking_tokens, e.unsplit_tokens, e.speed, e.confidence,
            e.data_source, e.note, e.sig, int(e.fork_burst), run_id, run_id, __version__, SCHEMA_VERSION,
            e.source_id,
        ),
    )  # fmt: skip


_MAX_FIELDS = (*_COUNTERS, "thinking_tokens", "ts", "speed", "model", "model_source", "is_subagent", "agent", "note",
               "confidence", "session_key", "project", "source_id")  # fmt: skip


def _from_row(row: sqlite3.Row) -> UsageEvent:
    return UsageEvent(
        provider=row["provider"], event_key=row["event_key"], ts=row["ts"], model=row["model"],
        session_key=row["session_key"], input_tokens=row["input_tokens"], cache_read_tokens=row["cache_read_tokens"],
        cache_write_5m_tokens=row["cache_write_5m_tokens"], cache_write_1h_tokens=row["cache_write_1h_tokens"],
        output_tokens=row["output_tokens"], thinking_tokens=row["thinking_tokens"], unsplit_tokens=row["unsplit_tokens"],
        confidence=row["confidence"], data_source=row["data_source"], model_source=row["model_source"],
        project=row["project"], agent=row["agent"], is_subagent=bool(row["is_subagent"]), speed=row["speed"],
        note=row["note"], merge=MERGE_MAX, source_id=row["source_id"],
    )  # fmt: skip


def _update_max(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    e: UsageEvent,
    run_id: int,
    tz: tzinfo | None,
    relabel_sources: Collection[int] | None = None,
    gone_sources: Collection[int] = frozenset(),
) -> bool:
    merged = _from_row(row)
    # First copy of this row read in a relabelling (full) run: the stored labels are not a copy of this
    # run, so they do not take part (a label written by older code may come from no line that exists now).
    # Unless the file they came from is gone: then no line can give them again, and they are the better
    # knowledge (the original's folder), kept instead of the surviving copy's.
    first_touch = relabel_sources is not None and row["last_run"] != run_id
    if relabel_sources is not None and first_touch and row["source_id"] in relabel_sources:
        merged.session_key, merged.project, merged.source_id = e.session_key, e.project, e.source_id
        parts = [part for part in (merged.note or "").split("; ") if part and part != REQUEST_SESSION]
        merged.note = "; ".join(parts) or None  # the marker, too, comes from this run's copies only
    merge_max_into(merged, e)
    # The labels are the same in a copy whose file still exists: point at that one, so the row is not
    # taken for one whose labels only a deleted file held (the shadow's exception, a full run's reset).
    same_labels = (merged.session_key, merged.project) == (e.session_key, e.project)
    live_copy = e.source_id is not None and e.source_id not in gone_sources
    if same_labels and live_copy and merged.source_id in gone_sources:
        merged.source_id = e.source_id
    _validate(merged)
    if all(getattr(merged, f) == (bool(row[f]) if f == "is_subagent" else row[f]) for f in _MAX_FIELDS):
        if first_touch:  # marks the row as read in this run, so its next copy merges instead of resetting
            conn.execute("UPDATE events SET last_run=? WHERE id=?", (run_id, row["id"]))
        return False
    day, hour, offset = local_parts(merged.ts, tz)
    conn.execute(
        f"""UPDATE events SET {", ".join(f"{f}=?" for f in _MAX_FIELDS)}, local_day=?, local_hour=?, tz_offset_min=?,
            price_ver=NULL, last_run=? WHERE id=?""",
        (*[int(getattr(merged, f)) if f == "is_subagent" else getattr(merged, f) for f in _MAX_FIELDS],
         day, hour, offset, run_id, row["id"]),
    )  # fmt: skip
    return True


def _better_place(e: UsageEvent, data_source: str, note: str | None, ts: float) -> bool:
    """This copy knows better when (and by which session) the request was made than the known one."""
    if data_source == USAGE_RECORD:  # a fork would repeat the record later, under its own session
        return e.data_source == USAGE_RECORD and e.ts < ts
    return TIME_GUESSED in (note or "") and TIME_GUESSED not in (e.note or "") and not _has_conflict(note)


def _update_strict(
    conn: sqlite3.Connection, row: sqlite3.Row, e: UsageEvent, run_id: int, gone_sources: Collection[int],
    tz: tzinfo | None,
) -> str:  # fmt: skip
    # The file the row was first read from is gone, but the record is read again from another one (Codex
    # moves every rollout from sessions/ to archived_sessions/): the row now lives in that file.
    if row["source_id"] in gone_sources and e.source_id is not None and e.source_id not in gone_sources:
        conn.execute("UPDATE events SET source_id=? WHERE id=?", (e.source_id, row["id"]))
    if _better_place(e, row["data_source"], row["note"], row["ts"]):
        day, hour, offset = local_parts(e.ts, tz)
        conn.execute(
            """UPDATE events SET ts=?, local_day=?, local_hour=?, tz_offset_min=?, session_key=?, project=?, agent=?,
               is_subagent=?, source_id=COALESCE(?, source_id), note=?, price_ver=NULL, last_run=? WHERE id=?""",
            (
                e.ts, day, hour, offset, e.session_key, clean_text(e.project), clean_text(e.agent),
                int(e.is_subagent), e.source_id, e.note, run_id, row["id"],
            ),
        )  # fmt: skip
    # A generation stored call by call is only ever replaced by another per-call record. A whole-generation
    # copy (another agy folder, an older scan) counts the same calls together: letting it in, even when it
    # is cross-checked, would add the other calls of the generation a second time.
    split_kept = row["data_source"] == SPLIT_SOURCE and not e.replaces
    if tuple(row[name] for name in _COUNTERS) != _counters(e):
        if split_kept:
            return "unchanged"
        if (e.replaces or _supersedes(e.confidence, row["confidence"])) and not row["fork_burst"]:
            _validate(e)
            # The model name follows the same rule as everywhere else: a weaker observation never replaces it.
            if model_rank(e.model_source) >= model_rank(row["model_source"]):
                model, source = e.model, e.model_source
            else:
                model, source = row["model"], row["model_source"]
            conn.execute(
                f"""UPDATE events SET {", ".join(f"{name}=?" for name in _COUNTERS)}, thinking_tokens=?, confidence=?,
                    data_source=?, note=?, model=?, model_source=?, price_ver=NULL, last_run=? WHERE id=?""",
                (
                    *_counters(e),
                    e.thinking_tokens,
                    e.confidence,
                    e.data_source,
                    e.note,
                    model,
                    source,
                    run_id,
                    row["id"],
                ),
            )
            return "superseded"
        if _supersedes(row["confidence"], e.confidence):
            return "unchanged"  # a provisional copy never overrides a cross-checked value
        if _has_conflict(row["note"]):
            return "unchanged"  # already reported; do not log the same conflict on every scan
        _record_conflict(conn, e, tuple(row[name] for name in _COUNTERS), run_id)
        conn.execute(
            "UPDATE events SET confidence=?, note=COALESCE(note||'; ','')||'conflict', last_run=? WHERE id=?",
            (UNCERTAIN, run_id, row["id"]),
        )
        return "conflicts"
    if e.fork_burst and not row["fork_burst"]:
        # Stored before this copy was recognised as one: the fork resolution decides about it from now on.
        conn.execute("UPDATE events SET fork_burst=1, note=?, last_run=? WHERE id=?", (e.note, run_id, row["id"]))
        return "updated"
    # The confidence of a replayed (fork_burst) event is decided by the fork resolution, not by a re-read.
    better = _RANK[e.confidence] > _RANK[row["confidence"]] and not row["fork_burst"] and not _has_conflict(row["note"])
    fill_model = model_rank(e.model_source) > model_rank(row["model_source"]) and e.model != row["model"]
    # The same value, now known to be a per-call record: the label is what protects it later
    # (an older whole-generation copy is then not taken for a conflict), so it is stored too.
    relabel = e.replaces and row["data_source"] != e.data_source and not row["fork_burst"]
    if not better and not fill_model and not relabel:
        return "unchanged"
    conn.execute(
        "UPDATE events SET confidence=?, data_source=?, model=?, model_source=?, price_ver=NULL, last_run=? WHERE id=?",
        (
            e.confidence if better else row["confidence"],
            e.data_source if (better and not split_kept) or relabel else row["data_source"],
            clean_text(e.model) if fill_model else row["model"],
            e.model_source if fill_model else row["model_source"],
            run_id,
            row["id"],
        ),
    )
    return "updated"


def _record_conflict(conn: sqlite3.Connection, event: UsageEvent, other: tuple[int, ...], run_id: int) -> int:
    detail = {"counters": list(_COUNTERS), "a": list(_counters(event)), "b": list(other), "source": event.data_source}
    conn.execute(
        "INSERT INTO conflicts(provider,event_key,detail,run_id,ts) VALUES(?,?,?,?,?)",
        (event.provider, event.event_key, json.dumps(detail), run_id, time.time()),
    )
    conn.execute("DELETE FROM conflicts WHERE id <= (SELECT MAX(id) FROM conflicts) - 5000")
    return 1


def backup(conn: sqlite3.Connection, target: Path) -> Path:
    """Consistent copy through SQLite's online backup API, verified before it is kept."""
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.unlink(missing_ok=True)
    copy = sqlite3.connect(tmp)
    try:
        conn.backup(copy)
        verdict = copy.execute("PRAGMA integrity_check").fetchone()[0]
    except BaseException:
        copy.close()
        tmp.unlink(missing_ok=True)  # a half-written copy is never left behind
        raise
    finally:
        copy.close()
    if verdict != "ok":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(tr("the backup failed its integrity check: {0}", verdict))
    tmp.replace(target)
    return target


def _keep_current(db_path: Path, keep: Path) -> None:
    """Keep the archive that is about to be replaced. A healthy one is copied through SQLite; a damaged
    one (the usual reason to restore) cannot be, so its files are copied byte for byte instead."""
    try:
        live = connect(db_path, readonly=True)
        try:
            backup(live, keep)
            return
        finally:
            live.close()
    except (sqlite3.Error, RuntimeError) as exc:
        reason = f"{type(exc).__name__}: {exc}"
    for suffix in ("", "-wal", "-shm"):
        part = db_path.with_name(db_path.name + suffix)
        if part.exists():
            shutil.copy2(part, keep.with_name(keep.name + suffix))
    keep.with_name(keep.name + ".damaged.txt").write_text(
        tr(
            "The archive could not be copied with SQLite before the restore ({0}); the files were copied as they are.\n",
            reason,
        ),
        encoding="utf-8",
    )


def check_copy(backup_file: Path, *, immutable: bool = False) -> None:
    """Raise RestoreError or SchemaTooNew unless the file is a sound archive this program can use.
    `immutable` reads it without creating -wal/-shm files beside it."""
    if not backup_file.is_file():
        raise RestoreError(tr("no such backup file: {0}", backup_file))
    if backup_file.stat().st_size == 0:
        raise RestoreError(tr("the backup is damaged (empty file): {0}", backup_file))
    try:
        uri = backup_file.resolve().as_uri() + ("?mode=ro&immutable=1" if immutable else "?mode=ro")
        check = sqlite3.connect(uri, uri=True)
        try:
            check.execute("PRAGMA trusted_schema=OFF")  # the file is checked before it is trusted
            verdict = check.execute("PRAGMA integrity_check").fetchone()[0]
            version = int(check.execute("PRAGMA user_version").fetchone()[0])
            has_events = check.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'").fetchone()
        finally:
            check.close()
    except sqlite3.Error as exc:
        what = tr("damaged") if error_code(exc) in DAMAGED_CODES else tr("could not be read")
        raise RestoreError(tr("the backup {0} ({1}): {2}", what, exc, backup_file)) from exc
    if verdict != "ok":
        raise RestoreError(tr("the backup is damaged ({0}): {1}", verdict, backup_file))
    if version < 1 or not has_events:
        raise RestoreError(tr("this file is not a Berkut Token Report archive: {0}", backup_file))
    if version > SCHEMA_VERSION:
        raise SchemaTooNew(
            tr("backup schema version {0}, this program knows {1}; update the program", version, SCHEMA_VERSION)
        )


def restore(backup_file: Path, db_path: Path) -> None:
    """Replace the archive with a verified backup. The current archive is kept beside it first.

    Order matters: the backup is copied in full beside the archive before anything of the live archive
    (including its WAL) is touched, so a failed copy leaves the archive exactly as it was."""
    check_copy(backup_file)
    tmp = db_path.with_name(db_path.name + ".restore")
    tmp.unlink(missing_ok=True)
    try:
        source = sqlite3.connect(backup_file.resolve().as_uri() + "?mode=ro", uri=True)
        dest = sqlite3.connect(tmp)
        try:
            source.backup(dest)
            dest.execute("PRAGMA journal_mode=DELETE")  # one self-contained file, no -wal beside it
            copied = dest.execute("PRAGMA integrity_check").fetchone()[0]
            if copied != "ok":
                raise RuntimeError(tr("the restored copy is damaged: {0}", copied))
        finally:
            dest.close()
            source.close()
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        if db_path.exists():
            keep = db_path.with_name(f"{db_path.stem}-before-restore-{time.strftime('%Y%m%d-%H%M%S')}.db")
            _keep_current(db_path, keep)
            _fold_wal(db_path)  # after this the main file holds everything; the swap may fail without loss
            for suffix in ("-wal", "-shm"):
                db_path.with_name(db_path.name + suffix).unlink(missing_ok=True)
        _replace_retrying(tmp, db_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _fold_wal(db_path: Path) -> None:
    """Write the WAL of a healthy archive into its main file, so removing the WAL loses nothing even if the
    swap that follows fails. A damaged archive cannot be checkpointed; its files were kept by _keep_current."""
    wal = db_path.with_name(db_path.name + "-wal")
    if not wal.exists() or wal.stat().st_size == 0:
        return
    try:
        conn = sqlite3.connect(db_path)
        try:
            busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.warning(
            tr("restore: the live archive's WAL could not be written to the main file (%s); a copy was kept"), exc
        )
        return
    if busy:
        raise RestoreError(tr("another process is using the archive; try again shortly"))


def _replace_retrying(src: Path, dst: Path) -> None:
    """os.replace, retried briefly: on Windows a reader holding the file open makes it fail for a moment."""
    for attempt in range(6):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * 2**attempt)


def rebucket(conn: sqlite3.Connection, tz: tzinfo | None) -> int:
    """Recompute local day/hour of every event after a time-zone change. Returns rows changed."""
    rows = conn.execute("SELECT id, ts, local_day, local_hour, tz_offset_min FROM events").fetchall()
    changes = []
    for row in rows:
        parts = local_parts(row["ts"], tz)
        if parts != (row["local_day"], row["local_hour"], row["tz_offset_min"]):
            changes.append((*parts, row["id"]))
    conn.executemany("UPDATE events SET local_day=?, local_hour=?, tz_offset_min=?, price_ver=NULL WHERE id=?", changes)
    return len(changes)
