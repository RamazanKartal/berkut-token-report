"""Quota observations stay independent of token accounting and shadow archives."""

import json
import logging
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from importlib import resources
from pathlib import Path
from typing import Any

from berkut_token_report import claude_usage, codex_usage
from berkut_token_report.config import ENV_SOURCE_HOME, Paths, Settings, SettingsError, chosen_tool_dir, load_settings
from berkut_token_report.i18n import mark, tr
from berkut_token_report.storage import db

LOG = logging.getLogger("berkut_token_report")
GROUPS = {"gemini": "antigravity", "3p": "antigravity_3p"}
WINDOWS = {"5h": ("primary", 300), "weekly": ("secondary", 10080)}
# Every 30 minutes unless the user chose a longer pace: Claude's endpoint allows only a few questions an
# hour, shared with open Claude sessions. The collector runs every 5 minutes and stamps the time a few
# seconds into a run, so a limit of exactly 1800 s would skip the run 30 minutes later and make it 35.
INTERVAL = 1740


def pace(settings: Settings) -> int:
    return settings.quota_minutes * 60 - 60


MANUAL_INTERVAL = 60  # "update now" does not wait for INTERVAL; this only stops repeated clicks


def number(value: object, limit: float) -> float | None:
    if type(value) not in (float, int) or not isinstance(value, (int, float)) or not 0 <= value <= limit:
        return None
    return float(value) if math.isfinite(value) else None


def window(used: float, minutes: int, reset: object) -> dict[str, Any]:
    return {"used_percent": round(used, 4), "window_minutes": minutes, "resets_at": number(reset, 253402300799)}


def _has_window(detail: dict[str, Any]) -> bool:
    return isinstance(detail.get("primary"), dict) or isinstance(detail.get("secondary"), dict)


def fold_limit_hits(conn: sqlite3.Connection, provider: str) -> int:
    """Turn "limit reached" marker rows (no windows) into a mark on the reading before them.

    Reaching a limit is normal and the reading itself rarely says 100 (Codex: weekly 99 % and then the
    refusal). The fullest window still open at that moment is the one that ran out; it is marked
    `full`, and the record gets `limit_reached_at`. Marker rows are then removed: they are not readings.
    Returns how many markers were folded; safe to run again."""
    rows = conn.execute(
        "SELECT id, ts, detail FROM quota_snapshots WHERE provider=? ORDER BY ts", (provider,)
    ).fetchall()
    parsed = [(rid, ts, json.loads(detail)) for rid, ts, detail in rows]
    markers = [(rid, ts) for rid, ts, detail in parsed if not _has_window(detail) and not detail.get("limit_window")]
    for rid, ts, detail in parsed:
        # A refusal that names its window and reset time (Claude) is a reading of its own: that window
        # is spent until the reset. The other window is not copied, or an old percentage would carry
        # this newer time and look current.
        key = {"five_hour": "primary", "seven_day": "secondary"}.get(str(detail.get("limit_window")))
        if key is not None:
            reading = {
                key: {"used_percent": 100.0, "window_minutes": WINDOWS["5h" if key == "primary" else "weekly"][1],
                      "resets_at": number(detail.get("resets_at"), 253402300799), "full": True},
                "limit_reached_at": ts,
            }  # fmt: skip
            conn.execute("UPDATE quota_snapshots SET detail=? WHERE id=?", (json.dumps(reading), rid))
        elif "limit_window" in detail:
            conn.execute("DELETE FROM quota_snapshots WHERE id=?", (rid,))  # an unknown window: no reading
    for rid, hit in markers:
        before = conn.execute(
            "SELECT id, detail FROM quota_snapshots WHERE provider=? AND ts<=? AND id!=? ORDER BY ts DESC",
            (provider, hit, rid),
        ).fetchall()
        target = next(((tid, json.loads(d)) for tid, d in before if _has_window(json.loads(d))), None)
        if target is not None:
            tid, detail = target
            open_windows = {
                key: w
                for key in ("primary", "secondary")
                if isinstance(w := detail.get(key), dict)
                and isinstance(w.get("used_percent"), (int, float))
                and not (isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] <= hit)
            }
            if open_windows:
                top = max(w["used_percent"] for w in open_windows.values())
                for w in open_windows.values():
                    if w["used_percent"] == top:
                        w["full"] = True
            detail["limit_reached_at"] = max(hit, detail.get("limit_reached_at") or 0)
            conn.execute("UPDATE quota_snapshots SET detail=? WHERE id=?", (json.dumps(detail), tid))
        conn.execute("DELETE FROM quota_snapshots WHERE id=?", (rid,))
    return len(markers)


