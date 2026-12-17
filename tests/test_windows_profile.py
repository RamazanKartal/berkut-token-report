"""Findings of the clean-Windows test: profile names with letters outside the code pages, a tray that Windows
blocks, an install that is cut off, and messages that did not say what to do next. Temporary folders only."""

import io
import subprocess
import sys
from pathlib import Path

import pytest

from berkut_token_report import cli, collector, diagnostics, quotas, scheduler, tray
from berkut_token_report.config import Paths, SettingsError, load_settings
from conftest import Env
from helpers import pretend_windows

NAME = "Örnek Kişi Łukasz Ωμ"  # no single ANSI or console code page has all of these letters
NEVER_RUN = "durum Ready; son çalışma -; son sonuç 0x00041303; sonraki -"
RUNNING = "durum Running; son çalışma -; son sonuç 0x00041301; sonraki -"
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")


@windows_only
def test_a_known_folder_keeps_its_letters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    profile = tmp_path / NAME
    profile.mkdir()
    real = subprocess.run

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        # The same child and decoding; only the folder Windows would name is replaced.
        script = cmd[-1].replace("[Environment]::GetFolderPath('Desktop')", "$env:TR2_FAKE")
        assert script != cmd[-1]
        return real([*cmd[:-1], script], **kw)  # type: ignore[call-overload, no-any-return]

    monkeypatch.setenv("TR2_FAKE", str(profile))
    monkeypatch.setattr(subprocess, "run", run)
    assert scheduler._folder("Desktop") == profile


@windows_only
def test_a_shortcut_keeps_its_letters(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / NAME
    python = home / "runtime-1" / "Scripts" / "pythonw.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    monkeypatch.setattr(scheduler, "_folder", lambda name: home)
    for _ in range(2):  # an update replaces the existing shortcut
        assert scheduler._shortcut("open", python, home)
    script = (
        "[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false;"
        "$l=(New-Object -ComObject Shell.Application).NameSpace($env:TR2_DIR).ParseName($env:TR2_NAME).GetLink;"
        "$l.Path;$l.Arguments;$l.WorkingDirectory"
    )
    env = scheduler.powershell_env({"TR2_DIR": str(home), "TR2_NAME": scheduler.SHORTCUT})
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, encoding="utf-8", check=True, env=env
    )
    assert done.stdout.splitlines() == [str(python), f'-m berkut_token_report --home "{home}" open', str(home)]


def test_a_path_outside_the_code_page_does_not_fail_the_collection(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    home = env.paths.home.parent / NAME
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    assert cli.main(["--home", str(home), "collect"]) == 0
    sys.stdout.flush()
    assert b"Rapor       : " in raw.getvalue() and b"Ki\\u015fi" in raw.getvalue()


def test_the_tray_reads_the_collector_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
        seen.update(kw)
        return subprocess.CompletedProcess(cmd, 0, "kota codex: soruldu\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    assert tray.update_now() == "Güncellendi. Kota soruldu: Codex."
    child = seen["env"]
    assert seen["encoding"] == "utf-8" and isinstance(child, dict) and child["PYTHONIOENCODING"] == "utf-8"


@pytest.mark.parametrize("state, asked", [(NEVER_RUN, True), (RUNNING, False)])
def test_doctor_knows_a_blocked_tray_before_its_first_run(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], state: str, asked: bool
) -> None:
    env.collect()
    scripts = env.paths.home / "runtime-1" / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "pythonw.exe").touch()
    (scripts.parent / "READY").touch()
    monkeypatch.setattr(scheduler, "task_states", lambda: {scheduler.TASK_TRAY: state})
    monkeypatch.setattr(scheduler, "tray_problem", lambda python, home: "Windows engelledi")
    diagnostics.run(env.paths)
    assert ("tepsi açılamıyor: Windows engelledi" in capsys.readouterr().out) is asked


def fake_install(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Paths, Path, list[str]]:
    runtime = tmp_path / "runtime-new"
    built: list[str] = []

    def deploy(paths: Paths) -> Path:
        built.append("x")
        (runtime / "Scripts").mkdir(parents=True)
        return runtime / "Scripts" / "pythonw.exe"

    pretend_windows(monkeypatch)
    monkeypatch.setattr(scheduler, "foreign_write_access", lambda targets: [])
    monkeypatch.setattr(scheduler, "deploy_runtime", deploy)
    monkeypatch.setattr(scheduler, "_folder", lambda name: tmp_path)
    monkeypatch.setattr(scheduler, "_task_snapshot", lambda *_names: {})
    monkeypatch.setattr(scheduler, "_activate", lambda *args: 1)
    return Paths.at(tmp_path), runtime, built


