"""The Claude quota query, run against a fake `claude` that is a real process.

The result text and the log lines have the form Claude Code 2.1.347 writes; the percentages are made up."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import claude_usage, local_cli, quotas
from berkut_token_report.config import ENV_SOURCE_HOME, Settings, load_settings
from berkut_token_report.dashboard.build import _quota
from berkut_token_report.storage import db
from conftest import Env
from helpers import claude_line, write_jsonl

ASKED = "2026-12-15T09:06:55.216Z [DEBUG] fetchUtilization: GET /api/oauth/usage (attempt 1)\n"
ANSWERED = ASKED + "2026-12-15T09:06:57.287Z [DEBUG] fetchUtilization: 200 after 1 attempt(s)\n"
SNAPSHOT = "2026-12-15T09:07:17.287Z [DEBUG] Usage read answered from a snapshot 21s old; endpoint not asked\n"
REFUSED = ASKED + "x [ERROR] Failed to load usage data: connect ECONNREFUSED\n"
SIGNED_OUT = "x [DEBUG] [Bootstrap] Skipped: no usable OAuth, WIF, or API key\n"  # seen with 2.1.351
BUSY = ASKED + "x [DEBUG] fetchUtilization: 429 remembered for this bearer; not asking again for 1626s\n"
MODEL = "2026-12-15T09:06:56.000Z [DEBUG] [API REQUEST] /v1/messages source=quota_check\n"
NOW = datetime.fromisoformat("2026-12-28T19:56:00+03:00").timestamp()
ZONE = "(Europe/Istanbul)"
TEXT = f"""You are currently using your subscription to power your Claude Code usage

Current session: 13% used \u00b7 1h 24m of 5h \u00b7 resets Dec 28, 10pm {ZONE}
Current week (all models): 10% used \u00b7 day 1 of 7 \u00b7 resets Jan 3, 7pm {ZONE}
Current week (Fable): 81% used \u00b7 resets Jan 3, 7pm {ZONE}

What's contributing to your usage?
Last 24h \u00b7 12 requests \u00b7 2 sessions
  97%  Current session: 55% used by something else
"""


def at(stamp: str) -> float:
    return datetime.fromisoformat(stamp + "+03:00").timestamp()


# ---------- The text ----------
def test_only_the_two_account_windows_are_read() -> None:
    assert claude_usage.parse_result(TEXT, NOW) == {
        "five_hour": {"used_percentage": 13, "resets_at": at("2026-12-28T22:00:00")},
        "seven_day": {"used_percentage": 10, "resets_at": at("2027-01-03T19:00:00")},
    }


@pytest.mark.parametrize(
    "now, reset, expected",
    [
        ("2026-12-15T17:16:00", "resets Dec 15, 6:40pm", "2026-12-15T18:40:00"),
        ("2026-12-15T17:16:00", "resets 6:40pm", "2026-12-15T18:40:00"),
        ("2026-12-15T22:30:00", "resets 1am", "2026-12-16T01:00:00"),
        ("2026-12-15T17:16:00", "resets Dec 20, 11pm", "2026-12-20T23:00:00"),
        ("2026-12-15T17:16:00", "resets Dec 20 at 12am", "2026-12-20T00:00:00"),
        ("2026-12-31T21:00:00", "resets Jan 1, 12:30am", "2027-01-01T00:30:00"),
        (
            "2026-12-30T16:10:00",
            "resets Jan 4, 2027, 7pm",
            "2027-01-04T19:00:00",
        ),  # the year is written across a new year
        ("2026-12-30T16:10:00", "resets Jan 4, 2027 at 7pm", "2027-01-04T19:00:00"),
        ("2026-12-30T16:10:00", "resets Jan 4, 2026, 7pm", None),  # in the past
        ("2026-12-15T17:16:00", "resets Feb 31, 1am", None),
        ("2026-12-15T17:16:00", "resets Dec 30, 1am", None),  # further away than any window lasts
        ("2026-12-15T17:16:00", "resets soon", None),
    ],
)
def test_reset_times(now: str, reset: str, expected: str | None) -> None:
    windows = claude_usage.parse_result(f"Current session: 40% used \u00b7 {reset} {ZONE}\n", at(now))
    assert windows["five_hour"]["resets_at"] == (at(expected) if expected else None)


# ---------- The process ----------
FAKE = """
import json, os, subprocess, sys, time
from pathlib import Path
spec = json.loads(Path(r"@spec@").read_text(encoding="utf-8"))
argv = sys.argv[1:]
seen = {"argv": argv, "env": sorted(os.environ), "cwd": os.getcwd()}
with Path(r"@seen@").open("a", encoding="utf-8") as handle:
    handle.write(json.dumps(seen) + "\\n")
