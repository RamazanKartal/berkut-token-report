"""The tray must not be reported as started when it cannot open. Fake tasks and fake import failures only."""

import ctypes
import importlib.machinery
import subprocess
import sys
import time
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

from berkut_token_report import cli, collector, diagnostics, scheduler, tray
from berkut_token_report.config import Paths, ensure_home
from conftest import Env
from helpers import pretend_windows

BLOCKED = 4551  # Smart App Control / App Control policy refused the file
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows error texts")


class Refuse:
    """Import hook: `name` fails with the given error, whatever is installed."""

    def __init__(self, name: str, error: ImportError) -> None:
        self.name, self.error = name, error

    def find_spec(
        self, name: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        if name == self.name:
            raise self.error
        return None


def refuse(monkeypatch: pytest.MonkeyPatch, name: str, error: ImportError) -> None:
    # Only the refused package is loaded again: macOS cannot define pystray's Objective-C classes twice.
    for loaded in [m for m in sys.modules if m.split(".")[0] == name.split(".")[0]]:
        monkeypatch.delitem(sys.modules, loaded)
    monkeypatch.setattr(sys, "meta_path", [Refuse(name, error), *sys.meta_path])


def open_tray(env: Env, monkeypatch: pytest.MonkeyPatch) -> int:
    ensure_home(env.paths)
    monkeypatch.setattr(collector.log, "handlers", [])  # an earlier test may have opened its own log file
    return tray.run(env.paths)


def blocked_error() -> ImportError:
    text = ""
    if sys.platform == "win32":  # the only test that uses this runs only there
        text = ctypes.FormatError(BLOCKED)
    return ImportError(f"DLL load failed while importing _imaging: {text}")


def test_a_missing_package_is_named_as_missing(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refuse(monkeypatch, "pystray", ModuleNotFoundError("No module named 'pystray'", name="pystray"))
    assert open_tray(env, monkeypatch) == 1
    shown = capsys.readouterr().err
    assert "kurulu değil" in shown and "uv sync --extra tray" in shown


@windows_only
def test_a_blocked_file_is_not_called_a_missing_package(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refuse(monkeypatch, "PIL._imaging", blocked_error())
    assert open_tray(env, monkeypatch) == 1
    shown = capsys.readouterr().err
    assert "Windows" in shown and "engelledi" in shown
    assert "uv sync" not in shown  # reinstalling the same unsigned file changes nothing
    for handler in collector.log.handlers:
        handler.flush()
    assert "engelledi" in (env.paths.logs / "collector.log").read_text(encoding="utf-8")  # pythonw has no console


def test_another_load_error_keeps_its_own_text(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    refuse(monkeypatch, "PIL._imaging", ImportError("bozuk dosya 123"))
    assert open_tray(env, monkeypatch) == 1
    shown = capsys.readouterr().err
    assert "bozuk dosya 123" in shown and "kurulu değil" not in shown and "engelledi" not in shown


def test_check_option_only_loads_the_packages(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tray, "run", lambda paths: pytest.fail("the icon must not open"))
    assert cli.main(["--home", str(env.paths.home), "tray", "--check"]) == 0
    refuse(monkeypatch, "PIL._imaging", ImportError("bozuk dosya 123"))
    assert cli.main(["--home", str(env.paths.home), "tray", "--check"]) == 1


def install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, problem: str | None, state: str, run_code: int = 0
) -> tuple[int, Path, list[str]]:
    """Run `install --tray` on fakes. Returns the exit code, the new runtime and the schtasks verbs used."""
    paths = Paths.at(tmp_path)
    python = tmp_path / "runtime-new" / "Scripts" / "pythonw.exe"
    python.parent.mkdir(parents=True)
    verbs: list[str] = []

    def schtasks(*args: str) -> subprocess.CompletedProcess[str]:
        verbs.append(args[0])
        return subprocess.CompletedProcess(args, run_code if args[0] == "/Run" else 0, "", "reddedildi")

    pretend_windows(monkeypatch)
    monkeypatch.setattr(scheduler, "foreign_write_access", lambda targets: [])
    monkeypatch.setattr(scheduler, "acl_targets", lambda *args: [])
    monkeypatch.setattr(scheduler, "deploy_runtime", lambda paths: python)
    monkeypatch.setattr(scheduler, "_folder", lambda name: tmp_path)
    monkeypatch.setattr(scheduler, "_task_snapshot", lambda *_names: {})
    monkeypatch.setattr(scheduler, "_register", lambda name, xml: True)
    monkeypatch.setattr(scheduler, "_schtasks", schtasks)
    monkeypatch.setattr(scheduler, "task_xml", lambda *args, **kw: "new")
    monkeypatch.setattr(scheduler, "tray_problem", lambda python, home: problem, raising=False)
    monkeypatch.setattr(scheduler, "task_states", lambda: {scheduler.TASK_TRAY: state})
    monkeypatch.setattr(time, "sleep", lambda _: None)
    return scheduler.install(paths, tray=True, shortcut=False), python.parent.parent, verbs


RUNNING = "durum Running; son çalışma -; son sonuç 0x00041301; sonraki -"
DIED = "durum Ready; son çalışma -; son sonuç 0x00000001; sonraki -"
ALREADY_OPEN = "durum Ready; son çalışma -; son sonuç 0x00000003; sonraki -"


@pytest.mark.parametrize(
    "problem, state, run_code, expected",
    [
        ("Windows bir dosyayı engelledi", DIED, 0, "engelledi"),
        (None, DIED, 0, "0x00000001"),
        (None, "okunamadı: hata", 0, "okunamadı: hata"),
        (None, DIED, 1, "reddedildi"),
    ],
)
def test_install_keeps_the_collector_but_does_not_call_a_dead_tray_a_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    problem: str | None, state: str, run_code: int, expected: str,
) -> None:  # fmt: skip
    code, runtime, verbs = install(tmp_path, monkeypatch, problem=problem, state=state, run_code=run_code)
    out = capsys.readouterr()
    assert code == 1
    assert (runtime / "READY").exists() and not (tmp_path / "install.pending").exists()  # not rolled back
    assert "TEPSİ AÇILMADI" in out.err and expected in out.err and "başlatıldı" not in out.out
    assert ("/Run" in verbs) == (problem is None)


@pytest.mark.parametrize("state", [RUNNING, ALREADY_OPEN])
def test_install_succeeds_when_an_icon_is_open(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    code, _runtime, _verbs = install(tmp_path, monkeypatch, problem=None, state=state)
    assert code == 0


def test_tray_problem_reads_the_reason_from_the_new_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if sys.platform == "win32":  # the installed tray, and its python.exe, exist only there
        assert scheduler.tray_problem(Path(sys.executable), tmp_path) is None
    done = subprocess.CompletedProcess([], 1, "", "neden metni\n")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kw: done)
    assert scheduler.tray_problem(Path(sys.executable), tmp_path) == "neden metni"


def test_doctor_gives_the_same_explanation(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.collect()
    runtime = env.paths.home / "runtime-1"
    (runtime / "Scripts").mkdir(parents=True)
    (runtime / "Scripts" / "pythonw.exe").touch()
    (runtime / "READY").touch()
    monkeypatch.setattr(scheduler, "task_states", lambda: {scheduler.TASK_TRAY: DIED})
    monkeypatch.setattr(scheduler, "tray_problem", lambda python, home: "aynı neden", raising=False)
    assert diagnostics.run(env.paths) == 1
    assert "tepsi açılamıyor: aynı neden" in capsys.readouterr().out
