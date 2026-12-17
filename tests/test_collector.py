"""Archive robustness: idempotency, incremental == full, file changes, locks, crashes, disk full, restore."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from berkut_token_report import collector
from berkut_token_report.config import Paths
from berkut_token_report.storage import db
from conftest import TOK, Env
from helpers import CodexSession, agy_db, agy_usage, claude_line, write_jsonl

SRC = str(Path(__file__).resolve().parents[1] / "src")


def seed(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [claude_line(f"m{i}", f"r{i}", f"2026-12-01T10:0{i}:00Z", inp=i, out=10) for i in range(1, 6)],
    )
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    agy_db(env.agy / "antigravity" / "conversations" / "c.db",
           gens=[(agy_usage("R1", inp=3, read=0, think=1, visible=1), "gemini-4-neon", "2026-12-01T10:00:00Z")])  # fmt: skip


# claude 1..5 + 5*10 = 65; codex 110; agy 3 + 2 = 5 -> 180
SEED_TOTAL = 180


def snapshot(paths: Paths) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(paths.db)
    try:
        return [
            tuple(r)
            for r in conn.execute(f"SELECT provider, event_key, {TOK}, excluded, confidence FROM events ORDER BY 1,2")
        ]
    finally:
        conn.close()


def test_idempotent_and_unchanged_files_are_skipped(env: Env) -> None:
    seed(env)
    assert env.collect() == collector.EXIT_OK
    first = snapshot(env.paths)
    assert env.total() == SEED_TOTAL
    assert env.collect() == collector.EXIT_OK
    assert snapshot(env.paths) == first
    with env.db() as conn:
        stats = json.loads(conn.execute("SELECT stats FROM provider_status WHERE provider='claude'").fetchone()[0])
    assert stats["files_unchanged"] == 1 and "files_scanned" not in stats
    assert env.collect(full=True) == collector.EXIT_OK  # a forced full re-read changes nothing either
    assert snapshot(env.paths) == first


def test_incremental_equals_full_scan(env: Env, tmp_path: Path) -> None:
    seed(env)
    env.collect()
    write_jsonl(
        env.claude / "p" / "a.jsonl", [claude_line("m9", "r9", "2026-12-01T11:00:00Z", inp=7, out=3)], append=True
    )
    s = CodexSession("B", "2026-12-01T12:00:00Z").call("2026-12-01T12:00:05Z", 50, 0, 5)
    write_jsonl(env.codex / "sessions" / "rollout-b.jsonl", s.lines)
    env.collect()
    fresh = Paths.at(tmp_path / "fresh")
    collector.run(full=True, paths=fresh)
    assert snapshot(env.paths) == snapshot(fresh)
    assert env.total() == SEED_TOTAL + 10 + 55


def test_truncation_and_same_size_rewrite(env: Env) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(
        path,
        [
            claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=10),
            claude_line("m2", "r2", "2026-12-01T10:01:00Z", inp=2, out=10),
        ],
    )
    env.collect()
    assert env.total() == 23
    # Same size, different content (m3 replaces m2, same digit count): detected by the content fingerprint.
    write_jsonl(
        path,
        [
            claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=10),
            claude_line("m3", "r3", "2026-12-01T10:01:00Z", inp=2, out=10),
        ],
    )
    env.collect()
    assert env.total() == 23 + 12  # m2 stays in the archive (history is never deleted), m3 is added
    # Truncation: the file is cut back to one line, then grows again. Nothing is double counted.
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=10)])
    env.collect()
    write_jsonl(path, [claude_line("m4", "r4", "2026-12-01T10:02:00Z", inp=4, out=10)], append=True)
    env.collect()
    assert env.total() == 23 + 12 + 14


def test_missing_source_keeps_history(env: Env) -> None:
    seed(env)
    env.collect()
    (env.claude / "p" / "a.jsonl").unlink()
    env.collect()
    assert env.total() == SEED_TOTAL
    with env.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM sources WHERE missing_since IS NOT NULL").fetchone()[0] == 1


def test_second_collector_exits_immediately(env: Env) -> None:
    seed(env)
    env.paths.home.mkdir(parents=True, exist_ok=True)
    with collector.single_instance(env.paths.lock):
        assert env.collect() == collector.EXIT_BUSY
    assert env.collect() == collector.EXIT_OK


def test_locked_archive_fails_cleanly_and_recovers(env: Env) -> None:
    seed(env)
    env.collect()
    report_before = env.paths.report_data.read_bytes()
    blocker = sqlite3.connect(env.paths.db, timeout=0)
    blocker.execute("BEGIN IMMEDIATE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            env.collect()
    finally:
        blocker.rollback()
        blocker.close()
    assert env.paths.report_data.read_bytes() == report_before  # the last good report survives
    assert env.collect() == collector.EXIT_OK
    assert env.total() == SEED_TOTAL


def test_paused_tracking_does_nothing(env: Env) -> None:
    seed(env)
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.pause_flag.write_text("x", encoding="utf-8")
    assert env.collect() == collector.EXIT_PAUSED
    assert not env.paths.db.exists()


def test_one_failing_provider_does_not_stop_the_others(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(env)
    from berkut_token_report.providers import codex

    def boom(self: object) -> list[Path]:
        raise PermissionError("erisim yok")

    monkeypatch.setattr(codex.CodexProvider, "discover", boom)
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.total("claude") == 65 and env.total("antigravity") == 5
    with env.db() as conn:
        assert "erisim yok" in conn.execute("SELECT error FROM provider_status WHERE provider='codex'").fetchone()[0]


def test_interrupted_batch_rolls_back_and_is_redone(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(env)
    real = db.upsert_events
    calls = {"n": 0}

    def failing_once(conn: sqlite3.Connection, *args: object, **kw: object) -> object:
        calls["n"] += 1
        result = real(conn, *args, **kw)  # type: ignore[arg-type]
        if calls["n"] == 1:
            raise RuntimeError("yarıda kesildi")  # after the rows were written, before COMMIT
        return result

    monkeypatch.setattr(db, "upsert_events", failing_once)
    # The batch is rolled back as a whole and then stored file by file: nothing is lost or doubled.
    assert env.collect() == collector.EXIT_OK
    assert env.total() == SEED_TOTAL
    with env.db() as conn:
        stats = json.loads(conn.execute("SELECT stats FROM provider_status WHERE provider='claude'").fetchone()[0])
    assert stats["batch_retries"] == 1


def test_a_file_that_cannot_be_stored_does_not_block_the_others(env: Env) -> None:
    seed(env)
    bad = claude_line("mx", "rx", "2026-12-01T10:00:00Z", inp=1, out=1)
    bad["message"]["model"] = "\ud800"  # a lone surrogate: valid JSON, not valid UTF-8
    huge = claude_line("my", "ry", "2026-12-01T10:00:00Z", inp=2**63, out=1)
    numeric_ts = claude_line("mz", "rz", "2026-12-01T10:00:00Z", inp=1, out=1)
    numeric_ts["timestamp"] = 1764583200
    write_jsonl(env.claude / "p" / "0-bad.jsonl", [bad, huge, numeric_ts])
    # The other files are stored; the two lines left out make the run partial instead of looking complete.
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.total() == SEED_TOTAL + 2  # the lone-surrogate line is kept with a cleaned model name
    assert env.collect() == collector.EXIT_OK  # counted once: the next run reads nothing new
    with env.db() as conn:
        stats = json.loads(conn.execute("SELECT stats FROM sources WHERE path LIKE '%0-bad.jsonl'").fetchone()[0])
        model = conn.execute("SELECT model FROM events WHERE input_tokens=1 AND output_tokens=1").fetchone()[0]
    assert stats["bad_lines"] == 2
    assert model == "?"


def test_process_killed_mid_write_loses_nothing(env: Env) -> None:
    seed(env)
    script = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {SRC!r})
        from berkut_token_report import collector
        from berkut_token_report.storage import db
        real = db.upsert_events
        def crash(*a, **k):
            real(*a, **k)
            os._exit(9)          # power loss / kill: no rollback, no cleanup
        db.upsert_events = crash
        collector.run()
        """
    )
    done = subprocess.run([sys.executable, "-c", script], env=os.environ.copy(), check=False)
    assert done.returncode == 9
    assert env.collect() == collector.EXIT_OK  # the stale lock and the uncommitted transaction are gone
    assert env.total() == SEED_TOTAL
    with env.db() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_disk_full_while_writing_report_keeps_previous_report(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seed(env)
    env.collect()
    before = env.paths.report_data.read_bytes()
    write_jsonl(
        env.claude / "p" / "a.jsonl", [claude_line("m9", "r9", "2026-12-01T11:00:00Z", inp=7, out=3)], append=True
    )

    real_replace = os.replace

    def full_disk(src: str, dst: str) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", full_disk)
    with pytest.raises(OSError):
        env.collect()
    monkeypatch.setattr(os, "replace", real_replace)
    assert env.paths.report_data.read_bytes() == before
    assert not list(env.paths.home.glob("*.tmp"))
    assert env.total() == SEED_TOTAL + 10  # the archive itself committed before the report step
    env.collect()
    assert env.paths.report_data.read_bytes() != before


def test_backup_and_restore(env: Env, tmp_path: Path) -> None:
    seed(env)
    env.collect()
    conn = db.connect(env.paths.db)
    backup = db.backup(conn, tmp_path / "yedek.db")
    conn.close()
    write_jsonl(
        env.claude / "p" / "a.jsonl", [claude_line("m9", "r9", "2026-12-01T11:00:00Z", inp=7, out=3)], append=True
    )
    env.collect()
    assert env.total() == SEED_TOTAL + 10
    db.restore(backup, env.paths.db)
    assert env.total() == SEED_TOTAL
    assert list(env.paths.home.glob("archive-before-restore-*.db"))  # the replaced archive was kept
    env.collect(full=True)  # the source records are still there: a full scan brings the newer row back
    assert env.total() == SEED_TOTAL + 10


def test_restore_refuses_a_corrupt_backup(env: Env, tmp_path: Path) -> None:
    bad = tmp_path / "bozuk.db"
    bad.write_bytes(b"SQLite format 3\x00" + b"\x00" * 200)
    with pytest.raises((RuntimeError, sqlite3.DatabaseError)):
        db.restore(bad, env.paths.db)


def test_schema_newer_than_program_is_refused(env: Env) -> None:
    env.paths.home.mkdir(parents=True)
    conn = sqlite3.connect(env.paths.db)
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(db.SchemaTooNew):
        env.collect()


def test_timezone_day_boundaries(env: Env) -> None:
    env.paths.home.mkdir(parents=True)
    env.paths.settings.write_text(json.dumps({"timezone": "Europe/Istanbul"}), encoding="utf-8")
    write_jsonl(env.claude / "p" / "a.jsonl", [
        claude_line("m1", "r1", "2026-12-31T21:30:00Z", inp=1, out=1),  # 00:30 on 1 January in Istanbul (UTC+3)
        claude_line("m2", "r2", "2026-12-31T20:59:59Z", inp=1, out=1),  # 23:59:59 on 31 December
        claude_line("m3", "r3", "2026-06-15T23:30:00+05:00", inp=1, out=1),  # an offset other than Z: 21:30 Istanbul
    ])  # fmt: skip
    env.collect()
    with env.db() as conn:
        rows = sorted(tuple(r) for r in conn.execute("SELECT local_day, local_hour, tz_offset_min FROM events"))
    assert rows == [("2026-06-15", 21, 180), ("2026-12-31", 23, 180), ("2027-01-01", 0, 180)]
