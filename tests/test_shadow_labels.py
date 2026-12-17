"""Session and project labels of copied Claude requests do not depend on the order files are read in.

A fork copies requests of an older session into its own file, with the same counters but its own session
and project. Scheduled scans read the original first and kept its labels; the fresh full scan reads files
in path order, met the fork first and kept the fork's. These tests pin the order-independent rule
(storage.db.merge_max_into) and the reading of marked copies (providers.claude, `requestSessionId`): a
marked copy decides the session, equal cache-write totals are chosen independent of order, and a label
whose file Claude deleted is kept and reported apart by the shadow."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import collector, shadow
from berkut_token_report.config import Paths
from berkut_token_report.core.normalization import opaque
from berkut_token_report.models import MERGE_MAX, MERGE_STRICT, VERIFIED, UsageEvent
from berkut_token_report.providers.claude import ClaudeProvider
from berkut_token_report.storage import db
from conftest import Env
from helpers import claude_line, iteration, write_jsonl

T1, T2, T3 = "2026-12-01T10:00:00.000Z", "2026-12-01T10:05:00.000Z", "2026-12-01T11:00:00.000Z"


def _copy(entry: dict[str, Any], *, session: str, cwd: str, marked: bool) -> dict[str, Any]:
    """What a fork writes: the same request under the fork's own session and folder."""
    out = dict(entry, sessionId=session, cwd=cwd, uuid=entry["uuid"] + "-copy")
    if marked:
        out["requestSessionId"] = entry["sessionId"]
    return out


def _write_sessions(env: Env, *, marked: bool) -> tuple[Path, Path, list[dict[str, Any]]]:
    # The fork's folder sorts before the original's, so a path-order scan meets the copies first.
    orig = env.claude / "z-original" / "orig.jsonl"
    fork = env.claude / "a-fork" / "fork.jsonl"
    first = claude_line("m1", "r1", T1, inp=10, out=5, session="orig", cwd="C:\\work\\Alpha")
    second = claude_line("m2", "r2", T2, inp=20, out=6, session="orig", cwd="C:\\work\\Alpha")
    write_jsonl(orig, [first, second])
    copies = [_copy(e, session="fork", cwd="/root/Beta", marked=marked) for e in (first, second)]
    own = claude_line("m3", "r3", T3, inp=30, out=7, session="fork", cwd="/root/Beta")
    return orig, fork, [*copies, own]


def _labels(path: Path) -> dict[str, tuple[str, str | None]]:
    conn = sqlite3.connect(path)
    try:
        return {k: (s, p) for k, s, p in conn.execute("SELECT event_key, session_key, project FROM events")}
    finally:
        conn.close()


def _shadow_diff(archive: Path, fresh: Path) -> dict[str, Any]:
    conn = db.connect(archive, readonly=True)
    try:
        conn.execute("ATTACH DATABASE ? AS fresh", (fresh.resolve().as_uri() + "?mode=ro",))
        return shadow._compare(conn, 4102444800.0)  # 2100-01-01: every event is compared
    finally:
        conn.close()


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_late_unreadable_original_keeps_labels_across_batches(
    env: Env, monkeypatch: pytest.MonkeyPatch, error: type[OSError]
) -> None:
    orig, fork, copies = _write_sessions(env, marked=False)
    assert env.collect() == collector.EXIT_OK
    write_jsonl(fork, copies)
    for number in range(199):
        write_jsonl(
            env.claude / "b-fill" / f"{number:03}.jsonl",
            [
                claude_line(
                    f"fill-{number}", f"r-{number}", T3, inp=1, out=1, session=f"fill-{number}", cwd="/root/Fill"
                )
            ],
        )
    original_scan = ClaudeProvider.scan

    def fail_original(self: ClaudeProvider, path: Path, cursor: dict[str, Any] | None, full: bool) -> Any:
        if path == orig and full:
            raise error("simulated")
        return original_scan(self, path, cursor, full)

    with monkeypatch.context() as patch:
        patch.setattr(ClaudeProvider, "scan", fail_original)
        assert env.collect(full=True) == (collector.EXIT_PARTIAL if error is PermissionError else collector.EXIT_OK)
    with env.db() as conn:
        assert (
            conn.execute("SELECT project FROM events WHERE event_key=?", (opaque("claude", "m1", "r1"),)).fetchone()[0]
            == "Alpha"
        )
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        assert (
            conn.execute("SELECT project FROM events WHERE event_key=?", (opaque("claude", "m1", "r1"),)).fetchone()[0]
            == "Alpha"
        )


