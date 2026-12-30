"""Read the plan limits with the installed Claude Code's own `/usage` command and the user's sign-in.

`claude -p /usage` is answered by Claude Code itself: it asks its usage endpoint and no model runs (seen
with 2.1.347: no `/v1/messages` request, `num_turns` 0, cost 0). That is checked on every run. A version
that does call the model is remembered and not run again until another version is installed.

The text does not say how old its values are. Only Claude's own debug log tells: `fetchUtilization: 200`
when the server answered, or the age of the snapshot it used instead of asking. A reading without one of
these two lines is refused, so a change in Claude's wording stops the readings (with an error) instead of
passing an old value off as new.

That endpoint refuses an account that asks often, and open Claude sessions spend the same allowance. For that
time `ask_model` can read the limits from the answer to one very small model request (off by default).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple, TypeGuard
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from berkut_token_report import local_cli
from berkut_token_report.i18n import mark

# Windows of a single model ("Current week (Fable)") are left out.
_WINDOW = re.compile(
    r"^(Current session|Current week(?: \(all models\))?): (\d{1,3}(?:\.\d+)?)% (used|left)\b(.*)$", re.I | re.M
)
_RESET = re.compile(
    r"Resets?\s+(?:(\w{3})\s+(\d{1,2}),?\s+(?:(\d{4}),?\s+)?(?:at\s+)?)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*\(([^)]+)\)",
    re.I,
)
_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_ANSWERED = re.compile(r"\bfetchUtilization: 200 after \d+ attempt")
_SNAPSHOT = re.compile(r"\bUsage read answered from a snapshot (\d+)s old\b")
_REFUSED = re.compile(r"\bfetchUtilization: 429\b(?:.*\bnot asking again for (\d+)s)?")
_SIGNED_OUT = re.compile(r"\bSkipped: no usable OAuth\b")  # seen with 2.1.347 and 2.1.351, only while signed out
_MODEL_CALL = re.compile(r"/v1/messages\b|\bsource=quota_check\b")
TIMEOUT_SECONDS = 30
DEFAULT_WAIT, MAX_WAIT = 1800, 6 * 3600  # seconds
WORK = "claude-usage-probe"
BLOCKED_FILE = "version-that-called-a-model.txt"
COSTLY_FILE = "costly-fallback-version.txt"
MAX_REQUEST_USD = 0.005  # list price; measured 0.0003 with 2.1.347

UNCONFIRMED = mark("the new reading could not be verified")
SIGNED_OUT = mark(
    "Claude CLI is not signed in: run `claude` in a terminal and type /login (the desktop app's sign-in is separate)"
)
MODEL_CALLED = mark("Claude Code called a model for the quota query; it will not be asked again with this version")
COSTLY = mark("the fallback query costs more than expected; it will not be sent again with this version")
BUSY = mark("asked too often (429); will ask again after {0}")
OUTDATED = mark("no quota window in the answer, update Claude Code")


class Reading(NamedTuple):
    windows: dict[str, dict[str, float | None]]
    ts: float  # when Claude got these values from its server


class ClaudeUsageError(OSError):
    """A fixed, short reason. Claude's own output can hold account details and is not repeated."""


class ClaudeUsageBusy(ClaudeUsageError):
    """The server refuses usage questions for now (HTTP 429): the account asked too often, from any program."""

    def __init__(self, until: float) -> None:
        super().__init__(BUSY.format(f"{datetime.fromtimestamp(until):%H:%M}"))
        self.until = until


def refused_until(log: str, now: float) -> float | None:
    """Until when the server wants no more questions; None when it did not refuse. The wait is limited, so
    an odd number cannot stop the readings for days."""
    refused = _REFUSED.search(log)
    if refused is None:
        return None
    return now + min(int(refused[1] or DEFAULT_WAIT), MAX_WAIT)


def measured_at(log: str, now: float) -> float | None:
    """When the values were measured, from Claude's debug log; None when it does not say."""
    if _ANSWERED.search(log):
        return now
    snapshot = _SNAPSHOT.search(log)
    return now - int(snapshot[1]) if snapshot else None


