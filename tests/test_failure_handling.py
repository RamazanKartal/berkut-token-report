"""What happens when something goes wrong: folder permissions, conflicting copies, a failed restore, backup,
report or shadow run, malformed settings, a file in use.

Expected numbers are worked out by hand in the comments.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import time as _time
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import backups, collector, config, diagnostics, scheduler, shadow, tray
from berkut_token_report.config import load_settings
from berkut_token_report.dashboard import build
from berkut_token_report.models import SINGLE_SOURCE, UNCERTAIN, VERIFIED, UsageEvent
from berkut_token_report.providers import antigravity, jsonl
from berkut_token_report.storage import db
from conftest import Env
from helpers import agy_db, agy_usage, claude_line, iteration, pb, pb_ts, write_jsonl

DAY = "2026-12-01"
TS = 1764583200.0  # 2026-12-01 10:00:00 UTC


# ---------- ACL: an allowlist, parent folders and the base Python folder ----------
ME = "S-1-5-21-1-2-3-1001"
OTHER = "S-1-5-21-1-2-3-1002"


def test_acl_refuses_any_other_account_with_write_access_and_checks_parent_folders() -> None:
    home, parent, python = r"C:\Users\me\.berkut-token-report", r"C:\Users\me", r"C:\Python314"
    masks = {home: scheduler.WRITE_MASK, parent: scheduler.ANCESTOR_MASK, python: scheduler.WRITE_MASK}
    text = "\n".join([
        f"ME|{ME}",
        f"{home}|{ME}|PC\\me|2032127|Allow|0",  # the user who installs: trusted
        f"{home}|S-1-5-18|SYSTEM|2032127|Allow|0",  # trusted
        f"{home}|S-1-5-32-544|BUILTIN\\Administrators|2032127|Allow|0",  # trusted
        f"{home}|{OTHER}|PC\\other|1245631|Allow|0",  # another local user, Modify: refused (old code passed it)
        f"{home}|S-1-5-21-9-9-9-5000|PC\\Ekip|2|Allow|0",  # a custom group, write data: refused
        f"{home}|S-1-1-0|Everyone|278|Deny|0",  # a deny entry is never a grant
        f"{home}|S-1-5-32-545|BUILTIN\\Users|1179817|Allow|0",  # read and execute only: fine
        f"{parent}|S-1-5-11|Authenticated Users|4|Allow|0",  # may create a new folder, cannot replace one: fine
        f"{parent}|S-1-5-11|Authenticated Users|-536805376|Allow|2",  # inherit-only template: not a grant here
        f"{parent}|S-1-5-32-545|BUILTIN\\Users|64|Allow|0",  # delete child on a parent: could swap the home
        f"{python}|S-1-5-32-545|BUILTIN\\Users|1179817|Allow|0",  # read only: fine
    ])  # fmt: skip
    assert sorted(scheduler.parse_acl(text, masks)) == sorted(
        [
            f"{home}: PC\\Ekip",
            f"{home}: PC\\other",
            f"{parent}: BUILTIN\\Users",
        ]
    )


def test_acl_without_the_current_user_is_an_error_not_a_pass() -> None:
    with pytest.raises(RuntimeError):
        scheduler.parse_acl("C:\\x|S-1-1-0|Everyone|2|Allow|0", {"C:\\x": scheduler.WRITE_MASK})


def test_acl_targets_cover_every_parent_of_the_home_and_of_python(tmp_path: Path) -> None:
    home, python = tmp_path / "a" / "home", tmp_path / "py"
    targets = dict(scheduler.acl_targets(home, python))
    assert targets[home.resolve()] == scheduler.WRITE_MASK
    assert targets[python.resolve()] == scheduler.WRITE_MASK
    assert targets[(tmp_path / "a").resolve()] == scheduler.ANCESTOR_MASK
    root = Path(home.resolve().anchor)
    assert targets[root] == scheduler.ANCESTOR_MASK


# ---------- In-batch merge follows the archive rules; superseding takes the better model ----------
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


def test_two_provisional_copies_in_one_batch_do_not_downgrade_a_verified_row(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(100, VERIFIED)])
        _store(conn, [_event(50, SINGLE_SOURCE), _event(60, SINGLE_SOURCE)])  # disagree with each other
        row = _row(conn)
        assert (row["input_tokens"], row["confidence"], row["note"]) == (100, VERIFIED, None)
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 0
    finally:
        conn.close()


def test_two_copies_in_one_batch_leave_a_per_call_row_alone(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(100, SINGLE_SOURCE, data_source=db.SPLIT_SOURCE, replaces=True)])
        _store(conn, [_event(50, SINGLE_SOURCE), _event(60, SINGLE_SOURCE)])
        row = _row(conn)
        assert (row["input_tokens"], row["confidence"]) == (100, SINGLE_SOURCE)
    finally:
        conn.close()


def test_two_disagreeing_copies_with_no_stored_row_are_still_a_conflict(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(50, SINGLE_SOURCE), _event(60, SINGLE_SOURCE)])
        assert _row(conn)["confidence"] == UNCERTAIN
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 1
    finally:
        conn.close()


def test_a_replayed_copy_is_not_replaced_inside_one_batch(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(50, SINGLE_SOURCE, fork_burst=True), _event(60, VERIFIED)])
        assert _row(conn)["input_tokens"] == 50  # as against the archive: the fork resolution decides
    finally:
        conn.close()


def test_superseding_a_provisional_row_also_takes_the_better_model_name(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(50, SINGLE_SOURCE, model="agy-enum-1024", model_source="enum")])
        _store(conn, [_event(60, VERIFIED, model="gemini-4-neon", model_source="record")])
        row = _row(conn)
        assert (row["input_tokens"], row["model"], row["model_source"]) == (60, "gemini-4-neon", "record")
    finally:
        conn.close()


def test_an_equal_value_found_to_be_a_per_call_record_takes_that_label(tmp_path: Path) -> None:
    # Two rows stored as "agy_gen+steps" before the split was known kept that
    # label, so a later whole-generation copy would have been logged as a conflict instead of ignored.
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(40, VERIFIED, data_source="agy_gen+steps")])
        _store(conn, [_event(40, VERIFIED, data_source=db.SPLIT_SOURCE, replaces=True)])
        assert _row(conn)["data_source"] == db.SPLIT_SOURCE
        _store(conn, [_event(100, SINGLE_SOURCE)])  # the older whole-generation copy
        row = _row(conn)
        assert (row["input_tokens"], row["confidence"]) == (40, VERIFIED)
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 0
    finally:
        conn.close()


def test_superseding_never_replaces_a_name_with_a_weaker_guess(tmp_path: Path) -> None:
    conn = _archive(tmp_path)
    try:
        _store(conn, [_event(50, SINGLE_SOURCE, model="gemini-4-neon", model_source="record")])
        _store(conn, [_event(60, VERIFIED, model="agy-enum-1024", model_source="enum")])
        row = _row(conn)
        assert (row["input_tokens"], row["model"]) == (60, "gemini-4-neon")
    finally:
        conn.close()


# ---------- Restore: the live archive is untouched until the copy is complete ----------
class _FailingBackup:
    """A connection whose backup() fails half-way (disk full, I/O error)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def backup(self, *_a: object, **_k: object) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _Sqlite:
    def __getattr__(self, name: str) -> Any:
        return getattr(sqlite3, name)

    @staticmethod
    def connect(*a: Any, **k: Any) -> Any:
        return _FailingBackup(sqlite3.connect(*a, **k))