@pytest.mark.parametrize("marked", [True, False])
def test_incremental_archive_and_fresh_scan_keep_the_same_labels(env: Env, tmp_path: Path, marked: bool) -> None:
    # The original is read by an earlier scheduled run, the fork appears later.
    _orig, fork, fork_lines = _write_sessions(env, marked=marked)
    assert env.collect() == collector.EXIT_OK
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    fresh = Paths.at(tmp_path / "fresh-home")
    assert collector.run(full=True, report=False, backup=False, paths=fresh) == collector.EXIT_OK
    assert _labels(env.paths.db) == _labels(fresh.db)
    diff = _shadow_diff(env.paths.db, fresh.db)
    assert (diff["different"]["events"], diff["missing_in_archive"]["events"], diff["only_in_archive"]["events"]) == (
        0, 0, 0,
    )  # fmt: skip


def test_marked_fork_copy_belongs_to_the_session_and_folder_that_made_the_request(env: Env) -> None:
    _orig, fork, fork_lines = _write_sessions(env, marked=True)
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        rows = {k: (s, p) for k, s, p in conn.execute("SELECT event_key, session_key, project FROM events")}
    original = (opaque("claude", "orig"), "Alpha")
    assert rows[opaque("claude", "m1", "r1")] == original
    assert rows[opaque("claude", "m2", "r2")] == original
    assert rows[opaque("claude", "m3", "r3")] == (opaque("claude", "fork"), "Beta")  # the fork's own request
    assert env.count("claude") == 3  # a copy is never a second request


def test_marked_copy_alone_states_no_project(env: Env) -> None:
    # The original file is gone (Claude deletes old transcripts): the copy's folder is the fork's, not the
    # request's, so the project stays unknown instead of guessed; the session is still the original one.
    _orig, fork, fork_lines = _write_sessions(env, marked=True)
    _orig.unlink()
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        row = conn.execute(
            "SELECT session_key, project FROM events WHERE event_key=?", (opaque("claude", "m1", "r1"),)
        ).fetchone()
    assert tuple(row) == (opaque("claude", "orig"), None)


def _event(
    session: str, project: str | None, *, marked: bool = False, writes: tuple[int, int] = (0, 0), source: int = 1
) -> UsageEvent:
    return UsageEvent(
        provider="claude", event_key="K", ts=1764583200.0, session_key=session, project=project, input_tokens=10,
        output_tokens=5, cache_write_5m_tokens=writes[0], cache_write_1h_tokens=writes[1], model="claude-opus-5-5",
        model_source="record", confidence=VERIFIED, data_source="claude_jsonl", merge=MERGE_MAX,
        note=db.REQUEST_SESSION if marked else None, source_id=source,
    )  # fmt: skip


def _fold(tmp_path: Path, events: list[UsageEvent], one_batch: bool) -> sqlite3.Row:
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        for run, batch in enumerate([events] if one_batch else [[e] for e in events], 1):
            with db.transaction(conn):
                db.upsert_events(conn, batch, run, None)
        row: sqlite3.Row = conn.execute(
            """SELECT session_key, project, input_tokens, cache_write_5m_tokens, cache_write_1h_tokens
               FROM events WHERE event_key='K'"""
        ).fetchone()
        return row
    finally:
        conn.close()


COPIES = [("s-un", "un-data-analyst"), ("s-nordic", "nordichunt"), ("s-none", None)]


@pytest.mark.parametrize("order", [(0, 1, 2), (2, 1, 0), (1, 2, 0), (2, 0, 1)])
@pytest.mark.parametrize("one_batch", [True, False])
def test_labels_do_not_depend_on_reading_order(tmp_path: Path, order: tuple[int, ...], one_batch: bool) -> None:
    # Copies without a marker: no field says which is the original, so a fixed order decides: a copy that
    # states a project wins over one that does not, then the smaller labels. Same result in one batch and
    # across runs (against a stored row), whatever came first.
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        events = [_event(*COPIES[i]) for i in order]
        batches = [events] if one_batch else [[e] for e in events]
        for run, batch in enumerate(batches, 1):
            with db.transaction(conn):
                db.upsert_events(conn, batch, run, None)
        row = conn.execute("SELECT session_key, project, input_tokens FROM events WHERE event_key='K'").fetchone()
        assert tuple(row) == ("s-nordic", "nordichunt", 10)
    finally:
        conn.close()


