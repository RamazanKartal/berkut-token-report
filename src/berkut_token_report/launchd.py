"""The background task on macOS: one launchd job of the signed-in user, without administrator rights.

The order is the one of the Windows install (scheduler.py): the new runtime is built and tried first, the
old job is written down, then the job is switched, and only a job that launchd has loaded counts as
installed. When a step fails, the old job comes back; when the install is killed while it switches, the next
`install` puts the old job back before it starts, and `doctor` says that this is needed.
"""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from types import FrameType
from xml.parsers.expat import ExpatError

from berkut_token_report import collector, legacy, quotas, scheduler
from berkut_token_report.config import TASK_MINUTES, Paths, atomic_write_text, data_home
from berkut_token_report.i18n import tr
from berkut_token_report.scheduler import LAUNCHD_LABEL

NOT_FOUND = 113  # `launchctl print`: this service does not exist
STOP_SECONDS = 30  # launchd itself kills a job that ignores the request to stop
FIRST_RUN_SECONDS = 600  # the job starts the moment it is loaded


class Stopped(RuntimeError):
    """The user or the system ended the install (Ctrl-C, a closed window, a shutdown)."""


def plist_path(label: str = LAUNCHD_LABEL) -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist"


def domain() -> str:
    if sys.platform == "win32":
        raise RuntimeError("launchd exists only on macOS")
    return f"gui/{os.getuid()}"


def _launchctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/bin/launchctl", *args], capture_output=True, text=True, encoding="utf-8", errors="replace", check=False
    )


def _said(done: subprocess.CompletedProcess[str]) -> str:
    return (done.stderr or done.stdout).strip()[:300]


def _job(label: str = LAUNCHD_LABEL) -> str | None:
    """What launchd says about the loaded job; None when it is not loaded. Any other answer is an error: a
    question that failed must never mean 'no job'."""
    done = _launchctl("print", f"{domain()}/{label}")
    if done.returncode == NOT_FOUND:
        return None
    if done.returncode != 0:
        raise RuntimeError(tr("launchd could not be asked about the background task: {0}", _said(done)))
    return done.stdout


def job(label: str) -> str | None:
    return _job(label)


def unload(label: str = LAUNCHD_LABEL) -> None:
    """Remove the job from launchd and wait until it is gone: until then launchd refuses a new one."""
    if _job(label) is None:
        return
    done = _launchctl("bootout", f"{domain()}/{label}")
    deadline = time.monotonic() + STOP_SECONDS
    while _job(label) is not None:
        if time.monotonic() >= deadline:
            raise RuntimeError(tr("the background task could not be stopped: {0}", _said(done)))
        time.sleep(0.2)


def _load(plist: Path) -> None:
    _launchctl("enable", f"{domain()}/{LAUNCHD_LABEL}")  # `launchctl unload -w` of an earlier version disabled it
    for _try in range(5):  # launchd can need a moment after it removed the old job
        done = _launchctl("bootstrap", domain(), str(plist))
        if _job() is not None:
            return
        time.sleep(1)
    raise RuntimeError(tr("launchd did not accept the background task: {0}", _said(done)))


def _wait_for_first_run() -> None:
    """The job starts at once and holds the collector lock; a full scan started meanwhile would be refused."""
    deadline = time.monotonic() + FIRST_RUN_SECONDS
    while time.monotonic() < deadline:
        job = _job()
        if job is None or not re.search(r"^\tlast exit code = \(never exited\)", job, re.MULTILINE):
            return
        time.sleep(1)


def job_plist(paths: Paths, python: Path) -> bytes:
    home = os.path.abspath(paths.home)
    return plistlib.dumps(
        {
            "Label": LAUNCHD_LABEL,
            # -I: neither a file in the working folder nor PYTHONPATH may replace a module.
            "ProgramArguments": [
                str(python), "-I", "-m", "berkut_token_report", "--home", home, "collect", "--scheduled",
            ],
            "WorkingDirectory": home,
            "StartInterval": TASK_MINUTES * 60,
            "RunAtLoad": True,
            "ProcessType": "Background",
            "LowPriorityIO": True,
            "StandardErrorPath": os.path.join(home, "logs", "launchd.err"),
        }
    )  # fmt: skip


def write_launcher(paths: Paths, python: Path) -> None:
    home = os.path.abspath(paths.home)
    target = paths.home / scheduler.LAUNCHER_POSIX
    atomic_write_text(
        target,
        f'#!/bin/sh\nexec {shlex.quote(str(python))} -I -m berkut_token_report --home {shlex.quote(home)} "$@"\n',
    )
    target.chmod(0o700)


