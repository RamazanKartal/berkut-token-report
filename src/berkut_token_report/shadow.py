"""Shadow check: does the incremental archive equal a fresh full scan of the same records?

Once a day a second archive is built from scratch in a temp folder and compared, event by
event, with the live archive for everything older than a cut-off (so records written while
the check runs do not count as differences).

- An event the full scan found but the live archive lacks, or one whose counters differ, is a
  failure: the incremental path lost or changed something.
- An event only the live archive holds is expected when its source file is gone (that is what
  the archive is for) and is reported separately.

This cannot catch an error both scans share. That is what the hand-computed fixtures in
tests/ are for: seven distinct passing days say that the archive agrees with its own full scan. The report says how many exist and never claims more.

Every run leaves one file: a comparison (passed or not), or an `outcome` of "failed" (it broke off) or
"skipped" (tracking paused, collector busy) with the reason.
"""

from __future__ import annotations

import json
import logging
import shutil
import sys
import tempfile
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from berkut_token_report import backups, collector
from berkut_token_report.config import Paths, atomic_write_text, ensure_home, load_settings
from berkut_token_report.i18n import tr
from berkut_token_report.models import MERGE_MAX_PROVIDERS
from berkut_token_report.storage import db

log = logging.getLogger("berkut_token_report")
CUTOFF_SECONDS = 900
UNFINISHED = ".unfinished"  # a running shadow's file; found at the next start, it is what a killed run left
COUNTERS = "input_tokens,output_tokens,cache_read_tokens,cache_write_5m_tokens,cache_write_1h_tokens,unsplit_tokens"
TOK = COUNTERS.replace(",", "+")


def _peak_memory_mb() -> float | None:
    try:
        import psutil
    except ImportError:
        return None
    info = psutil.Process().memory_info()
    return round(float(getattr(info, "peak_wset", info.rss)) / 1e6, 1)


def run(paths: Paths) -> int:
    """Daily check plus the daily backup. Holds the collector lock throughout, so no scheduled run
    changes the archive between the incremental update and the comparison."""
    ensure_home(paths)
    collector.setup_logging(paths)
    if paths.pause_flag.exists():
        return _skip(paths, tr("tracking is paused"), collector.EXIT_PAUSED)
    try:
        # Waits for a running collector (seconds) instead of skipping the day.
        with collector.single_instance(paths.lock, wait_seconds=600):
            return _run_recorded(paths)
    except collector.Busy:
        return _skip(paths, tr("a collector is running"), collector.EXIT_BUSY)
    except Exception:
        log.exception(tr("shadow stopped with an unexpected error"))  # the scheduled task has no console
        raise


def _outcome(outcome: str, reason: str) -> str:
    """The text of a result without a comparison. `passed` is false, so it can never count as a good day."""
    day = datetime.now().date().isoformat()
    return json.dumps(
        {"date": day, "started": time.time(), "outcome": outcome, "passed": False, "reason": reason[:500]},
        indent=1, ensure_ascii=False,
    )  # fmt: skip


def _skip(paths: Paths, reason: str, code: int) -> int:
    log.info(tr("shadow skipped: %s"), reason)
    print(tr("Shadow skipped: {0}", reason), file=sys.stderr)
    atomic_write_text(new_result_path(paths, datetime.now().date().isoformat()), _outcome("skipped", reason))
    return code


def _run_recorded(paths: Paths) -> int:
    """Run the check so that breaking off at any point leaves a failed result. The caller holds the lock."""
    for left in list(paths.shadow.glob("*" + UNFINISHED)):
        log.error(tr("shadow: the previous run was cut short: %s"), left.stem)
        left.replace(left.with_suffix(".json"))
    target = new_result_path(paths, datetime.now().date().isoformat())
    # Written before the work: a kill or a power cut runs no code, and a full disk may refuse a later file.
    unfinished = target.with_suffix(UNFINISHED)
    atomic_write_text(unfinished, _outcome("failed", tr("the run was cut short (it closed before writing a result)")))
    failure = None
    try:
        code = _run_locked(paths)
        if code not in (collector.EXIT_OK, collector.EXIT_PARTIAL):
            failure = tr("collector code {0}", code)
            log.error(tr("shadow failed: %s"), failure)
    except BaseException as exc:
        failure = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        if failure:  # should this write fail as well, the unfinished file stays and the next run records it
            atomic_write_text(target, _outcome("failed", failure))
        unfinished.unlink()
    return code


