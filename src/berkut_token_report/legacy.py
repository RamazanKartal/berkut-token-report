"""Takes over an installation of 1.0.0b1 or 1.0.0b2, whose folder, tasks and files had Turkish names.

`install` copies the archive, the settings and the other files of the user into the new data folder, and removes
the old tasks once the new ones are active. The old folder stays: only its launcher is changed, so a command
written down earlier reaches the new program. Until everything is active the old installation keeps working,
and a copy that was cut off is made again.

Another program of the same family uses the same old folder and task names. It is told apart by the name of
the installed package, and never touched.
"""

from __future__ import annotations

import json
import os
import plistlib
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from xml.parsers.expat import ExpatError
from xml.sax.saxutils import unescape

from berkut_token_report import claude_usage, collector, scheduler
from berkut_token_report.config import DEFAULT_SETTINGS, Paths, atomic_write_text
from berkut_token_report.i18n import tr
from berkut_token_report.storage import db

HOME = ".token-raporu"
ENV_HOME = "TOKEN_RAPORU_HOME"
ARCHIVE = "arsiv.db"
READY = "TAMAM"
TASKS = ("TokenRaporuV2-Toplayici", "TokenRaporuV2-Shadow", "TokenRaporuV2-Tray")
LAUNCHD_LABEL = "com.tokenraporu.collector"
LAUNCHERS = ("tokenraporu.cmd", "tokenraporu")  # Windows, macOS
PACKAGE = "berkut_token_report-1.0.0b*.dist-info"
PENDING = "move.pending"  # in the new folder while its archive is a copy that is not in use yet
DONE = "moved-from.txt"  # the copy is in use; what follows is only the removal of the old tasks


def find() -> Path | None:
    """The data folder of an installed 1.0.0b1 or 1.0.0b2, or None. Its own background task knows best: the
    folder can have been chosen with `--home`, or with a variable that only one window had."""
    override = os.environ.get(ENV_HOME)
    homes = [*_task_homes(), *([Path(override)] if override else []), Path.home() / HOME]
    old = next((home for home in homes if _is_ours(home)), None)
    if old is None:
        for home in homes:  # its program copies were deleted by hand, so nothing tells whose archive it is
            if (home / ARCHIVE).exists() and not any(home.glob(f"runtime-*/{READY}")):
                print(
                    tr(
                        "WARNING: {0} holds an archive, but no installed program. Nothing was taken over from it. Do not delete it if you need its history.",
                        home,
                    ),
                    file=sys.stderr,
                )
                break
    return old


def _is_ours(home: Path) -> bool:
    """Every complete program copy in it is 1.0.0b1 or 1.0.0b2: a folder shared with another program stays as it is."""
    ready = [marker.parent for marker in home.glob(f"runtime-*/{READY}")]
    packages = (f"Lib/site-packages/{PACKAGE}", f"lib/python*/site-packages/{PACKAGE}")
    return bool(ready) and all(any(any(one.glob(pattern)) for pattern in packages) for one in ready)


def _task_homes(names: tuple[str, ...] = TASKS, label: str = LAUNCHD_LABEL) -> list[Path]:
    if sys.platform == "darwin":
        home = _job_home(label)
        return [home] if home else []
    homes = (_task_home(xml) for xml in scheduler._task_snapshot(names).values())
    return list(dict.fromkeys(home for home in homes if home))


def _task_home(xml: str) -> Path | None:
    """The data folder on the command line of a task. `quote_arg` doubles the backslashes at its end."""
    found = re.search(r'--home "([^"]+)"', unescape(xml, {"&quot;": '"'}))
    return Path(found.group(1)) if found else None


def _job_home(label: str = LAUNCHD_LABEL) -> Path | None:
    from berkut_token_report import launchd

    plist = launchd.plist_path(label)
    if not plist.exists():
        return None
    try:
        arguments = plistlib.loads(plist.read_bytes())["ProgramArguments"]
        return Path(arguments[arguments.index("--home") + 1])
    except ValueError, KeyError, IndexError, TypeError, AttributeError, ExpatError:
        return None  # not a file that 1.0.0b1 or 1.0.0b2 wrote