def test_a_restore_that_fails_while_copying_leaves_the_live_archive_and_its_wal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    good = tmp_path / "yedek.db"
    conn = db.connect(good)
    db.migrate(conn)
    conn.close()
    live = tmp_path / "archive.db"
    live.write_bytes(b"live archive")
    wal = live.with_name(live.name + "-wal")
    wal.write_bytes(b"uncheckpointed writes")
    monkeypatch.setattr(db, "sqlite3", _Sqlite())
    with pytest.raises(sqlite3.OperationalError):
        db.restore(good, live)
    assert live.read_bytes() == b"live archive"
    assert wal.read_bytes() == b"uncheckpointed writes"  # the old order deleted it before copying
    assert not live.with_name(live.name + ".restore").exists()
    assert not list(tmp_path.glob("*before-restore*"))


# ---------- Claude: a zeroed copy with iterations ----------
def _zeroed(iterations: list[dict[str, Any]], *, flat_writes: int = 0) -> dict[str, Any]:
    line = claude_line("m1", "r1", f"{DAY}T10:00:00Z", iterations=iterations)
    usage = line["message"]["usage"]
    usage["cache_creation_input_tokens"] = flat_writes  # no TTL split at the top level
    usage["cache_creation"] = {}
    return line


def _claude_rows(env: Env) -> list[sqlite3.Row]:
    with env.db() as conn:
        conn.row_factory = sqlite3.Row
        return list(conn.execute("SELECT * FROM events WHERE provider='claude'"))


