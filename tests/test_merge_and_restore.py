"""Merging copies inside one batch, restore when the final swap fails, shadow results and unread permissions."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import collector, scheduler, shadow
from berkut_token_report.models import SINGLE_SOURCE, VERIFIED, UsageEvent
from berkut_token_report.storage import db
from conftest import Env
from helpers import claude_line, iteration, write_jsonl

TS = 1764583200.0  # 2026-12-01 10:00:00 UTC


def _archive(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "a.db")
    db.migrate(conn)
    return conn


def _event(inp: int, confidence: str, **kw: Any) -> UsageEvent:
    base: dict[str, Any] = {"model": "gemini-4-neon", "data_source": "agy_gen"} | kw
    return UsageEvent(
        provider="antigravity", event_key="K", ts=TS, session_key="s", input_tokens=inp, confidence=confidence, **base
    )


def _store(conn: sqlite3.Connection, events: list[UsageEvent]) -> None:
    with db.transaction(conn):
        db.upsert_events(conn, events, 1, None)


def _row(conn: sqlite3.Connection) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute("SELECT * FROM events WHERE event_key='K'").fetchone()
    return row


def _conflicts(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0])


# ---------- a cross-checked copy after two disagreeing ones in the same batch ----------
@pytest.mark.parametrize("stored", [None, SINGLE_SOURCE])
def test_a_verified_copy_after_two_disagreeing_ones_in_one_batch_wins(tmp_path: Path, stored: str | None) -> None:
    # Across runs: 50 vs 60 is a conflict, then 70 (verified) supersedes it. One batch must end the same way;
    # the old code kept the 50/60 dispute pending, logged it, and (with a stored row) marked that row
    # uncertain without ever writing 70, so the verified value was lost from the totals.
    conn = _archive(tmp_path)
    try:
        if stored:
            _store(conn, [_event(40, stored)])
        _store(conn, [_event(50, SINGLE_SOURCE), _event(60, SINGLE_SOURCE), _event(70, VERIFIED)])
        row = _row(conn)
        assert (row["input_tokens"], row["confidence"]) == (70, VERIFIED)
        assert _conflicts(conn) == 0
    finally:
        conn.close()


def test_a_per_call_copy_after_two_disagreeing_ones_in_one_batch_wins(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(50, SINGLE_SOURCE), _event(60, SINGLE_SOURCE),
                      _event(70, SINGLE_SOURCE, data_source=db.SPLIT_SOURCE, replaces=True)])  # fmt: skip
        row = _row(conn)
        assert (row["input_tokens"], row["data_source"], row["confidence"]) == (70, db.SPLIT_SOURCE, SINGLE_SOURCE)
        assert _conflicts(conn) == 0
    finally:
        conn.close()


# ---------- an equal value found to be a per-call record inside one batch ----------
def test_an_equal_per_call_copy_in_the_same_batch_takes_the_label(tmp_path: Path) -> None:
    # The archive path relabels such a row; the in-batch path once kept the whole-generation label, so a
    # later whole-generation copy with other numbers was logged as a conflict and marked the row uncertain.
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(40, VERIFIED, data_source="agy_gen+steps"),
                      _event(40, VERIFIED, data_source=db.SPLIT_SOURCE, replaces=True)])  # fmt: skip
        assert _row(conn)["data_source"] == db.SPLIT_SOURCE
        _store(conn, [_event(100, SINGLE_SOURCE)])
        row = _row(conn)
        assert (row["input_tokens"], row["confidence"]) == (40, VERIFIED)
        assert _conflicts(conn) == 0
    finally:
        conn.close()


def test_a_replayed_copy_does_not_take_a_per_call_label(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(40, SINGLE_SOURCE, fork_burst=True),
                      _event(40, SINGLE_SOURCE, data_source=db.SPLIT_SOURCE, replaces=True)])  # fmt: skip
        row = _row(conn)
        assert (row["data_source"], row["fork_burst"]) == ("agy_gen", 1)  # the fork resolution decides
    finally:
        conn.close()


# ---------- restore must not lose the live WAL when the final swap fails ----------
def _archive_with_unmerged_wal(tmp_path: Path) -> Path:
    """An archive whose last write is only in its -wal file (as after a crash)."""
    work = tmp_path / "work.db"
    conn = sqlite3.connect(work)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE t(v INTEGER)")
    conn.execute("INSERT INTO t VALUES (42)")
    conn.commit()
    live = tmp_path / "archive.db"
    shutil.copyfile(work, live)
    shutil.copyfile(work.with_name("work.db-wal"), live.with_name("archive.db-wal"))
    conn.close()
    assert live.with_name("archive.db-wal").stat().st_size > 0
    return live


def test_a_swap_that_fails_after_the_wal_is_removed_loses_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = tmp_path / "yedek.db"
    conn = db.connect(good)
    db.migrate(conn)
    conn.close()
    live = _archive_with_unmerged_wal(tmp_path)

    real = Path.replace

    def locked(self: Path, target: Any) -> Path:
        if Path(target) == live:  # a reader holding the archive open on Windows: the swap keeps failing
            raise PermissionError("the file is in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", locked)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        db.restore(good, live)
    check = sqlite3.connect(live)
    try:
        assert check.execute("SELECT v FROM t").fetchall() == [(42,)]  # the old order lost this row
    finally:
        check.close()
    assert not live.with_name(live.name + ".restore").exists()


def test_replace_is_retried_while_the_file_is_briefly_in_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src, dst = tmp_path / "a", tmp_path / "b"
    src.write_text("new", encoding="utf-8")
    dst.write_text("old", encoding="utf-8")
    real, calls = Path.replace, []

    def flaky(self: Path, target: Any) -> Path:
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError("in use")
        return real(self, target)

    monkeypatch.setattr(Path, "replace", flaky)
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    db._replace_retrying(src, dst)
    assert (dst.read_text(encoding="utf-8"), len(calls)) == ("new", 3)


# ---------- shadow results ----------
def test_a_parseable_but_incomplete_shadow_result_is_a_failure_not_a_crash(
    env: Env, capsys: pytest.CaptureFixture[str]
) -> None:
    env.paths.shadow.mkdir(parents=True, exist_ok=True)
    (env.paths.shadow / "2026-12-13-090000.json").write_text('{"date":"2026-12-13","passed":true}', encoding="utf-8")
    assert shadow.report(env.paths) == 1  # the old check let it through and report() raised KeyError
    assert "OKUNAMADI" in capsys.readouterr().out
    with pytest.raises(ValueError):
        shadow.load_result(env.paths.shadow / "2026-12-13-090000.json")


def test_two_shadow_runs_in_the_same_second_get_two_files(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    class Frozen:
        @staticmethod
        def now() -> Any:
            class T:
                @staticmethod
                def strftime(_fmt: str) -> str:
                    return "133000"

            return T()

    monkeypatch.setattr(shadow, "datetime", Frozen)
    env.paths.shadow.mkdir(parents=True, exist_ok=True)
    first = shadow.new_result_path(env.paths, "2026-12-13")
    first.write_text(json.dumps({}), encoding="utf-8")
    second = shadow.new_result_path(env.paths, "2026-12-13")
    assert (first.name, second.name) == ("2026-12-13-133000.json", "2026-12-13-133000-2.json")
    second.write_text("{}", encoding="utf-8")
    assert [p.name for p in shadow.result_files(env.paths)] == [first.name, second.name]


# ---------- a per-call row is never overwritten by a whole-generation copy ----------
def test_a_verified_whole_generation_copy_never_overwrites_a_per_call_row(tmp_path: Path) -> None:
    # One generation, two calls (40 + 60): stored call by call; the first call keeps the generation's id.
    # Another agy folder holds the same conversation unsplit and cross-checked: 100 under that id. Taking it
    # would count 100 + 60 = 160. The split row is only single_source,
    # but a verified whole-generation copy must not supersede it.
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(40, SINGLE_SOURCE, data_source=db.SPLIT_SOURCE, replaces=True)])
        _store(conn, [_event(100, VERIFIED, data_source="agy_gen+steps")])
        row = _row(conn)
        assert (row["input_tokens"], row["data_source"]) == (40, db.SPLIT_SOURCE)
        assert _conflicts(conn) == 0
    finally:
        conn.close()


def test_an_equal_whole_generation_copy_raises_confidence_but_keeps_the_per_call_label(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(40, SINGLE_SOURCE, data_source=db.SPLIT_SOURCE, replaces=True)])
        _store(conn, [_event(40, VERIFIED, data_source="agy_gen+steps")])
        row = _row(conn)
        assert (row["confidence"], row["data_source"]) == (VERIFIED, db.SPLIT_SOURCE)
    finally:
        conn.close()


# ---------- one unusable record must not fail every shadow run ----------
def test_shadow_passes_when_the_only_problem_is_a_record_both_scans_skip(env: Env) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=10)])
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        broken = json.dumps(claude_line("m9", "r9", "2026-12-01T10:00:30Z", inp=3, out=3))[:-7]
        handle.write(broken + "\n")  # a damaged usage line: read by every full scan, never usable
    write_jsonl(path, [claude_line("m2", "r2", "2026-12-01T10:01:00Z", inp=1, out=1)], append=True)
    assert env.collect() == collector.EXIT_PARTIAL  # the run that first meets it says so
    assert shadow.run(env.paths) == 0  # the old code failed here, and on every later day
    result = json.loads(shadow.result_files(env.paths)[-1].read_text(encoding="utf-8"))
    assert (result["passed"], result["full_scan_skipped_records"]) == (True, 1)


def test_a_provider_that_could_not_be_read_still_fails_the_shadow(env: Env) -> None:
    env.paths.home.mkdir(parents=True, exist_ok=True)
    conn = db.connect(env.paths.db)
    try:
        db.migrate(conn)
        with db.transaction(conn):
            conn.execute(
                "INSERT INTO runs(started, mode, status, stats, error) VALUES(0, 'x', 'partial', ?, 'codex')",
                (json.dumps({"claude": {"bad_lines": 1}}),),
            )
    finally:
        conn.close()
    assert shadow._skipped_only(env.paths.db) is None
    assert not shadow._clean(collector.EXIT_PARTIAL, None)


# ---------- an ACL that was not read back is a refusal, not a pass ----------
def test_a_folder_missing_from_the_acl_output_is_refused() -> None:
    home = r"C:\Users\Örnek\.berkut-token-report"
    text = "ME|S-1-5-21-1-2-3-1001\n" + r"C:\Users\?rnek\.berkut-token-report|S-1-5-18|SYSTEM|2032127|Allow|0"
    with pytest.raises(RuntimeError, match="okunamadı"):
        scheduler.parse_acl(text, {home: scheduler.WRITE_MASK})  # old code: [] (nobody else can write)


def test_acl_output_with_a_byte_order_mark_is_read() -> None:
    home = r"C:\Users\Örnek\.berkut-token-report"
    text = "\ufeffME|S-1-5-21-1-2-3-1001\n" + home + "|S-1-5-21-1-2-3-1002|PC\\other|2|Allow|0"
    assert scheduler.parse_acl(text, {home: scheduler.WRITE_MASK}) == [home + ": PC\\other"]


# ---------- busy and paused exits are not task failures ----------
@pytest.mark.parametrize(("code", "failed"), [(1, True), (2, True), (3, False), (4, False)])
def test_busy_and_paused_exits_are_not_task_failures(code: int, failed: bool) -> None:
    text = json.dumps({scheduler.TASK_COLLECT: {"state": "Ready", "last": "2026-12-13T09:40:01", "result": code,
                                                "next": ""}})  # fmt: skip
    state = scheduler.format_task_states(text, (scheduler.TASK_COLLECT,))[scheduler.TASK_COLLECT]
    assert (scheduler.task_failure(state) is not None) is failed
    assert {collector.EXIT_BUSY, collector.EXIT_PAUSED} <= scheduler.TASK_RESULTS_OK


# ---------- the restored copy itself is checked ----------
def test_a_restored_copy_that_fails_its_check_replaces_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    good = tmp_path / "yedek.db"
    conn = db.connect(good)
    db.migrate(conn)
    conn.close()
    live = _archive_with_unmerged_wal(tmp_path)
    real_connect = sqlite3.connect

    class Damaged(sqlite3.Connection):
        def execute(self, sql: str, *a: Any) -> sqlite3.Cursor:
            if sql == "PRAGMA integrity_check":
                return super().execute("SELECT 'page 3: btree damaged'")
            return super().execute(sql, *a)

    class Sqlite:
        def __getattr__(self, name: str) -> Any:
            return getattr(sqlite3, name)

        @staticmethod
        def connect(target: Any, *a: Any, **k: Any) -> Any:
            if str(target).endswith(".restore"):
                k["factory"] = Damaged
            return real_connect(target, *a, **k)

    monkeypatch.setattr(db, "sqlite3", Sqlite())
    with pytest.raises(RuntimeError, match="bozuk"):
        db.restore(good, live)
    check = real_connect(live)
    try:
        assert check.execute("SELECT v FROM t").fetchall() == [(42,)]
    finally:
        check.close()
    assert not live.with_name(live.name + ".restore").exists()


# ---------- a fallback whose final call left nothing keeps the earlier attempt ----------
def test_a_fallback_with_an_empty_final_call_keeps_the_earlier_attempt(env: Env) -> None:
    line = claude_line("m1", "r1", "2026-12-01T10:00:00Z",
                       iterations=[iteration("message", inp=7, out=9), iteration("fallback_message")])  # fmt: skip
    write_jsonl(env.claude / "p" / "a.jsonl", [line])
    env.collect()
    with env.db() as conn:
        rows = conn.execute("SELECT input_tokens, output_tokens, data_source FROM events").fetchall()
    assert rows == [(7, 9, "claude_jsonl_iteration")]  # the old code stored nothing at all