def full_until(item: dict[str, Any], now: float) -> float | None:
    """The reset time of a window that has run out and not yet reset; None otherwise. Such a window
    stays valid without new readings (none come while the limit blocks use), so it is never "stale"."""
    reset = item.get("resets_at")
    used = item.get("used_percent")
    if not isinstance(reset, (int, float)) or isinstance(reset, bool) or not math.isfinite(reset) or reset <= now:
        return None
    full = item.get("full") is True or (isinstance(used, (int, float)) and not isinstance(used, bool) and used >= 100)
    return float(reset) if full else None


FRESH_SECONDS = 2700  # Settings.quota_fresh_seconds at the default pace


def is_full(item: dict[str, Any], ts: float, now: float, fresh: float = FRESH_SECONDS) -> bool:
    """Whether to show "full". Without a reset time (AGY can leave it empty) nothing says when a spent
    window ends, so only a fresh reading may claim it."""
    if full_until(item, now) is not None:
        return True
    return (
        number(item.get("resets_at"), 253402300799) is None
        and (item.get("full") is True or (number(item.get("used_percent"), 1e6) or 0) >= 100)
        and -300 <= now - ts <= fresh
    )


# A refusal outranks a later percentage, because providers round and lag (Codex refused at "99 %").
# Within one window use only grows, so these are the signs that the quota really opened again.
REOPENED_BELOW = 95  # no rounding explains five points: a larger plan or added quota
REOPENED_RESET = 600  # a reset time this much later is a new window, not jitter


def _reopened(spent: dict[str, Any], item: dict[str, Any]) -> bool:
    used = number(item.get("used_percent"), 1e6)
    reset = number(item.get("resets_at"), 253402300799)
    return (
        item.get("window_minutes") != spent.get("window_minutes")
        or (used is not None and used < REOPENED_BELOW)
        or (reset is not None and reset > spent["resets_at"] + REOPENED_RESET)
    )