def test_zeroed_copy_takes_cache_writes_from_one_side_never_both(env: Env) -> None:
    # Top level: 100 written, TTL unknown (counted as 5 min). Iteration: the same 100 as 1-hour writes.
    # A per-field maximum gave 5 min 100 + 1 h 100 = 200; one observation gives 0 + 100.
    write_jsonl(env.claude / "p" / "a.jsonl", [_zeroed([iteration("message", inp=5, out=7, w1h=100)], flat_writes=100)])
    env.collect()
    (row,) = _claude_rows(env)
    assert (row["input_tokens"], row["output_tokens"]) == (5, 7)
    assert (row["cache_write_5m_tokens"], row["cache_write_1h_tokens"]) == (0, 100)
    assert "cache_ttl_unknown" not in (row["note"] or "")  # the chosen side states the TTL


def test_zeroed_copy_without_a_message_iteration_stores_nothing(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [_zeroed([iteration("compaction")])])
    env.collect()
    assert _claude_rows(env) == []  # the old code stored a 0-token verified event


def test_fallback_whose_final_call_has_no_ttl_is_marked(env: Env) -> None:
    final = iteration("fallback_message", inp=3, out=4)
    final["cache_creation_input_tokens"] = 50
    del final["cache_creation"]
    line = claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=3, out=4, iterations=[iteration("message", inp=1), final])
    write_jsonl(env.claude / "p" / "a.jsonl", [line])
    env.collect()
    # The earlier attempt is an event of its own; the final call is the one with input 3.
    (row,) = [r for r in _claude_rows(env) if r["input_tokens"] == 3]
    assert "cache_ttl_unknown" in (row["note"] or "")


# ---------- Antigravity: a per-call record keeps its own confidence ----------
def _split_gen(primary_rid: str, a_rid: str, b_rid: str, t: str) -> bytes:
    primary = agy_usage(primary_rid, inp=100, read=0, think=0, visible=0)
    a = agy_usage(a_rid, inp=40, read=0, think=0, visible=0)
    b = agy_usage(b_rid, inp=60, read=0, think=0, visible=0)
    inner = pb((3, 1533), (4, primary), (9, pb((4, pb_ts(t))))
               , (17, pb((2, a))), (17, pb((2, b))), (19, "gemini-4-neon"))  # fmt: skip
    return pb((1, inner))


def _agy_rows(env: Env) -> dict[str, tuple[int, str, str]]:
    with env.db() as conn:
        return {
            row[0]: (row[1], row[2], row[3])
            for row in conn.execute(
                "SELECT data_source || ':' || input_tokens, input_tokens, confidence, COALESCE(excluded,'') "
                "FROM events WHERE provider='antigravity'"
            )
        }