@pytest.mark.parametrize("relabel", [True, False])
def test_a_full_run_replaces_a_label_no_current_copy_carries(tmp_path: Path, relabel: bool) -> None:
    # Older code stored a marked copy under the fork's session ("s-aaa-fork"): no line yields that label any
    # more, and it sorts first, so merging can never remove it. A full run takes the labels from the copies
    # it reads (in two batches here, as files are stored in batches); an incremental run keeps merging.
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-aaa-fork", "OtherProject")], 1, None)
        for batch in ([_event("s-zzz", None)], [_event("s-orig", "OtherProject")]):
            with db.transaction(conn):
                db.upsert_events(conn, batch, 2, None, relabel_sources={1} if relabel else None)
        row = conn.execute("SELECT session_key, project, input_tokens FROM events WHERE event_key='K'").fetchone()
        expected = ("s-orig", "OtherProject") if relabel else ("s-aaa-fork", "OtherProject")
        assert tuple(row) == (*expected, 10)
    finally:
        conn.close()


def test_a_full_run_resets_a_label_once_even_when_its_first_copy_changes_nothing(tmp_path: Path) -> None:
    # The first copy of the run equals the stored row: nothing to write, but the row is now read in this run,
    # so the next copy merges with it instead of resetting it once more (batches come file by file).
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-orig", "OtherProject")], 1, None)
        for batch in ([_event("s-orig", "OtherProject")], [_event("s-zzz", None)]):
            with db.transaction(conn):
                db.upsert_events(conn, batch, 2, None, relabel_sources={1})
        row = conn.execute("SELECT session_key, project FROM events WHERE event_key='K'").fetchone()
        assert tuple(row) == ("s-orig", "OtherProject")
    finally:
        conn.close()


def test_a_full_run_keeps_labels_whose_file_is_gone(tmp_path: Path) -> None:
    # The original (file 1) was deleted; only a copy elsewhere (file 2) is read. Its labels are worse
    # knowledge than the stored ones, which no line can give again: kept.
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-orig", "Alpha", source=1)], 1, None)
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-orig", None, marked=True, source=2)], 2, None, relabel_sources={2})
        row = conn.execute("SELECT session_key, project, source_id FROM events WHERE event_key='K'").fetchone()
        assert tuple(row) == ("s-orig", "Alpha", 1)
    finally:
        conn.close()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("one_batch", [True, False])
def test_equal_cache_write_totals_do_not_depend_on_reading_order(
    tmp_path: Path, reverse: bool, one_batch: bool
) -> None:
    # Two copies state the same 100 written tokens with a different TTL split: one is chosen (never added),
    # and the choice must not be "whichever came first".
    events = [_event("s", "P", writes=(100, 0)), _event("s", "P", writes=(0, 100))]
    row = _fold(tmp_path, events[::-1] if reverse else events, one_batch)
    assert (row["cache_write_5m_tokens"], row["cache_write_1h_tokens"]) == (0, 100)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("one_batch", [True, False])
def test_a_marked_copy_decides_the_session_over_an_unmarked_fork(
    tmp_path: Path, reverse: bool, one_batch: bool
) -> None:
    # The original is gone. A newer fork's copy names the session that made the request; an older fork's
    # copy has no marker and carries its own session and folder. The marker is known, the folder a guess.
    events = [_event("s-orig", None, marked=True), _event("s-old-fork", "Beta")]
    row = _fold(tmp_path, events[::-1] if reverse else events, one_batch)
    assert (row["session_key"], row["project"]) == ("s-orig", None)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("one_batch", [True, False])
def test_a_marked_copy_takes_the_folder_of_the_original(tmp_path: Path, reverse: bool, one_batch: bool) -> None:
    # The usual case: the original is present and has no marker.
    events = [_event("s-orig", None, marked=True), _event("s-orig", "Zeta")]
    row = _fold(tmp_path, events[::-1] if reverse else events, one_batch)
    assert (row["session_key"], row["project"]) == ("s-orig", "Zeta")


@pytest.mark.parametrize("marked", [True, False])
def test_a_deleted_original_does_not_fail_the_shadow_on_labels(env: Env, tmp_path: Path, marked: bool) -> None:
    # Claude deletes transcripts older than 30 days. The archive read the original while it existed; the
    # fresh scan only sees the fork's copy. The labels differ for a known reason and are reported apart;
    # counters must still agree. A full run keeps the original's labels.
    orig, fork, fork_lines = _write_sessions(env, marked=marked)
    assert env.collect() == collector.EXIT_OK
    orig.unlink()
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    assert env.collect(full=True) == collector.EXIT_OK
    labels = _labels(env.paths.db)
    assert labels[opaque("claude", "m1", "r1")] == (opaque("claude", "orig"), "Alpha")
    fresh = Paths.at(tmp_path / "fresh-home")
    assert collector.run(full=True, report=False, backup=False, paths=fresh) == collector.EXIT_OK
    diff = _shadow_diff(env.paths.db, fresh.db)
    assert (diff["different"]["events"], diff["labels_from_gone_file"]["events"]) == (0, 2)
    assert diff["missing_in_archive"]["events"] == 0


