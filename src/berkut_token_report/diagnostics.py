"""`berkut-token-report doctor`: one screen that says whether the system is healthy and why not."""

from __future__ import annotations

import json
import logging
import sqlite3
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

from berkut_token_report import SCHEMA_VERSION, __version__, collector, launchd, quotas, release, scheduler, shadow
from berkut_token_report.config import (
    TOOL_DIRS,
    Paths,
    Settings,
    SettingsError,
    chosen_tool_dir,
    load_settings,
    source_home,
    tool_dir,
)
from berkut_token_report.core import pricing
from berkut_token_report.i18n import tr
from berkut_token_report.problems import explain
from berkut_token_report.storage import db


def _ago(ts: float | None) -> str:
    if not ts:
        return tr("never")
    minutes = (time.time() - ts) / 60
    return tr("{0:.0f} min ago", minutes) if minutes < 120 else tr("{0:.1f} hours ago", minutes / 60)


def _check_archive(paths: Paths, settings: Settings, paused: bool, problems: list[str]) -> None:
    conn = db.connect(paths.db, readonly=True)
    try:
        verdict = conn.execute("PRAGMA integrity_check").fetchone()[0]
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        size = paths.db.stat().st_size / 1e6
        print(tr("Archive      : {0:.1f} MB, schema {1}, integrity: {2}", size, version, verdict))
        if verdict != "ok":
            raise sqlite3.DatabaseError(verdict)  # the caller explains it, with the way back
        last = conn.execute("SELECT status, finished, duration_ms, mode FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        if last:
            print(
                tr(
                    "Last run     : {0} ({1}), {2}, {3} ms",
                    last["status"],
                    last["mode"],
                    _ago(last["finished"]),
                    last["duration_ms"],
                )
            )
            if last["status"] != "ok":
                problems.append(tr("last run was '{0}'", last["status"]))
        unusable: Counter[str] = Counter()
        for provider, stats in conn.execute("SELECT provider, stats FROM sources WHERE stats IS NOT NULL"):
            counts = json.loads(stats)
            unusable[provider] += sum(int(counts.get(key, 0)) for key in collector.SKIPPED_STATS)
        for row in conn.execute("SELECT * FROM provider_status ORDER BY provider"):
            if not settings.provider_enabled(row["provider"]):
                print(tr("  {0:<12} off (settings.json); not read, its history is in the archive", row["provider"]))
                continue
            # A paused tracker reads nothing on purpose: that is not an outage.
            stale = not paused and (
                not row["last_ok"] or time.time() - row["last_ok"] > settings.stale_after_minutes * 60
            )
            mark = tr("WARNING") if stale or row["error"] else tr("complete")
            print(
                tr(
                    "  {0:<12} {1}: last successful read {2}, last use {3}",
                    row["provider"],
                    mark,
                    _ago(row["last_ok"]),
                    datetime.fromtimestamp(row["last_event_ts"]).strftime("%Y-%m-%d %H:%M")
                    if row["last_event_ts"]
                    else "-",
                )
                + (tr(", error: {0}", row["error"]) if row["error"] else "")
            )
            if unusable[row["provider"]]:  # known and final, so not a problem to solve; but not hidden either
                print(
                    tr(
                        "  {0:<12} {1} broken [record|records] could not be read; not in the totals",
                        "",
                        unusable[row["provider"]],
                    )
                )
            if stale:
                problems.append(
                    tr(
                        "{0}: not read successfully for more than {1} minutes",
                        row["provider"],
                        settings.stale_after_minutes,
                    )
                )
            if row["error"]:
                problems.append(f"{row['provider']}: {row['error']}")
                # The archive and the report hold no folder names; here the user has to find the folder.
                for provider in collector.providers_for(settings, paths):
                    if provider.name == row["provider"]:
                        provider.discover()
                        problems.extend(tr("unreadable folder: {0}", folder) for folder in provider.unreadable_dirs)
        bad = conn.execute("SELECT provider, COUNT(*) FROM sources WHERE error IS NOT NULL GROUP BY 1").fetchall()
        for provider, count in bad:
            problems.append(tr("{0}: {1} source [file|files] could not be read", provider, count))
        totals = conn.execute(
            "SELECT confidence, COUNT(*) FROM events WHERE excluded IS NULL GROUP BY 1 ORDER BY 1"
        ).fetchall()
        print(tr("Records      : ") + ", ".join(f"{name}={count:,}" for name, count in totals))
        print(tr("Conflicts    : {0}", conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0]))
        catalog = pricing.Catalog.load(paths.pricing_override)
        stale_prices = conn.execute(
            "SELECT COUNT(*) FROM events WHERE price_ver IS NOT ?", (catalog.version,)
        ).fetchone()[0]
        print(tr("Price catalog: {0} ({1}), records to price again: {2}", catalog.label, catalog.version, stale_prices))
        if catalog.problem:
            problems.append(catalog.problem)
        quota_errors = conn.execute(
            "SELECT substr(key,13), value FROM meta WHERE key LIKE 'quota_error:%' AND value!=''"
        ).fetchall()
        print(
            tr("Quota        : ")
            + (
                ", ".join(tr("{0} could not be read ({1})", p, quotas.reason_text(v)) for p, v in quota_errors)
                or tr("no read errors")
            )
        )
        problems.extend(
            tr("quota of {0} could not be read: {1}{2}", p, quotas.reason_text(v), quotas.missing_cli_hint(v))
            for p, v in quota_errors
        )
    finally:
        conn.close()


