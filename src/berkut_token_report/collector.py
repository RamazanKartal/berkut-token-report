"""One collection run: read what changed, store it, rebuild the report.

Guarantees:
- Only one collector runs at a time (OS file lock); a second start exits at once.
- Per provider, events, file cursors and the provider's status commit in one transaction per
  batch of files. A crash rolls the batch back and the next run reads it again; because every
  event has a stable key, reading something twice never changes a total.
- A provider that fails does not stop the others. A file that fails keeps its old cursor.
- Source files are only read. Token counting needs no network; the one step that can reach a provider is
  the quota query (berkut_token_report.quotas), which runs the installed command line tools and can be switched off.
"""

from __future__ import annotations

import contextlib
import json
import logging
import pickle
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import IO, Any

from berkut_token_report import __version__, backups, quotas
from berkut_token_report.config import (
    TASK_MINUTES,
    TOOL_DIRS,
    Paths,
    Settings,
    chosen_tool_dir,
    data_home,
    ensure_home,
    export_tool_dirs,
    load_settings,
    tool_dir,
)
from berkut_token_report.core import deduplication, pricing
from berkut_token_report.core.normalization import opaque
from berkut_token_report.i18n import tr
from berkut_token_report.models import Provider, ScanResult, model_rank
from berkut_token_report.providers.antigravity import AntigravityProvider
from berkut_token_report.providers.claude import ClaudeProvider
from berkut_token_report.providers.codex import CodexProvider
from berkut_token_report.storage import db

log = logging.getLogger("berkut_token_report")
BATCH_FILES = 200
EXIT_OK, EXIT_PARTIAL, EXIT_BUSY, EXIT_PAUSED, EXIT_FAILED = 0, 1, 3, 4, 2


class Busy(RuntimeError):
    pass


@contextmanager
def single_instance(lock_path: Path, wait_seconds: float = 0) -> Iterator[None]:
    """Hold an exclusive OS lock for the whole run. Released by the OS even if we crash.
    With `wait_seconds`, keep trying that long before giving up."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle: IO[bytes] = lock_path.open("a+b")
    deadline = time.monotonic() + wait_seconds
    try:
        while True:
            try:
                _lock(handle)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise Busy(tr("another collector is running")) from exc
                time.sleep(2)
        yield
    finally:
        handle.close()


def _lock(handle: IO[bytes]) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def providers_for(settings: Settings, paths: Paths) -> list[Provider]:
    available: list[Provider] = [
        ClaudeProvider(tool_dir("claude", settings) / "projects"),
        CodexProvider(tool_dir("codex", settings)),
        AntigravityProvider(scratch=paths.home / "tmp"),
    ]
    return [p for p in available if settings.provider_enabled(p.name)]


class SharedLog(RotatingFileHandler):
    """The tray, the scheduled collector and a command each write this file. Windows does not rename a file
    that another process holds open, so the file is open only while a record is written, and a rotation
    that another process blocks at that moment is left to the next record."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        finally:
            self.close()

    def doRollover(self) -> None:  # noqa: N802 (the name logging calls)
        # Held by another process this moment: the record goes into the current file, and the next one tries again.
        with contextlib.suppress(PermissionError):
            super().doRollover()


def setup_logging(paths: Paths) -> None:
    if log.handlers:
        return
    handler = SharedLog(paths.logs / "collector.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8", delay=True)
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    log.addHandler(handler)
    log.setLevel(logging.INFO)


MANUAL_WAIT_SECONDS = 120


def run(
    *, full: bool = False, report: bool = True, backup: bool = True, paths: Paths | None = None,
    providers: list[Provider] | None = None, manual: bool = False, scheduled: bool = False,
) -> int:  # fmt: skip
    """`scheduled`: started by the background task, which steps aside until `collect_minutes` have passed.
    `manual`: the user asked for it now. It waits for a running collector instead of giving up, asks
    the providers without the scheduled interval, and prints what happened to each quota query."""
    paths = paths or Paths.at(data_home())
    ensure_home(paths)
    setup_logging(paths)
    if paths.pause_flag.exists():
        log.info(tr("tracking is paused; run skipped"))
        return EXIT_PAUSED
    try:
        with single_instance(paths.lock, MANUAL_WAIT_SECONDS if manual else 0):
            return run_locked(paths, full, report, providers, backup=backup, manual=manual, scheduled=scheduled)
    except Busy:
        log.info(tr("another collector is running; leaving"))
        return EXIT_BUSY
    except Exception:
        log.exception(tr("the collector stopped with an unexpected error"))
        raise