@contextmanager
def hold(paths: Paths) -> Iterator[Path | None]:
    """The old data folder, with its collector kept from running until the new tasks have taken over."""
    if any(paths.home.glob(f"runtime-*/{READY}")):
        raise RuntimeError(tr("{0} is the folder of an earlier version; choose another data folder", paths.home))
    others = (home for home in _current_homes() if not scheduler.same_folder(home, paths.home))
    used = next((home for home in others if (home / paths.db.name).exists()), None)
    if used:  # the history is there, not in the folder of the earlier version
        print(
            tr(
                "WARNING: the data folder was {0} until now. Its history stays there; it is not copied to {1}.",
                used,
                paths.home,
            ),
            file=sys.stderr,
        )
    old = None if used else find()
    if old is None:
        yield None
        return
    with (
        collector.single_instance(old / "install.lock"),
        collector.single_instance(old / "collector.lock", wait_seconds=60),
    ):
        yield old


def _current_homes() -> list[Path]:

    names = (scheduler.TASK_COLLECT, scheduler.TASK_SHADOW, scheduler.TASK_TRAY)
    return _task_homes(names, scheduler.LAUNCHD_LABEL)


def _identity(old: Path) -> str:
    """Which installation was copied. An earlier version that was installed again since then has a new runtime."""
    return f"{os.path.normcase(os.path.realpath(old))}\n{max(marker.parent.name for marker in old.glob(f'runtime-*/{READY}'))}\n"


def _says(marker: Path, text: str) -> bool:
    return marker.exists() and marker.read_text(encoding="utf-8") == text


def copy(old: Path | None, paths: Paths, *, cut_off: bool = False) -> bool:
    """Copy what belongs to the user. True when the old installation can be switched off afterwards: its history
    is in the new folder. An archive that an installed version already uses is never replaced.
    `cut_off`: the install before this one was stopped, and its tasks were taken back."""
    if old is None:
        (paths.home / PENDING).unlink(missing_ok=True)  # what an earlier attempt copied is now in use
        return False
    pending, identity = paths.home / PENDING, _identity(old)
    active = any(paths.home.glob("runtime-*/READY"))
    if _says(paths.home / DONE, identity) or (_says(pending, identity) and active and not cut_off):
        return True
    if active and not pending.exists():
        print(
            tr(
                "WARNING: {0} holds the history of an earlier version, but {1} is already in use with its own. Nothing was copied and the earlier version goes on. Do not delete its folder.",
                old,
                paths.home,
            ),
            file=sys.stderr,
        )
        return False
    retry = pending.exists()
    if active or not retry:  # written by a single `collect` before any install, or by tasks taken back
        _set_aside(old, paths)
    atomic_write_text(pending, identity)
    if (old / ARCHIVE).exists():
        _copy_archive(old, paths)
    else:
        print(
            tr("WARNING: there is no archive in {0}; only the settings were copied. Its backups stay there.", old),
            file=sys.stderr,
        )
    if retry and not active:  # taken away in the old folder since the first attempt
        for name, target in (("DURAKLATILDI", paths.pause_flag), ("fiyat-ek.json", paths.pricing_override)):
            if not (old / name).exists():
                target.unlink(missing_ok=True)
    for name, target in (
        ("ayarlar.json", paths.settings),
        ("fiyat-ek.json", paths.pricing_override),
        ("DURAKLATILDI", paths.pause_flag),
        ("claude-quota.ps1", paths.home / "claude-quota.ps1"),
        ("claude-quota.json", paths.home / "claude-quota.json"),
        ("claude-usage-probe/model-cagiran-surum.txt", paths.home / claude_usage.WORK / claude_usage.BLOCKED_FILE),
        ("claude-usage-probe/pahali-yedek-surum.txt", paths.home / claude_usage.WORK / claude_usage.COSTLY_FILE),
    ):
        if (old / name).exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old / name, target)
    paths.shadow.mkdir(parents=True, exist_ok=True)
    for result in (old / "shadow").glob("*.json"):
        shutil.copy2(result, paths.shadow / result.name)
    return True


def _set_aside(old: Path, paths: Paths) -> None:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    kept = []
    if paths.db.exists() and (old / ARCHIVE).exists():
        kept.append(paths.home / f"archive-before-move-{stamp}.db")
        db._keep_current(paths.db, kept[0])
        paths.db.unlink()
    unchanged = json.dumps(DEFAULT_SETTINGS, indent=2, ensure_ascii=False) + "\n"  # written by ensure_home
    for file, name in ((paths.settings, "ayarlar.json"), (paths.pricing_override, "fiyat-ek.json")):
        if file.exists() and (old / name).exists() and file.read_text(encoding="utf-8", errors="replace") != unchanged:
            kept.append(file.with_name(f"{file.stem}-before-move-{stamp}{file.suffix}"))
            shutil.copy2(file, kept[-1])
    for file in kept:
        print(tr("The file that was there before was kept: {0}", file))