def _run_locked(paths: Paths) -> int:
    code = collector.run_locked(paths, False, True, None)
    if code not in (collector.EXIT_OK, collector.EXIT_PARTIAL):
        print(tr("Shadow could not run: collector code {0}", code), file=sys.stderr)
        return code
    settings = load_settings(paths)
    backup_file = backups.daily_backup(paths, settings)
    cutoff = time.time() - CUTOFF_SECONDS
    result: dict[str, Any] = {
        "date": datetime.now().date().isoformat(),
        "started": time.time(),
        "cutoff": cutoff,
        "incremental_exit": code,
        "backup": str(backup_file),
    }
    # The fresh archive (and the conversation snapshots its scan makes) lives in the private data
    # home, not in the shared temp folder, and a copy left by a killed run is removed first.
    work = paths.home / "shadow-tmp"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    with tempfile.TemporaryDirectory(prefix="tara-", dir=work) as folder:
        fresh = Paths.at(Path(folder))
        fresh.home.mkdir(parents=True, exist_ok=True)
        for extra in (paths.settings, paths.pricing_override):
            if extra.exists():
                shutil.copy2(extra, fresh.home / extra.name)
        clock = time.perf_counter()
        full_code = collector.run(full=True, report=False, backup=False, paths=fresh)  # never into the real backups
        result["full_scan_seconds"] = round(time.perf_counter() - clock, 1)
        result["full_scan_exit"] = full_code
        result["full_scan_skipped_records"] = _skipped_only(fresh.db)
        result["peak_memory_mb"] = _peak_memory_mb()
        conn = db.connect(paths.db, readonly=True)
        try:
            # as_uri() percent-encodes '#', '?' and '%', which a data home path may contain.
            conn.execute("ATTACH DATABASE ? AS fresh", (fresh.db.resolve().as_uri() + "?mode=ro",))
            result.update(_compare(conn, cutoff))
        finally:
            conn.close()
    # Pass only when both archives agree in both directions. An event only the archive holds is
    # expected solely when the file it came from no longer exists; so is a session or project label (and
    # nothing else) that differs because the file it came from no longer exists (labels_from_gone_file).
    # A record the collector cannot use (a broken line, a damaged blob) is left out by both scans alike, so
    # it does not fail the comparison; a provider or file that could not be read does. Its count is kept
    # in the result (full_scan_skipped_records), and the run that first met it was already "partial".
    result["incremental_skipped_records"] = _skipped_only(paths.db) if code == collector.EXIT_PARTIAL else 0
    result["passed"] = (
        _clean(code, result["incremental_skipped_records"])
        and _clean(full_code, result["full_scan_skipped_records"])
        and not result["missing_in_archive"]["events"]
        and not result["different"]["events"]
        and not result["only_in_archive_source_present"]["events"]
    )
    if not result["passed"]:
        result["reason"] = _why(result, code, full_code)
    # One file per run: a later run on the same day never hides an earlier failure from the 7-day check.
    target = new_result_path(paths, result["date"])
    atomic_write_text(target, json.dumps(result, indent=1, ensure_ascii=False))
    print(tr("Shadow {0}: {1} -> {2}", result["date"], tr("PASSED") if result["passed"] else tr("FAILED"), target))
    if not result["passed"]:
        print(tr("Reason: {0}", result["reason"]))
    return 0 if result["passed"] else 1


def _why(result: dict[str, Any], code: int, full_code: int) -> str:
    """Why a comparison failed, in words: a difference, or a source that could not be read."""
    parts = [
        tr("{0} [record|records] {1}", result[key]["events"], text)
        for key, text in (
            ("missing_in_archive", tr("missing in the archive")),
            ("different", tr("different")),
            ("only_in_archive_source_present", tr("only in the archive although the file exists")),
        )
        if result[key]["events"]
    ]
    unread = not (
        _clean(code, result["incremental_skipped_records"]) and _clean(full_code, result["full_scan_skipped_records"])
    )
    if unread:
        same = "" if parts else tr("the archive equals the full scan, but ")
        parts.append(tr("{0}at least one source could not be read, so the day was not counted (details: doctor)", same))
    return "; ".join(parts)