def shared_folders(home: Path, base_python: Path) -> list[str]:
    """Folders through which another account could change the code the job runs: the data home and the folder
    of the base Python, each with every folder above it. The groups wheel and admin are trusted, like
    Administrators on Windows (Homebrew's folders belong to admin); staff is not: every local user is in it.
    Extended ACLs are not read."""
    found = []
    for start in (home.resolve(), base_python.resolve()):
        for folder in (start, *start.parents):
            info = folder.stat()
            open_to_group = info.st_mode & stat.S_IWGRP and info.st_gid not in (0, 80)
            # In a sticky folder (/tmp) nobody can replace another user's folder.
            sticky = info.st_mode & stat.S_ISVTX and folder != start
            if (open_to_group or info.st_mode & stat.S_IWOTH) and not sticky:
                found.append(f"{folder} ({stat.filemode(info.st_mode)})")
    return list(dict.fromkeys(found))


@contextmanager
def _on_stop_signals(handler: Callable[[int, FrameType | None], None] | signal.Handlers) -> Iterator[None]:
    """Ctrl-C, a closed window, a shutdown. A signal that is ignored already stays ignored (`nohup`)."""
    numbers = [getattr(signal, name) for name in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, name)]
    before = {number: signal.getsignal(number) for number in numbers}
    before = {number: old for number, old in before.items() if old != signal.SIG_IGN}
    for number in before:
        signal.signal(number, handler)
    try:
        yield
    finally:
        for number, old in before.items():
            signal.signal(number, old)


def _stop(_number: int, _frame: FrameType | None) -> None:
    raise Stopped(tr("the install was stopped"))


def _snapshot(paths: Paths) -> Path:
    home = paths.home
    loaded = _job() is not None
    old = plist_path().read_bytes() if plist_path().exists() else None
    if loaded and old is None:
        # The file was deleted by hand; the job runs until the next logout. Without a file there is no way back.
        ready = sorted(p.parent for p in home.glob("runtime-*/READY"))
        if not ready:
            raise RuntimeError(tr("the background task is loaded but its file is missing; run `uninstall` first"))
        old = job_plist(paths, scheduler.runtime_python(ready[-1]))
    saved = home / f"install-backup-{time.time_ns()}"
    saved.mkdir()
    if old is not None:
        (saved / "job.plist").write_bytes(old)
    if loaded:
        (saved / "loaded").touch()
    atomic_write_text(home / "install.pending", saved.name)
    return saved


def _saved(home: Path) -> Path | None:
    marker = home / "install.pending"
    if not marker.exists():
        return None
    name = marker.read_text(encoding="ascii").strip()
    if not re.fullmatch(r"install-backup-[0-9]+", name):
        raise RuntimeError(tr("Invalid install backup"))
    return home / name


def _forget(home: Path, saved: Path) -> None:
    (home / "install.pending").unlink()
    shutil.rmtree(saved, ignore_errors=True)  # a leftover copy of a job file harms nothing


def _recover(home: Path) -> None:
    """Put back the job that was there before an install that did not finish. Nothing cuts this off."""
    with _on_stop_signals(signal.SIG_IGN):
        _put_back(home)


def _put_back(home: Path) -> None:
    saved = _saved(home)
    if saved is None:
        return
    if not saved.is_dir():  # an empty backup would read as "there was no job" and remove a working one
        raise RuntimeError(tr("Invalid install backup"))
    try:
        if (saved / "job.plist").exists():
            _put(plist_path(), (saved / "job.plist").read_bytes())
            unload()
            if (saved / "loaded").exists():
                _load(plist_path())
        else:
            unload()
            plist_path().unlink(missing_ok=True)
    except (OSError, RuntimeError) as exc:
        raise RuntimeError(tr("Incomplete rollback ({0}): {1}", saved, exc)) from exc
    if (saved / "job.plist").exists():
        print(tr("The previous background task was restored."))
    _forget(home, saved)


