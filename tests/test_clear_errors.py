"""Known trouble (a damaged archive, a broken settings file, a bad backup) is explained, not dumped as a
traceback; the commands that are shown work when they are copied; `collect` says what it did."""

import json
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import claude_usage, cli, codex_usage, collector, diagnostics, launchd, quotas, scheduler, tray
from berkut_token_report.config import Paths, load_settings
from berkut_token_report.dashboard import build
from berkut_token_report.storage import db
from conftest import Env
from helpers import claude_line, write_jsonl

GARBAGE = b"this is not a database " * 400
windows_only = pytest.mark.skipif(sys.platform != "win32", reason="needs PowerShell")


def run(env: Env, *args: str) -> int:
    return cli.main(["--home", str(env.paths.home), *args])


def good_backup(env: Env, name: str = "archive-20260101.db") -> Path:
    env.collect(backup=False)
    with env.db() as conn:
        return db.backup(conn, env.paths.backups / name)


@pytest.mark.parametrize("command", [["collect"], ["collect", "--full"], ["report"], ["backup"], ["shadow"]])
def test_a_damaged_archive_names_the_file_and_the_way_back(
    env: Env, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture, command: list[str]
) -> None:
    good = good_backup(env)
    newer = env.paths.backups / "archive-20260102.db"
    newer.write_bytes(GARBAGE)  # newer, but damaged as well: it must not be recommended
    env.paths.db.write_bytes(GARBAGE)
    capsys.readouterr()
    assert run(env, *command) == collector.EXIT_FAILED
    err = capsys.readouterr().err
    assert "Arşiv bozuk" in err and str(env.paths.db) in err and "Traceback" not in err
    assert str(good) in err and str(newer) not in err and " restore " in err
    assert env.paths.db.read_bytes() == GARBAGE  # not deleted, recreated or restored on its own
    assert "Traceback" in caplog.text