def _too_soon(conn: sqlite3.Connection, paths: Paths, settings: Settings) -> bool:
    """Whether the pace the user chose leaves this start of the background task out. A run that was not
    complete is repeated at once, and changed settings take effect without waiting."""
    if settings.collect_minutes <= TASK_MINUTES:
        return False
    last = conn.execute("SELECT started, status FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    if last is None or last["status"] != "ok" or paths.settings.stat().st_mtime > last["started"]:
        return False
    # A minute less: the start is stamped a few seconds into a run.
    age = time.time() - float(last["started"])
    return 0 <= age < settings.collect_minutes * 60 - 60


def run_locked(
    paths: Paths, full: bool, report: bool, providers: list[Provider] | None, *, backup: bool = True,
    manual: bool = False, scheduled: bool = False,
) -> int:  # fmt: skip
    """One run; the caller already holds the collector lock."""
    settings = load_settings(paths)
    export_tool_dirs(settings)
    conn = db.connect(paths.db)
    try:
        db.migrate(conn, paths.backups)
        if scheduled and _too_soon(conn, paths, settings):
            return EXIT_OK
        zone = settings.raw.get("timezone") or f"sistem:{datetime.now().astimezone().tzinfo}"
        if db.meta_get(conn, "timezone") != zone:
            with db.transaction(conn):
                moved = db.rebucket(conn, settings.tz)
                db.meta_set(conn, "timezone", zone)
            if moved:
                log.info(tr("time zone %s: %d records moved to their new local days"), zone, moved)
        started = time.time()
        clock = time.perf_counter()
        with db.transaction(conn):
            run_id = conn.execute(
                "INSERT INTO runs(started,mode,status,version) VALUES(?,?,?,?)",
                (started, "full" if full else "incremental", "running", __version__),
            ).lastrowid
        assert run_id is not None
        try:
            return _run_body(conn, paths, settings, full, report, providers, run_id, clock, backup, manual)
        except BaseException as exc:
            # Record the failure on the run itself, so it never stays "running".
            try:
                with db.transaction(conn):
                    conn.execute(
                        "UPDATE runs SET finished=?, status='failed', error=? WHERE id=? AND finished IS NULL",
                        (time.time(), f"{type(exc).__name__}: {exc}"[:500], run_id),
                    )
            except sqlite3.Error:
                log.exception(tr("run %s could not be marked as failed"), run_id)
            raise
    finally:
        conn.close()


# Provider statistics that count a record left out of the archive because it could not be read.
SKIPPED_STATS = ("bad_lines", "oversized_lines", "no_timestamp", "bad_records", "broken_tail")


def _run_body(
    conn: sqlite3.Connection, paths: Paths, settings: Settings, full: bool, report: bool,
    providers: list[Provider] | None, run_id: int, clock: float, backup: bool, manual: bool,
) -> int:  # fmt: skip
    stats: dict[str, dict[str, int]] = {}
    failed: list[str] = []
    unanswered = False
    scratch = paths.home / "tmp"
    if scratch.exists():
        shutil.rmtree(scratch)  # snapshots a killed run may have left behind
    for provider in providers if providers is not None else providers_for(settings, paths):
        try:
            stats[provider.name] = _collect_provider(conn, provider, run_id, full, settings, paths.home)
        except Exception as exc:  # one provider must never stop the others
            if isinstance(exc, sqlite3.DatabaseError) and db.trouble(paths.db):
                raise  # the archive is damaged, not this provider
            log.exception(tr("%s could not be read"), provider.name)
            failed.append(provider.name)
            with db.transaction(conn):
                conn.execute(
                    """INSERT INTO provider_status(provider,last_scan,error) VALUES(?,?,?)
                       ON CONFLICT(provider) DO UPDATE SET last_scan=excluded.last_scan, error=excluded.error""",
                    (provider.name, time.time(), f"{type(exc).__name__}: {exc}"[:500]),
                )
    if report and providers is None:
        outcomes = quotas.refresh(conn, paths, settings, manual=manual)
        if manual:
            quotas.print_outcomes(conn, settings, outcomes)
            # The collection itself may be complete: only the exit code says that nobody answered.
            unanswered = bool(outcomes) and all(
                outcome in (quotas.FAILED, quotas.WAITING) for outcome in outcomes.values()
            )
    with db.transaction(conn):
        stats["post"], price_problem = _post_process(conn, paths)
    degraded = any(s.get("file_errors") or s.get("warnings") for s in stats.values())
    # Records a provider read but could not use (broken or over-long lines, no usable time, damaged
    # blobs) are left out of the archive: the run that meets them says so instead of looking complete.
    skipped = {name: sum(s.get(key, 0) for key in SKIPPED_STATS) for name, s in stats.items()}
    for name, count in skipped.items():
        if count:
            log.warning(
                tr("%s: %d records could not be read and were not archived (details: sources.stats)"), name, count
            )
    if price_problem:
        log.warning(price_problem)
        # For shadow._skipped_only: nothing is wrong with the records of such a run.
        stats["post"]["price_file_only"] = int(not failed)
    complete = not failed and not degraded and not any(skipped.values()) and not price_problem
    status = "ok" if complete else "partial"
    notes = [text for text in (", ".join(failed), price_problem) if text]
    duration_ms = int((time.perf_counter() - clock) * 1000)
    with db.transaction(conn):
        conn.execute(
            "UPDATE runs SET finished=?, status=?, duration_ms=?, stats=?, error=? WHERE id=?",
            (time.time(), status, duration_ms, json.dumps(stats), "; ".join(notes) or None, run_id),
        )
        conn.execute("DELETE FROM runs WHERE id < ?", (run_id - 5000,))
    log.info(tr("run %s [%s]: %s, %d ms, %s"), run_id, paths.home, status, duration_ms, json.dumps(stats))
    if report:
        from berkut_token_report.dashboard import build

        try:
            build.write_report(conn, paths, settings)
        except BaseException as exc:
            # The run row is already closed: record the failure on it, not only in the log.
            _close_run_late(
                conn, run_id, "failed", tr("the dashboard could not be written: {0}: {1}", type(exc).__name__, exc)
            )
            raise
    if backup and backups.due(paths, settings):
        try:
            log.info(tr("daily backup: %s"), backups.daily_backup(paths, settings))
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            log.exception(tr("the daily backup failed"))  # also reported by `doctor` through the backup age
            _close_run_late(conn, run_id, "partial", tr("the daily backup failed: {0}: {1}", type(exc).__name__, exc))
            status = "partial"
    return EXIT_OK if status == "ok" and not unanswered else EXIT_PARTIAL


def _close_run_late(conn: sqlite3.Connection, run_id: int, status: str, error: str) -> None:
    """Change the status of a run whose row was already closed (a step after the scan failed)."""
    with db.transaction(conn):
        conn.execute(
            "UPDATE runs SET status=?, error=COALESCE(error||'; ','')||? WHERE id=?", (status, error[:500], run_id)
        )


def _collect_provider(
    conn: sqlite3.Connection, provider: Provider, run_id: int, full: bool, settings: Settings, home: Path
) -> dict[str, int]:
    totals: Counter[str] = Counter()
    known = {
        row["path"]: row
        for row in conn.execute(
            "SELECT id, path, cursor, missing_since FROM sources WHERE provider=?", (provider.name,)
        )
    }
    if isinstance(provider, AntigravityProvider):
        provider.model_names = {int(k): v for k, v in conn.execute("SELECT enum, name FROM agy_models")}
    # A full run that stopped half way (crash, kill) left some rows relabelled and others not, and the
    # files it did not reach keep current cursors, so incremental runs would never read them again: the
    # next run of this provider is full, whatever it was asked for.
    pending_key = f"full_pending:{provider.name}"
    if not full and db.meta_get(conn, pending_key):
        log.warning(tr("%s: finishing a full read that was cut short"), provider.name)
        full = True
        totals["full_resumed"] = 1
    if full:
        with db.transaction(conn):
            db.meta_set(conn, pending_key, str(run_id))
    found = provider.discover()
    totals["files"] = len(found)
    # A full run re-reads every source, so it also re-derives the labels (db.upsert_events), except where
    # they came from a file that is gone: those it keeps. A file that turns out unreadable or vanishes
    # before it is read leaves the set as soon as that is known.
    relabel_sources: set[int] | None = set() if full else None
    found_paths = {str(p) for p in found}
    # A known file inside a folder that could not be listed is neither found nor gone: it keeps its labels
    # and is not marked missing, or the rules for deleted files would apply to a file that still exists.
    unreadable = provider.unreadable_dirs
    unseen = {
        path
        for path in known
        if path not in found_paths and any(Path(path).is_relative_to(folder) for folder in unreadable)
    }
    gone_sources = {row["id"] for path, row in known.items() if path not in found_paths and path not in unseen}
    vanished: set[str] = set()
    unread: list[float] = []
    pending: list[tuple[Path, ScanResult]] = []
    errors: list[tuple[Path, str]] = []

    def store(batch: list[tuple[Path, ScanResult]], failed: list[tuple[Path, str]]) -> None:
        counted: Counter[str] = Counter()
        with db.transaction(conn):
            _store_batch(
                conn, provider, batch, failed, run_id, settings, counted,
                relabel_sources=relabel_sources, gone_sources=gone_sources,
            )  # fmt: skip
        totals.update(counted)

    def flush() -> None:
        nonlocal pending, errors
        if not pending and not errors:
            return
        try:
            store(pending, errors)
        except Exception:
            # One bad file must not hold back the others: store file by file, and keep the old cursor
            # (and an error) only for the file that still fails.
            log.warning(tr("%s: batch failed, retrying file by file"), provider.name, exc_info=True)
            totals["batch_retries"] += 1
            for item in pending:
                try:
                    store([item], [])
                except Exception as exc:
                    totals["file_errors"] += 1
                    store([], [(item[0], f"{type(exc).__name__}: {exc}"[:300])])
            if errors:
                store([], errors)
        pending, errors = [], []

    # A full scan cannot relabel the first batch before it knows whether a later label-giving file
    # can actually be read. Stage scan results on disk, then replay bounded batches after that decision.
    # The private data home holds the staging file only during full scans. The OS closes and removes
    # it even if the collector dies; full_pending remains in the DB.
    with tempfile.TemporaryFile(dir=home) if full else nullcontext(None) as staged:
        staged_count = 0
        for path in found:
            row = known.get(str(path))
            # A returning file may have exactly its old size and mtime. Its old cursor cannot prove
            # that the event's source pointer still points here, so read it again.
            cursor = (
                json.loads(row["cursor"])
                if row is not None and row["cursor"] and row["missing_since"] is None
                else None
            )
            try:
                result = provider.scan(path, cursor, full)
            except FileNotFoundError:
                vanished.add(str(path))  # removed between discovery and reading: handled as missing below
                if row is not None:
                    gone_sources.add(row["id"])
                continue
            except Exception as exc:  # any failure of one file is that file's error, never the provider's
                log.warning(
                    tr("%s: %s could not be read: %s"), provider.name, opaque("file", str(path)), type(exc).__name__
                )
                errors.append((path, f"{type(exc).__name__}: {exc}"[:300]))
                totals["file_errors"] += 1
                continue
            if result is None:
                totals["files_unchanged"] += 1
                continue
            totals["files_scanned"] += 1
            unread.extend(result.extra.get("unread", []))
            if relabel_sources is not None and row is not None:
                relabel_sources.add(row["id"])
            if full:
                assert staged is not None
                pickle.dump((path, result), staged, protocol=pickle.HIGHEST_PROTOCOL)
                staged_count += 1
            else:
                pending.append((path, result))
                if len(pending) >= BATCH_FILES:
                    flush()
        if full:
            assert staged is not None
            staged.seek(0)
            for _ in range(staged_count):
                pending.append(pickle.load(staged))
                if len(pending) >= BATCH_FILES:
                    flush()
    flush()
    with db.transaction(conn):
        present = found_paths - vanished
        now = time.time()
        for path_text, row in known.items():
            if path_text in unseen:
                continue
            if path_text not in present and row["missing_since"] is None:
                conn.execute("UPDATE sources SET missing_since=? WHERE id=?", (now, row["id"]))
                totals["files_gone"] += 1
            elif path_text in present and row["missing_since"] is not None:
                conn.execute("UPDATE sources SET missing_since=NULL WHERE id=?", (row["id"],))
        if isinstance(provider, CodexProvider):
            totals["records_paired_later"] += deduplication.drop_paired_records(conn)
            totals.update(deduplication.resolve_codex_forks(conn))
        last_event = conn.execute("SELECT MAX(ts) FROM events WHERE provider=?", (provider.name,)).fetchone()[0]
        # A record dated in the future (a wrong clock) must not hide what comes after it.
        counted = conn.execute(
            "SELECT MAX(ts) FROM events WHERE provider=? AND ts<=?", (provider.name, now + 300)
        ).fetchone()[0]
        unread_count = _unread_replies(conn, provider.name, unread, full, counted or 0.0)
        # A run with unreadable files, or a source folder that suddenly looks empty, is degraded:
        # it reports an error and does not count as a successful read of this provider.
        warning = None
        # A source folder that held files before and is now absent or unreadable is an outage, not
        # "no usage": it stays a warning on every run until the folder is back (switch the provider off
        # in settings.json if that is intended). A folder that is readable but empty is normal while
        # another folder of the provider still has files (Codex moves every rollout from sessions/ to
        # archived_sessions/); it is an outage only when the provider finds no file at all.
        lost_roots = [
            root
            for root in provider.source_roots()
            if any(Path(path).is_relative_to(root) for path in known) and (not _readable_dir(root) or not found)
        ]
        if lost_roots:
            warning = tr("source folder missing, empty or unreadable: ") + ", ".join(root.name for root in lost_roots)
        elif unreadable:
            warning = tr(
                "{0} [folder|folders] could not be read; new usage in [it|them] is not counted", len(unreadable)
            )
        elif totals["file_errors"]:
            warning = tr(
                "{0} source [file|files] could not be read; what was read earlier is still in the archive",
                totals["file_errors"],
            )
        elif not found and provider.name in TOOL_DIRS and chosen_tool_dir(provider.name, settings):
            # The folder was named by the user: finding nothing there is a mistake, not a tool without use.
            warning = tr(
                "no records in the folder chosen with {0} or {1}",
                TOOL_DIRS[provider.name][0],
                TOOL_DIRS[provider.name][1],
            )
        elif not found and any(row["missing_since"] is None for row in known.values()):
            warning = tr("the source folder is empty; the history in the archive is kept")
        elif unread_count >= UNREAD_LIMIT:
            warning = tr(
                "at least {0} of the latest replies have no usage that this version can read, so they are not counted; the tool may have changed its record format: install the newest version of this program",
                min(unread_count, UNREAD_KEPT),
            )
        if warning:
            totals["warnings"] += 1
        conn.execute(
            """INSERT INTO provider_status(provider,last_scan,last_ok,last_event_ts,error,stats) VALUES(?,?,?,?,?,?)
               ON CONFLICT(provider) DO UPDATE SET last_scan=excluded.last_scan,
               last_ok=COALESCE(excluded.last_ok, provider_status.last_ok),
               last_event_ts=excluded.last_event_ts, error=excluded.error, stats=excluded.stats""",
            (provider.name, now, None if warning else now, last_event, warning, json.dumps(totals)),
        )
        if full:  # every file was reached (one that failed is that file's error, retried by the next run)
            conn.execute("DELETE FROM meta WHERE key=?", (pending_key,))
    return dict(totals)


def _store_batch(
    conn: sqlite3.Connection, provider: Provider, batch: list[tuple[Path, ScanResult]], errors: list[tuple[Path, str]],
    run_id: int, settings: Settings, totals: Counter[str], *, relabel_sources: set[int] | None = None,
    gone_sources: set[int] | frozenset[int] = frozenset(),
) -> None:  # fmt: skip
    now = time.time()
    events = []
    sessions: list[dict[str, str | None]] = []
    quota: dict[str, Any] | None = None
    limit_hit: float | None = None
    window_hits: dict[str, dict[str, float]] = {}  # Claude: which window refused, until when
    for path, result in batch:
        if isinstance(provider, CodexProvider):
            sessions.extend(result.extra.get("sessions", []))
            deduplication.store_codex_pairs(conn, result.extra.get("paired", []))
            snapshot = result.extra.get("quota")
            if snapshot and (quota is None or snapshot["ts"] > quota["ts"]):
                quota = snapshot
            hit = result.extra.get("quota_limit_hit")
            if hit is not None and (limit_hit is None or hit > limit_hit):
                limit_hit = hit
        for window, found in result.extra.get("quota_limit_hits", {}).items():
            known = window_hits.get(window)
            if known is None or (found["resets_at"], found["ts"]) > (known["resets_at"], known["ts"]):
                window_hits[window] = found
        for enum, name in result.extra.get("agy_models", {}).items():
            conn.execute(
                "INSERT INTO agy_models(enum,name) VALUES(?,?) ON CONFLICT(enum) DO UPDATE SET name=excluded.name",
                (enum, db.clean_text(name)),
            )
        for key, value in result.stats.items():
            totals[key] += value
        file_totals = dict(result.stats)
        if result.stats.get("scan:append") or result.stats.get("scan:stable_tail"):
            # An appended file adds to what earlier scans of the same file counted.
            previous = conn.execute("SELECT stats FROM sources WHERE path=?", (str(path),)).fetchone()
            for key, value in (json.loads(previous[0]) if previous and previous[0] else {}).items():
                # A broken end of file is a state, not a count: this scan has just judged it again.
                if not key.startswith("scan:") and key != "broken_tail":
                    file_totals[key] = file_totals.get(key, 0) + value
        file_stats = json.dumps(file_totals)
        conn.execute(
            """INSERT INTO sources(provider,path,cursor,stats,first_seen,last_scan) VALUES(?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET cursor=excluded.cursor, stats=excluded.stats, last_scan=excluded.last_scan,
               missing_since=NULL, error=NULL""",
            (provider.name, str(path), json.dumps(result.cursor), file_stats, now, now),
        )
        source_id = conn.execute("SELECT id FROM sources WHERE path=?", (str(path),)).fetchone()[0]
        for event in result.events:
            event.source_id = source_id
        events.extend(result.events)
    for path, message in errors:
        conn.execute(
            """INSERT INTO sources(provider,path,first_seen,last_scan,error) VALUES(?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET last_scan=excluded.last_scan, error=excluded.error""",
            (provider.name, str(path), now, now, message),
        )
    stored = db.upsert_events(
        conn, events, run_id, settings.tz, relabel_sources=relabel_sources, gone_sources=gone_sources
    )
    for key, value in stored.items():
        totals[key] += value
    # A generation stored call by call supersedes its whole-generation row, whichever copy of the
    # conversation was read first: the keys live in the cursors of the sources that split it.
    superseded = {key for _path, result in batch for key in result.extra.get("superseded_keys", [])}
    for (cursor_text,) in conn.execute(
        "SELECT cursor FROM sources WHERE provider=? AND cursor LIKE '%superseded_keys%'", (provider.name,)
    ).fetchall():
        superseded.update(json.loads(cursor_text).get("superseded_keys", []))
    for chunk in db.chunks(sorted(superseded)):
        marks = ",".join("?" * len(chunk))
        conn.execute(
            f"""UPDATE events SET excluded='split_generation' WHERE provider=? AND excluded IS NULL
                AND event_key IN ({marks})""",
            (provider.name, *chunk),
        )
    for _path, result in batch:
        # A model name that arrived after its event was stored by an earlier scan.
        # The same rule as inside a scan (codex._Rollout._patch_model): a weaker source never overwrites.
        for key, model, origin in result.extra.get("model_patches", []):
            model = db.clean_text(model) or "unknown"
            row = conn.execute(
                "SELECT id, model, model_source FROM events WHERE provider=? AND event_key=?", (provider.name, key)
            ).fetchone()
            if row is None or (row["model"], row["model_source"]) == (model, origin):
                continue
            if model_rank(origin) >= model_rank(row["model_source"]):
                conn.execute(
                    "UPDATE events SET model=?, model_source=?, price_ver=NULL WHERE id=?", (model, origin, row["id"])
                )
    if sessions:
        deduplication.update_codex_roots(conn, sessions)
    if quota is not None:
        conn.execute(
            "INSERT OR IGNORE INTO quota_snapshots(provider,ts,detail) VALUES(?,?,?)",
            (provider.name, quota["ts"], json.dumps(quota["detail"])),
        )
        conn.execute(
            "DELETE FROM quota_snapshots WHERE provider=? AND id NOT IN (SELECT id FROM quota_snapshots WHERE provider=? ORDER BY ts DESC LIMIT 3000)",
            (provider.name, provider.name),
        )
    if limit_hit is not None:
        # Stored as a marker row, then folded into the reading it belongs to (the same path repairs the
        # marker rows older versions stored as if they were readings).
        conn.execute(
            "INSERT OR IGNORE INTO quota_snapshots(provider,ts,detail) VALUES(?,?,?)",
            (provider.name, limit_hit, json.dumps({"limit_hit": True})),
        )
        quotas.fold_limit_hits(conn, provider.name)
    if window_hits:
        for window, found in window_hits.items():
            conn.execute(
                "INSERT OR IGNORE INTO quota_snapshots(provider,ts,detail) VALUES(?,?,?)",
                (provider.name, found["ts"], json.dumps({"limit_hit": True, "limit_window": window,
                                                         "resets_at": found["resets_at"]})),
            )  # fmt: skip
        quotas.fold_limit_hits(conn, provider.name)
    if isinstance(provider, AntigravityProvider):
        conn.execute(
            """UPDATE events SET model=(SELECT name FROM agy_models WHERE 'agy-enum-'||enum = events.model), model_source='enum_map',
               price_ver=NULL WHERE provider='antigravity' AND model_source='enum'
               AND EXISTS(SELECT 1 FROM agy_models WHERE 'agy-enum-'||enum = events.model)"""
        )


def _post_process(conn: sqlite3.Connection, paths: Paths) -> tuple[dict[str, int], str | None]:
    catalog = pricing.Catalog.load(paths.pricing_override)
    return {"priced": pricing.apply(conn, catalog)}, catalog.problem


# So many replies in a row without readable usage are no accident (an interrupted reply has none either).
UNREAD_LIMIT = 10
UNREAD_KEPT = 100
# A session imported from elsewhere writes thousands of old replies within a second (seen in Codex). Real
# replies take time, so at most one is counted in this many seconds.
UNREAD_SECONDS = 10
UNREAD_DAYS = 14  # older replies say nothing about the format of today


def _unread_replies(conn: sqlite3.Connection, name: str, found: list[float], full: bool, last_event: float) -> int:
    """How many replies newer than the last counted usage had no usage this version can read.

    A tool that renames its usage fields would otherwise look like a tool nobody uses. The times are kept
    between runs, because a run every few minutes sees only a few replies; usage that can be read clears them."""
    key = f"unread:{name}"
    if not full:  # a full run has just read every file again
        found = [*json.loads(db.meta_get(conn, key) or "[]"), *found]
    since = max(last_event, time.time() - UNREAD_DAYS * 86400)
    newer = sorted({int(ts // UNREAD_SECONDS): ts for ts in found if ts > since}.values())
    db.meta_set(conn, key, json.dumps(newer[-UNREAD_KEPT:]))
    return len(newer)


def _readable_dir(path: Path) -> bool:
    """The folder exists and can be listed (a permission error counts as unreadable)."""
    try:
        if not path.is_dir():
            return False
        next(iter(path.iterdir()), None)
    except OSError:
        return False
    return True