def _reset_time(text: str, now: float) -> float | None:
    match = _RESET.search(text)
    if match is None:
        return None
    month, day, year, hours, minutes, period, zone = match.groups()
    try:
        local = datetime.fromtimestamp(now, ZoneInfo(zone))
        hour = int(hours)
        if period:
            if not 1 <= hour <= 12:
                return None
            hour = hour % 12 + (12 if period.lower() == "pm" else 0)
        reset = local.replace(hour=hour, minute=int(minutes or 0), second=0, microsecond=0)
        if month and day:
            reset = reset.replace(year=int(year or reset.year), month=_MONTHS.index(month.lower()) + 1, day=int(day))
            if not year and reset < local and local.month == 12 and reset.month == 1:
                reset = reset.replace(year=reset.year + 1)
        elif reset < local:
            reset += timedelta(days=1)
    except ValueError, ZoneInfoNotFoundError:
        return None
    stamp = reset.timestamp()
    return stamp if now - 60 <= stamp <= now + 8 * 86400 else None


def parse_result(text: str, now: float) -> dict[str, dict[str, float | None]]:
    """Only the two account windows: no model windows, and nothing from the advice below them."""
    result: dict[str, dict[str, float | None]] = {}
    for label, number, word, rest in _WINDOW.findall(text):
        key = "five_hour" if "session" in label.lower() else "seven_day"
        if (value := float(number)) <= 100 and key not in result:
            result[key] = {
                "used_percentage": value if word.lower() == "used" else 100 - value,
                "resets_at": _reset_time(rest, now),
            }
    return result


def _version_mark(exe: str) -> str:
    """Changes when another version is installed; `claude --version` would be one more process every time."""
    real = Path(exe).resolve()
    package = real.parent / "node_modules/@anthropic-ai/claude-code/package.json"
    if real.suffix.lower() == ".cmd" and package.is_file():
        real = package  # npm's starter stays the same when the version behind it changes
    stat = real.stat()
    return f"{real} {stat.st_size} {stat.st_mtime_ns}"


def _command(exe: str, log: Path) -> list[str]:
    options = json.dumps({"disableAllHooks": True, "remoteControlAtStartup": False})
    return [exe, "--setting-sources", "", "--strict-mcp-config", "--no-chrome", "--tools", "",
            "--permission-mode", "default", "--settings", options, "--debug-file", str(log),
            "-p", "--output-format", "json", "--no-session-persistence", "/usage"]  # fmt: skip


def _environment() -> dict[str, str]:
    env = dict(os.environ, DISABLE_AUTOUPDATER="1", PATH=local_cli.search_path())
    for key in (
        "CLAUDECODE",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
    ):
        env.pop(key, None)
    return env


def _workplace(home: Path) -> tuple[str, Path]:
    name = "claude.exe" if sys.platform == "win32" else "claude"
    # npm installs no claude.exe on PATH, only a claude.cmd that starts it.
    others = ("claude.cmd",) if sys.platform == "win32" else ()
    exe = local_cli.find(name, Path.home() / ".local/bin" / name, *others)
    work = home / WORK
    work.mkdir(exist_ok=True)
    if work.resolve() != home.resolve() / work.name:
        raise OSError("redirected Claude quota working directory")
    return exe, work


def _answer(command: list[str], work: Path, env: dict[str, str], timeout: float) -> bytes | None:
    """What Claude printed; None when it did not finish in time and was stopped."""
    process = local_cli.start(command, work, env, stdin=subprocess.DEVNULL)
    try:
        return process.communicate(timeout=timeout)[0]
    except subprocess.TimeoutExpired:
        return None
    finally:
        if process.poll() is None:
            local_cli.stop(process)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.communicate(timeout=5)


def _model_command(exe: str) -> list[str]:
    options = json.dumps({"disableAllHooks": True, "remoteControlAtStartup": False})
    return [exe, "--setting-sources", "", "--strict-mcp-config", "--no-chrome", "--tools", "",
            "--permission-mode", "default", "--settings", options, "--model", "haiku", "--max-turns", "1",
            "--system-prompt", "Reply with: 1", "--disable-slash-commands",
            "-p", "--output-format", "stream-json", "--verbose", "--no-session-persistence", "1"]  # fmt: skip