def test_a_counter_difference_still_fails_when_the_label_file_is_gone(env: Env, tmp_path: Path) -> None:
    orig, fork, fork_lines = _write_sessions(env, marked=True)
    assert env.collect() == collector.EXIT_OK
    orig.unlink()
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        conn.execute(
            "UPDATE events SET output_tokens=output_tokens+1 WHERE event_key=?", (opaque("claude", "m1", "r1"),)
        )
    fresh = Paths.at(tmp_path / "fresh-home")
    assert collector.run(full=True, report=False, backup=False, paths=fresh) == collector.EXIT_OK
    diff = _shadow_diff(env.paths.db, fresh.db)
    assert (diff["different"]["events"], diff["labels_from_gone_file"]["events"]) == (1, 1)


# The shadow's exception is for copies only, a source
# pointer follows a surviving file, a file that cannot be read in a full run keeps its labels and is seen
# as gone when it is, a full run cut short is finished by the next run, and the marker is pinned.


def _archive(path: Path, events: list[UsageEvent], gone: set[int]) -> None:
    conn = db.connect(path)
    db.migrate(conn)
    try:
        with db.transaction(conn):
            for source in (1, 2):
                conn.execute(
                    "INSERT INTO sources(id,provider,path,first_seen,last_scan,missing_since) VALUES(?,?,?,?,?,?)",
                    (source, "x", f"file-{source}", 0, 0, 1.0 if source in gone else None),
                )
            db.upsert_events(conn, events, 1, None)
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("provider", "merge", "excused"), [("claude", MERGE_MAX, True), ("codex", MERGE_STRICT, False)]
)
def test_only_copied_labels_are_excused_when_their_file_is_gone(
    tmp_path: Path, provider: str, merge: str, excused: bool
) -> None:
    # A Codex or Antigravity row is one record: a label that differs from a fresh scan is wrong, even when
    # the file it was first read from moved (Codex archives every rollout) or was deleted.
    archive, fresh = tmp_path / "archive.db", tmp_path / "fresh.db"
    _archive(archive, [replace(_event("s", "Alpha", source=1), provider=provider, merge=merge)], gone={1})
    _archive(fresh, [replace(_event("s", "Beta", source=2), provider=provider, merge=merge)], gone=set())
    diff = _shadow_diff(archive, fresh)
    expected = (0, 1) if excused else (1, 0)
    assert (diff["different"]["events"], diff["labels_from_gone_file"]["events"]) == expected


@pytest.mark.parametrize(("merge", "project"), [(MERGE_STRICT, "Alpha"), (MERGE_MAX, "Alpha"), (MERGE_MAX, None)])
@pytest.mark.parametrize("gone", [True, False])
def test_a_row_moves_to_a_surviving_file_that_holds_the_same_record(
    tmp_path: Path, merge: str, project: str | None, gone: bool
) -> None:
    # File 1 is gone, file 2 still gives the same record: the row points at file 2. A copy whose labels
    # differ (project None against Alpha) does not take over a MERGE_MAX row's labels or file.
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        with db.transaction(conn):
            db.upsert_events(conn, [replace(_event("s", "Alpha", source=1), merge=merge)], 1, None)
        with db.transaction(conn):
            copy = replace(_event("s", project, source=2), merge=merge)
            db.upsert_events(conn, [copy], 2, None, gone_sources={1} if gone else set())
        row = conn.execute("SELECT project, source_id, input_tokens FROM events WHERE event_key='K'").fetchone()
        moves = gone and (merge == MERGE_STRICT or project == "Alpha")
        assert tuple(row) == ("Alpha", 2 if moves else 1, 10)
    finally:
        conn.close()


class _Crash(BaseException):
    """A kill in the middle of a run: not an error of one file, it stops the whole run."""


def _failing_scan(monkeypatch: pytest.MonkeyPatch, name: str, exc: BaseException) -> None:
    real = ClaudeProvider.scan

    def scan(self: ClaudeProvider, path: Path, cursor: Any, full: bool) -> Any:
        if path.name == name and full:
            raise exc
        return real(self, path, cursor, full)

    monkeypatch.setattr(ClaudeProvider, "scan", scan)


