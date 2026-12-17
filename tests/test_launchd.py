"""The macOS install: what the job runs, the way back after a failure, `uninstall` and `doctor`.

launchd is a stand-in that follows the rules measured on macOS 27: an unknown job answers 113, a second
bootstrap of a loaded job fails with 5, and a removed job can stay visible for a moment."""

from __future__ import annotations

import os
import plistlib
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import collector, diagnostics, launchd, quotas, scheduler
from berkut_token_report.config import Paths
from conftest import Env

REAL = "\tstate = not running\n\tprogram = /x\n\truns = 2\n\tlast exit code = {0}\n\tcoalition = {{\n\t\tstate = active\n\t}}\n"


class FakeLaunchd:
    def __init__(self) -> None:
        self.loaded: str | None = None  # the program of the loaded job
        self.refuse: set[str] = set()  # programs (parts of the path) that are not accepted
        self.lingers = 0
        self.unreachable = False
        self.first_run_lasts = 0  # questions until the job has ended for the first time
        self.calls: list[str] = []

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        self.calls.append(args[0])
        code, out = 0, ""
        if self.unreachable:
            code = 112
        elif args[0] == "print":
            if self.loaded is None and self.lingers == 0:
                code = launchd.NOT_FOUND
            else:
                self.lingers = max(0, self.lingers - 1)
                out = REAL.format("(never exited)" if self.first_run_lasts else "0")
                self.first_run_lasts = max(0, self.first_run_lasts - 1)
        elif args[0] == "bootout":
            self.loaded, self.lingers = None, 2
        elif args[0] == "bootstrap":
            program = plistlib.loads(Path(args[2]).read_bytes())["ProgramArguments"][0]
            if self.loaded or self.lingers or any(part in program for part in self.refuse):
                code = 5
            else:
                self.loaded = program
        return subprocess.CompletedProcess(list(args), code, out, "Bootstrap failed: 5" if code else "")


@pytest.fixture
def mac(env: Env, monkeypatch: pytest.MonkeyPatch) -> FakeLaunchd:
    fake = FakeLaunchd()
    if sys.platform == "win32":  # fcntl does not exist there
        monkeypatch.setattr(collector, "_lock", lambda _handle: None)
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(launchd, "_launchctl", fake)
    monkeypatch.setattr(launchd, "domain", lambda: "gui/501")
    monkeypatch.setattr(launchd, "shared_folders", lambda *_a: [])  # the tests' own folders are not judged
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    numbers = iter(range(1, 100))

    def deploy(paths: Paths) -> Path:
        python = paths.home / f"runtime-20260101-{next(numbers):06d}" / "bin" / "python"
        python.parent.mkdir(parents=True)
        python.touch()
        return python

    monkeypatch.setattr(scheduler, "deploy_runtime", deploy)
    return fake


def install(env: Env, **kw: Any) -> int:
    return scheduler.install(env.paths, tray=False, shortcut=False, **kw)


def runtimes(env: Env) -> list[str]:
    return sorted(p.name[-1] for p in env.paths.home.glob("runtime-*"))


def test_the_job_runs_the_private_copy_for_this_data_home(env: Env, mac: FakeLaunchd) -> None:
    assert install(env) == 0
    plist = plistlib.loads(launchd.plist_path().read_bytes())
    args = plist["ProgramArguments"]
    assert mac.loaded == args[0] == str(env.paths.home / "runtime-20260101-000001" / "bin" / "python")
    assert args[args.index("--home") + 1] == str(env.paths.home)
    assert args[-2:] == ["collect", "--scheduled"] and "-I" in args
    assert (plist["StartInterval"], plist["RunAtLoad"]) == (300, True)
    assert launchd.check() == ("yüklü; durum not running; çalışma sayısı 2; son çıkış kodu 0", [])
    assert not list(env.paths.home.glob("install*-*")) and not (env.paths.home / "install.pending").exists()