def _compare(conn: Any, cutoff: float) -> dict[str, Any]:
    def one(sql: str) -> dict[str, int]:
        row = conn.execute(sql, (cutoff,)).fetchone()
        return {"events": row[0], "tokens": row[1] or 0}

    same_cols = " AND ".join(f"a.{c} IS f.{c}" for c in COUNTERS.split(","))  # IS: NULL never hides a difference
    rest_same = f"""({same_cols} AND a.excluded IS f.excluded AND a.confidence IS f.confidence AND a.model IS f.model
                     AND a.speed IS f.speed AND a.agent IS f.agent AND a.is_subagent IS f.is_subagent
                     AND a.local_day IS f.local_day AND a.cost_usd IS f.cost_usd
                     AND a.thinking_tokens IS f.thinking_tokens AND a.local_hour IS f.local_hour AND a.ts IS f.ts)"""
    labels_same = "(a.project IS f.project AND a.session_key IS f.session_key)"
    # The archive's labels came from a file that no longer exists (Claude deletes old transcripts): the
    # fresh scan only sees the surviving copy, so it cannot give them. Everything else must still agree.
    # Only copies merged across files (MERGE_MAX) take labels from another file; a single-record provider
    # with a label difference is wrong, wherever its first file went.
    max_providers = ",".join(f"'{name}'" for name in MERGE_MAX_PROVIDERS)  # constants, not input
    label_file_gone = f"""(a.provider IN ({max_providers}) AND EXISTS
        (SELECT 1 FROM main.sources s WHERE s.id=a.source_id AND s.missing_since IS NOT NULL))"""
    joined = """FROM fresh.events f JOIN main.events a ON a.provider=f.provider AND a.event_key=f.event_key
                WHERE f.ts<?"""
    tok_f = "SUM(f.input_tokens+f.output_tokens+f.cache_read_tokens+f.cache_write_5m_tokens+f.cache_write_1h_tokens+f.unsplit_tokens)"
    out: dict[str, Any] = {
        "archive": one(f"SELECT COUNT(*), SUM({TOK}) FROM main.events WHERE ts<? AND excluded IS NULL"),
        "full_scan": one(f"SELECT COUNT(*), SUM({TOK}) FROM fresh.events WHERE ts<? AND excluded IS NULL"),
        "missing_in_archive": one(
            f"""SELECT COUNT(*), SUM({TOK}) FROM fresh.events f WHERE f.ts<? AND NOT EXISTS
                (SELECT 1 FROM main.events a WHERE a.provider=f.provider AND a.event_key=f.event_key)"""
        ),
        "different": one(
            f"""SELECT COUNT(*), {tok_f} {joined} AND NOT ({rest_same} AND {labels_same})
                AND NOT ({rest_same} AND {label_file_gone})"""
        ),
        "labels_from_gone_file": one(
            f"SELECT COUNT(*), {tok_f} {joined} AND {rest_same} AND NOT {labels_same} AND {label_file_gone}"
        ),
        "only_in_archive": one(
            f"""SELECT COUNT(*), SUM({TOK}) FROM main.events a WHERE a.ts<? AND a.excluded IS NULL AND NOT EXISTS
                (SELECT 1 FROM fresh.events f WHERE f.provider=a.provider AND f.event_key=a.event_key)"""
        ),
        "only_in_archive_source_present": one(
            f"""SELECT COUNT(*), SUM({TOK}) FROM main.events a JOIN main.sources s ON s.id=a.source_id
                WHERE a.ts<? AND a.excluded IS NULL AND s.missing_since IS NULL AND NOT EXISTS
                (SELECT 1 FROM fresh.events f WHERE f.provider=a.provider AND f.event_key=a.event_key)"""
        ),
    }
    out["by_provider"] = [
        list(row)
        for row in conn.execute(
            f"""SELECT provider, SUM(a), SUM(f) FROM (
                  SELECT provider, {TOK} a, 0 f FROM main.events WHERE ts<?1 AND excluded IS NULL
                  UNION ALL SELECT provider, 0, {TOK} FROM fresh.events WHERE ts<?1 AND excluded IS NULL) GROUP BY 1""",
            (cutoff,),
        )
    ]
    out["sources"] = [
        list(row)
        for row in conn.execute(
            "SELECT provider, COUNT(*), SUM(missing_since IS NOT NULL) FROM main.sources GROUP BY 1"
        )
    ]
    return out