def _is_number(value: object) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_events(output: str, now: float) -> tuple[dict[str, dict[str, float | None]], float]:
    """The account windows from the last `rate_limit_event`, and the list price of the whole run."""
    windows: dict[str, dict[str, float | None]] = {}
    cost = 0.0
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue  # not an event; without any usable event the caller reports an error
        if not isinstance(event, dict):
            continue
        if event.get("type") == "result" and isinstance(event.get("total_cost_usd"), (int, float)):
            cost = float(event["total_cost_usd"])
        info = event.get("rate_limit_info") if event.get("type") == "rate_limit_event" else None
        found = info.get("unifiedWindows") if isinstance(info, dict) else None
        for key in ("five_hour", "seven_day"):
            item = found.get(key) if isinstance(found, dict) else None
            used, reset = (item.get("utilization"), item.get("resetsAt")) if isinstance(item, dict) else (None, None)
            if _is_number(used) and _is_number(reset) and used >= 0 and reset > now - 60:
                windows[key] = {"used_percentage": min(round(used * 100, 2), 100.0), "resets_at": float(reset)}
    return windows, cost


def ask_model(home: Path, now: float, timeout: float = TIMEOUT_SECONDS) -> Reading:
    """The quota windows that come with the answer to one very small model request. It uses a little of the
    quota, so a version with which it costs more than expected is not asked this way again."""
    exe, work = _workplace(home)
    version, costly = _version_mark(exe), work / COSTLY_FILE
    if costly.exists() and costly.read_text(encoding="utf-8") == version:
        raise ClaudeUsageError(COSTLY)
    env = dict(_environment(), DISABLE_PROMPT_CACHING="1", MAX_THINKING_TOKENS="0")
    output = _answer(_model_command(exe), work, env, timeout)
    if output is None:
        raise ClaudeUsageError(mark("timed out"))
    windows, cost = parse_events(output.decode("utf-8", errors="replace"), now)
    if cost > MAX_REQUEST_USD:
        costly.write_text(version, encoding="utf-8")  # this reading is paid for and good: it is still used
    if not windows:
        raise ClaudeUsageError(mark("unexpected answer"))
    return Reading(windows, now)


def query(home: Path, now: float, timeout: float = TIMEOUT_SECONDS) -> Reading:
    """The usable quota windows. Raises ClaudeUsageError when there is none or their age is unknown."""
    exe, work = _workplace(home)
    version, blocked = _version_mark(exe), work / BLOCKED_FILE
    if blocked.exists() and blocked.read_text(encoding="utf-8") == version:
        raise ClaudeUsageError(MODEL_CALLED)
    # The debug log names local folders: it exists only while Claude runs. One left by a killed run goes first.
    for leftover in work.glob("*.log"):
        with contextlib.suppress(PermissionError, FileNotFoundError):  # still held: a later run removes it
            leftover.unlink()
    handle, log_name = tempfile.mkstemp(suffix=".log", dir=work)
    os.close(handle)
    log_file = Path(log_name)
    try:
        output = _answer(_command(exe, log_file), work, _environment(), timeout)
        log = log_file.read_text(encoding="utf-8", errors="replace")
    finally:
        # Still held by the closing process: the next run removes it before it starts.
        with contextlib.suppress(PermissionError):
            log_file.unlink(missing_ok=True)
    try:
        answer = json.loads(output or b"")
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        answer = {}
    turns = answer.get("num_turns")
    # First of all, whatever else is wrong with the answer: this must not go unnoticed or be repeated.
    if _MODEL_CALL.search(log) or turns or answer.get("total_cost_usd"):
        blocked.write_text(version, encoding="utf-8")
        raise ClaudeUsageError(MODEL_CALLED)
    if output is None:
        raise ClaudeUsageError(mark("timed out"))
    if turns != 0:
        raise ClaudeUsageError(mark("unexpected answer"))
    observed = measured_at(log, now)
    if observed is None:
        until = refused_until(log, now)
        if until is not None:
            raise ClaudeUsageBusy(until)
        raise ClaudeUsageError(SIGNED_OUT if _SIGNED_OUT.search(log) else UNCONFIRMED)
    windows = parse_result(str(answer.get("result") or ""), now)
    if not windows:
        raise ClaudeUsageError(OUTDATED)
    # In use, but until when? Such a window is left out, and the caller reports it as missing.
    usable = {key: w for key, w in windows.items() if w["resets_at"] is not None or w["used_percentage"] == 0}
    if not usable:
        raise ClaudeUsageError(mark("unexpected answer"))
    return Reading(usable, observed)
