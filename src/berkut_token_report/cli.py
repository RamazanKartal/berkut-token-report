"""Command line entry point: python -m berkut_token_report <komut>."""

from __future__ import annotations

import argparse
import codecs
import io
import json
import logging
import os
import re
import sys
import threading
import time
import webbrowser
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

from berkut_token_report import collector, options, problems, scheduler
from berkut_token_report.config import (
    ENV_HOME,
    PROVIDER_NAMES,
    Paths,
    SettingsError,
    data_home,
    ensure_home,
    load_settings,
)
from berkut_token_report.i18n import tr
from berkut_token_report.storage import db


def _paths() -> Paths:
    paths = Paths.at(data_home())
    ensure_home(paths)
    return paths


# The Turkish letters that western code pages lack.
_PLAIN = {0x11E: "G", 0x11F: "g", 0x130: "I", 0x131: "i", 0x15E: "S", 0x15F: "s"}


def _plain_letters(error: UnicodeError) -> tuple[str, int]:
    if not isinstance(error, UnicodeEncodeError):
        raise error
    text, at = error.object, error.start
    line = text[text.rfind("\n", 0, at) + 1 : at]
    # A path keeps the code of the letter: "Kisi" instead of "Kişi" would name another folder.
    plain = None if re.search(r"[\\/]", line) else _PLAIN.get(ord(text[at]))
    return plain or text[at].encode("ascii", "backslashreplace").decode(), at + 1


def _safe_output() -> None:
    """Redirected output uses the ANSI code page: a letter it lacks must not fail finished work."""
    codecs.register_error("berkut_token_report", _plain_letters)
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(errors="berkut_token_report")


FIRST_SIGN_SECONDS, NEXT_SIGN_SECONDS = 2.0, 10.0


@contextmanager
def _signs_of_life() -> Iterator[None]:
    """Say every few seconds that a long read is still running; a short one prints nothing."""
    done, started = threading.Event(), time.monotonic()

    def work() -> None:
        wait = FIRST_SIGN_SECONDS
        while not done.wait(wait):
            print(
                tr("Reading records, {0:.0f} s (the first read can take minutes)", time.monotonic() - started),
                flush=True,
            )
            wait = NEXT_SIGN_SECONDS

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join()


def cmd_collect(args: argparse.Namespace) -> int:
    def run() -> int:
        return collector.run(full=args.full, report=not args.no_report, manual=args.now, scheduled=args.scheduled)

    if sys.stdout is None:  # the scheduled task (pythonw): nobody reads it, the log has the details
        return run()
    with _signs_of_life():
        code = run()
    paths = Paths.at(data_home())
    if code == collector.EXIT_PAUSED:
        resume = scheduler.command(paths, "pause", "--off")
        print(tr("Tracking is paused; nothing was read. To resume:\n  {0}", resume), file=sys.stderr)
    elif code == collector.EXIT_BUSY:
        print(tr("Another collector is running; this request was not carried out. Try again shortly."), file=sys.stderr)
    else:
        _print_result(paths, code, report=not args.no_report)
    return code