@pytest.mark.parametrize(
    ("steps_inp", "expected"), [(None, SINGLE_SOURCE), (100, VERIFIED), (999, UNCERTAIN)]
)  # fmt: skip
def test_split_primary_is_only_as_sure_as_its_cross_check(env: Env, steps_inp: int | None, expected: str) -> None:
    t = "2026-11-01T10:00:05Z"
    path = env.agy / "antigravity" / "conversations" / "g.db"
    steps = [] if steps_inp is None else [(agy_usage("P", inp=steps_inp, read=0, think=0, visible=0), t)]
    agy_db(path, steps=steps)
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO gen_metadata VALUES(0, ?, 0)", (_split_gen("P", "P", "B", t),))
    conn.commit()
    conn.close()
    env.collect()
    rows = _agy_rows(env)
    # P holds its own call (40) as the per-call record; the steps row holds the whole generation (100):
    # equal to the generation total, that is a match (verified); 999 is a disagreement (uncertain).
    assert rows[f"{db.SPLIT_SOURCE}:40"][1] == expected


# ---------- Antigravity: the WAL disappears between the check and the copy ----------
def test_wal_removed_by_a_checkpoint_during_the_copy_is_retried(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = env.agy / "antigravity" / "conversations" / "g.db"
    agy_db(path, gens=[(agy_usage("R1", inp=10, read=0, think=0, visible=0), "gemini-4-neon", "2026-11-01T10:00:05Z")])
    calls = {"has_wal": 0}

    def has_wal(_path: Path) -> bool:
        calls["has_wal"] += 1
        return calls["has_wal"] == 1  # a WAL at the first look, checkpointed away right after

    real_copy = shutil.copy2

    def copy2(src: Any, dst: Any) -> Any:
        if str(src).endswith("-wal"):
            raise FileNotFoundError(src)
        return real_copy(src, dst)

    monkeypatch.setattr(antigravity.AntigravityProvider, "_has_wal", staticmethod(has_wal))
    monkeypatch.setattr(shutil, "copy2", copy2)
    provider = antigravity.AntigravityProvider(roots=[path.parent], scratch=tmp_path / "scratch")
    result = provider.scan(path, None, True)
    assert result is not None and len(result.events) == 1  # the old code raised: "file vanished", skipped


# ---------- Antigravity: a value that is not a BLOB ----------
def test_non_blob_values_are_bad_records_not_an_allocation_or_a_crash(env: Env) -> None:
    path = env.agy / "antigravity" / "conversations" / "g.db"
    agy_db(path, gens=[(agy_usage("R1", inp=10, read=0, think=0, visible=0), "gemini-4-neon", "2026-11-01T10:00:05Z")])
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO gen_metadata VALUES(5, 10000000000, 0)")  # bytes() would allocate 10 GB
    conn.execute("INSERT INTO gen_metadata VALUES(6, 'tekst', 0)")  # bytes() would raise TypeError
    conn.commit()
    conn.close()
    assert env.collect() == collector.EXIT_PARTIAL  # two records could not be read: said, not hidden
    assert env.total("antigravity") == 10
    with env.db() as c:
        stats = json.loads(c.execute("SELECT stats FROM sources WHERE path LIKE '%g.db'").fetchone()[0])
    assert stats["bad_records"] == 2


# ---------- Antigravity: split and unsplit copies of one conversation, in either order ----------
@pytest.mark.parametrize("split_first", [True, False])
def test_split_generation_is_counted_once_whichever_copy_is_read_first(env: Env, split_first: bool) -> None:
    t = "2026-11-01T10:00:05Z"
    split_db = env.agy / "antigravity-ide" / "conversations" / "c.db"
    whole_db = env.agy / "antigravity" / "conversations" / "c.db"

    def write_split() -> None:
        agy_db(split_db)
        conn = sqlite3.connect(split_db)
        conn.execute("INSERT INTO gen_metadata VALUES(0, ?, 0)", (_split_gen("P", "A", "B", t),))
        conn.commit()
        conn.close()

    def write_whole() -> None:
        agy_db(whole_db, gens=[(agy_usage("P", inp=100, read=0, think=0, visible=0), "gemini-4-neon", t)])

    first, second = (write_split, write_whole) if split_first else (write_whole, write_split)
    first()
    env.collect()
    second()
    env.collect()
    assert env.total("antigravity") == 100  # A 40 + B 60; the whole-generation P (100) excluded
    assert env.count("antigravity", where="excluded='split_generation'") == 1


# ---------- The run row tells the truth about the report and the backup ----------
def _last_run(env: Env) -> tuple[str, str | None]:
    with env.db() as conn:
        row = conn.execute("SELECT status, error FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return row[0], row[1]


def test_a_failed_daily_backup_makes_the_run_partial_in_the_archive_too(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])

    def broken(*_a: object, **_k: object) -> Path:
        raise OSError("yedek diski dolu")

    monkeypatch.setattr(backups, "daily_backup", broken)
    assert env.collect() == collector.EXIT_PARTIAL
    status, error = _last_run(env)
    assert status == "partial" and "yedek" in (error or "")  # the old code left 'ok' in the runs table


def test_a_report_that_cannot_be_written_marks_the_run_failed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])

    def broken(*_a: object, **_k: object) -> None:
        raise OSError("rapor yazılamadı")

    monkeypatch.setattr(build, "write_report", broken)
    with pytest.raises(OSError):
        env.collect()
    assert _last_run(env)[0] == "failed"