def _skipped_only(db_path: Path) -> int | None:
    """Records skipped by the archive's last run when skipping them was its only problem, else None."""
    conn = db.connect(db_path, readonly=True)
    try:
        row = conn.execute("SELECT error, stats FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    if row is None:
        return None  # no run recorded
    stats = json.loads(row[1] or "{}")
    if row[0] and not stats.get("post", {}).get("price_file_only"):
        return None  # a provider failed
    per_provider = [s for s in stats.values() if isinstance(s, dict)]
    if any(s.get("file_errors") or s.get("warnings") for s in per_provider):
        return None
    return sum(int(s.get(key, 0)) for s in per_provider for key in collector.SKIPPED_STATS)


def _clean(code: int, skipped: int | None) -> bool:
    """A run that read everything it could: OK, or partial only because some records or the
    user's price file were unusable."""
    return code == collector.EXIT_OK or (code == collector.EXIT_PARTIAL and skipped is not None)


def new_result_path(paths: Paths, date: str) -> Path:
    """Where a new run's result goes: `YYYY-MM-DD-HHMMSS.json`, never an existing file (two runs within one
    second get `-2`, `-3` ...), so no run can hide another from the 7-day check."""
    stem = f"{date}-{datetime.now().strftime('%H%M%S')}"
    target, n = paths.shadow / f"{stem}.json", 1
    while target.exists():
        n += 1
        target = paths.shadow / f"{stem}-{n}.json"
    return target


def result_files(paths: Paths) -> list[Path]:
    """Shadow results, oldest first (older versions wrote one `YYYY-MM-DD.json` per day)."""
    return sorted(
        paths.shadow.glob("*.json"), key=lambda path: path.stem if len(path.stem) > 10 else path.stem + "-000000"
    )


def load_result(path: Path) -> dict[str, Any]:
    """One shadow result: a comparison, or an `outcome` without one (see _outcome; files of earlier versions
    have no such field). Raises ValueError for a damaged file, which then counts as a failed run."""
    result = json.loads(path.read_text(encoding="utf-8"))
    if (
        isinstance(result, dict)
        and result.get("outcome") in ("failed", "skipped")
        and isinstance(result.get("date"), str)
        and isinstance(result.get("reason"), str)
        and result.get("passed") is False
    ):
        return result
    if not (
        isinstance(result, dict)
        and isinstance(result.get("date"), str)
        and isinstance(result.get("passed"), bool)
        and isinstance(result.get("full_scan_seconds"), int | float)
        and all(
            isinstance(result.get(part), dict) and isinstance(result[part].get(field), int)
            for part, field in _REQUIRED_COUNTS
        )
    ):
        raise ValueError(tr("{0}: the shadow result does not have the expected form", path.name))
    return result


# What report() prints from every result; a file without one of these is damaged, never a pass.
_REQUIRED_COUNTS = (
    ("archive", "tokens"),
    ("full_scan", "tokens"),
    ("missing_in_archive", "events"),
    ("different", "events"),
    ("only_in_archive", "events"),
)


def report(paths: Paths) -> int:
    files = result_files(paths)
    if not files:
        print(tr("No shadow result yet."))
        return 1
    passed_days: set[str] = set()
    skipped_days: set[str] = set()
    failed = 0
    period_start: str | None = None
    print(
        tr(
            "date         result archive tokens      full scan tokens    missing differ  extra  only in archive  label(deleted file)     full scan s"
        )
    )
    for path in files:
        try:
            r = load_result(path)
        except (OSError, ValueError) as exc:
            failed += 1  # a result that cannot be read is not a pass
            passed_days.clear()
            period_start = None
            print(tr("{0:<12} UNREADABLE: {1}", path.stem, exc))
            continue
        if r.get("outcome") == "skipped":  # says nothing about the archive: neither a pass nor a failure
            skipped_days.add(r["date"])
            print(tr("{0}   SKIPPED: {1}", r["date"], r["reason"]))
            continue
        if r["passed"]:
            if period_start is None:
                period_start = r["date"]
            passed_days.add(r["date"])
        else:
            failed += 1
            passed_days.clear()
            period_start = None
        if "outcome" in r:
            print(tr("{0}   FAILED: {1}", r["date"], r["reason"]))
            continue
        print(
            f"{r['date']}   {tr('PASSED') if r['passed'] else tr('FAILED')}  {r['archive']['tokens']:>18,}  {r['full_scan']['tokens']:>18,}  "
            f"{r['missing_in_archive']['events']:>5}  {r['different']['events']:>6}  "
            f"{r.get('only_in_archive_source_present', {}).get('events', '-'):>5}  {r['only_in_archive']['events']:>14}  "
            f"{r.get('labels_from_gone_file', {}).get('events', '-'):>22}  {r['full_scan_seconds']:>8}"
        )
        if r.get("reason"):
            print(tr("             reason: {0}", r["reason"]))
    done = len(passed_days) >= 7
    print(tr("\nVerification period: {0}.", period_start or tr("waiting for a new successful result")))
    print(tr("Different days passed: {0} / 7, failed or unreadable in the past: {1}.", len(passed_days), failed))
    if period_start:
        gaps = [
            day + (tr(" (skipped)") if day in skipped_days else "")
            for day in _days_until_yesterday(period_start)
            if day not in passed_days
        ]
        listed = ", ".join(gaps[:MAX_LISTED_DAYS]) + (" ..." if len(gaps) > MAX_LISTED_DAYS else "")
        print(tr("Days in the period without a comparison: {0} {1}", len(gaps), listed).rstrip())
    print(
        tr("The seven-day verification is COMPLETE.") if done else tr("The seven-day verification is NOT COMPLETE yet.")
    )
    print(
        tr("This shows that the archive equals its own full scan; it does not mean that it equals the provider's bill.")
    )
    return 0 if done else 1


MAX_LISTED_DAYS = 10


def _days_until_yesterday(start: str) -> list[str]:
    """Every day from `start` on whose run should be over; today's may still come."""
    first = date.fromisoformat(start)
    return [(first + timedelta(days=n)).isoformat() for n in range((datetime.now().date() - first).days)]