def _print_result(paths: Paths, code: int, *, report: bool) -> None:
    conn = db.connect(paths.db, readonly=True)
    try:
        last = conn.execute("SELECT status, duration_ms, stats, error FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        errors = conn.execute("SELECT provider, error FROM provider_status WHERE error IS NOT NULL").fetchall()
    finally:
        conn.close()
    stats: dict[str, dict[str, int]] = json.loads(last["stats"] or "{}")
    # runs.error: the providers that failed ("claude, codex"), then what went wrong after the scan.
    parts = [part for part in (last["error"] or "").split("; ") if part]
    failed = {name for part in parts for name in part.split(", ") if name in PROVIDER_NAMES}
    # An old error of a provider that is switched off now is not part of this run.
    warnings = [f"{name}: {error}" for name, error in errors if name in stats or name in failed]
    for name, counts in stats.items():
        skipped = sum(counts.get(key, 0) for key in collector.SKIPPED_STATS)
        if skipped:
            warnings.append(
                tr("{0}: {1} [record|records] could not be read and [was|were] not archived", name, skipped)
            )
    warnings += [part for part in parts if not set(part.split(", ")) <= set(PROVIDER_NAMES)]
    if code == collector.EXIT_PARTIAL and last["status"] == "ok":
        warnings.append(tr("none of the quota queries was answered (exit code {0})", code))
    print(
        tr(
            "Result      : {0}, {1:.1f} s",
            tr("complete") if last["status"] == "ok" else tr("partial"),
            last["duration_ms"] / 1000,
        )
    )
    print(
        tr(
            "New records : {0} (including copies that are not counted)",
            sum(counts.get("inserted", 0) for counts in stats.values()),
        )
    )
    for warning in warnings:
        print(tr("Warning     : {0}", warning))
    if report:
        print(tr("Dashboard   : {0}", paths.report_html))


def cmd_open(args: argparse.Namespace) -> int:
    """Open the last good report at once; refresh in the background if a collector is not already running."""
    paths = _paths()
    if not paths.report_html.exists() or args.refresh:
        code = collector.run()
        if code not in (collector.EXIT_OK, collector.EXIT_PARTIAL, collector.EXIT_BUSY, collector.EXIT_PAUSED):
            return code
        if code == collector.EXIT_PAUSED and paths.db.exists():  # the archive of an earlier version, copied here
            cmd_report(args)
    if not paths.report_html.exists():
        print(tr("There is no dashboard yet."), file=sys.stderr)
        return 1
    if not webbrowser.open(paths.report_html.resolve().as_uri()):
        print(tr("The browser could not be opened; file: {0}", paths.report_html), file=sys.stderr)
        return 1
    return 0


# A command the user typed waits briefly for a running collector (a run takes about a second).
USER_WAIT_SECONDS = 120


def cmd_report(_args: argparse.Namespace) -> int:
    from berkut_token_report.dashboard import build

    paths = _paths()
    with collector.single_instance(paths.lock, USER_WAIT_SECONDS):  # one writer of the report files at a time
        conn = db.connect(paths.db)
        try:
            db.migrate(conn, paths.backups)
            build.write_report(conn, paths, load_settings(paths))
        finally:
            conn.close()
    print(paths.report_html)
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    paths = _paths()
    if not paths.status.exists():
        print(tr("No run yet."))
        return 1
    print(json.dumps(json.loads(paths.status.read_text(encoding="utf-8")), indent=2, ensure_ascii=False))
    # The summary is from the last good run; say so when nothing can be collected any more.
    load_settings(paths)
    trouble = problems.archive_trouble(paths)
    if trouble:
        print(tr("This summary is from the last good run.\n{0}", trouble), file=sys.stderr)
        return collector.EXIT_FAILED
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    paths = _paths()
    folder = load_settings(paths).backup_dir(paths)
    target = Path(args.to) if args.to else folder / f"archive-manual-{time.strftime('%Y%m%d-%H%M%S')}.db"
    if not paths.db.exists():
        print(tr("No archive, so there is nothing to back up: {0}", paths.db), file=sys.stderr)
        return 1
    conn = db.connect(paths.db, readonly=True)
    try:
        print(db.backup(conn, target))
    finally:
        conn.close()
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    paths = _paths()
    with collector.single_instance(paths.lock, USER_WAIT_SECONDS):
        db.restore(Path(args.file), paths.db)
        # The dashboard cache is keyed on the archive's change counter, which a restored file can repeat.
        (paths.home / "report-cache.json").unlink(missing_ok=True)
    print(tr("Restored: {0}", paths.db))
    return 0


def cmd_pause(args: argparse.Namespace) -> int:
    paths = _paths()
    if args.off:
        paths.pause_flag.unlink(missing_ok=True)
        print(tr("Tracking is on."))
    else:
        paths.pause_flag.write_text("paused\n", encoding="utf-8")
        print(tr("Tracking is paused."))
    return 0


def cmd_settings(args: argparse.Namespace) -> int:
    paths = _paths()
    if args.key is None:
        settings = load_settings(paths)
        for option in options.OPTIONS:
            now = options.shown(option, options.current(settings, option))
            print(tr("{0:<28} {1:<12} (choices: {2})", option.key, now, options.choices(option)))
        print(tr("To change one:\n  {0}", scheduler.command(paths, "settings", "collect_minutes", "10")))
        print(tr("Other settings: {0}", paths.settings))
        return 0
    chosen = next((o for o in options.OPTIONS if o.key == args.key), None)
    if chosen is None:
        print(
            tr("No such setting: {0}\nSettings: {1}", args.key, ", ".join(o.key for o in options.OPTIONS)),
            file=sys.stderr,
        )
        return 2
    if args.value is None:
        print(options.shown(chosen, options.current(load_settings(paths), chosen)))
        return 0
    value = options.parse(chosen, args.value)
    if value is None:
        print(
            tr("Invalid value: {0}. Choices for {1}: {2}", args.value, chosen.key, options.choices(chosen)),
            file=sys.stderr,
        )
        return 2
    options.change(paths, chosen, value)
    print(
        tr(
            "{0}: {1}. Takes effect with the next collection (within 5 minutes).",
            chosen.key,
            options.shown(chosen, value),
        )
    )
    return 0


def cmd_doctor(_args: argparse.Namespace) -> int:
    from berkut_token_report import diagnostics

    return diagnostics.run(_paths())


def cmd_install(args: argparse.Namespace) -> int:
    return scheduler.install(_paths(), tray=args.tray, shortcut=not args.no_shortcut)


def cmd_uninstall(_args: argparse.Namespace) -> int:
    return scheduler.uninstall()


def cmd_tray(args: argparse.Namespace) -> int:
    from berkut_token_report import tray

    return tray.check() if args.check else tray.run(_paths())


def cmd_shadow(args: argparse.Namespace) -> int:
    from berkut_token_report import shadow

    return shadow.report(_paths()) if args.report else shadow.run(_paths())


def _use_language(argv: list[str] | None) -> None:
    """The help and the first messages come before the command reads the settings."""
    early = argparse.ArgumentParser(add_help=False)
    early.add_argument("--home")
    with suppress(SettingsError, OSError, argparse.ArgumentError, SystemExit):  # reported by the command itself
        load_settings(Paths.at(Path(early.parse_known_args(argv)[0].home or data_home())))


def main(argv: list[str] | None = None) -> int:
    _use_language(argv)
    _safe_output()  # before parsing: --help prints as well
    parser = argparse.ArgumentParser(prog="berkut-token-report", description="Berkut Token Report")
    parser.add_argument(
        "--home", help=tr("data folder (instead of BERKUT_TOKEN_REPORT_HOME; the scheduled tasks pass this)")
    )
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("collect", help=tr("process changed records and refresh the dashboard"))
    p.add_argument("--full", action="store_true", help=tr("read every source again from the start"))
    p.add_argument("--no-report", action="store_true")
    p.add_argument(
        "--now", action="store_true", help=tr("ask the providers for quota now, without waiting for the query interval")
    )
    p.add_argument("--scheduled", action="store_true", help=argparse.SUPPRESS)  # the background task
    p.set_defaults(func=cmd_collect)
    p = sub.add_parser("open", help=tr("open the dashboard in the browser"))
    p.add_argument("--refresh", action="store_true", help=tr("update first"))
    p.set_defaults(func=cmd_open)
    sub.add_parser("report", help=tr("rebuild the dashboard from the archive")).set_defaults(func=cmd_report)
    sub.add_parser("status", help=tr("summary of the last state")).set_defaults(func=cmd_status)
    p = sub.add_parser("backup", help=tr("make a verified backup of the archive"))
    p.add_argument("--to")
    p.set_defaults(func=cmd_backup)
    p = sub.add_parser("restore", help=tr("restore the archive from a backup"))
    p.add_argument("file")
    p.set_defaults(func=cmd_restore)
    p = sub.add_parser("pause", help=tr("pause / resume tracking"))
    p.add_argument("--off", action="store_true")
    p.set_defaults(func=cmd_pause)
    p = sub.add_parser("settings", help=tr("show or change the common settings"))
    p.add_argument("key", nargs="?", help=tr("name of the setting, for example collect_minutes"))
    p.add_argument("value", nargs="?", help=tr("new value"))
    p.set_defaults(func=cmd_settings)
    sub.add_parser("doctor", help=tr("run the diagnostics")).set_defaults(func=cmd_doctor)
    p = sub.add_parser("install", help=tr("install the background task and the shortcut"))
    p.add_argument("--tray", action="store_true", help=tr("also start the system tray app at logon"))
    p.add_argument("--no-shortcut", action="store_true")
    p.set_defaults(func=cmd_install)
    sub.add_parser(
        "uninstall", help=tr("remove the background tasks and the shortcut (the archive is not touched)")
    ).set_defaults(func=cmd_uninstall)
    p = sub.add_parser("tray", help=tr("run the system tray app"))
    p.add_argument(
        "--check", action="store_true", help=tr("test whether the required packages load, without showing the icon")
    )
    p.set_defaults(func=cmd_tray)
    p = sub.add_parser("shadow", help=tr("compare the incremental archive with a full scan of the same records"))
    p.add_argument("--report", action="store_true", help=tr("summarise the daily results so far"))
    p.set_defaults(func=cmd_shadow)
    args = parser.parse_args(argv)
    if args.home:
        os.environ[ENV_HOME] = args.home  # read by config.data_home() in every command
    try:
        return int(args.func(args))
    except collector.Busy:
        print(tr("Another collector is running; try again shortly."), file=sys.stderr)
        return collector.EXIT_BUSY
    except Exception as exc:
        paths = Paths.at(data_home())
        text = problems.explain(exc, paths)
        if text is None:
            raise
        collector.setup_logging(paths)
        # The collector and the shadow check have logged the traceback already.
        logged = args.command in ("collect", "shadow")
        logging.getLogger("berkut_token_report").error("%s", text, exc_info=None if logged else exc)
        print(tr("{0}\n  Details: {1}", text, paths.logs / "collector.log"), file=sys.stderr)
        return collector.EXIT_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