@pytest.mark.parametrize("exc", [FileNotFoundError("gone"), PermissionError("locked")])
def test_a_file_a_full_run_cannot_read_keeps_its_labels(
    env: Env, monkeypatch: pytest.MonkeyPatch, exc: OSError
) -> None:
    # Both files are read; the original's labels win (Alpha < Beta). In a full run the original vanishes
    # (or cannot be opened) after discovery: no line of it was read, so its labels are not reset from the
    # fork's copy. A vanished file is recorded as gone in that run; a locked one is not.
    orig, fork, fork_lines = _write_sessions(env, marked=False)
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    _failing_scan(monkeypatch, orig.name, exc)
    env.collect(full=True)
    assert _labels(env.paths.db)[opaque("claude", "m1", "r1")] == (opaque("claude", "orig"), "Alpha")
    with env.db() as conn:
        (missing,) = conn.execute("SELECT missing_since FROM sources WHERE path=?", (str(orig),)).fetchone()
    assert (missing is not None) == isinstance(exc, FileNotFoundError)


def test_a_full_run_cut_short_is_finished_by_the_next_run(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Labels left by older code; a full run would fix them but is killed half way. The files it did not
    # reach are unchanged, so an ordinary next run would skip them: it runs as a full one instead.
    _orig, fork, fork_lines = _write_sessions(env, marked=True)
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        conn.execute("UPDATE events SET session_key='0-stale', project='Aaa'")
    # A context of its own: undoing the fixture's monkeypatch would also undo the env fixture's source and
    # data homes, and the next run would read the real logs.
    with monkeypatch.context() as patch:
        _failing_scan(patch, "orig.jsonl", _Crash())
        with pytest.raises(_Crash):
            env.collect(full=True)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        assert db.meta_get(conn, "full_pending:claude") is None
    fresh = Paths.at(tmp_path / "fresh-home")
    assert collector.run(full=True, report=False, backup=False, paths=fresh) == collector.EXIT_OK
    assert _labels(env.paths.db) == _labels(fresh.db)


def test_a_full_run_drops_a_marker_no_current_copy_carries(tmp_path: Path) -> None:
    # The stored row says a marked copy decided its session; the full run reads only an unmarked copy of
    # the same file. The marker must go, or the row would keep refusing unmarked copies no line justifies.
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    try:
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-orig", None, marked=True, source=1)], 1, None)
        with db.transaction(conn):
            db.upsert_events(conn, [_event("s-orig", "Zeta", source=1)], 2, None, relabel_sources={1})
        row = conn.execute("SELECT session_key, project, note FROM events WHERE event_key='K'").fetchone()
        assert tuple(row) == ("s-orig", "Zeta", None)
    finally:
        conn.close()


def test_an_earlier_attempt_in_a_marked_copy_belongs_to_the_request_session(env: Env) -> None:
    # A fallback line copied by a newer fork (marked) and by an older fork (no marker): the earlier attempt
    # is an event of its own and, like the request, takes the session the marker names.
    fallback = [iteration("message", inp=2, out=2, w1h=100), iteration("fallback_message", inp=3, out=4, w1h=50)]
    line = claude_line("m1", "r1", T1, inp=3, out=4, session="orig", cwd="C:\\work\\Alpha", iterations=fallback)
    write_jsonl(env.claude / "b-new-fork" / "new.jsonl", [_copy(line, session="new", cwd="/root/Beta", marked=True)])
    write_jsonl(env.claude / "a-old-fork" / "old.jsonl", [_copy(line, session="old", cwd="/root/Gamma", marked=False)])
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        rows = conn.execute("SELECT data_source, session_key, project FROM events").fetchall()
    assert {(d, s, p) for d, s, p in rows} == {
        ("claude_jsonl", opaque("claude", "orig"), None),
        ("claude_jsonl_iteration", opaque("claude", "orig"), None),
    }


def test_collect_full_brings_stale_labels_in_line_with_a_fresh_scan(env: Env, tmp_path: Path) -> None:
    _orig, fork, fork_lines = _write_sessions(env, marked=True)
    write_jsonl(fork, fork_lines)
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:  # what older code could leave behind: labels that sort first and no line yields
        conn.execute("UPDATE events SET session_key='0-stale', project='Aaa'")
    assert env.collect(full=True) == collector.EXIT_OK
    fresh = Paths.at(tmp_path / "fresh-home")
    assert collector.run(full=True, report=False, backup=False, paths=fresh) == collector.EXIT_OK
    assert _labels(env.paths.db) == _labels(fresh.db)
    assert _shadow_diff(env.paths.db, fresh.db)["different"]["events"] == 0