def _same_disk(one: Path, other: Path) -> bool:
    if sys.platform == "win32":
        return one.resolve().drive == other.resolve().drive
    # There are no drive letters: each mounted disk has a device number. A folder that does not exist yet
    # will be made on the disk of the nearest one that does.
    devices = [
        next(p for p in (path, *path.parents) if p.exists()).stat().st_dev for path in map(Path.resolve, (one, other))
    ]
    return devices[0] == devices[1]


def run(paths: Paths) -> int:
    problems: list[str] = []
    unchecked: list[str] = []
    print(
        tr(
            "Berkut Token Report {0} (schema {1}), Python {2}, {3}",
            __version__,
            SCHEMA_VERSION,
            sys.version.split()[0],
            sys.platform,
        )
    )
    age = release.age_days()
    if age is not None and age >= release.OLD_AFTER_DAYS:
        print(tr("Version      : {0} days old; look for a newer one: {1}", age, release.PAGE))
    print(tr("Data folder  : {0}", paths.home))
    print(tr("Source root  : {0}", source_home()))
    try:
        settings = load_settings(paths)
    except SettingsError as exc:
        print(tr("Settings     : {0}\n  The checks below used the default settings.", exc))
        problems.append(str(exc))
        settings = Settings()
    for name, (key, variable, _folder) in TOOL_DIRS.items():
        folder = tool_dir(name, settings)
        print(f"{name.capitalize():<13}: {folder}{'' if folder.is_dir() else tr(' (folder missing)')}")
        named = chosen_tool_dir(name)
        if named is not None and named != folder:
            problems.append(
                tr(
                    "{0} says {1}, but {2} in settings.json is {3}; records are read from the latter",
                    variable,
                    named,
                    key,
                    folder,
                )
            )
    paused = paths.pause_flag.exists()
    print(tr("Time zone    : {0}; tracking {1}", settings.tz or tr("system"), tr("PAUSED") if paused else tr("on")))
    try:
        with collector.single_instance(paths.lock):
            print(tr("Lock         : free (no collector is running now)"))
    except collector.Busy:
        print(tr("Lock         : a collector is running now"))
    if not paths.db.exists():
        print(tr("Archive      : NONE"))
        problems.append(tr("there is no archive; to create it:\n{0}", scheduler.command(paths, "collect")))
    else:
        try:
            _check_archive(paths, settings, paused, problems)
        except Exception as exc:  # the checks below are still worth their answers
            text = explain(exc, paths)
            if text is None:
                collector.setup_logging(paths)
                logging.getLogger("berkut_token_report").exception(tr("doctor: the archive check stopped"))
                text = tr("the archive check stopped with an unexpected error ({0}: {1})", type(exc).__name__, exc)
            print(text.partition("\n")[0])
            problems.append(text)
    try:
        problems.extend(quotas.status_line_problems(paths))
    except (OSError, ValueError) as exc:
        problems.append(tr("Claude's statusLine setting could not be checked: {0}", type(exc).__name__))
    note = quotas.unasked_note(settings)
    if note:
        print(tr("Quota query  : {0}", note))
    if sys.platform == "darwin":
        state, found = launchd.check()
        print(tr("Task {0}: {1}", scheduler.LAUNCHD_LABEL, state))
        problems.extend(found)
    elif sys.platform != "win32":
        print(tr("Task         : not checked (the background task can be checked on Windows only)"))
        unchecked.append(tr("background task: not confirmed that tracking continues by itself"))
    if scheduler.unfinished_install(paths):
        if sys.platform == "darwin":
            problems.append(tr("the last install was cut short; {0}", tr(scheduler.INSTALL_HINT_MACOS)))
        else:
            problems.append(tr("the last install was cut short; run it again, {0}", scheduler.INSTALL_HINT))
    for name, state in scheduler.task_states().items():
        print(tr("Task {0}: {1}", name, tr(state)))
        if name == scheduler.TASK_COLLECT and state == scheduler.NOT_INSTALLED:
            problems.append(tr("the background task is not installed; {0}", tr(scheduler.INSTALL_HINT)))
        failure = scheduler.task_failure(state)
        if failure:
            problems.append(tr("task {0}: {1}", name, failure))
        if name == scheduler.TASK_TRAY:
            problem = scheduler.installed_tray_problem(paths, state)
            if problem:
                problems.append(tr("the tray cannot start: {0}", problem))
    backups = sorted(settings.backup_dir(paths).glob("archive-*.db"), key=lambda p: p.stat().st_mtime)
    if backups:
        age_days = (time.time() - backups[-1].stat().st_mtime) / 86400
        print(tr("Last backup  : {0} ({1:.1f} days ago), {2} in total", backups[-1], age_days, len(backups)))
        if age_days > 3:
            problems.append(tr("the last backup is {0:.0f} days old", age_days))
    else:
        print(tr("Last backup  : NONE ({0})", settings.backup_dir(paths)))
        problems.append(tr("the archive has no backup at all; to make one:\n{0}", scheduler.command(paths, "backup")))
    if _same_disk(settings.backup_dir(paths), paths.home):
        print(
            tr(
                "              warning: the backup is on the same disk as the archive; it does not protect against disk loss"
            )
        )
    shadow_files = shadow.result_files(paths)
    if shadow_files:
        for path in reversed(shadow_files):
            try:
                latest = shadow.load_result(path)
            except (OSError, ValueError) as exc:
                print(
                    tr(
                        "Shadow       : {0} [result|results], the latest could not be read ({1})",
                        len(shadow_files),
                        exc,
                    )
                )
                problems.append(tr("the latest shadow result could not be read: {0}", path.name))
                break
            if latest.get("outcome") == "skipped":  # it must not hide the failure of an earlier run
                print(tr("Shadow       : {0} skipped ({1})", latest["date"], latest["reason"]))
                continue
            print(
                tr(
                    "Shadow       : {0} [result|results], latest {1} {2}",
                    len(shadow_files),
                    latest["date"],
                    tr("PASSED") if latest["passed"] else tr("FAILED"),
                )
                + (f" ({latest['reason']})" if "reason" in latest else "")
            )
            if not latest["passed"]:
                problems.append(tr("the last shadow comparison failed"))
            break
    else:
        print(tr("Shadow       : no result yet"))
    print()
    if problems:
        print(tr("PROBLEMS:"))
        for problem in problems:
            print("  - " + problem.replace("\n", "\n    "))
    for item in unchecked:
        print(tr("NOT CHECKED: {0}", item))
    if problems:
        return 1
    print(tr("No problem in what could be checked.") if unchecked else tr("No problems found."))
    return 0