def test_without_a_valid_backup_none_is_promised(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect(backup=False)
    env.paths.db.write_bytes(GARBAGE)
    assert run(env, "collect") == collector.EXIT_FAILED
    err = capsys.readouterr().err
    assert "Geçerli yedek bulunamadı" in err and " restore " not in err


def test_damage_inside_the_archive_is_not_blamed_on_a_provider(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    write_jsonl(env.claude / "proj" / "s.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5)])
    good_backup(env)
    data = bytearray(env.paths.db.read_bytes())
    size = int.from_bytes(data[16:18], "big")
    data[size:] = b"\xff" * (len(data) - size)  # the header and the schema page stay readable
    for suffix in ("-wal", "-shm"):
        env.paths.db.with_name(env.paths.db.name + suffix).unlink(missing_ok=True)
    env.paths.db.write_bytes(data)
    assert run(env, "collect") == collector.EXIT_FAILED
    assert "Arşiv bozuk" in capsys.readouterr().err


def test_an_emptied_archive_is_not_replaced_by_a_new_one(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    good = good_backup(env)
    for suffix in ("-wal", "-shm"):
        env.paths.db.with_name(env.paths.db.name + suffix).unlink(missing_ok=True)
    env.paths.db.write_bytes(b"")
    assert run(env, "collect") == collector.EXIT_FAILED
    assert str(good) in capsys.readouterr().err
    assert env.paths.db.stat().st_size == 0


def test_a_busy_archive_is_not_called_damaged(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect()
    holder = sqlite3.connect(env.paths.db, isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        assert run(env, "collect") == collector.EXIT_FAILED
    finally:
        holder.close()
    err = capsys.readouterr().err
    assert "kullanılıyor" in err and "bozuk" not in err.lower() and "restore" not in err


def test_an_unexpected_error_is_not_dressed_up(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    foreign = env.paths.home / "other.db"  # e.g. a damaged database of another tool
    foreign.write_bytes(GARBAGE)

    def broken(*_args: object, **_kw: object) -> None:
        sqlite3.connect(foreign).execute("SELECT * FROM sqlite_master")

    monkeypatch.setattr(build, "write_report", broken)
    with pytest.raises(sqlite3.DatabaseError):
        run(env, "report")
    monkeypatch.setattr(build, "write_report", lambda *_a, **_k: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run(env, "report")


@pytest.mark.parametrize(
    "text, expected",
    [
        ('{\n  "timezone": "",\n  "backup_keep" 14\n}', "satır 3, sütun 17"),
        ('{"timezone": "Europe/Nowhere"}', "timezone"),
        ('{"stale_after_minutes": "often"}', "stale_after_minutes"),
        ('{"providers": null}', "providers"),
        ("[]", "JSON nesnesi"),
    ],
)
def test_broken_settings_say_where(env: Env, capsys: pytest.CaptureFixture[str], text: str, expected: str) -> None:
    env.collect()
    env.paths.settings.write_text(text, encoding="utf-8")
    assert run(env, "collect") == collector.EXIT_FAILED
    err = capsys.readouterr().err
    assert str(env.paths.settings) in err and expected in err and "Traceback" not in err
    assert env.paths.settings.read_text(encoding="utf-8") == text
    with pytest.raises(ValueError):
        load_settings(env.paths)


def test_settings_saved_with_a_byte_order_mark_are_read(env: Env) -> None:
    env.collect()
    env.paths.settings.write_text('{"stale_after_minutes": 7}', encoding="utf-8-sig")
    assert load_settings(env.paths).stale_after_minutes == 7


def test_doctor_goes_on_after_broken_files(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    good = good_backup(env)
    env.paths.db.write_bytes(GARBAGE)
    env.paths.settings.write_text("{", encoding="utf-8")
    assert run(env, "doctor") == 1
    out = capsys.readouterr().out
    assert "Arşiv bozuk" in out and "satır 1" in out and f"Son yedek   : {good}" in out and "Shadow" in out
    env.paths.db.unlink()
    assert run(env, "doctor") == 1
    out = capsys.readouterr().out
    assert "YOK" in out and "Son yedek" in out
    assert not env.paths.db.exists()


@pytest.mark.parametrize("content", [None, GARBAGE, b""])
def test_a_bad_backup_changes_nothing(env: Env, capsys: pytest.CaptureFixture[str], content: bytes | None) -> None:
    good = good_backup(env)
    bad = env.paths.home / "bad.db"
    if content is not None:
        bad.write_bytes(content)
    before = env.count()
    assert run(env, "restore", str(bad)) == collector.EXIT_FAILED
    err = capsys.readouterr().err
    assert str(bad) in err and str(good) in err and "Traceback" not in err
    assert env.count() == before and bad.exists() == (content is not None)


def test_the_tray_names_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    err = "Arşiv bozuk: archive.db\n  Dosya: C:\\work\\archive.db\n"
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 2, "", err))
    assert tray.update_now() == "Güncelleme başarısız (Arşiv bozuk: archive.db); ayrıntı Tanılama'da."


# --- collect -------------------------------------------------------------------------------------


def test_collect_says_what_it_did(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    lines = [claude_line(f"m{i}", f"r{i}", "2026-12-01T10:00:00Z", inp=5) for i in (1, 2)]
    write_jsonl(env.claude / "proj" / "s.jsonl", lines)
    assert run(env, "collect", "--full") == 0
    out = capsys.readouterr().out
    assert re.search(r"Sonuç +: tamam, [\d.]+ sn", out) and re.search(r"Yeni kayıt +: 2\b", out)
    assert str(env.paths.report_html) in out and "Uyarı" not in out
    with (env.claude / "proj" / "s.jsonl").open("a", encoding="utf-8") as handle:
        handle.write('{"type":"assistant","message":{"usage": broken\n')
    assert run(env, "collect") == collector.EXIT_PARTIAL
    out = capsys.readouterr().out
    assert "Sonuç       : eksik" in out and "claude: 1 kayıt okunamadı" in out


def test_collect_says_why_it_did_nothing(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect()
    with collector.single_instance(env.paths.lock):
        assert run(env, "collect") == collector.EXIT_BUSY
    assert "Başka bir toplayıcı çalışıyor" in capsys.readouterr().err
    env.paths.pause_flag.touch()
    assert run(env, "collect") == collector.EXIT_PAUSED
    err = capsys.readouterr().err
    assert "duraklatılmış" in err and "pause --off" in err


def test_a_long_read_shows_that_it_is_running(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(cli, "FIRST_SIGN_SECONDS", 0.05)

    def refresh(*_args: object, **_kw: object) -> dict[str, str]:
        time.sleep(0.4)
        return {}

    monkeypatch.setattr(quotas, "refresh", refresh)
    assert run(env, "collect") == 0
    assert "Kayıtlar okunuyor" in capsys.readouterr().out


def test_the_scheduled_run_has_no_console(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    assert run(env, "collect") == 0
    env.paths.db.write_bytes(GARBAGE)
    assert run(env, "collect") == collector.EXIT_FAILED
    assert "Arşiv bozuk" in caplog.text


def failing_codex(monkeypatch: pytest.MonkeyPatch, claude: str) -> None:
    def refresh(conn: sqlite3.Connection, *_args: object, **_kw: object) -> dict[str, str]:
        with db.transaction(conn):
            db.meta_set(conn, "quota_error:codex", "zaman aşımı")
            db.meta_set(conn, "quota_error:claude_auto", "" if claude == quotas.ASKED else "TimeoutExpired")
        return {"claude": claude, "codex": quotas.FAILED}

    monkeypatch.setattr(quotas, "refresh", refresh)


def test_collect_now_gives_the_reasons_and_the_tray_still_reads_it(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    failing_codex(monkeypatch, quotas.ASKED)
    assert run(env, "collect", "--now") == 0  # one answered
    out = capsys.readouterr().out
    assert "kota claude: soruldu\nkota codex: hata\n" in out and "codex: zaman aşımı" in out
    failing_codex(monkeypatch, quotas.FAILED)
    assert run(env, "collect", "--now") == collector.EXIT_PARTIAL
    out = capsys.readouterr().out
    assert "claude: zaman aşımı" in out and "hiçbiri" in out
    with env.db() as conn:  # the collection itself was complete
        assert conn.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0] == "ok"
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, collector.EXIT_PARTIAL, out, "")
    )
    assert tray.update_now().endswith("Kota okunamadı, son ölçüm duruyor: Claude, Codex.")


# --- commands on the page -------------------------------------------------------------------------


def page_settings(env: Env) -> dict[str, Any]:
    text = env.paths.report_data.read_text(encoding="utf-8")
    data = json.loads(text[len("window.__TR_DATA__=") : text.index(";window.__TR_UPDATE__")])
    return dict(data["settings"])


def powershell(line: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["powershell", "-NoProfile", "-Command", line], capture_output=True, text=True, errors="replace", cwd=cwd,
        env=scheduler.powershell_env({"PYTHONIOENCODING": "utf-8"}), check=False,
    )  # fmt: skip


@windows_only
@pytest.mark.parametrize("installed", [False, True])
def test_a_copied_command_runs_in_powershell(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, installed: bool) -> None:
    home = tmp_path / "Çiğdem O'Şey $x 100%" / "veri"
    env = Env(src=tmp_path / "src", paths=Paths.at(home))
    env.src.mkdir()
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_SOURCE_HOME", str(env.src))
    env.collect()
    if installed:
        runtime = home / "runtime-20260101-000000"
        (runtime / "Scripts").mkdir(parents=True)
        venv = Path(sys.executable).parents[1]
        shutil.copy(venv / "pyvenv.cfg", runtime)
        shutil.copy(sys.executable, runtime / "Scripts" / "python.exe")
        monkeypatch.setenv("PYTHONPATH", str(venv / "Lib" / "site-packages") + ";" + str(Path(cli.__file__).parents[1]))
        scheduler.write_launcher(env.paths, runtime / "Scripts" / "pythonw.exe")
        env.collect()
    command = page_settings(env)["command"]
    assert ("runtime-" not in command) and (("berkut-token-report.cmd" in command) == installed)
    monkeypatch.delenv("BERKUT_TOKEN_REPORT_HOME")  # a user's own window does not have it
    done = powershell(command + " status; exit $LASTEXITCODE", tmp_path)
    assert done.returncode == 0 and '"last_run"' in done.stdout, done.stderr

    backup = home / "backups" / "archive-20260101.db"
    with env.db() as conn:
        db.backup(conn, backup)
    env.paths.db.write_bytes(GARBAGE)
    failed = powershell(command + " collect; exit $LASTEXITCODE", tmp_path)
    assert failed.returncode == collector.EXIT_FAILED
    shown = scheduler.command(env.paths, "restore", str(backup))
    assert powershell(shown + "; exit $LASTEXITCODE", tmp_path).returncode == 0
    assert env.count() == 0  # readable again


def test_a_launcher_to_a_deleted_runtime_is_not_shown(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    python = env.paths.home / "runtime-20260101-000000" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    scheduler.write_launcher(env.paths, python)
    assert scheduler.LAUNCHER in scheduler.command(env.paths)
    python.unlink()
    assert scheduler.LAUNCHER not in scheduler.command(env.paths)


def test_every_command_is_listed_on_the_page(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    listed = page[page.index("const CMDS") : page.index("TABFN.settings")]
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    names = re.search(r"\{([a-z,]+)\}", capsys.readouterr().out)
    assert names
    for name in names.group(1).split(","):
        assert name == "install" or re.search(rf"\[(?:tr\()?['\"]{name}\b", listed), (
            name
        )  # `install` runs only from the source folder
    assert "'berkut-token-report " not in page  # that short name is not on PATH


def test_the_cost_tab_repeats_no_quota_percentage(env: Env) -> None:
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    cost_tab = page[page.index("TABFN.cost") : page.index("/* ================= 8. Quota")]
    assert "used_percent" not in cost_tab and "#quota" in cost_tab


# --- Other systems ----------------------------------------------------------------------------------------


def test_an_unsupported_system_says_that_quota_is_not_asked(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("BERKUT_TOKEN_REPORT_SOURCE_HOME")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(collector, "_lock", lambda _handle: None)  # fcntl does not exist on Windows
    monkeypatch.setattr(quotas, "query_agy", lambda *_a: pytest.fail("off by default"))
    assert env.collect(manual=True) == 0
    assert "yalnız Windows" in capsys.readouterr().out
    assert page_settings(env)["quota_unasked"] == "platform"
    with env.db() as conn:
        db.backup(conn, env.paths.backups / "archive-20260101.db")
    assert diagnostics.run(env.paths) == 0
    out = capsys.readouterr().out
    assert "yalnız Windows" in out and "denetlenemedi" in out and "Sorun bulunmadı" not in out


def test_a_mac_asks_for_quota_and_checks_its_job(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("BERKUT_TOKEN_REPORT_SOURCE_HOME")
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(collector, "_lock", lambda _handle: None)  # fcntl does not exist on Windows
    unused: dict[str, float | None] = {"used_percentage": 0, "resets_at": None}
    reading = claude_usage.Reading({"five_hour": unused, "seven_day": unused}, 1_800_000_000.0)
    monkeypatch.setattr(claude_usage, "query", lambda *_a: reading)
    monkeypatch.setattr(codex_usage, "query", lambda *_a: {"rateLimits": {}, "ordinaryUsageAllowed": False})
    assert env.collect(manual=True) == 0
    out = capsys.readouterr().out
    assert "kota claude: soruldu" in out and "kota codex: soruldu" in out and "sorulmuyor" not in out
    assert page_settings(env)["quota_unasked"] == "" and page_settings(env)["has_tray"] is False
    with env.db() as conn:
        db.backup(conn, env.paths.backups / "archive-20260101.db")
    monkeypatch.setattr(launchd, "check", lambda: ("yüklü", []))
    assert diagnostics.run(env.paths) == 0
    out = capsys.readouterr().out
    assert "sorulmuyor" not in out and "com.berkuttokenreport.collector: yüklü" in out and "Sorun bulunmadı" in out
    monkeypatch.setattr(launchd, "check", lambda: ("yüklü değil", ["görev yok"]))
    assert diagnostics.run(env.paths) == 1
    assert "  - görev yok" in capsys.readouterr().out