def current_reading(readings: list[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    """The newest reading (given in time order), where a window that ran out stays full until it resets,
    it reopens (`_reopened`), or the provider says use is allowed. Computed from the stored history on every
    report, so the order in which refusals and query results were stored does not matter."""
    spent: dict[str, dict[str, Any]] = {}
    detail: dict[str, Any] = {}
    for ts, stored in readings:
        detail = dict(stored)
        if detail.get("allowed") is True:
            spent.clear()  # about earlier refusals; a later one marks this same reading itself
        for key in ("primary", "secondary"):
            before, item = spent.pop(key, None), detail.get(key)
            if before is not None and before["resets_at"] > ts:
                if not isinstance(item, dict):
                    item = before
                elif not _reopened(before, item):
                    item = {**item, "full": True, "resets_at": item.get("resets_at") or before["resets_at"]}
            if isinstance(item, dict):
                detail[key] = item
                if full_until(item, ts) is not None:
                    spent[key] = item
    return detail


STATUS_SCRIPT = "claude-quota.ps1"


def packaged_status_script() -> bytes:
    return resources.files("berkut_token_report").joinpath(STATUS_SCRIPT).read_bytes()


def claude_status_command(paths: Paths) -> str | None:
    """The statusLine command in Claude Code's settings.json; None when there is none.
    A settings file that cannot be read or parsed raises: the caller reports it."""
    try:
        moved = chosen_tool_dir("claude", load_settings(paths))
    except SettingsError:  # reported by whoever needs the settings themselves
        moved = chosen_tool_dir("claude")
    path = (moved or Path.home() / ".claude") / "settings.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    line = data.get("statusLine") if isinstance(data, dict) else None
    command = line.get("command") if isinstance(line, dict) else None
    return command if isinstance(command, str) else None


def status_script_in_use(paths: Paths, home: Path | None = None) -> bool:
    """Claude Code's status line runs the copy of the wrapper in this data folder, or in `home`."""
    command = claude_status_command(paths)
    target = str((home or paths.home) / STATUS_SCRIPT).replace("\\", "/").lower()
    return command is not None and target in command.replace("\\", "/").lower()


def sync_status_script(paths: Paths) -> str | None:
    """On install: bring the wrapper the status line runs up to this version. The user switches
    the status line on by hand; a folder where it never was is left alone."""
    target = paths.home / STATUS_SCRIPT
    if not target.exists() and not status_script_in_use(paths):
        return None
    data = packaged_status_script()
    if target.exists() and target.read_bytes() == data:
        return None
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(target.name + ".new")
    staged.write_bytes(data)
    os.replace(staged, target)
    return tr("Claude quota script updated: {0}", target)


def status_line_problems(paths: Paths) -> list[str]:
    target = paths.home / STATUS_SCRIPT
    problems = []
    in_use = status_script_in_use(paths)
    if in_use and not target.exists():
        problems.append(
            tr("Claude Code's statusLine calls {0} but the file is missing; the status line does not work", target)
        )
    command = claude_status_command(paths) if in_use else None
    start = re.match(r"""\s*(?:"([^"]+)"|'([^']+)'|(\S+))""", command or "")  # a quoted path may hold spaces
    shell = next(filter(None, start.groups()), "") if start else ""
    # The wrapper runs only if the program the command starts with can be found (pwsh is not on
    # every Windows): otherwise no measurement ever arrives and nothing else reports why.
    if shell and shutil.which(shell) is None:
        problems.append(
            tr("Claude Code's statusLine uses '{0}' but '{1}' was not found; quota cannot be measured", shell, shell)
        )
    if target.exists() and target.read_bytes() != packaged_status_script():
        problems.append(tr("{0} differs from the installed version (`install` updates it)", target))
    return problems


def uninstall_notice(paths: Paths) -> str | None:
    """What `uninstall` must tell the user about the status line. ~/.claude/settings.json is the
    user's file: it is pointed out, never rewritten here."""
    try:
        in_use = status_script_in_use(paths)
    except (OSError, ValueError) as exc:
        return tr(
            "WARNING: ~/.claude/settings.json could not be read ({0}); statusLine was not checked.", type(exc).__name__
        )
    if not in_use:
        return None
    return tr(
        "WARNING: Claude Code's statusLine still calls {0}. Before you delete this folder, restore the statusLine command in ~/.claude/settings.json (example: pwsh -NoProfile -File ~/.claude/statusline.ps1).",
        paths.home / STATUS_SCRIPT,
    )


def _iso_seconds(stamp: object) -> float | None:
    """A bucket's reset time. One bad or zone-less stamp loses only that reset time, not the bucket
    or the other buckets: the percentage is still right, and no reset time means none is shown."""
    if not isinstance(stamp, str) or not stamp:
        return None
    try:
        dt = datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return dt.timestamp() if dt.tzinfo is not None else None


def throttled(checked: str | None, now: float, interval: float = INTERVAL) -> bool:
    """True while the last query is less than `interval` old. A stamp in the future (the clock went
    back) or one that is not a number does not count: otherwise polling would stop silently."""
    try:
        age = now - float(checked or 0)
    except ValueError:
        return False
    return 0 <= age < interval


def parse_agy(data: dict[str, Any], dropped: list[str] | None = None) -> dict[str, dict[str, Any]]:
    """`dropped` collects recognised buckets whose value was unusable, so a partial read is reported
    instead of looking complete. A malformed group or bucket costs only itself."""
    result: dict[str, dict[str, Any]] = {}
    for group in data["command"]["data"]["groups"]:
        for b in (group.get("buckets") or []) if isinstance(group, dict) else []:
            if not isinstance(b, dict) or not isinstance(b.get("id"), str):
                continue
            unit = b.get("window")
            if unit not in WINDOWS:
                continue
            prefix, _, suffix = b["id"].partition("-")
            if prefix not in GROUPS or suffix != unit:
                continue
            left = number(b.get("remaining_fraction"), 1)
            if left is None:
                if dropped is not None:
                    dropped.append(b["id"])
                continue
            reset = _iso_seconds(b.get("reset_time"))
            key, minutes = WINDOWS[unit]
            result.setdefault(GROUPS[prefix], {})[key] = window((1 - left) * 100, minutes, reset)
    if not result:
        raise ValueError("no quota")
    return result


def parse_claude(data: dict[str, Any], dropped: list[str] | None = None) -> dict[str, Any]:
    result = {}
    for field, (key, minutes) in zip(("five_hour", "seven_day"), WINDOWS.values(), strict=True):
        item = data.get(field) or {}
        used = number(item.get("used_percentage"), 100) if isinstance(item, dict) else None
        if used is not None:
            result[key] = window(used, minutes, item.get("resets_at"))
        elif item and dropped is not None:
            dropped.append(field)  # present but unusable: reported, never silently lost
    if not result:
        raise ValueError("no quota")
    return result


def parse_codex(data: dict[str, Any]) -> dict[str, Any]:
    """One reading from `account/rateLimits/read`, in the shape the rollout records give. The account id is
    not copied. `{"limit_hit": True}` when Codex refuses use and names no window (see fold_limit_hits)."""
    by_id = data.get("rateLimitsByLimitId")
    limits = by_id.get("codex") if isinstance(by_id, dict) else None
    if not isinstance(limits, dict):
        limits = data["rateLimits"]
    plan, name, credits = limits.get("planType"), limits.get("limitName"), limits.get("credits")
    detail: dict[str, Any] = {
        "plan_type": plan[:40] if isinstance(plan, str) else None,
        "limit_name": name[:40] if isinstance(name, str) else None,
    }
    if isinstance(credits, dict):
        balance = credits.get("balance")
        detail["credits"] = {
            "has_credits": credits.get("hasCredits") is True,
            "unlimited": credits.get("unlimited") is True,
            "balance": float(balance) if isinstance(balance, str) and balance.replace(".", "", 1).isdecimal() else None,
        }
    allowed = data.get("ordinaryUsageAllowed")
    if isinstance(allowed, bool):
        detail["allowed"] = allowed
    windows = []
    for key in ("primary", "secondary"):
        item = limits.get(key)
        used = number(item.get("usedPercent"), 1e6) if isinstance(item, dict) else None
        if isinstance(item, dict) and used is not None:
            detail[key] = {
                "used_percent": min(used, 100.0),
                "window_minutes": number(item.get("windowDurationMins"), 1e7),
                "resets_at": number(item.get("resetsAt"), 253402300799),
            }
            windows.append(detail[key])
    # Use can also be blocked by workspace credits or a spending cap; then no window has run out.
    spent = allowed is False and limits.get("rateLimitReachedType") in (None, "rate_limit_reached")
    if not windows:
        if spent:
            return {"limit_hit": True}
        raise ValueError("no quota")
    top = max(windows, key=lambda item: float(item["used_percent"]))
    if spent and top["used_percent"] >= REOPENED_BELOW:
        top["full"] = True
    return detail


def agy_executable() -> str:
    """The usual per-user install, else whatever `agy` is on PATH. Never a shell."""
    exe = Path.home() / "AppData/Local/agy/bin/agy.exe"
    if exe.exists():
        return str(exe)
    found = shutil.which("agy")
    if found is None:
        raise FileNotFoundError("agy")
    return found


def query_agy(dropped: list[str] | None = None) -> dict[str, dict[str, Any]]:
    raw = subprocess.run(
        [agy_executable(), "usage", "--json"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=25,
        check=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return parse_agy(json.loads(raw.stdout), dropped)


def _save_reading(conn: sqlite3.Connection, name: str, ts: float, detail: dict[str, Any]) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO quota_snapshots(provider,ts,detail) VALUES(?,?,?)", (name, ts, json.dumps(detail))
    )
    conn.execute(
        "DELETE FROM quota_snapshots WHERE provider=? AND id NOT IN (SELECT id FROM quota_snapshots WHERE provider=? ORDER BY ts DESC LIMIT 3000)",
        (name, name),
    )


def _waiting(until: str | None, now: float) -> bool:
    """The provider asked for no more questions until then. A time no refusal can give (the clock went back)
    does not count."""
    try:
        left = float(until or 0) - now
    except ValueError:
        return False
    return 0 < left <= claude_usage.MAX_WAIT


TIMED_OUT = mark("timed out")
MISSING = mark("missing: ")
NO_CLI = mark("{0} CLI not found")


def _turn(conn: sqlite3.Connection, name: str, checked: str, now: float, interval: float) -> tuple[bool, bool]:
    """Whether to ask now, and whether that is the one extra try the next run makes after a timeout."""
    last = db.meta_get(conn, checked)
    if not throttled(last, now, interval):
        return True, False
    again = db.meta_get(conn, f"{name}_retry") == "1" and not throttled(last, now, MANUAL_INTERVAL)
    return again, again


def _note_timeout(conn: sqlite3.Connection, name: str, timed_out: bool, extra: bool) -> None:
    """Only a first timeout earns the extra try: a slow provider is not asked at every run."""
    db.meta_set(conn, f"{name}_retry", "1" if timed_out and not extra else "")


def _poll(
    conn: sqlite3.Connection, key: str, checked: str, enabled: bool, now: float, interval: float,
    ask: Callable[[], tuple[float, dict[str, Any]]], name: str,
) -> str | None:  # fmt: skip
    """Ask one signed-in CLI and store what it says. Returns the outcome, or None when it is off. A failure
    stores no reading, so the last one keeps its own time."""
    if not enabled:
        if db.meta_get(conn, key):
            with db.transaction(conn):
                db.meta_set(conn, key, "")
        return None
    ask_now, extra = _turn(conn, name, checked, now, interval)
    if not ask_now:
        return SKIPPED
    wait = f"{name}_wait_until"
    if _waiting(db.meta_get(conn, wait), now):
        return WAITING  # the reason stored with the refusal stays
    with db.transaction(conn):
        db.meta_set(conn, checked, str(now))
        db.meta_set(conn, wait, "")
        _note_timeout(conn, name, False, extra)
    try:
        ts, detail = ask()
    except FileNotFoundError:
        # Someone who never used this tool here has nothing to repair.
        used = conn.execute("SELECT 1 FROM sources WHERE provider=? LIMIT 1", (name,)).fetchone()
        reason = NO_CLI.format(name.capitalize()) if used else ""
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        named = isinstance(exc, (claude_usage.ClaudeUsageError, codex_usage.CodexUsageError))
        reason = str(exc) if named else type(exc).__name__
        if isinstance(exc, claude_usage.ClaudeUsageBusy):
            with db.transaction(conn):
                db.meta_set(conn, wait, str(exc.until))
    else:
        with db.transaction(conn):
            _save_reading(conn, name, ts, detail)
            if detail.get("limit_hit"):
                fold_limit_hits(conn, name)
                missing = []
            else:
                missing = [w for w in ("primary", "secondary") if name == "claude" and w not in detail]
            db.meta_set(conn, key, MISSING + ", ".join(missing) if missing else "")
        return ASKED
    if reason:
        LOG.warning(tr("%s automatic quota read failed: %s"), name, reason)
    with db.transaction(conn):
        db.meta_set(conn, key, reason)
        _note_timeout(conn, name, reason == TIMED_OUT, extra)
    return FAILED if reason else None


def _claude_by_model(
    conn: sqlite3.Connection, paths: Paths, settings: Settings, now: float, manual: bool
) -> str | None:
    """While Claude's usage endpoint refuses questions: read the quota with one small model request. Returns
    None when the refusal stands. A request can open a new 5-hour window and spends quota, so none is sent
    after a limit was reached, nor unasked when Claude was not used here since the last reading."""
    stored = conn.execute("SELECT ts, detail FROM quota_snapshots WHERE provider='claude' ORDER BY ts").fetchall()
    last = float(stored[-1][0]) if stored else 0.0
    latest = current_reading([(ts, json.loads(detail)) for ts, detail in stored[-400:]])
    if any(isinstance(w := latest.get(key), dict) and full_until(w, now) for key in ("primary", "secondary")):
        return None
    key, checked = "quota_error:claude_auto", "claude_model_checked"
    used = conn.execute("SELECT 1 FROM events WHERE provider='claude' AND ts>? LIMIT 1", (last,)).fetchone()
    due = not throttled(db.meta_get(conn, checked), now, MANUAL_INTERVAL if manual else pace(settings))
    if not due or not (used or manual):
        if 0 <= now - last <= settings.quota_fresh_seconds:
            with db.transaction(conn):
                db.meta_set(conn, key, "")  # the fallback keeps the reading fresh: nothing to report
        return SKIPPED if manual and not due else None
    with db.transaction(conn):
        db.meta_set(conn, checked, str(now))
    try:
        reading = claude_usage.ask_model(paths.home, now)
        detail = parse_claude(reading.windows)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError) as exc:
        # The refusal stays the reason shown; the last reading keeps its own time.
        reason = str(exc) if isinstance(exc, claude_usage.ClaudeUsageError) else type(exc).__name__
        LOG.warning(tr("claude fallback quota read failed: %s"), reason)
        return None
    missing = [w for w in ("primary", "secondary") if w not in detail]
    with db.transaction(conn):
        _save_reading(conn, "claude", reading.ts, detail)
        db.meta_set(conn, key, MISSING + ", ".join(missing) if missing else "")
    return ASKED


ASKED, SKIPPED, FAILED, WAITING = mark("asked"), mark("skipped"), mark("error"), mark("waiting")


def unasked() -> str:
    """Why Claude and Codex are never asked here, whatever the settings say; empty when they are."""
    if sys.platform not in ("win32", "darwin"):
        return "platform"
    # An archive redirected to someone else's transcripts must not query the current user's account.
    return "kaynak" if os.environ.get(ENV_SOURCE_HOME) else ""


UNASKED_TEXT = {
    "platform": mark("Claude and Codex quota is not asked on this computer (supported on Windows and macOS only)"),
    "kaynak": mark("Claude and Codex quota is not asked ({0} is set)"),
}


def missing_cli_hint(reason: str) -> str:
    """How to end the report of a tool that is not installed here any more (or only as an editor extension)."""
    name = reason.partition(" ")[0].lower()
    if reason != NO_CLI.format(name.capitalize()):
        return ""
    name = "agy" if name == "antigravity" else name  # the setting has the name of the command
    return tr('; if you do not want this quota, set "{0}_quota_command": false in settings.json', name)


def unasked_note(settings: Settings) -> str:
    wanted = any(
        settings.provider_enabled(name) and settings.raw.get(f"{name}_quota_command") is True
        for name in ("claude", "codex")
    )
    text = UNASKED_TEXT.get(unasked(), "") if wanted else ""
    return tr(text, ENV_SOURCE_HOME) if text else ""


_REASONS = {
    "CalledProcessError": mark("the command failed"),
    "TimeoutExpired": mark("timed out"),
    "TimeoutError": mark("timed out"),
}


def reason_text(stored: str) -> str:
    """A `quota_error:*` value for the user. The archive keeps the English text, or the name of an error."""
    if stored.startswith(MISSING):
        return tr(MISSING) + stored.removeprefix(MISSING)
    busy = re.fullmatch(re.escape(claude_usage.BUSY).replace(r"\{0\}", r"(\d\d:\d\d)"), stored)
    if busy:
        return tr(claude_usage.BUSY, busy[1])
    name = stored.removesuffix(NO_CLI.removeprefix("{0}"))
    return tr(NO_CLI, name) if name != stored else tr(_REASONS.get(stored, stored))


def print_outcomes(conn: sqlite3.Connection, settings: Settings, outcomes: dict[str, str]) -> None:
    """The result of `collect --now`. The tray reads the lines with an outcome (tray.update_now)."""
    for name, outcome in outcomes.items():
        print(tr("quota {0}: {1}", name, tr(outcome)))
    for key, value in conn.execute("SELECT key, value FROM meta WHERE key LIKE 'quota_error:%' AND value!=''"):
        name = key.removeprefix("quota_error:").removesuffix("_auto")
        print(tr("  reason, {0}: {1}{2}", name, reason_text(value), missing_cli_hint(value)))
    note = unasked_note(settings)
    if note:
        print(tr("  note: {0}", note))
    elif not outcomes:
        print(tr("  note: no provider was asked for quota (queries are off or the command line tool is missing)"))


def refresh(conn: sqlite3.Connection, paths: Paths, settings: Settings, *, manual: bool = False) -> dict[str, str]:
    """Ask the providers whose quota command is on. Returns what happened to each of them."""
    now = time.time()
    interval = MANUAL_INTERVAL if manual else pace(settings)
    outcomes: dict[str, str] = {}
    # Repairs marker rows stored by earlier versions as if they were readings (cheap, idempotent).
    with db.transaction(conn):
        for name in ("codex", "claude"):
            fold_limit_hits(conn, name)
    for provider in ("claude", "antigravity"):
        ts = now
        dropped: list[str] = []
        key = "quota_error:" + provider
        extra = False
        off = not settings.provider_enabled(provider) or (
            provider == "antigravity" and settings.raw.get("agy_quota_command") is not True
        )
        source = paths.home / "claude-quota.json"
        if off or (provider == "claude" and not source.exists()):
            # Nothing is read, so an old error no longer describes anything: clear it.
            if db.meta_get(conn, key):
                with db.transaction(conn):
                    db.meta_set(conn, key, "")
            continue
        try:
            if provider == "claude":
                data = json.loads(source.read_text(encoding="utf-8-sig"))
                observed = number(data["ts"], now + 60)
                if observed is None:
                    raise ValueError("invalid timestamp")
                ts = observed
                records = {"claude": parse_claude(data, dropped)}
            else:
                ask_now, extra = _turn(conn, "agy", "agy_checked", now, interval)
                if not ask_now:
                    outcomes[provider] = SKIPPED
                    continue
                with db.transaction(conn):
                    db.meta_set(conn, "agy_checked", str(now))
                    _note_timeout(conn, "agy", False, extra)
                records = query_agy(dropped)
                ts = time.time()
            with db.transaction(conn):
                for name, detail in records.items():
                    _save_reading(conn, name, ts, detail)
                if provider == "antigravity":
                    outcomes[provider] = ASKED
                # What was usable is saved; a window that was present but unusable stays visible.
                db.meta_set(conn, key, MISSING + ", ".join(dropped) if dropped else "")
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
            OSError,
            subprocess.SubprocessError,
        ) as exc:
            # Do not include CLI output or account details in the report/log.
            LOG.warning(tr("%s quota read failed: %s"), provider, type(exc).__name__)
            if provider == "antigravity":
                outcomes[provider] = FAILED
            with db.transaction(conn):
                # Only `agy` can be missing here: the Claude file was found above.
                no_cli = provider == "antigravity" and isinstance(exc, FileNotFoundError)
                db.meta_set(conn, key, NO_CLI.format("Antigravity") if no_cli else type(exc).__name__)
                if provider == "antigravity":
                    _note_timeout(conn, "agy", isinstance(exc, subprocess.TimeoutExpired), extra)

    def ask_claude() -> tuple[float, dict[str, Any]]:
        reading = claude_usage.query(paths.home, now)
        return reading.ts, parse_claude(reading.windows)

    def ask_codex() -> tuple[float, dict[str, Any]]:
        detail = parse_codex(codex_usage.query(paths.home))
        return time.time(), detail

    own = not unasked()
    for name, key, ask in (
        ("claude", "quota_error:claude_auto", ask_claude),
        ("codex", "quota_error:codex", ask_codex),
    ):
        enabled = own and settings.provider_enabled(name) and settings.raw.get(f"{name}_quota_command") is True
        outcome = _poll(conn, key, f"{name}_checked", enabled, now, interval, ask, name)
        if (
            name == "claude"
            and outcome in (WAITING, FAILED)
            and settings.raw.get("claude_quota_model_fallback") is True
            and _waiting(db.meta_get(conn, "claude_wait_until"), now)
        ):
            outcome = _claude_by_model(conn, paths, settings, now, manual) or outcome
        if outcome:
            outcomes[name] = outcome
    return outcomes
