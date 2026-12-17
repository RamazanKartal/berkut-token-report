"""Cross-file duplicate resolution that needs the whole archive, not one file.

Codex: a forked session replays its parent's history with new timestamps and identical
counters. Within one session family (a session and every fork of it), each (running total,
last usage) pair is counted once: the earliest occurrence wins and later occurrences in forked
sessions are excluded as `fork_copy`. Because the running total is part of the pair, two genuine
requests with equal usage never collide.

The kept event of a forked session is `verified` (it is the child's own request, or the only
copy of history whose parent file is in the archive anyway). When the parent file is gone and
the event was written in the replay window at the start of the file, it is the only surviving
record of the parent's usage: `recovered`.

A session that starts from another one's compacted state repeats that session's last pair without
naming it (`inherited`). The pair includes the running total of a whole session, so an earlier event
with the same pair anywhere in the archive is its original.

The result is a pure function of the archive, so it is recomputed on every run: when a
missing parent file comes back, its copies become excluded and nothing is counted twice.
"""

from __future__ import annotations

import sqlite3

from berkut_token_report.models import INHERITED, RECOVERED, UNCERTAIN, USAGE_RECORD, VERIFIED

FORK_COPY = "fork_copy"
REPLAY_GAP = 1.0


def update_codex_roots(conn: sqlite3.Connection, sessions: list[dict[str, str | None]]) -> None:
    for item in sessions:
        conn.execute(
            """INSERT INTO codex_sessions(session_key,parent_key) VALUES(?,?)
               ON CONFLICT(session_key) DO UPDATE SET parent_key=COALESCE(excluded.parent_key, parent_key)""",
            (item["session_key"], item["parent_key"]),
        )
    parents = dict(conn.execute("SELECT session_key, parent_key FROM codex_sessions").fetchall())
    for key in parents:
        root, seen = key, {key}
        while parents.get(root) and parents[root] not in seen:
            root = parents[root]
            seen.add(root)  # a parent we never saw still names the family
        conn.execute(
            "UPDATE codex_sessions SET root_key=? WHERE session_key=? AND root_key IS NOT ?", (root, key, root)
        )


def store_codex_pairs(conn: sqlite3.Connection, keys: list[str]) -> None:
    conn.executemany("INSERT OR IGNORE INTO codex_paired(response_key) VALUES(?)", [(key,) for key in keys])


def drop_paired_records(conn: sqlite3.Connection) -> int:
    """A response whose token_count turned up (in a later scan, or in another copy of the session) is
    counted by that event. The row of its usage record says nothing more and is removed."""
    return conn.execute(
        """DELETE FROM events WHERE provider='codex' AND data_source=?
           AND event_key IN (SELECT response_key FROM codex_paired)""",
        (USAGE_RECORD,),
    ).rowcount


def resolve_codex_forks(conn: sqlite3.Connection) -> dict[str, int]:
    """Exclude replayed copies; decide the confidence of every event of a forked session.

    A forked file starts with its parent's history, written in one burst within a fraction of a
    second; the fork's own requests come seconds later. An event of a forked session is a copy only
    when it lies in that opening burst (each event at most REPLAY_GAP after the previous one) and
    equals an earlier event of the family. A later request whose counters happen to equal one in
    the parent is never taken for a copy. Events without a token breakdown never end the burst."""
    roots = dict(conn.execute("SELECT session_key, root_key FROM codex_sessions").fetchall())
    parents = dict(
        conn.execute("SELECT session_key, parent_key FROM codex_sessions WHERE parent_key IS NOT NULL").fetchall()
    )
    have_events = {row[0] for row in conn.execute("SELECT DISTINCT session_key FROM events WHERE provider='codex'")}
    forked_families = {roots.get(key, key) for key in parents}
    rows = conn.execute(
        """SELECT id, session_key, sig, ts, excluded, confidence, fork_burst, COALESCE(note,'') note
           FROM events WHERE provider='codex' AND sig IS NOT NULL ORDER BY ts, id"""
    ).fetchall()
    first: set[tuple[str, str]] = set()
    earlier: set[str] = set()
    in_prefix: dict[str, bool] = {}
    last_seen: dict[str, float] = {}
    changes: list[tuple[str | None, str, int]] = []
    stats = {"fork_copies": 0, "fork_own_events": 0, "fork_recovered": 0}
    for row in rows:
        known, inherited = row["sig"] in earlier, INHERITED in row["note"].split("; ")
        earlier.add(row["sig"])
        family = roots.get(row["session_key"], row["session_key"])
        if inherited:
            first.add((family, row["sig"]))  # a fork of this session replays it once more
            confidence = row["confidence"] if row["confidence"] == UNCERTAIN else VERIFIED if known else RECOVERED
            if (row["excluded"], row["confidence"]) != (FORK_COPY if known else None, confidence):
                changes.append((FORK_COPY if known else None, confidence, row["id"]))
            stats["fork_copies" if known else "fork_recovered"] += 1
            continue
        if family not in forked_families:
            continue
        group = (family, row["sig"])
        wanted: str | None = None
        confidence = row["confidence"]
        session = row["session_key"]
        if row["fork_burst"] and in_prefix.setdefault(session, True):
            # The replayed history is one burst at the start of the fork: consecutive events at most
            # REPLAY_GAP apart (measured: the whole replay takes under 0.2 s; a model call takes
            # seconds). Inside the burst an event that matches an earlier one of the family is a copy;
            # one that does not (its original is not in the archive) is kept. The first gap ends the
            # burst, and nothing after it is ever taken for a copy.
            previous = last_seen.get(session)
            if previous is not None and row["ts"] - previous > REPLAY_GAP:
                in_prefix[session] = False
            elif group in first:
                wanted = FORK_COPY
                stats["fork_copies"] += 1
            last_seen[session] = row["ts"]
        if wanted is None:
            first.add(group)
            if row["fork_burst"] and confidence != UNCERTAIN:
                parent_known = parents.get(session) in have_events
                recovered = not parent_known and "replay_window" in row["note"]
                confidence = RECOVERED if recovered else VERIFIED
                stats["fork_recovered" if recovered else "fork_own_events"] += 1
        if row["excluded"] != wanted or row["confidence"] != confidence:
            changes.append((wanted, confidence, row["id"]))
    conn.executemany("UPDATE events SET excluded=?, confidence=? WHERE id=?", changes)
    stats["fork_changes"] = len(changes)
    return stats
