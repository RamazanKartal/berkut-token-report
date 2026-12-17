"""Strict reading of damaged or implausible records, restore, the status and the report data file.

Expected numbers are computed by hand in the comments.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import cli, collector, scheduler, shadow, tray
from berkut_token_report.config import load_settings
from berkut_token_report.core.normalization import parse_ts, plausible_ts
from berkut_token_report.dashboard import build
from berkut_token_report.models import model_rank
from berkut_token_report.providers.jsonl import bounded_lines, read_complete_lines
from berkut_token_report.storage import db
from conftest import Env
from helpers import (
    CodexSession,
    agy_db,
    agy_usage,
    claude_line,
    codex_ctx,
    codex_meta,
    codex_tc,
    codex_usage,
    pb,
    pretend_windows,
    report_payload,
    write_jsonl,
)

DAY = "2026-12-01"


def rollout(env: Env, name: str, folder: str = "sessions") -> Path:
    return env.codex / folder / "2026" / "12" / "01" / f"rollout-{name}.jsonl"


# ---------- JSONL reading ----------
def test_a_line_that_is_a_single_nul_byte_is_data_not_the_over_long_marker(tmp_path: Path) -> None:
    # The old reader used b"\x00" in-band to mean "over-long line"; a real NUL line was then skipped unread
    # and its length mis-reported. Now the line comes back as itself and the offsets still add up.
    good = b'{"a":1}\n'
    path = tmp_path / "x.jsonl"
    path.write_bytes(b"\x00\n" + good)
    with path.open("rb") as handle:
        assert list(bounded_lines(handle)) == [(b"\x00\n", 2, True), (good, len(good), True)]
    assert list(read_complete_lines(path, 0)) == [(b"\x00", 2), (b'{"a":1}', 2 + len(good))]


# ---------- Strict counters ----------
@pytest.mark.parametrize("bad", [-5, "12", True, 2**53, 1.5])
def test_claude_line_with_an_impossible_counter_is_rejected_whole(env: Env, bad: object) -> None:
    broken = claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=7, out=3)
    broken["message"]["usage"]["output_tokens"] = bad
    fine = claude_line("m2", "r2", f"{DAY}T10:01:00Z", inp=1, out=2)
    write_jsonl(env.claude / "p" / "a.jsonl", [broken, fine])
    env.collect()
    assert env.count("claude") == 1
    assert env.total("claude") == 3  # only the good line: 1 + 2


@pytest.mark.parametrize("bad", [-1, "40", False, 2**60])
def test_codex_token_count_with_an_impossible_counter_is_not_stored(env: Env, bad: object) -> None:
    s = CodexSession("A", f"{DAY}T10:00:00Z").call(f"{DAY}T10:00:05Z", 100, 0, 10)
    broken_last = codex_usage(50, 0, 5)
    broken_last["output_tokens"] = bad  # type: ignore[assignment]
    s.lines.append(codex_tc(f"{DAY}T10:00:09Z", codex_usage(150, 0, 15), broken_last))
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    assert env.total("codex") == 110  # the first call only


def test_codex_without_a_reasoning_counter_stores_unknown_thinking(env: Env) -> None:
    last = codex_usage(100, 0, 40)
    del last["reasoning_output_tokens"]
    lines = [codex_meta(f"{DAY}T10:00:00Z", "A"), codex_ctx(f"{DAY}T10:00:00Z", "gpt-6-sol"),
             codex_tc(f"{DAY}T10:00:05Z", dict(last), last)]  # fmt: skip
    write_jsonl(rollout(env, "a"), lines)
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT output_tokens, thinking_tokens FROM events").fetchone() == (40, None)


def test_codex_token_count_without_a_timestamp_is_a_bad_line(env: Env) -> None:
    s = CodexSession("A", f"{DAY}T10:00:00Z").call(f"{DAY}T10:00:05Z", 100, 0, 10)
    s.lines[-1]["timestamp"] = None
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    assert env.count("codex") == 0


def test_claude_thinking_above_output_is_clamped_to_output(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=5, out=100, thinking=500)]
    )
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT output_tokens, thinking_tokens FROM events").fetchone() == (100, 100)


# ---------- Timestamps ----------
def test_implausible_timestamps_are_refused() -> None:
    with pytest.raises(ValueError, match="olası olmayan"):
        parse_ts("1970-01-01T00:00:01Z")
    with pytest.raises(ValueError, match="olası olmayan"):
        parse_ts("2200-01-01T00:00:00Z")
    assert not plausible_ts(0.0)
    assert not plausible_ts(4_200_000_000.0)  # year 2103
    assert plausible_ts(1_796_000_000.0)  # 2026


def test_claude_line_dated_1970_is_not_stored(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [
            claude_line("m1", "r1", "1970-01-01T00:00:01Z", inp=5, out=5),
            claude_line("m2", "r2", f"{DAY}T10:00:00Z", out=2),
        ],
    )
    env.collect()
    assert env.count("claude") == 1
    assert env.total("claude") == 2


# ---------- Codex copies ----------
def test_every_copy_of_a_codex_rollout_is_read_and_counted_once(env: Env) -> None:
    # The live copy stopped after call 1; the archived copy holds calls 1 and 2. 110 + 220 = 330.
    s = CodexSession("A", f"{DAY}T10:00:00Z").call(f"{DAY}T10:00:05Z", 100, 0, 10)
    write_jsonl(rollout(env, "a"), s.lines)
    s.call(f"{DAY}T10:01:05Z", 200, 0, 20)
    write_jsonl(rollout(env, "a", "archived_sessions"), s.lines)
    env.collect()
    assert env.total("codex") == 330
    assert env.count("codex") == 2
    env.collect(full=True)
    assert env.total("codex") == 330


def test_a_rollout_moved_to_the_archive_folder_is_not_a_lost_source(env: Env) -> None:
    s = CodexSession("A", f"{DAY}T10:00:00Z").call(f"{DAY}T10:00:05Z", 100, 0, 10)
    write_jsonl(rollout(env, "a"), s.lines)
    assert env.collect() == collector.EXIT_OK
    target = rollout(env, "a", "archived_sessions")
    target.parent.mkdir(parents=True)
    rollout(env, "a").replace(target)  # sessions/ is now empty but readable, as Codex leaves it
    assert env.collect() == collector.EXIT_OK
    assert env.total("codex") == 110


# ---------- Antigravity ----------
def test_damaged_nested_workspace_message_does_not_stop_the_file(env: Env) -> None:
    path = env.agy / "antigravity" / "conversations" / "g.db"
    usage = agy_usage("R1", inp=100, read=0, think=0, visible=10)
    agy_db(path, gens=[(usage, "gemini-4-neon", f"{DAY}T10:00:05Z")])
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM trajectory_metadata_blob")
    conn.execute("INSERT INTO trajectory_metadata_blob VALUES('t', ?)", (pb((1, b"\x0a\xff\xff\xff")),))
    conn.commit()
    conn.close()
    env.collect()
    assert env.total("antigravity") == 110


# ---------- Model naming ----------
def test_model_sources_are_ranked_from_guess_to_record() -> None:
    order = ["unknown", "enum", "turn_context_later", "turn_context", "record", "response"]
    assert [model_rank(name) for name in order] == sorted(model_rank(name) for name in order)
    assert model_rank("enum") < model_rank("turn_context") < model_rank("response")
    assert model_rank("something-new") == 0


# ---------- Restore and backup ----------
def test_restore_works_over_a_damaged_archive_and_keeps_its_bytes(env: Env, tmp_path: Path) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    good = tmp_path / "yedek.db"
    conn = db.connect(env.paths.db, readonly=True)
    try:
        db.backup(conn, good)
    finally:
        conn.close()
    for suffix in ("-wal", "-shm"):
        env.paths.db.with_name(env.paths.db.name + suffix).unlink(missing_ok=True)
    damaged = b"bu bir sqlite dosyasi degil" * 100
    env.paths.db.write_bytes(damaged)
    db.restore(good, env.paths.db)
    assert env.total("claude") == 3
    kept = list(env.paths.db.parent.glob("*before-restore*.db"))
    assert len(kept) == 1
    assert kept[0].read_bytes() == damaged  # the damaged archive is kept as it was, for inspection
    assert kept[0].with_name(kept[0].name + ".damaged.txt").exists()


def test_backup_without_an_archive_fails_and_creates_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["backup"]) == 1
    assert not env.paths.db.exists()
    assert "Arşiv yok" in capsys.readouterr().err


def test_restore_drops_the_dashboard_cache(env: Env, tmp_path: Path) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    good = tmp_path / "yedek.db"
    conn = db.connect(env.paths.db, readonly=True)
    try:
        db.backup(conn, good)
    finally:
        conn.close()
    cache = env.paths.home / "report-cache.json"
    assert cache.exists()
    assert cli.main(["restore", str(good)]) == 0
    assert not cache.exists()


def test_home_option_points_every_command_at_that_archive(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other-home"
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_HOME", str(tmp_path / "wrong-home"))
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    assert cli.main(["--home", str(other), "collect"]) == collector.EXIT_OK
    assert (other / "archive.db").exists() or any(other.glob("*.db"))
    assert not (tmp_path / "wrong-home").exists()


# ---------- Disabled providers ----------
def _disable(env: Env, name: str) -> None:
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text(json.dumps({"providers": {name: False}}), encoding="utf-8")


def test_disabled_provider_is_listed_in_the_status_and_never_called_stale(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    _disable(env, "antigravity")
    env.collect()
    settings = load_settings(env.paths)
    conn = db.connect(env.paths.db, readonly=True)
    try:
        status = build.collect_status(conn, settings)
    finally:
        conn.close()
    assert status["disabled_providers"] == ["antigravity"]
    assert not tray.unhealthy(status, "antigravity", None)
    assert tray.unhealthy(status, "codex", None)  # enabled and never read: that one is a problem
    lines = tray.summary_groups(status, paused=False).usage
    assert any(line.startswith("Antigravity") and line.endswith("(kapalı)") for line in lines)


def test_tray_judges_staleness_against_the_clock() -> None:
    status: dict[str, Any] = {"stale_after_minutes": 15}
    health = {"last_ok": 1_000_000.0, "error": None}
    assert not tray.unhealthy(status, "claude", health, now=1_000_000.0 + 14 * 60)
    assert tray.unhealthy(status, "claude", health, now=1_000_000.0 + 16 * 60)


# ---------- Report data file ----------
def test_report_data_holds_the_payload_once(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    text = env.paths.report_data.read_text(encoding="utf-8")
    assert text.count('"daily"') == 1
    assert text.startswith("window.__TR_DATA__=")
    assert report_payload(env.paths.report_data)["sessions"]


def test_sessions_carry_their_local_days_in_the_report_zone(env: Env) -> None:
    # 12:00 UTC on 1 December is already 2 December at UTC+14; the session filter must use that day.
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text(json.dumps({"timezone": "Pacific/Kiritimati"}), encoding="utf-8")
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T12:00:00Z", inp=1, out=2)])
    env.collect()
    (row,) = report_payload(env.paths.report_data)["sessions"]
    assert row[11:13] == ["2026-12-02", "2026-12-02"]


def test_dashboard_template_keeps_unknown_values_unknown() -> None:
    template = (Path(build.__file__).parent / "template.html").read_text(encoding="utf-8")
    assert "f.thb > 0 ? f.th : null" in template  # export: unknown thinking is null, not 0
    assert "typeof s[11] === 'string'" in template  # sessions filtered by report-zone day
    assert "unk === subs.length" in template  # no "$0,00 / ay" when no amount is known
    assert "pm / C.len" not in template  # average delta: same divisor for both periods


# ---------- Shadow ----------
def test_shadow_attaches_a_fresh_archive_whose_path_has_uri_characters(env: Env, tmp_path: Path) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", f"{DAY}T10:00:00Z", inp=1, out=2)])
    env.collect()
    folder = tmp_path / "taze #1 %20"  # characters a plain file: URI would misread
    folder.mkdir()
    fresh = folder / "archive.db"
    conn = db.connect(env.paths.db, readonly=True)
    try:
        db.backup(conn, fresh)
    finally:
        conn.close()
    with sqlite3.connect(fresh) as edit:
        edit.execute("UPDATE events SET model='baska-model'")
    edit.close()
    conn = db.connect(env.paths.db, readonly=True)
    try:
        conn.execute("ATTACH DATABASE ? AS fresh", (fresh.resolve().as_uri() + "?mode=ro",))
        result = shadow._compare(conn, 4_000_000_000.0)
    finally:
        conn.close()
    assert result["different"]["events"] == 1
    assert result["missing_in_archive"]["events"] == 0


# ---------- Scheduler ----------
# The ACL check is covered by test_failure_handling.py (allowlist, parent folders, base Python).


def test_task_states_are_read_without_depending_on_the_display_language() -> None:
    names = (scheduler.TASK_COLLECT, scheduler.TASK_SHADOW, scheduler.TASK_TRAY)
    text = json.dumps({
        scheduler.TASK_COLLECT: {"state": "Ready", "last": "2026-12-13T09:40:01", "result": 0, "next": "2026-12-13T09:45:00"},
        scheduler.TASK_SHADOW: {"state": "Ready", "last": "", "result": 267011, "next": "2026-12-13T13:30:00"},
        scheduler.TASK_TRAY: None,
    })  # fmt: skip
    states = scheduler.format_task_states(text, names)
    assert "son sonuç 0 (başarılı)" in states[scheduler.TASK_COLLECT]
    assert "son çalışma -" in states[scheduler.TASK_SHADOW] and "0x00041303" in states[scheduler.TASK_SHADOW]
    assert states[scheduler.TASK_TRAY] == scheduler.NOT_INSTALLED
    assert scheduler.format_task_states("not json", names)[scheduler.TASK_COLLECT].startswith("okunamadı")


def test_scheduled_tasks_carry_the_data_home() -> None:
    xml = scheduler.task_xml(
        "collect", logon=False, every_minutes=5, daily_at=None, limit="PT15M", description="d",
        python=Path(sys.executable), workdir=Path("C:/veri"), home=Path("C:/veri"),
    )  # fmt: skip
    assert '--home "C:' in xml and "collect" in xml


def test_runtime_install_uses_the_lock_file_with_hashes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def record(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:2] == ["venv"]:  # stand in for the interpreter uv would create
            scripts = Path(cmd[-1]) / "Scripts"
            scripts.mkdir(parents=True)
            (scripts / "pythonw.exe").write_bytes(b"")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    pretend_windows(monkeypatch)  # macOS: test_launchd.py
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    monkeypatch.setattr(subprocess, "run", record)
    from berkut_token_report.config import Paths

    scheduler.deploy_runtime(Paths.at(tmp_path))
    joined = [" ".join(c) for c in calls]
    assert any("export --locked" in c and "--no-emit-project" in c for c in joined)
    assert any("--require-hashes" in c for c in joined)
    assert any("--no-deps" in c for c in joined)
    # The build backend comes from the hashed lock, never fetched unpinned in an isolated build.
    assert any("export --locked" in c and "--group build" in c for c in joined)
    assert any("--no-deps --no-build-isolation" in c for c in joined)
    assert not any("[tray]" in c for c in joined)  # never resolved afresh from the index


# ---------- Prices ----------
def test_long_context_cached_input_has_a_listed_openai_price() -> None:
    # gpt-6-sol above 272K prompt tokens: 300,000 x $4 + 100,000 cached x $0.40 + 1,000 out x $15 = $1.255.
    # The cached rate is listed on the official page so the price is exact, not "~tahmini".
    from berkut_token_report.core import pricing

    quote = pricing.Catalog.load().quote(
        "codex",
        "gpt-6-sol",
        "2026-12-13",
        input_tokens=300_000,
        cache_read=100_000,
        write_5m=0,
        write_1h=0,
        output=1_000,
    )
    assert quote is not None
    assert quote.price_id == "openai/gpt-6-sol+long"
    assert quote.cost == pytest.approx(1.255)
    catalog = pricing.Catalog.load()
    assert all(e["confidence"] == "full" for e in catalog.entries if e["provider"] == "codex")