# ---------- Stable-tail reads add to the file's statistics ----------
def test_a_stable_tail_read_adds_to_the_file_statistics(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    path = env.claude / "p" / "a.jsonl"
    first = claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)
    last = claude_line("m2", "r2", f"{DAY}T10:01:00Z", inp=3, out=4)
    write_jsonl(path, [first])
    write_jsonl(path, [last], append=True, final_newline=False)
    env.collect()
    # The file is left exactly as it was (same size and time), only now counted as stable: the planner
    # reads the tail from the cursor ("stable_tail"). Touching the file would force a full re-read instead.
    monkeypatch.setattr(jsonl, "STABLE_SECONDS", -1)
    env.collect()
    with env.db() as conn:
        reasons = json.loads(conn.execute("SELECT stats FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0])
    assert reasons["claude"].get("scan:stable_tail") == 1
    assert env.total("claude") == 10
    with env.db() as conn:
        stats = json.loads(conn.execute("SELECT stats FROM sources WHERE path LIKE '%a.jsonl'").fetchone()[0])
    assert stats["records"] == 2  # the old code kept only the tail read's count (1)


# ---------- Shadow results: one file per run, damage counts as failure ----------
def _shadow_result(env: Env, name: str, passed: bool) -> None:
    env.paths.shadow.mkdir(parents=True, exist_ok=True)
    zero = {"events": 0, "tokens": 0}
    body = {"date": name[:10], "passed": passed, "archive": zero, "full_scan": zero, "missing_in_archive": zero,
            "different": zero, "only_in_archive": zero, "full_scan_seconds": 1}  # fmt: skip
    (env.paths.shadow / f"{name}.json").write_text(json.dumps(body), encoding="utf-8")


def test_a_later_pass_on_the_same_day_does_not_hide_an_earlier_failure(env: Env) -> None:
    _shadow_result(env, "2026-12-13-090000", passed=False)
    _shadow_result(env, "2026-12-13-130000", passed=True)
    assert shadow.report(env.paths) == 1
    assert [p.stem for p in shadow.result_files(env.paths)] == ["2026-12-13-090000", "2026-12-13-130000"]


def test_old_and_new_shadow_file_names_sort_by_time(env: Env) -> None:
    _shadow_result(env, "2026-12-13", passed=True)  # written by the previous version, one per day
    _shadow_result(env, "2026-12-13-130000", passed=False)
    assert shadow.result_files(env.paths)[-1].stem == "2026-12-13-130000"


def test_a_damaged_shadow_file_is_a_failure_not_a_crash(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.paths.shadow.mkdir(parents=True, exist_ok=True)
    (env.paths.shadow / "2026-12-13-090000.json").write_text('{"date":', encoding="utf-8")
    assert shadow.report(env.paths) == 1
    assert "OKUNAMADI" in capsys.readouterr().out


# ---------- doctor: paused tracking, failing tasks ----------
def test_doctor_does_not_call_a_paused_tracker_stale(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    with env.db() as conn:
        conn.execute("UPDATE provider_status SET last_ok=?", (_time.time() - 86400,))
    monkeypatch.setattr(scheduler, "task_states", dict)
    env.paths.pause_flag.write_text("paused\n", encoding="utf-8")
    diagnostics.run(env.paths)
    assert "dakikadan uzun süredir başarıyla okunmadı" not in capsys.readouterr().out
    env.paths.pause_flag.unlink()
    diagnostics.run(env.paths)
    assert "dakikadan uzun süredir başarıyla okunmadı" in capsys.readouterr().out


def test_a_task_whose_last_run_failed_is_a_problem() -> None:
    names = (scheduler.TASK_COLLECT, scheduler.TASK_SHADOW, scheduler.TASK_TRAY)
    text = json.dumps({
        scheduler.TASK_COLLECT: {"state": "Ready", "last": "2026-12-13T09:40:01", "result": 2, "next": ""},
        scheduler.TASK_SHADOW: {"state": "Ready", "last": "", "result": 0x41303, "next": ""},
        scheduler.TASK_TRAY: {"state": "Running", "last": "2026-12-13T08:00:00", "result": 0x41301, "next": ""},
    })  # fmt: skip
    states = scheduler.format_task_states(text, names)
    assert scheduler.task_failure(states[scheduler.TASK_COLLECT]) == "son çalışma hata koduyla bitti (0x00000002)"
    assert scheduler.task_failure(states[scheduler.TASK_SHADOW]) is None  # never run yet
    assert scheduler.task_failure(states[scheduler.TASK_TRAY]) is None  # running
    assert scheduler.task_failure("okunamadı: erisim engellendi") == "okunamadı: erisim engellendi"


# ---------- Tray: pause, missing providers, error text ----------
class _Icon:
    def __init__(self) -> None:
        self.sent: list[str] = []

    def notify(self, text: str, _title: str) -> None:
        self.sent.append(text)


def test_tray_alert_ignores_a_paused_tracker_and_sees_a_provider_never_read() -> None:
    now = _time.time()
    ok = {"last_ok": now, "error": None}
    status: dict[str, Any] = {"stale_after_minutes": 15, "providers": {"claude": ok, "codex": ok}}
    assert tray.provider_alert(status, paused=False)  # antigravity has no entry at all: never read
    assert not tray.provider_alert(status, paused=True)
    status["providers"]["antigravity"] = ok
    assert not tray.provider_alert(status, paused=False)


def test_tray_notification_names_the_error_instead_of_staleness() -> None:
    now = _time.time()
    status: dict[str, Any] = {
        "stale_after_minutes": 15,
        "providers": {"claude": {"last_ok": now, "error": "OSError: erisim engellendi"},
                      "codex": {"last_ok": now, "error": None}, "antigravity": {"last_ok": now, "error": None}},
    }  # fmt: skip
    icon, sent = _Icon(), set[str]()
    tray._notify(icon, status, {"errors": True}, sent)
    assert icon.sent == ["Claude Code okunamıyor: OSError: erisim engellendi"]
    paused_icon = _Icon()
    tray._notify(paused_icon, status, {"errors": True}, set(), paused=True)
    assert paused_icon.sent == []


# ---------- Malformed settings and cache ----------
def test_a_settings_section_that_is_not_an_object_is_reported(env: Env) -> None:
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text('{"providers": null}', encoding="utf-8")
    with pytest.raises(ValueError, match="providers"):
        load_settings(env.paths)


@pytest.mark.parametrize("damage", ["[]", "{}", '{"key": null, "data": 5}'])
def test_a_cache_file_of_the_wrong_shape_is_rebuilt(env: Env, damage: str) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    cache = env.paths.home / "report-cache.json"
    cache.write_text(damage, encoding="utf-8")
    assert env.collect(report=True) == collector.EXIT_OK
    assert json.loads(cache.read_text(encoding="utf-8"))["data"]


# ---------- A reader holding the target for a moment ----------
def test_atomic_write_retries_a_sharing_violation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "report-data.js"
    real, fails = os.replace, {"left": 2}

    def flaky(src: Any, dst: Any) -> None:
        if fails["left"]:
            fails["left"] -= 1
            raise PermissionError(32, "The process cannot access the file")
        real(src, dst)

    monkeypatch.setattr(os, "replace", flaky)
    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    config.atomic_write_text(target, "yeni")
    assert target.read_text(encoding="utf-8") == "yeni"


def test_atomic_write_gives_up_and_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def locked(_src: Any, _dst: Any) -> None:
        raise PermissionError(32, "The process cannot access the file")

    monkeypatch.setattr(os, "replace", locked)
    monkeypatch.setattr(_time, "sleep", lambda _s: None)
    with pytest.raises(PermissionError):
        config.atomic_write_text(tmp_path / "a.txt", "x")
    assert list(tmp_path.iterdir()) == []


# ---------- Dashboard edge cases (the behaviour is checked in a browser as well) ----------
def test_dashboard_template_handles_empty_and_hostile_input() -> None:
    html = (Path(build.__file__).parent / "template.html").read_text(encoding="utf-8")
    assert "try { h = decodeURIComponent(location.hash.slice(1)); } catch" in html
    assert "v: idle ? '—'" in html and "v: idleM ? '—'" in html
    assert "if (!nop) r.removeAttribute('stroke-dasharray')" in html
    assert "if (g.dataset.provs === X.provs.join(',')) return;" in html


def _luminance(hex_colour: str) -> float:
    def channel(v: int) -> float:
        c = v / 255
        return c / 12.92 if c <= 0.03928 else float(((c + 0.055) / 1.055) ** 2.4)

    r, g, b = (int(hex_colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def test_every_series_colour_carries_a_readable_label_in_both_themes() -> None:
    # Measured in a browser: the light Claude blue gave 4.46:1 for the "%98" inside the
    # share bar. inkOn() picks near-black or white; the better of the two must reach 4.5:1 (normal text).
    html = (Path(build.__file__).parent / "template.html").read_text(encoding="utf-8")
    block = html.split("const HEX = {", 1)[1].split("};", 1)[0]

    pairs = re.findall(r"(\w+): \['(#[0-9a-f]{6})', '(#[0-9a-f]{6})'\]", block)
    assert len(pairs) >= 7
    ink = _luminance("#0b0b0b")
    for name, light, dark in pairs:
        if name in ("adj", "line", "ver"):
            continue  # neutrals for textures and lines: never filled behind a label
        for colour in (light, dark):
            lum = _luminance(colour)
            best = max((lum + 0.05) / (ink + 0.05), 1.05 / (lum + 0.05))
            assert best >= 4.5, f"{name} {colour}: {best:.2f}:1"


# ---------- Command lines ----------
@pytest.mark.parametrize(
    ("home", "quoted"),
    [(r"C:\Users\me\.berkut-token-report", r'"C:\Users\me\.berkut-token-report"'), ("D:\\", '"D:\\\\"'),
     (r"C:\a b\c", r'"C:\a b\c"')],
)  # fmt: skip
def test_home_is_quoted_so_windows_reads_it_back_whole(home: str, quoted: str) -> None:
    assert scheduler.quote_arg(home) == quoted