def _put(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = target.with_name(target.name + ".new")
    staged.write_bytes(data)
    staged.chmod(0o644)  # launchd refuses a file that others can write, which a loose umask would make
    os.replace(staged, target)


def _remove_half_built(home: Path) -> None:
    """Runtimes of installs that never finished. Only called when no install is pending: no job uses them."""
    for folder in home.glob("runtime-*"):
        if not (folder / "READY").exists():
            shutil.rmtree(folder, ignore_errors=True)


def install(paths: Paths, *, tray: bool) -> int:
    home = paths.home
    try:
        home.mkdir(parents=True, exist_ok=True)
        home.chmod(0o700)  # the archive is private, and the job runs the code in here
        shared = shared_folders(home, Path(getattr(sys, "_base_executable", sys.executable)).parent)
        if shared:
            raise RuntimeError(
                tr("Other accounts can write to the code the scheduled tasks would run; nothing was installed:\n  ")
                + "\n  ".join(shared)
            )
        with collector.single_instance(home / "install.lock"):
            # The collector lock is held until the job is switched, so no running collection is cut off.
            with (
                _on_stop_signals(_stop),
                collector.single_instance(paths.lock, wait_seconds=60),
                legacy.hold(paths) as old,
            ):
                cut_off = (home / "install.pending").exists()
                _recover(home)
                _remove_half_built(home)
                python = saved = None
                try:
                    python = scheduler.deploy_runtime(paths)
                    moved = legacy.copy(old, paths, cut_off=cut_off)
                    had_archive = paths.db.exists()  # the new job creates one within a second
                    saved = _snapshot(paths)
                    _put(plist_path(), job_plist(paths, python))
                    unload()
                    _load(plist_path())
                    with _on_stop_signals(signal.SIG_IGN):
                        done = python.parent.parent / "READY"
                        done.write_text(time.strftime("%Y-%m-%d %H:%M:%S\n"), encoding="utf-8")
                        _forget(home, saved)
                except BaseException:
                    switched = saved is not None and not (home / "install.pending").exists()
                    _recover(home)
                    if python and not switched:
                        shutil.rmtree(python.parent.parent, ignore_errors=True)
                    _remove_half_built(home)
                    raise
                if old and moved:
                    legacy.finish(old, paths)
            print(tr("{0}: installed", LAUNCHD_LABEL))
            print(tr("Runtime: {0}", python.parent.parent))
            scheduler.refresh_files(paths, python)
            scheduler.remove_old_runtimes(paths, python)
            if tray:
                print(tr("WARNING: --tray is not supported on macOS; no tray icon was installed."))
            if not had_archive:
                return 0
            _wait_for_first_run()
            sys.stdout.flush()  # or the lines above come after those of the scan when the output is a file
            return scheduler.full_scan(paths, python)
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def uninstall() -> int:
    paths = Paths.at(data_home())
    try:
        with collector.single_instance(paths.home / "install.lock"):
            known = _job() is not None or plist_path().exists()
            unload()
            plist_path().unlink(missing_ok=True)
            # An install that was cut off must not bring the job back later.
            (paths.home / "install.pending").unlink(missing_ok=True)
            for saved in paths.home.glob("install-backup-*"):
                shutil.rmtree(saved, ignore_errors=True)
    except (RuntimeError, OSError) as exc:
        print(f"{LAUNCHD_LABEL}: {tr('could not be removed: ')}{exc}", file=sys.stderr)
        return 1
    print(f"{LAUNCHD_LABEL}: {tr('removed') if known else tr(scheduler.NOT_INSTALLED)}")
    print(tr("The archive, the dashboard, the launcher and the runtime were left in place: {0}", paths.home))
    notice = quotas.uninstall_notice(paths)
    if notice:
        print(notice)
    return 0


# Exit codes that are no failure: done, another collector was running, tracking is paused.
EXITS_OK = {collector.EXIT_OK, collector.EXIT_BUSY, collector.EXIT_PAUSED}


def check() -> tuple[str, list[str]]:
    """For `doctor`: the state of the job in one line, and what is wrong with it."""
    hint = tr(scheduler.INSTALL_HINT_MACOS)
    if not plist_path().exists():
        return tr(scheduler.NOT_INSTALLED), [tr("the background task is not installed; {0}", hint)]
    problems = []
    try:
        python = Path(plistlib.loads(plist_path().read_bytes())["ProgramArguments"][0])
    except (OSError, ValueError, KeyError, IndexError, TypeError, ExpatError) as exc:
        problems.append(tr("the file of the background task cannot be read ({0}); {1}", type(exc).__name__, hint))
    else:
        if not python.exists():  # also when the Python it links to was removed
            problems.append(tr("the background task cannot run: {0} is missing; {1}", python, hint))
        elif not (python.parent.parent / "READY").exists():
            problems.append(tr("the background task does not run an installed copy ({0}); {1}", python, hint))
    try:
        job = _job()
    except (RuntimeError, OSError) as exc:
        return tr("could not be read: {0}", exc), [*problems, str(exc)]
    if job is None:
        return tr("not loaded"), [*problems, tr("the background task is installed but not loaded; {0}", hint)]
    state, failure = describe(job)
    return state, [*problems, *([failure] if failure else [])]


def describe(job: str) -> tuple[str, str | None]:
    """`launchctl print` in one line, and the failure of the last run. Apple does not promise this format:
    a value that is not found is shown as unknown, never as a success."""

    def value(name: str) -> str | None:
        found = re.search(rf"^\t{name} = (.+)$", job, re.MULTILINE)  # one tab: the job itself, not its parts
        return found.group(1).strip() if found else None

    last, killed = value("last exit code"), value("last terminating signal")
    failure = None
    if killed:
        failure = tr("the last run of the background task was ended by a signal ({0})", killed)
    elif last and (code := re.match(r"\d+", last)) and int(code.group()) not in EXITS_OK:
        failure = tr("the last run of the background task ended with code {0}", last)
    elif last is None:
        failure = tr("the last result of the background task could not be read from launchd")
    text = tr("loaded; state {0}; runs {1}; last exit code {2}", value("state") or "?", value("runs") or "?", killed or last or "?")  # fmt: skip
    return text, failure