def _copy_archive(old: Path, paths: Paths) -> None:
    for suffix in ("-wal", "-shm"):  # of a copy that was cut off; they would not fit the new one
        paths.db.with_name(paths.db.name + suffix).unlink(missing_ok=True)
    try:
        source = db.connect(old / ARCHIVE, readonly=True)
        try:
            db.backup(source, paths.db)  # checks the integrity of the copy
            expected = _records(source)
        finally:
            source.close()
        copied = db.connect(paths.db, readonly=True)
        try:
            complete = _records(copied) == expected
        finally:
            copied.close()
    except sqlite3.Error as exc:
        raise RuntimeError(tr("the archive of the earlier version could not be copied: {0}", exc)) from exc
    if not complete:
        raise RuntimeError(tr("the archive of the earlier version could not be copied: {0}", old / ARCHIVE))
    print(tr("Archive and settings copied from {0} ([{1} record|{1} records])", old, expected))


def _records(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])


def finish(old: Path, paths: Paths) -> None:
    """The new tasks are active: remove the old ones. A failure is named and tried again by the next install."""
    moved = (paths.home / PENDING).exists()
    try:
        if moved:
            (paths.home / PENDING).replace(paths.home / DONE)
        removed = _remove_job(old) if sys.platform == "darwin" else _remove_tasks(old)
        _forward_launcher(old, paths)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(tr("WARNING: the earlier version could not be switched off completely: {0}", exc), file=sys.stderr)
        return
    if moved or removed:
        print(
            tr(
                "The data folder is now {0}. The earlier one is no longer used, but it stays with its backups: {1}",
                paths.home,
                old,
            )
        )
    _status_line_notice(old, paths)


def _remove_tasks(old: Path) -> bool:
    removed = False
    for name, xml in scheduler._task_snapshot(TASKS).items():
        home = _task_home(xml)
        if home is None or not scheduler.same_folder(home, old):
            continue
        scheduler._schtasks("/End", "/TN", name)  # closes an open tray icon
        done = scheduler._schtasks("/Delete", "/TN", name, "/F")
        if done.returncode:
            raise RuntimeError(f"{name}: {(done.stderr or done.stdout).strip()}")
        print(f"{name}: {tr('removed')}")
        removed = True
    for link, _text in scheduler._link_texts():  # one that this install did not write again
        if scheduler.belongs_to(link, old):
            link.unlink()
            print(tr("{0}: removed", link.name))
    return removed


def _remove_job(old: Path) -> bool:
    from berkut_token_report import launchd

    plist = launchd.plist_path(LAUNCHD_LABEL)
    if plist.exists():
        home = _job_home()
        if home is None:
            raise RuntimeError(tr("{0} cannot be read", plist))
        if not scheduler.same_folder(home, old):
            return False
    elif f"{old}/runtime-" not in (launchd.job(LAUNCHD_LABEL) or ""):
        return False  # no job, or one that belongs to another folder
    launchd.unload(LAUNCHD_LABEL)
    plist.unlink(missing_ok=True)
    print(f"{LAUNCHD_LABEL}: {tr('removed')}")
    return True


def _forward_launcher(old: Path, paths: Paths) -> None:
    windows = sys.platform == "win32"
    launcher = old / LAUNCHERS[0 if windows else 1]
    if not launcher.exists() or old.resolve().parent != paths.home.resolve().parent:
        return  # only a path relative to the file is free of code page questions
    new = paths.home.name
    if not new.isascii():
        return
    if windows:
        text = f'@"%~dp0..\\{new}\\{scheduler.LAUNCHER}" %*\r\n'
    else:
        text = f'#!/bin/sh\nexec "$(dirname "$0")/../{new}/{scheduler.LAUNCHER_POSIX}" "$@"\n'
    atomic_write_text(launcher, text)
    if not windows:
        launcher.chmod(0o700)


def _status_line_notice(old: Path, paths: Paths) -> None:
    """~/.claude/settings.json is the user's file: it is pointed out, never rewritten here."""
    from berkut_token_report import quotas

    try:
        in_use = quotas.status_script_in_use(paths, old)
    except OSError, ValueError:
        return  # `doctor` names a settings file that cannot be read
    if in_use:
        print(
            tr(
                "WARNING: Claude Code's statusLine still calls the script in {0}. Change that path in ~/.claude/settings.json to {1}.",
                old,
                paths.home / quotas.STATUS_SCRIPT,
            ),
            file=sys.stderr,
        )