def test_a_missing_folder_is_found_before_the_runtime_is_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths, _runtime, built = fake_install(tmp_path, monkeypatch)
    monkeypatch.setattr(scheduler, "_folder", lambda name: None)
    assert scheduler.install(paths, tray=False, shortcut=True) == 1
    assert not built


def test_a_failed_install_removes_its_runtime_only_after_the_way_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths, runtime, built = fake_install(tmp_path, monkeypatch)
    assert scheduler.install(paths, tray=False, shortcut=False) == 1
    assert built and not runtime.exists()
    calls: list[Path] = []

    def recover(home: Path) -> None:
        calls.append(home)
        if len(calls) == 2:  # the first call is the check before the install
            raise RuntimeError("Geri yükleme eksik")

    monkeypatch.setattr(scheduler, "_recover", recover)
    assert scheduler.install(paths, tray=False, shortcut=False) == 1
    assert runtime.exists()  # a task may still point at it


def test_doctor_names_an_unfinished_install(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect()
    (env.paths.home / "install.pending").write_text("install-backup-1", encoding="ascii")
    with collector.single_instance(env.paths.home / "install.lock"):
        assert not scheduler.unfinished_install(env.paths)  # it is still running
    assert diagnostics.run(env.paths) == 1
    assert "yarıda kalmış" in capsys.readouterr().out


def test_the_permission_advice_fits_the_folder(tmp_path: Path) -> None:
    home, python = tmp_path / "other" / "data", tmp_path / "python"
    everyone = "Everyone"
    advice = scheduler.acl_advice([f"{python}: {everyone}"], home, python)
    assert "winget install" in advice and "BERKUT_TOKEN_REPORT_HOME" not in advice and "icacls" not in advice
    advice = scheduler.acl_advice([f"{home}: {everyone}"], home, python)
    assert "BERKUT_TOKEN_REPORT_HOME" in advice and "winget" not in advice
    root = Path(Path.home().resolve().anchor)
    advice = scheduler.acl_advice([f"{root}: {everyone}"], Path.home() / ".berkut-token-report", python)
    assert f'icacls "{root}"' in advice and "winget" not in advice and "BERKUT_TOKEN_REPORT_HOME" not in advice


def test_without_any_backup_the_way_to_start_again_is_shown(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect(backup=False)
    env.paths.db.write_bytes(b"this is not a database " * 400)
    home = ["--home", str(env.paths.home)]
    assert cli.main([*home, "status"]) == collector.EXIT_FAILED  # its summary is from before the damage
    assert "Arşiv bozuk" in capsys.readouterr().err
    assert cli.main([*home, "collect"]) == collector.EXIT_FAILED
    err = capsys.readouterr().err
    assert "collect --full" in err and "silmeyin" in err
    for suffix in ("", "-wal", "-shm"):  # what the message says
        path = env.paths.db.with_name(env.paths.db.name + suffix)
        if path.exists():
            path.rename(env.paths.home / f"eski{suffix}")
    assert cli.main([*home, "collect", "--full"]) == 0
    assert cli.main([*home, "status"]) == 0


def test_a_bad_backup_does_not_suggest_to_start_again(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect(backup=False)
    assert cli.main(["--home", str(env.paths.home), "restore", str(env.paths.home / "yok.db")]) == 2
    assert "taşıyın" not in capsys.readouterr().err


@pytest.mark.parametrize("text", [r'{"backup_dir": "D:\Yedek"}', r'{"backup_dir": "D:\backup"}'])
def test_a_single_backslash_is_explained(env: Env, text: str) -> None:
    env.collect()
    env.paths.settings.write_text(text, encoding="utf-8")
    with pytest.raises(SettingsError, match="iki kez"):
        load_settings(env.paths)


def test_a_missing_tool_says_how_to_stop_asking() -> None:
    assert '"codex_quota_command": false' in quotas.missing_cli_hint("Codex CLI not found")
    assert quotas.missing_cli_hint("zaman aşımı") == ""


def test_the_quota_card_does_not_wait_for_a_status_line(env: Env) -> None:
    env.collect()
    assert "durum satırından ilk" not in env.paths.report_html.read_text(encoding="utf-8")
