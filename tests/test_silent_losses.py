"""Things that once went wrong without a word: a price file with a mistake, a changed record format, a record
cut off at the end of a file, a quota query that is off, old program copies that pile up."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import __released__, claude_usage, collector, diagnostics, release, scheduler, shadow, tray
from berkut_token_report.config import Paths
from berkut_token_report.providers import antigravity
from conftest import Env
from helpers import CodexSession, agy_db, agy_usage, claude_line, write_jsonl


def stamp(minutes_ago: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - minutes_ago * 60))


def status(env: Env) -> dict[str, Any]:
    return dict(json.loads(env.paths.status.read_text(encoding="utf-8")))


def one_reply(env: Env, name: str = "a", minutes_ago: float = 300) -> Path:
    path = env.claude / "p" / f"{name}.jsonl"
    write_jsonl(path, [claude_line(f"m-{name}", f"r-{name}", stamp(minutes_ago), inp=10, out=5)])
    return path


# ---------- the user's price file ----------
OWN = '{"entries": [{"id": "own", "provider": "claude", "prefixes": ["claude-"], "input": 1000, "output": 1000}]}'


def costs(env: Env) -> list[float | None]:
    with contextlib.closing(sqlite3.connect(env.paths.db)) as conn:
        return [row[0] for row in conn.execute("SELECT cost_usd FROM events ORDER BY id")]


def test_a_price_file_with_a_byte_order_mark_is_read(env: Env) -> None:
    one_reply(env)
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.pricing_override.write_text(OWN, encoding="utf-8-sig")
    assert env.collect() == collector.EXIT_OK
    assert costs(env) == [pytest.approx(0.015)]


@pytest.mark.parametrize(
    "text",
    [
        '{"entries": [,]}',
        "[]",
        '{"entries": ["x"]}',
        '{"entries": [{"id": "x"}]}',
        OWN.replace("1000}", '"1000"}'),
        OWN.replace("1000}", "NaN}"),
        OWN.replace("1000}", "-1}"),
        OWN.replace("1000}", '1000, "fast": 3}'),
        OWN.replace("1000}", '1000, "long": {"input": 5}}'),
        OWN.replace("1000}", '1000, "from": 20260101}'),
        OWN.replace("1000}", "null}"),
        OWN.replace("1000}", "1" * 400 + "}"),
        OWN.replace('["claude-"]', "[1]"),
        OWN.replace('["claude-"]', '"claude-"'),
    ],
)
def test_a_mistake_in_the_price_file_is_named_and_stops_nothing(
    env: Env, capsys: pytest.CaptureFixture[str], text: str
) -> None:
    one_reply(env)
    env.paths.home.mkdir(parents=True, exist_ok=True)
    env.paths.pricing_override.write_text(text, encoding="utf-8")
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.paths.report_html.exists() and list(env.paths.backups.glob("archive-*.db"))
    built_in = costs(env)
    with contextlib.closing(sqlite3.connect(env.paths.db)) as conn:
        assert "prices.json kullanılmıyor" in conn.execute("SELECT error FROM runs").fetchone()[0]
    assert "prices.json kullanılmıyor" in env.paths.report_data.read_text(encoding="utf-8")
    assert shadow._skipped_only(env.paths.db) == 0  # no record is at fault
    diagnostics.run(env.paths)
    assert "prices.json kullanılmıyor" in capsys.readouterr().out

    env.paths.pricing_override.write_text(OWN, encoding="utf-8")  # corrected: used by the next run
    assert env.collect() == collector.EXIT_OK
    assert costs(env) == [pytest.approx(0.015)] != built_in


# ---------- a changed record format ----------
def renamed(number: int, minutes_ago: float) -> dict[str, Any]:
    line = claude_line(f"new{number}", f"q{number}", stamp(minutes_ago), inp=10, out=5)
    line["message"]["tokenUsage"] = line["message"].pop("usage")
    return line


def claude_error(env: Env) -> str | None:
    error = status(env)["providers"]["claude"]["error"]
    assert error is None or isinstance(error, str)
    return error


def test_replies_without_readable_usage_are_reported_across_runs_until_usage_is_read(env: Env) -> None:
    path = one_reply(env)
    assert env.collect() == collector.EXIT_OK
    write_jsonl(path, [renamed(i, 200 - i) for i in range(9)], append=True)
    assert env.collect() == collector.EXIT_OK and claude_error(env) is None
    write_jsonl(path, [renamed(9, 100)], append=True)  # the tenth arrives in another run
    assert env.collect() == collector.EXIT_PARTIAL
    assert "en az 10 tanesinde" in (claude_error(env) or "")
    assert env.collect() == collector.EXIT_PARTIAL  # nothing new: the warning stays
    assert env.collect(full=True) == collector.EXIT_PARTIAL  # counted once, not twice
    assert "en az 10 tanesinde" in (claude_error(env) or "")
    write_jsonl(path, [claude_line("m2", "r2", stamp(50), inp=1, out=1)], append=True)
    assert env.collect() == collector.EXIT_OK and claude_error(env) is None


def test_renamed_counters_inside_a_usage_block_are_noticed(env: Env) -> None:
    lines = [claude_line(f"m{i}", f"r{i}", stamp(100 - i), inp=10, out=5) for i in range(12)]
    for line in lines:
        line["message"]["usage"] = {"tokensIn": 10, "tokensOut": 5}
    write_jsonl(env.claude / "p" / "a.jsonl", lines)
    assert env.collect() == collector.EXIT_PARTIAL
    assert "en az 12 tanesinde" in (claude_error(env) or "")


def test_several_lines_of_one_reply_and_other_lines_are_not_several_replies(env: Env) -> None:
    lines: list[dict[str, Any]] = [renamed(1, 100) for _ in range(30)]
    lines += [{"type": "user", "timestamp": stamp(90), "message": {"role": "user", "content": "assistant"}}] * 30
    synthetic = renamed(2, 80)
    synthetic["message"]["model"] = "<synthetic>"
    lines += [{**synthetic, "message": {**synthetic["message"], "id": f"s{i}"}} for i in range(30)]
    write_jsonl(env.claude / "p" / "a.jsonl", lines)
    assert env.collect() == collector.EXIT_OK and claude_error(env) is None


def codex_reply(minutes_ago: float) -> dict[str, Any]:
    return {
        "timestamp": stamp(minutes_ago),
        "type": "response_item",
        "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "SECRET"}]},
    }


def test_codex_replies_count_as_read_when_usage_follows_them(env: Env) -> None:
    session = CodexSession("11111111-1111-4111-8111-111111111111", stamp(300))
    for i in range(12):
        session.lines.append(codex_reply(200 - 2 * i))
        session.call(stamp(199 - 2 * i), 100, 0, 10, 0)
    path = env.codex / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T10-00-00-a.jsonl"
    write_jsonl(path, session.lines)
    assert env.collect() == collector.EXIT_OK
    write_jsonl(path, [codex_reply(90 - i) for i in range(10)], append=True)
    assert env.collect() == collector.EXIT_PARTIAL
    assert "en az 10 tanesinde" in status(env)["providers"]["codex"]["error"]


def codex_file(env: Env, lines: list[dict[str, Any]]) -> None:
    write_jsonl(env.codex / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T10-00-00-a.jsonl", lines)


def test_old_replies_do_not_speak_for_the_format_of_today(env: Env) -> None:
    codex_file(env, [codex_reply(500 * 1440 - i) for i in range(12)])
    assert env.collect() == collector.EXIT_OK


def test_a_server_that_reports_no_usage_is_not_a_changed_format(env: Env) -> None:
    lines = []
    for i in range(12):
        nothing = {"type": "event_msg", "payload": {"type": "token_count", "info": None}}
        lines += [codex_reply(100 - i), {"timestamp": stamp(99.5 - i), **nothing}]
    codex_file(env, lines)
    assert env.collect() == collector.EXIT_OK


def test_a_record_dated_in_the_future_hides_nothing(env: Env) -> None:
    lines = [claude_line("m1", "r1", stamp(-5 * 1440), inp=10, out=5), *(renamed(i, 100 - i) for i in range(12))]
    write_jsonl(env.claude / "p" / "a.jsonl", lines)
    assert env.collect() == collector.EXIT_PARTIAL


def test_an_imported_session_written_at_once_is_not_a_changed_format(env: Env) -> None:
    now = time.time() - 600
    lines = [codex_reply(0) for _ in range(2000)]
    for i, line in enumerate(lines):  # 2000 old replies in a quarter of a second
        moment = now + i / 8000
        line["timestamp"] = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(moment)) + f".{int(moment % 1 * 1000):03d}Z"
    write_jsonl(env.codex / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T10-00-00-a.jsonl", lines)
    assert env.collect() == collector.EXIT_OK and status(env)["providers"]["codex"]["error"] is None


# ---------- a record cut off at the end of a file ----------
def cut_off(path: Path, entry: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(entry)[:-40])


def skipped(env: Env) -> int:
    with contextlib.closing(sqlite3.connect(env.paths.db)) as conn:
        rows = conn.execute("SELECT stats FROM sources").fetchall()
    return sum(json.loads(row[0]).get("broken_tail", 0) for row in rows)


def test_a_cut_off_last_record_is_reported_once_the_file_is_finished(env: Env) -> None:
    path = one_reply(env)
    cut_off(path, claude_line("m2", "r2", stamp(200), inp=1, out=2))
    assert env.collect() == collector.EXIT_OK and skipped(env) == 0  # it may still grow
    old = time.time() - 7200
    os.utime(path, (old, old))
    assert env.collect(full=True) == collector.EXIT_PARTIAL and skipped(env) == 1
    assert env.collect() == collector.EXIT_OK and skipped(env) == 1  # told once, still listed by doctor
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(claude_line("m2", "r2", stamp(200), inp=1, out=2))[-40:] + "\n")
    assert env.collect() == collector.EXIT_OK and skipped(env) == 0  # it was only slow
    assert len(costs(env)) == 2


def test_a_cut_off_line_without_usage_is_no_loss(env: Env) -> None:
    path = one_reply(env)
    cut_off(path, {"type": "user", "message": {"role": "user", "content": "x" * 100}})
    old = time.time() - 7200
    os.utime(path, (old, old))
    assert env.collect() == collector.EXIT_OK and skipped(env) == 0


def test_a_cut_off_codex_record_is_reported(env: Env) -> None:
    session = CodexSession("11111111-1111-4111-8111-111111111111", stamp(300))
    session.call(stamp(200), 100, 0, 10, 0)
    last = session.lines[-1]
    path = env.codex / "sessions" / "2026" / "12" / "17" / "rollout-2026-12-17T10-00-00-a.jsonl"
    write_jsonl(path, session.lines)
    cut_off(path, last)
    old = time.time() - 7200
    os.utime(path, (old, old))
    assert env.collect() == collector.EXIT_PARTIAL and skipped(env) == 1


# ---------- the tray ----------
def test_a_quota_query_that_is_off_is_shown_as_off(env: Env) -> None:
    one_reply(env)
    env.paths.settings.parent.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text('{"claude_quota_command": false, "codex_quota_command": false}', encoding="utf-8")
    env.collect()
    shown = tray.tooltip(status(env), False)
    assert "Claude kapalı" in shown and "Codex kapalı" in shown and "veri yok" not in shown


def test_a_current_reading_from_the_records_is_shown_although_the_query_is_off() -> None:
    now = time.time()
    window = {"used_percent": 40.0, "window_minutes": 10080, "resets_at": now + 9999}
    shown: dict[str, Any] = {
        "codex_quota_command": False,
        "quota": {"codex": {"ts": now, "latest": {"secondary": window}}},
    }
    assert not tray.quota_unasked(shown, "codex")
    shown["quota"]["codex"]["ts"] = now - 7 * 86400
    assert tray.quota_unasked(shown, "codex")
    assert not tray.quota_unasked({**shown, "codex_quota_command": True}, "codex")
    assert not tray.quota_unasked({"quota": {}}, "codex")  # a status file of an earlier version


# ---------- old program copies ----------
def copies(home: Path, *names: str, done: bool = True) -> None:
    for name in names:
        (home / name / "Scripts").mkdir(parents=True)
        if done:
            (home / name / "READY").touch()


def left(home: Path) -> list[str]:
    return sorted(p.name for p in home.iterdir() if p.is_dir())


def test_an_update_keeps_the_copy_before_it_and_those_in_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    days = [f"runtime-2026010{n}-120000" for n in range(1, 8)]
    copies(home, *days)
    copies(home, "runtime-20260106-130000", done=False)
    copies(home, "install-backup-9", "install-backup-10", "runtime-elle", "backups")
    monkeypatch.setattr(scheduler, "_in_use_text", lambda _paths: f"<Command>{home}\\{days[1]}\\Scripts</Command>")
    monkeypatch.setattr(scheduler, "_running", lambda folder: folder.name == days[2])
    scheduler.remove_old_runtimes(Paths.at(home), home / days[6] / "Scripts" / "pythonw.exe")
    assert left(home) == sorted([days[1], days[2], days[5], days[6], "install-backup-10", "runtime-elle", "backups"])
    assert "Silinen eski program kopyası: 4" in capsys.readouterr().out


def test_nothing_is_removed_when_the_tasks_cannot_be_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [f"runtime-2026010{n}-120000" for n in range(1, 5)]
    copies(tmp_path, *names)

    def refuse(_paths: Paths) -> str:
        raise subprocess.CalledProcessError(1, "powershell")

    monkeypatch.setattr(scheduler, "_in_use_text", refuse)
    scheduler.remove_old_runtimes(Paths.at(tmp_path), tmp_path / names[3] / "Scripts" / "pythonw.exe")
    assert left(tmp_path) == names and "silinemedi" in capsys.readouterr().err


def test_one_copy_that_cannot_be_removed_does_not_stop_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = [f"runtime-2026010{n}-120000" for n in range(1, 6)]
    copies(tmp_path, *names)
    monkeypatch.setattr(scheduler, "_in_use_text", lambda _paths: "")
    monkeypatch.setattr(scheduler, "_running", lambda _folder: False)
    real = shutil.rmtree

    def held(folder: Path) -> None:
        if folder.name == names[0]:
            raise PermissionError(13, "held")
        real(folder)

    monkeypatch.setattr(shutil, "rmtree", held)
    scheduler.remove_old_runtimes(Paths.at(tmp_path), tmp_path / names[4] / "Scripts" / "pythonw.exe")
    assert left(tmp_path) == [names[0], names[3], names[4]] and not (tmp_path / names[0] / "READY").exists()
    assert "held" in capsys.readouterr().err


def test_an_unknown_shortcut_folder_removes_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = [f"runtime-2026010{n}-120000" for n in range(1, 5)]
    copies(tmp_path, *names)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_task_snapshot", dict)
    monkeypatch.setattr(scheduler, "_folder", lambda _name: None)
    scheduler.remove_old_runtimes(Paths.at(tmp_path), tmp_path / names[3] / "Scripts" / "pythonw.exe")
    assert left(tmp_path) == names


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file locks")
def test_a_running_copy_is_recognised(tmp_path: Path) -> None:
    runtime = tmp_path / "runtime-20260101-120000"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(runtime)], check=True)
    assert not scheduler._running(runtime)
    with subprocess.Popen(
        [runtime / "Scripts" / "python.exe", "-c", "print(1, flush=True); input()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as program:  # fmt: skip
        assert program.stdout and program.stdout.readline()
        assert scheduler._running(runtime)
        program.communicate(b"\n")


def test_the_shortcuts_count_as_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(scheduler, "_task_snapshot", lambda: {"a": "<Task>runtime-1</Task>"})
    monkeypatch.setattr(scheduler, "_folder", lambda _name: tmp_path)
    (tmp_path / scheduler.LAUNCHER).write_text("runtime-4", encoding="utf-8")
    (tmp_path / scheduler.SHORTCUT).write_bytes(b"\x01" + "C:\\x\\runtime-2\\y".encode("utf-16-le"))
    (tmp_path / scheduler.STARTUP_SHORTCUT).write_bytes(b"\x01\x02C:\\x\\runtime-3\\y")
    text = scheduler._in_use_text(Paths.at(tmp_path))
    assert all(f"runtime-{n}" in text for n in (1, 2, 3, 4))


# ---------- small ones ----------
def test_a_held_leftover_log_does_not_stop_the_quota_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "eski.log").touch()
    monkeypatch.setattr(claude_usage, "_workplace", lambda _home: (Path("claude"), tmp_path))
    monkeypatch.setattr(claude_usage, "_version_mark", lambda _exe: "1")
    real = Path.unlink

    def held(path: Path, missing_ok: bool = False) -> None:
        if path.name == "eski.log":
            raise PermissionError(32, "in use")
        real(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", held)
    monkeypatch.setattr(claude_usage, "_answer", lambda *_a: None)
    with pytest.raises(claude_usage.ClaudeUsageError):  # it got as far as asking; no answer is another matter
        claude_usage.query(tmp_path, time.time())


def test_a_write_ahead_log_that_vanishes_is_not_a_vanished_database(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    path = env.agy / "antigravity-cli" / "conversations" / "c.db"
    usage = agy_usage("a1", inp=10, read=5, think=1, visible=2)
    agy_db(path, gens=[(usage, "Gemini 4 Neon", stamp(90))], steps=[], created=stamp(99), workspace="file:///c:/x")
    real = Path.exists
    monkeypatch.setattr(Path, "exists", lambda p, **kw: p.name.endswith("-wal") or real(p, **kw))  # gone right after
    assert env.collect() == collector.EXIT_OK
    with contextlib.closing(sqlite3.connect(env.paths.db)) as conn:
        assert conn.execute("SELECT missing_since FROM sources").fetchall() == [(None,)]
    assert antigravity._wal_state(path) == []


def test_the_same_disk_is_judged_by_device_where_there_are_no_drive_letters(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    other.mkdir()
    real = Path.stat

    class Elsewhere:
        st_dev, st_mode = -1, real(other).st_mode

    monkeypatch.setattr(Path, "stat", lambda p, **kw: Elsewhere if p.name == "other" else real(p, **kw))
    monkeypatch.setattr(sys, "platform", "darwin")
    assert diagnostics._same_disk(tmp_path / "not" / "yet", tmp_path)
    assert not diagnostics._same_disk(other / "backups", tmp_path)


def test_the_age_of_a_release(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(release, "__released__", "2026-01-01")
    assert release.age_days(date(2026, 3, 2)) == release.OLD_AFTER_DAYS
    monkeypatch.setattr(release, "__released__", "")
    assert release.age_days() is None


def test_doctor_mentions_an_old_release(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for age, told in ((59, False), (60, True)):
        monkeypatch.setattr(release, "__released__", (date.today() - timedelta(days=age)).isoformat())
        diagnostics.run(env.paths)
        assert (release.PAGE in capsys.readouterr().out) is told


def test_the_changelog_gives_the_same_day() -> None:
    if __released__:
        log = (Path(__file__).parent.parent / "CHANGELOG.md").read_text(encoding="utf-8")
        assert f"({__released__})" in log.split("\n## ")[1].splitlines()[0]