if "--debug-file" in argv:
    Path(argv[argv.index("--debug-file") + 1]).write_text(spec["log"], encoding="utf-8")
if spec.get("hang"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    Path(r"@seen@").with_suffix(".pid").write_text(str(child.pid))
    time.sleep(60)
sys.stdout.buffer.write(spec["out"].encode("utf-8"))
sys.exit(spec.get("code", 0))
"""


class Fake:
    def __init__(self, folder: Path) -> None:
        self.spec, self.seen, self.script = folder / "spec.json", folder / "seen.jsonl", folder / "fake.py"
        folder.mkdir(parents=True)
        self.script.write_text(FAKE.replace("@spec@", str(self.spec)).replace("@seen@", str(self.seen)), "utf-8")
        self.installed = folder / "claude.exe"  # only its size and time are looked at
        self.installed.write_bytes(b"1")

    def says(self, log: str, text: str | None = TEXT, *, turns: object = 0, cost: float = 0, **spec: Any) -> None:
        out = json.dumps({"type": "result", "result": text, "num_turns": turns, "total_cost_usd": cost})
        self.spec.write_text(json.dumps({"log": log, "out": out, **spec}), encoding="utf-8")

    def answers(self, out: str) -> None:
        self.spec.write_text(json.dumps({"log": "", "out": out}), encoding="utf-8")

    def runs(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.seen.read_text("utf-8").splitlines()] if self.seen.exists() else []


@pytest.fixture
def fake(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Fake:
    made = Fake(tmp_path / "fake")
    real = subprocess.Popen

    def popen(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        if argv[0] == str(made.installed):
            argv = [sys.executable, str(made.script), *argv[1:]]
        return real(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", popen)
    monkeypatch.setattr(local_cli, "find", lambda name, usual, *others: str(made.installed))
    return made


@pytest.mark.parametrize("log, age", [(ANSWERED, 0), (SNAPSHOT, 21)])
def test_a_confirmed_reading_has_the_time_it_was_measured(tmp_path: Path, fake: Fake, log: str, age: int) -> None:
    fake.says(log)
    reading = claude_usage.query(tmp_path, NOW)
    assert (reading.windows["five_hour"]["used_percentage"], reading.ts) == (13, NOW - age)
    assert not list(tmp_path.rglob("*.log"))  # Claude's debug log never stays behind


def test_the_query_cannot_start_a_conversation(tmp_path: Path, fake: Fake, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "CLAUDE_CODE_OAUTH_TOKEN")
    for name in (*secrets, "CLAUDECODE"):
        monkeypatch.setenv(name, "x")
    fake.says(ANSWERED)
    claude_usage.query(tmp_path, NOW)
    run = fake.runs()[0]
    argv = run["argv"]
    assert argv[-1] == "/usage" and {"-p", "--no-session-persistence", "--strict-mcp-config", "--no-chrome"} <= {*argv}
    assert argv[argv.index("--tools") + 1] == "" and argv[argv.index("--setting-sources") + 1] == ""
    assert json.loads(argv[argv.index("--settings") + 1])["disableAllHooks"] is True
    assert not {*secrets, "CLAUDECODE"} & {*run["env"]}
    assert Path(run["cwd"]).parent == tmp_path  # not a project of the user


@pytest.mark.parametrize("log", ["", ASKED, REFUSED])
def test_values_of_unknown_age_are_refused(tmp_path: Path, fake: Fake, log: str) -> None:
    fake.says(log)
    with pytest.raises(claude_usage.ClaudeUsageError, match="the new reading could not be verified"):
        claude_usage.query(tmp_path, NOW)


def test_a_signed_out_claude_is_named_as_such(tmp_path: Path, fake: Fake) -> None:
    fake.says(SIGNED_OUT, "Estimated cost: $0.0000")
    with pytest.raises(claude_usage.ClaudeUsageError, match="^Claude CLI is not signed in"):
        claude_usage.query(tmp_path, NOW)
    fake.says(SIGNED_OUT + ANSWERED)  # a reading the server confirmed counts, whatever else the log says
    assert claude_usage.query(tmp_path, NOW).windows["five_hour"]["used_percentage"] == 13


@pytest.mark.parametrize(
    "log, spec", [(ANSWERED + MODEL, {}), (ANSWERED, {"turns": 1}), (ANSWERED, {"cost": 0.001}), (MODEL, {"code": 1})]
)
def test_a_version_that_calls_the_model_is_run_once(tmp_path: Path, fake: Fake, log: str, spec: dict[str, Any]) -> None:
    fake.says(log, **spec)
    for _ in range(3):
        with pytest.raises(claude_usage.ClaudeUsageError, match="called a model"):
            claude_usage.query(tmp_path, NOW)
    assert len(fake.runs()) == 1
    fake.installed.write_bytes(b"22")  # another version is installed
    fake.says(ANSWERED)
    assert claude_usage.query(tmp_path, NOW).windows
    assert claude_usage.query(tmp_path, NOW).windows and len(fake.runs()) == 3


@pytest.mark.parametrize(
    "text", ["You are currently using your subscription to power your Claude Code usage", "", None]
)
def test_a_version_without_the_windows_asks_for_an_update(tmp_path: Path, fake: Fake, text: str | None) -> None:
    fake.says(ANSWERED, text)
    with pytest.raises(claude_usage.ClaudeUsageError, match="update Claude Code"):
        claude_usage.query(tmp_path, NOW)
    assert len(fake.runs()) == 1  # no second way is tried


def test_a_window_in_use_without_a_reset_time_is_left_out(tmp_path: Path, fake: Fake) -> None:
    week = f"Current week (all models): 10% used \u00b7 resets 10pm {ZONE}"
    fake.says(ANSWERED, f"Current session: 0% used\n{week}")
    assert claude_usage.query(tmp_path, NOW).windows["five_hour"] == {"used_percentage": 0, "resets_at": None}
    fake.says(ANSWERED, f"Current session: 5% used\n{week}")
    assert list(claude_usage.query(tmp_path, NOW).windows) == ["seven_day"]
    fake.says(ANSWERED, "Current session: 5% used")
    with pytest.raises(claude_usage.ClaudeUsageError, match="unexpected answer"):
        claude_usage.query(tmp_path, NOW)


def test_the_folders_launchd_leaves_out_are_searched(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "bin")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert {"bin", "/opt/homebrew/bin", "/usr/local/bin"} <= {*local_cli.search_path().split(os.pathsep)}
    monkeypatch.setattr(sys, "platform", "win32")
    assert local_cli.search_path() == "bin"


@pytest.mark.parametrize("out", ["", "not json", "[]", '{"result": "x"}'])
def test_another_kind_of_answer_is_an_error(tmp_path: Path, fake: Fake, out: str) -> None:
    fake.says(ANSWERED, out=out)
    with pytest.raises(claude_usage.ClaudeUsageError, match="unexpected answer"):
        claude_usage.query(tmp_path, NOW)


def test_a_silent_claude_is_stopped_with_its_children(tmp_path: Path, fake: Fake) -> None:
    fake.says(ASKED, hang=True)
    started = time.monotonic()
    with pytest.raises(claude_usage.ClaudeUsageError, match="timed out"):
        claude_usage.query(tmp_path, NOW, timeout=3)
    assert time.monotonic() - started < 20
    if sys.platform == "win32":
        pid = fake.seen.with_suffix(".pid").read_text()
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=True)
        assert "python" not in listed.stdout.lower()


# ---------- In the collector ----------
def test_auto_quota_runs_without_statusline_and_keeps_last_reading_on_failure(
    env: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:  # fmt: skip
    assert env.collect() == 0
    # Remove only the app's source override; conftest still isolates Path.home and HOME/USERPROFILE.
    monkeypatch.delenv(ENV_SOURCE_HOME)
    now = 1_800_000_000.0
    attempts = []

    def query(home: Path, observed: float) -> claude_usage.Reading:
        assert home == env.paths.home
        attempts.append(observed)
        if len(attempts) > 1:
            raise TimeoutError
        windows: dict[str, dict[str, float | None]] = {
            "five_hour": {"used_percentage": 13, "resets_at": observed + 500},
            "seven_day": {"used_percentage": 10, "resets_at": observed + 3000},
        }
        return claude_usage.Reading(windows, observed - 40)

    monkeypatch.setattr(claude_usage, "query", query)
    with env.db() as conn:
        settings = Settings()
        settings.raw["codex_quota_command"] = False
        monkeypatch.setattr(time, "time", lambda: now)
        quotas.refresh(conn, env.paths, settings)
        first = _quota(conn)["claude"]
        assert first["ts"] == int(now - 40)  # when Claude measured it, not when it was stored
        assert first["latest"]["primary"]["used_percent"] == 13
        assert first["latest"]["secondary"]["used_percent"] == 10
        monkeypatch.setattr(time, "time", lambda: now + 300)
        quotas.refresh(conn, env.paths, settings)
        assert attempts == [now]
        monkeypatch.setattr(time, "time", lambda: now + 1800)
        quotas.refresh(conn, env.paths, settings)
        assert attempts == [now, now + 1800]
        assert _quota(conn)["claude"] == first
        assert db.meta_get(conn, "quota_error:claude_auto") == "TimeoutError"


@pytest.mark.parametrize(
    "log, wait",
    [(BUSY, 1626), (ASKED + "x fetchUtilization: 429\n", 1800), (BUSY.replace("1626", "9999999"), 6 * 3600)],
)
def test_a_refusal_says_how_long_to_wait(tmp_path: Path, fake: Fake, log: str, wait: int) -> None:
    fake.says(log, "no windows here")
    with pytest.raises(claude_usage.ClaudeUsageBusy, match="429") as caught:
        claude_usage.query(tmp_path, NOW)
    assert caught.value.until == NOW + wait


def test_a_refused_question_is_not_repeated_before_its_time(
    env: Env, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert env.collect() == 0
    monkeypatch.delenv(ENV_SOURCE_HOME)
    settings = Settings()
    settings.raw["codex_quota_command"] = False
    with env.db() as conn:

        def ask(after: float, *, manual: bool = False) -> dict[str, str]:
            monkeypatch.setattr(time, "time", lambda: NOW + after)
            return quotas.refresh(conn, env.paths, settings, manual=manual)

        fake.says(BUSY.replace("1626", "3500"), "no windows here")
        assert ask(0) == {"claude": "error"}
        reason = db.meta_get(conn, "quota_error:claude_auto")
        assert reason and reason.startswith("asked too often (429); ")
        assert ask(1800) == ask(1900, manual=True) == {"claude": "waiting"}
        assert len(fake.runs()) == 1 and db.meta_get(conn, "quota_error:claude_auto") == reason
        fake.says(ANSWERED)
        assert ask(3600) == {"claude": "asked"}
        assert len(fake.runs()) == 2 and db.meta_get(conn, "quota_error:claude_auto") == ""


# ---------- The model request that replaces refused questions ----------
def events(now: float, five: object = 0.28, cost: float = 0.0003) -> str:
    windows = {
        "five_hour": {"utilization": five, "resetsAt": now + 9000},
        "seven_day": {"utilization": 0.63, "resetsAt": now + 90000},
    }
    lines: list[Any] = [
        {"type": "system"},
        {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": windows}},
        {"type": "result", "is_error": False, "total_cost_usd": cost},
    ]
    return "\n".join(map(json.dumps, lines))


def test_the_windows_come_with_a_small_model_answer(tmp_path: Path, fake: Fake) -> None:
    fake.answers(events(NOW))
    reading = claude_usage.ask_model(tmp_path, NOW)
    assert reading.ts == NOW and reading.windows == {
        "five_hour": {"used_percentage": 28, "resets_at": NOW + 9000},
        "seven_day": {"used_percentage": 63, "resets_at": NOW + 90000},
    }
    argv = fake.runs()[0]["argv"]
    assert argv[argv.index("--model") + 1] == "haiku" and argv[argv.index("--tools") + 1] == ""
    assert "--no-session-persistence" in argv and argv[-1] == "1"


@pytest.mark.parametrize("out", ["", "not json", "[1]", '{"type": "rate_limit_event", "rate_limit_info": null}'])
def test_a_model_answer_without_windows_is_an_error(tmp_path: Path, fake: Fake, out: str) -> None:
    fake.answers(out)
    with pytest.raises(claude_usage.ClaudeUsageError, match="unexpected answer"):
        claude_usage.ask_model(tmp_path, NOW)


def test_a_costly_version_is_asked_once(tmp_path: Path, fake: Fake) -> None:
    fake.answers(events(NOW, cost=0.02))
    assert claude_usage.ask_model(tmp_path, NOW).windows
    for _ in range(2):
        with pytest.raises(claude_usage.ClaudeUsageError, match="costs more"):
            claude_usage.ask_model(tmp_path, NOW)
    assert len(fake.runs()) == 1
    fake.installed.write_bytes(b"another version")
    assert claude_usage.ask_model(tmp_path, NOW).windows


@pytest.mark.parametrize("on", [True, False])
def test_the_fallback_runs_only_while_questions_are_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch, on: bool
) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-28T16:55:00Z", inp=100, out=20)])
    assert env.collect() == 0
    monkeypatch.delenv(ENV_SOURCE_HOME)
    settings = Settings()
    assert settings.raw["claude_quota_model_fallback"] is False
    settings.raw.update({"codex_quota_command": False, "claude_quota_model_fallback": on})
    asked: list[float] = []
    used = {"share": 28.0}

    def refuse(home: Path, now: float) -> claude_usage.Reading:
        raise claude_usage.ClaudeUsageBusy(NOW + 7200)

    def model(home: Path, now: float) -> claude_usage.Reading:
        asked.append(now - NOW)
        windows: dict[str, dict[str, float | None]] = {
            "five_hour": {"used_percentage": used["share"], "resets_at": NOW + 9000},
            "seven_day": {"used_percentage": 63, "resets_at": NOW + 90000},
        }
        return claude_usage.Reading(windows, now)

    monkeypatch.setattr(claude_usage, "query", refuse)
    monkeypatch.setattr(claude_usage, "ask_model", model)
    with env.db() as conn:

        def ask(after: float, *, manual: bool = False) -> str:
            monkeypatch.setattr(time, "time", lambda: NOW + after)
            return quotas.refresh(conn, env.paths, settings, manual=manual)["claude"]

        def use(at: float) -> None:
            with db.transaction(conn):
                conn.execute("UPDATE events SET ts=? WHERE provider='claude'", (NOW + at,))

        if not on:
            assert (ask(0), ask(1800)) == ("error", "waiting") and asked == []
            return
        assert ask(0) == "asked" and db.meta_get(conn, "quota_error:claude_auto") == ""
        use(100)
        assert ask(600) == "skipped" and asked == [0]  # used again, but less than 30 minutes ago
        assert ask(1800) == "asked" and asked == [0, 1800]
        assert ask(3540) == "waiting" and asked == [0, 1800]  # not used since: no request of its own accord
        assert ask(3550, manual=True) == "asked" and asked[-1] == 3550
        assert ask(3590, manual=True) == "skipped"
        used["share"] = 100.0
        assert ask(3650, manual=True) == "asked"
        use(3700)
        assert ask(5900, manual=True) == "waiting" and len(asked) == 4  # a spent window: never


def test_a_failed_fallback_leaves_the_refusal_and_the_last_reading(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    with env.db() as conn:
        with db.transaction(conn):
            db.meta_set(conn, "quota_error:claude_auto", "asked too often (429)")
        monkeypatch.setattr(claude_usage, "ask_model", lambda *a: (_ for _ in ()).throw(OSError("x")))
        assert quotas._claude_by_model(conn, env.paths, load_settings(env.paths), NOW, True) is None
        assert db.meta_get(conn, "quota_error:claude_auto") == "asked too often (429)"
        assert conn.execute("SELECT count(*) FROM quota_snapshots WHERE provider='claude'").fetchone()[0] == 0


def test_an_offline_run_keeps_the_last_reading_and_the_tokens(
    env: Env, fake: Fake, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-28T10:00:00Z", inp=100, out=20)])
    assert env.collect(report=False) == 0
    with env.db() as conn:
        quotas._save_reading(conn, "claude", NOW - 1200, {"primary": quotas.window(5, 300, NOW + 60)})
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [claude_line("m2", "r2", "2026-12-28T11:00:00Z", inp=7, out=3)],
        append=True,
    )
    monkeypatch.setattr(quotas, "ENV_SOURCE_HOME", "TR2_TEST_NO_OVERRIDE")  # the reader is off for a redirected source
    monkeypatch.setattr(time, "time", lambda: NOW)
    fake.says(REFUSED)
    assert env.collect() == 0
    assert env.total("claude") == 130
    with env.db() as conn:
        rows = conn.execute("SELECT ts FROM quota_snapshots WHERE provider='claude'").fetchall()
        assert rows == [(NOW - 1200,)]  # no new row: the old value was not stored under the time of this run
        assert db.meta_get(conn, "quota_error:claude_auto") == "the new reading could not be verified"