def test_an_update_switches_the_job_and_keeps_the_archive(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.collect()
    before = env.paths.db.read_bytes()
    scans: list[Path] = []

    def scan(_paths: Paths, python: Path) -> int:
        scans.append(python)
        return 0

    monkeypatch.setattr(scheduler, "full_scan", scan)
    assert install(env) == 0 and install(env) == 0
    assert mac.loaded and "000002" in mac.loaded
    assert len(scans) == 2 and env.paths.db.read_bytes() == before
    assert runtimes(env) == ["1", "2"]


def test_a_refused_job_brings_the_old_one_back(env: Env, mac: FakeLaunchd, capsys: pytest.CaptureFixture[str]) -> None:
    assert install(env) == 0
    old = launchd.plist_path().read_bytes()
    mac.refuse = {"000002"}
    assert install(env) == 1
    said = capsys.readouterr()
    assert "kabul etmedi" in said.err and "geri yüklendi" in said.out
    assert mac.loaded and "000001" in mac.loaded and launchd.plist_path().read_bytes() == old
    assert runtimes(env) == ["1"] and not scheduler.unfinished_install(env.paths)


def test_a_first_install_that_fails_leaves_no_job(
    env: Env, mac: FakeLaunchd, capsys: pytest.CaptureFixture[str]
) -> None:
    mac.refuse = {"runtime"}
    assert install(env) == 1
    assert "geri yüklendi" not in capsys.readouterr().out  # there was none
    assert mac.loaded is None and not launchd.plist_path().exists() and runtimes(env) == []


def test_a_runtime_that_does_not_work_never_touches_the_job(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert install(env) == 0
    mac.calls.clear()

    def broken(paths: Paths) -> Path:
        (paths.home / "runtime-20260101-000009").mkdir()  # cut off while it was built
        raise RuntimeError("kurulamadı")

    monkeypatch.setattr(scheduler, "deploy_runtime", broken)
    assert install(env) == 1
    assert mac.calls == [] and mac.loaded and "000001" in mac.loaded
    assert runtimes(env) == ["1"]


def test_launchd_that_does_not_answer_is_not_taken_for_no_job(env: Env, mac: FakeLaunchd) -> None:
    assert install(env) == 0
    old = launchd.plist_path().read_bytes()
    mac.unreachable = True
    assert install(env) == 1 and launchd.plist_path().read_bytes() == old
    assert scheduler.uninstall() == 1 and launchd.plist_path().exists()
    assert launchd.check()[1]


def killed_while_switching(env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stop dead between the old and the new job, as with `kill -9`: no way back runs."""
    with monkeypatch.context() as patch:

        def die(_plist: Path) -> None:
            raise KeyboardInterrupt

        patch.setattr(launchd, "_load", die)
        patch.setattr(launchd, "_remove_half_built", lambda _home: None)
        real = launchd._recover
        calls: list[Path] = []

        def recover(home: Path) -> None:
            calls.append(home)
            if len(calls) == 1:  # the check before the install, not the way back
                real(home)

        patch.setattr(launchd, "_recover", recover)
        with pytest.raises(KeyboardInterrupt):
            install(env)
    assert mac.loaded is None and scheduler.unfinished_install(env.paths)


def test_the_next_install_first_restores_a_killed_one(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert install(env) == 0
    killed_while_switching(env, mac, monkeypatch)
    env.collect()
    assert diagnostics.run(env.paths) == 1
    out = capsys.readouterr().out
    assert "yarıda kalmış" in out and "install.sh | sh" in out and "yüklü değil" in out
    monkeypatch.setattr(scheduler, "full_scan", lambda *_a: 0)
    mac.refuse = {"000003"}  # the new attempt fails as well: the first version must be back
    assert install(env) == 1
    assert mac.loaded and "000001" in mac.loaded and runtimes(env) == ["1"]
    mac.refuse = set()
    assert install(env) == 0 and mac.loaded and "000004" in mac.loaded


def test_a_lost_backup_does_not_remove_a_working_job(env: Env, mac: FakeLaunchd) -> None:
    assert install(env) == 0
    (env.paths.home / "install.pending").write_text("install-backup-1", encoding="ascii")
    assert install(env) == 1
    assert mac.loaded and launchd.plist_path().exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM)])
def test_a_stopped_install_goes_the_way_back(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch, number: signal.Signals
) -> None:
    assert install(env) == 0
    before = signal.getsignal(number)
    real = launchd._load

    def load(plist: Path) -> None:
        os.kill(os.getpid(), number)  # also while the old job is put back: that must not be cut off
        real(plist)

    monkeypatch.setattr(launchd, "_load", load)
    assert install(env) == 1
    assert mac.loaded and "000001" in mac.loaded and runtimes(env) == ["1"]
    assert signal.getsignal(number) == before


def test_uninstall_removes_the_job_and_nothing_else(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(scheduler, "full_scan", lambda *_a: 0)
    env.collect()
    assert install(env) == 0
    killed_while_switching(env, mac, monkeypatch)
    before = env.paths.db.read_bytes()
    assert scheduler.uninstall() == 0
    assert mac.loaded is None and not launchd.plist_path().exists()
    assert env.paths.db.read_bytes() == before and (env.paths.home / "berkut-token-report").exists()
    assert "kaldırıldı" in capsys.readouterr().out
    assert not scheduler.unfinished_install(env.paths)  # it must not bring the job back later
    assert launchd.check()[0] == scheduler.NOT_INSTALLED or "kurulu değil" in launchd.check()[0]
    assert scheduler.uninstall() == 0 and "kurulu değil" in capsys.readouterr().out
    assert install(env) == 0 and mac.loaded


def test_doctor_names_a_job_that_cannot_run(env: Env, mac: FakeLaunchd) -> None:
    assert "kurulu değil" in launchd.check()[1][0]
    assert install(env) == 0
    marker = env.paths.home / "runtime-20260101-000001" / "READY"
    marker.unlink()
    assert "kurulu bir kopyayı çalıştırmıyor" in launchd.check()[1][0]
    shutil.rmtree(marker.parent)
    assert "yok" in launchd.check()[1][0]
    launchd.plist_path().write_bytes(b"<plist")
    assert "okunamıyor" in launchd.check()[1][0]


@pytest.mark.parametrize(
    "result, problem",
    [
        ("0", None),
        ("(never exited)", None),
        ("3", None),  # another collector was running
        ("4", None),  # paused
        ("1", "1 koduyla"),
        ("78: EX_CONFIG", "78: EX_CONFIG koduyla"),
    ],
)
def test_the_last_exit_code_is_judged(result: str, problem: str | None) -> None:
    text, failure = launchd.describe(REAL.format(result))
    assert result in text and "not running" in text
    assert failure is None if problem is None else failure and problem in failure


def test_a_signal_and_an_unknown_format_are_no_success() -> None:
    assert "Killed: 9" in (launchd.describe("\tstate = not running\n\tlast terminating signal = Killed: 9\n")[1] or "")
    assert "okunamadı" in (launchd.describe("something new")[1] or "")


def test_a_tray_is_refused_in_words(env: Env, mac: FakeLaunchd, capsys: pytest.CaptureFixture[str]) -> None:
    assert scheduler.install(env.paths, tray=True, shortcut=False) == 0
    assert "tepsi simgesi kurulmadı" in capsys.readouterr().out
    assert install(env) == 0
    assert "tepsi" not in capsys.readouterr().out.lower()


def test_the_status_line_notice_is_kept(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(quotas, "uninstall_notice", lambda _paths: "statusLine!")
    assert scheduler.uninstall() == 0 and "statusLine!" in capsys.readouterr().out


@pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
def test_the_launcher_runs_the_runtime_from_anywhere(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths.at(tmp_path / "it's a home")
    python = paths.home / "runtime-20260101-000001" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n', encoding="utf-8")
    python.chmod(0o700)
    monkeypatch.setattr(sys, "platform", "darwin")
    launchd.write_launcher(paths, python)
    shown = scheduler.command(paths, "restore", "a b.db")
    assert "/berkut_token_report' restore" in shown
    done = subprocess.run(["/bin/sh", "-c", shown], capture_output=True, text=True, cwd="/", check=True)
    assert done.stdout.splitlines() == [
        "-I",
        "-m",
        "berkut_token_report",
        "--home",
        str(paths.home),
        "restore",
        "a b.db",
    ]
    python.unlink()
    assert scheduler.LAUNCHER_POSIX not in scheduler.command(paths).split(" -m ")[0]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_a_folder_that_others_can_write_is_named(tmp_path: Path) -> None:
    home, python = tmp_path / "data", tmp_path / "python"
    home.mkdir()
    python.mkdir()
    assert [line for line in launchd.shared_folders(home, python) if str(tmp_path) in line] == []
    python.chmod(0o777)
    assert any(str(python) in line for line in launchd.shared_folders(home, python))
    python.chmod(0o1777)  # sticky protects what others own, not new files in the folder itself
    assert any(str(python) in line for line in launchd.shared_folders(home, python))


def test_the_runtime_is_built_from_the_lock_file_with_hashes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def record(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        if cmd[1:2] == ["venv"]:
            (Path(cmd[-1]) / "bin").mkdir(parents=True)
            (Path(cmd[-1]) / "bin" / "python").touch()
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(shutil, "which", lambda name: "uv")
    monkeypatch.setattr(subprocess, "run", record)
    python = scheduler.deploy_runtime(Paths.at(tmp_path))
    assert python.name == "python" and calls[-1][0] == str(python) and "--help" in calls[-1]
    joined = [" ".join(c) for c in calls]
    assert any("export --locked --no-dev --group build --no-emit-project" in c for c in joined)
    assert any("--require-hashes" in c for c in joined)
    assert any("--no-deps --no-build-isolation" in c for c in joined)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_a_stop_during_the_way_back_is_ignored(env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch) -> None:
    assert install(env) == 0
    mac.refuse = {"000002"}
    real = launchd._put_back

    def put_back(home: Path) -> None:
        os.kill(os.getpid(), signal.SIGINT)  # the first signal of this install
        real(home)

    monkeypatch.setattr(launchd, "_put_back", put_back)
    assert install(env) == 1
    assert mac.loaded and "000001" in mac.loaded and not scheduler.unfinished_install(env.paths)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_nohup_is_respected() -> None:
    before = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        with launchd._on_stop_signals(launchd._stop):
            os.kill(os.getpid(), signal.SIGTERM)
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, before)


def test_a_loaded_job_without_its_file_comes_back_too(
    env: Env, mac: FakeLaunchd, capsys: pytest.CaptureFixture[str]
) -> None:
    assert install(env) == 0
    launchd.plist_path().unlink()
    mac.refuse = {"000002"}
    assert install(env) == 1
    assert mac.loaded and "000001" in mac.loaded and launchd.plist_path().exists()
    launchd.plist_path().unlink()
    (env.paths.home / "runtime-20260101-000001" / "READY").unlink()  # nothing to rebuild it from
    assert install(env) == 1 and mac.loaded and "000001" in mac.loaded
    assert "önce `uninstall`" in capsys.readouterr().err


def test_a_job_that_was_not_loaded_is_not_loaded_by_the_way_back(env: Env, mac: FakeLaunchd) -> None:
    assert install(env) == 0
    mac.loaded, mac.refuse = None, {"000002"}
    assert install(env) == 1
    assert mac.loaded is None and launchd.plist_path().exists()


def test_no_collection_runs_while_the_job_is_switched(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[Path] = []
    seen: list[bool] = []
    real_lock, real_load = collector.single_instance, launchd._load

    @contextmanager
    def lock(path: Path, wait_seconds: float = 0) -> Iterator[None]:
        with real_lock(path, wait_seconds):
            held.append(path)
            yield
            held.remove(path)

    def load(plist: Path) -> None:
        seen.append(env.paths.lock in held)
        real_load(plist)

    monkeypatch.setattr(collector, "single_instance", lock)
    monkeypatch.setattr(launchd, "_load", load)
    assert install(env) == 0 and seen == [True]


def test_the_full_scan_waits_for_the_first_run_of_the_job(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.collect()
    mac.first_run_lasts = 5
    left: list[int] = []

    def scan(*_args: object) -> int:
        left.append(mac.first_run_lasts)
        return 0

    monkeypatch.setattr(scheduler, "full_scan", scan)
    assert install(env) == 0 and left == [0]


def test_a_shared_folder_stops_the_install(
    env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(launchd, "shared_folders", lambda *_a: ["/ortak (drwxrwxrwx)"])
    assert install(env) == 1
    assert "/ortak" in capsys.readouterr().err and mac.calls == [] and runtimes(env) == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_the_files_have_safe_permissions(env: Env, mac: FakeLaunchd) -> None:
    before = os.umask(0o002)
    try:
        assert install(env) == 0
    finally:
        os.umask(before)
    assert launchd.plist_path().stat().st_mode & 0o777 == 0o644  # launchd refuses a group-writable one
    assert env.paths.home.stat().st_mode & 0o777 == 0o700
