"""The way from 1.0.0b1 and 1.0.0b2, whose folder, tasks and files had Turkish names."""

from __future__ import annotations

import json
import plistlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

from berkut_token_report import collector, launchd, legacy, scheduler
from berkut_token_report.config import Paths, ensure_home
from berkut_token_report.storage import db
from conftest import Env
from helpers import claude_line, write_jsonl
from test_launchd import FakeLaunchd, mac  # noqa: F401  (a fixture)

OTHER = "tokenraporu-2.0.0.dist-info"  # another program in the same folder


def earlier(env: Env, package: str = "berkut_token_report-1.0.0b2.dist-info") -> Path:
    """An installed earlier version with three records, as it looks on this disk."""
    old = Path.home() / legacy.HOME
    source = Paths.at(old)
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [claude_line(f"m{i}", f"r{i}", "2026-12-16T10:00:00Z", inp=10, out=5) for i in range(3)],
    )
    assert collector.run(paths=source) == collector.EXIT_OK
    for now, then in (("archive.db", "arsiv.db"), ("settings.json", "ayarlar.json")):
        (old / now).rename(old / then)
    (old / "ayarlar.json").write_text(json.dumps({"collect_minutes": 30}), encoding="utf-8")
    (old / "fiyat-ek.json").write_text('{"entries": []}', encoding="utf-8")
    (old / "shadow" / "2026-12-16-133000.json").write_text("{}", encoding="utf-8")
    (old / "tokenraporu.cmd").write_text("old", encoding="utf-8")
    (old / "tokenraporu").write_text("old", encoding="utf-8")
    runtime = old / "runtime-20260101-000000"
    (runtime / "Lib" / "site-packages" / package).mkdir(parents=True)
    (runtime / "Scripts").mkdir()
    (runtime / "Scripts" / "pythonw.exe").touch()
    (runtime / legacy.READY).touch()
    return old


def link_to(home: Path) -> bytes:
    return b"\x4c\x00\x00" + f'-m tokenraporu --home "{home}" open\0'.encode("utf-16-le")


class Windows:
    """Task Scheduler and the two shortcut folders, in memory."""

    def __init__(self, env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tasks: dict[str, str] = {}
        self.refuse = ""
        self.folder = env.src.parent / "links"
        self.folder.mkdir()
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(scheduler, "foreign_write_access", lambda _targets: [])
        monkeypatch.setattr(scheduler, "deploy_runtime", self.deploy)
        monkeypatch.setattr(scheduler, "_folder", lambda _name: self.folder)
        monkeypatch.setattr(scheduler, "_task_snapshot", self.snapshot)
        monkeypatch.setattr(scheduler, "_register", self.register)
        monkeypatch.setattr(scheduler, "_schtasks", self.schtasks)
        monkeypatch.setattr(scheduler, "_shortcut", lambda *_a, **_k: True)
        monkeypatch.setattr(scheduler, "full_scan", lambda *_a: 0)
        monkeypatch.setattr(scheduler, "_running", lambda _folder: False)

    def deploy(self, paths: Paths) -> Path:
        python = paths.home / "runtime-20260202-000000" / "Scripts" / "pythonw.exe"
        python.parent.mkdir(parents=True)
        python.touch()
        return python

    def snapshot(
        self, names: tuple[str, ...] = (scheduler.TASK_COLLECT, scheduler.TASK_SHADOW, scheduler.TASK_TRAY)
    ) -> dict[str, str]:
        return {name: xml for name, xml in self.tasks.items() if name in names}

    def register(self, name: str, xml: str) -> bool:
        if name == self.refuse:
            return False
        self.tasks[name] = xml
        return True

    def schtasks(self, *args: str) -> subprocess.CompletedProcess[str]:
        code = 0 if args[2] in self.tasks and args[2] != self.refuse else 1
        if args[0] == "/Delete" and code == 0:
            del self.tasks[args[2]]
        return subprocess.CompletedProcess(list(args), code, "", "refused")

    def old_tasks(self, home: Path) -> None:
        for name in legacy.TASKS:
            self.tasks[name] = f'<Task>--home "{home}" collect</Task>'


@pytest.fixture
def windows(env: Env, monkeypatch: pytest.MonkeyPatch) -> Windows:
    if sys.platform != "win32":
        pytest.skip("paths and shortcuts of Windows")
    return Windows(env, monkeypatch)


def install(env: Env) -> int:
    return scheduler.install(env.paths, tray=False, shortcut=False)


NEW = {scheduler.TASK_COLLECT, scheduler.TASK_SHADOW}


def test_everything_moves_and_the_old_folder_stays(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (windows.folder / scheduler.STARTUP_SHORTCUT).write_bytes(link_to(old))
    before = (old / "arsiv.db").read_bytes()
    assert install(env) == 0
    assert set(windows.tasks) == NEW and not list(windows.folder.iterdir())
    assert env.count("claude") == 3
    assert json.loads(env.paths.settings.read_text(encoding="utf-8"))["collect_minutes"] == 30
    assert env.paths.pricing_override.exists() and (env.paths.shadow / "2026-12-16-133000.json").exists()
    assert (old / "arsiv.db").read_bytes() == before and (old / "ayarlar.json").exists()
    assert not (env.paths.home / legacy.PENDING).exists()
    out = capsys.readouterr().out
    assert str(env.paths.home) in out and str(old) in out


def test_the_next_update_takes_nothing_again(env: Env, windows: Windows, monkeypatch: pytest.MonkeyPatch) -> None:
    windows.old_tasks(earlier(env))
    assert install(env) == 0
    with env.db() as conn:
        conn.execute("DELETE FROM events WHERE rowid = (SELECT MIN(rowid) FROM events)")
    env.paths.settings.write_text('{"collect_minutes": 15}', encoding="utf-8")
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    assert install(env) == 0
    assert env.count("claude") == 2 and "15" in env.paths.settings.read_text(encoding="utf-8")


def test_a_failed_install_leaves_the_old_one_working_and_copies_again(env: Env, windows: Windows) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    windows.refuse = scheduler.TASK_SHADOW
    assert install(env) == 1
    assert set(windows.tasks) == set(legacy.TASKS)
    conn = sqlite3.connect(old / "arsiv.db")  # the old version goes on counting
    conn.execute("DELETE FROM events WHERE rowid = (SELECT MIN(rowid) FROM events)")
    conn.commit()
    conn.close()
    windows.refuse = ""
    assert install(env) == 0
    assert set(windows.tasks) == NEW and env.count("claude") == 2


def test_a_damaged_archive_stops_the_install_and_changes_nothing(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (old / "arsiv.db").write_bytes(b"not a database" * 100)
    assert install(env) == 1
    assert set(windows.tasks) == set(legacy.TASKS) and not env.paths.db.exists()
    assert "kopyalanamadı" in capsys.readouterr().err


def test_another_program_in_the_same_folder_is_never_touched(env: Env, windows: Windows) -> None:
    old = earlier(env, OTHER)
    windows.old_tasks(old)
    before = {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}
    assert install(env) == 0
    assert set(windows.tasks) == NEW | set(legacy.TASKS) and not env.paths.db.exists()
    assert {p: p.read_bytes() for p in old.rglob("*") if p.is_file()} == before


def test_a_task_of_another_folder_stays(env: Env, windows: Windows) -> None:
    earlier(env)
    windows.old_tasks(Path("D:/elsewhere"))
    assert install(env) == 0
    assert set(windows.tasks) == NEW | set(legacy.TASKS)


def test_a_task_that_cannot_be_removed_is_named_and_tried_again(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    windows.old_tasks(earlier(env))
    windows.refuse = legacy.TASKS[0]
    assert install(env) == 0
    assert legacy.TASKS[0] in capsys.readouterr().err and legacy.TASKS[0] in windows.tasks
    windows.refuse = ""
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    assert install(env) == 0 and set(windows.tasks) == NEW


def test_an_archive_from_a_run_before_the_install_is_set_aside(env: Env, windows: Windows) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (env.claude / "p" / "a.jsonl").unlink()  # the history is only in the old archive
    assert env.collect() == 0 and env.count() == 0
    assert install(env) == 0
    assert env.count("claude") == 3 and set(windows.tasks) == NEW
    assert list(env.paths.home.glob("archive-before-move-*.db"))
    assert not list(env.paths.home.glob("settings-before-move-*"))  # nobody had changed them


def test_two_histories_in_use_are_both_kept(env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]) -> None:
    assert install(env) == 0
    env.collect()
    old = earlier(env)
    windows.old_tasks(old)
    env.paths.settings.write_text('{"collect_minutes": 15}', encoding="utf-8")
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    assert install(env) == 0
    assert set(windows.tasks) == NEW | set(legacy.TASKS) and "15" in env.paths.settings.read_text(encoding="utf-8")
    said = capsys.readouterr()
    assert "silmeyin" in said.err and "silebilirsiniz" not in said.out


def test_a_stop_between_the_switch_and_the_removal_replaces_nothing(
    env: Env, windows: Windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    windows.old_tasks(earlier(env))
    with monkeypatch.context() as patch:
        patch.setattr(legacy, "finish", lambda *_a: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            install(env)
    assert set(windows.tasks) == NEW | set(legacy.TASKS)
    env.paths.settings.write_text('{"collect_minutes": 15}', encoding="utf-8")
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    assert install(env) == 0
    assert set(windows.tasks) == NEW and "15" in env.paths.settings.read_text(encoding="utf-8")


def test_settings_move_without_an_archive(env: Env, windows: Windows) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (old / "arsiv.db").unlink()
    assert install(env) == 0
    assert json.loads(env.paths.settings.read_text(encoding="utf-8"))["collect_minutes"] == 30


def test_the_folder_comes_from_the_task(env: Env, windows: Windows) -> None:
    moved = env.src.parent / "a & b"
    earlier(env).rename(moved)
    for name in legacy.TASKS:
        windows.tasks[name] = scheduler.task_xml("collect", logon=False, every_minutes=5, daily_at=None, limit="PT1H", description="", home=moved)  # fmt: skip
    assert install(env) == 0
    assert env.count("claude") == 3 and set(windows.tasks) == NEW


def test_a_folder_with_a_longer_name_is_another_one(env: Env, windows: Windows) -> None:
    old = earlier(env)
    windows.old_tasks(old.with_name(old.name + "-v2"))
    assert install(env) == 0
    assert env.count("claude") == 3 and set(windows.tasks) == NEW | set(legacy.TASKS)


def test_shortcuts_of_another_program_stay(env: Env, windows: Windows, monkeypatch: pytest.MonkeyPatch) -> None:
    other = earlier(env, OTHER)
    links = [windows.folder / name for name in (scheduler.SHORTCUT, scheduler.STARTUP_SHORTCUT)]
    for link in links:
        link.write_bytes(link_to(other))
    written: list[str] = []

    def shortcut(*_args: object, name: str = scheduler.SHORTCUT, **_kw: object) -> bool:
        written.append(name)
        return True

    monkeypatch.setattr(scheduler, "_shortcut", shortcut)
    monkeypatch.setattr(scheduler, "_start_tray", lambda *_a: None)
    assert scheduler.install(env.paths, tray=True, shortcut=True) == 0
    assert scheduler.uninstall() == 0
    assert [link.read_bytes() for link in links] == [link_to(other)] * 2 and not written
    links[0].write_bytes(link_to(env.src / "gone"))  # its program no longer exists: free to use
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    assert scheduler.install(env.paths, tray=False, shortcut=True) == 0 and written


def test_an_earlier_version_used_again_after_the_move_is_not_called_useless(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    assert install(env) == 0
    (old / "runtime-20260101-000000").rename(old / "runtime-20260303-000000")  # installed again
    windows.old_tasks(old)
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    capsys.readouterr()
    assert install(env) == 0
    said = capsys.readouterr()
    assert set(windows.tasks) == NEW | set(legacy.TASKS)
    assert "silmeyin" in said.err and "silebilirsiniz" not in said.out


def test_a_stop_before_the_switch_is_complete_copies_again(
    env: Env, windows: Windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    assert install(env) == 0
    (env.paths.home / legacy.DONE).rename(env.paths.home / legacy.PENDING)  # as it is before `finish`
    windows.old_tasks(old)
    env.paths.db.unlink()
    (env.paths.home / "install.pending").write_text("x", encoding="ascii")
    (env.paths.home / "runtime-20260202-000000").rename(env.paths.home / "runtime-20260201-000000")
    monkeypatch.setattr(scheduler, "_recover", lambda home: (home / "install.pending").unlink(missing_ok=True))
    assert install(env) == 0
    assert env.count("claude") == 3 and set(windows.tasks) == NEW


@pytest.mark.skipif(sys.platform != "win32", reason="Windows shortcuts")
@pytest.mark.parametrize("user", ["Ayşe Iğdır", "Šimon", "plain"])
def test_a_real_shortcut_is_read_with_any_user_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str) -> None:
    home, other = tmp_path / user / ".token-raporu", tmp_path / user / ".berkut-token-report"
    python = home / "runtime-20260101-000000" / "Scripts" / "pythonw.exe"
    python.parent.mkdir(parents=True)
    python.touch()
    other.mkdir()
    monkeypatch.setattr(scheduler, "_folder", lambda _name: tmp_path)
    assert scheduler._shortcut("open", python, home)
    link = tmp_path / scheduler.SHORTCUT
    assert scheduler.belongs_to(link, home) and not scheduler.belongs_to(link, other)
    assert not scheduler._free(link, other)
    monkeypatch.setattr(scheduler, "data_home", lambda: other)
    monkeypatch.setattr(scheduler, "_schtasks", lambda *args: subprocess.CompletedProcess(list(args), 1, "", ""))
    assert scheduler.uninstall() == 0 and link.exists()


def test_a_shortcut_that_names_no_folder_is_left_alone(tmp_path: Path) -> None:
    link = tmp_path / "x.lnk"
    link.write_bytes(b"something else")
    assert not scheduler.belongs_to(link, tmp_path) and not scheduler._free(link, tmp_path)


def test_backups_without_an_archive_are_named(env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (old / "arsiv.db").unlink()
    assert install(env) == 0
    said = capsys.readouterr()
    assert "arşiv yok" in said.err and "silebilirsiniz" not in said.out


def test_a_pause_that_was_lifted_after_a_failed_install_does_not_come_back(
    env: Env, windows: Windows, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    (old / "DURAKLATILDI").touch()
    with monkeypatch.context() as patch:
        patch.setattr(scheduler, "_activate", lambda *_a: 1)
        assert install(env) == 1
    assert env.paths.pause_flag.exists()
    (old / "DURAKLATILDI").unlink()
    assert install(env) == 0 and not env.paths.pause_flag.exists()


def test_an_archive_without_a_program_is_named_and_left(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    old = earlier(env)
    (old / "runtime-20260101-000000" / legacy.READY).unlink()
    assert install(env) == 0
    assert str(old) in capsys.readouterr().err and (old / "arsiv.db").exists()


def test_a_folder_shared_with_another_program_is_left(env: Env, windows: Windows) -> None:
    old = earlier(env)
    windows.old_tasks(old)
    other = old / "runtime-20250101-000000"
    (other / "Lib" / "site-packages" / OTHER).mkdir(parents=True)
    (other / legacy.READY).touch()
    assert install(env) == 0 and set(windows.tasks) == NEW | set(legacy.TASKS)


def test_another_new_folder_does_not_get_the_stale_archive(
    env: Env, windows: Windows, capsys: pytest.CaptureFixture[str]
) -> None:
    windows.old_tasks(earlier(env))
    assert install(env) == 0
    capsys.readouterr()
    second = Paths.at(env.src.parent / "second")
    ensure_home(second)
    assert scheduler.install(second, tray=False, shortcut=False) == 0
    assert str(env.paths.home) in capsys.readouterr().err and not (second.home / legacy.DONE).exists()


def test_recovery_leaves_the_shortcut_of_another_program(env: Env, windows: Windows) -> None:
    ensure_home(env.paths)
    scheduler._snapshot(env.paths.home, False, True)  # and then the install was stopped
    link = windows.folder / scheduler.SHORTCUT
    link.write_bytes(link_to(env.src / "other"))
    scheduler._recover(env.paths.home)
    assert link.read_bytes() == link_to(env.src / "other")


@pytest.mark.parametrize("place, free", [("gone", True), ("missing-drive/x", False), ("there", False)])
def test_a_shortcut_is_free_only_when_its_folder_was_deleted(tmp_path: Path, place: str, free: bool) -> None:
    (tmp_path / "there").mkdir()
    link = tmp_path / "x.lnk"
    link.write_bytes(link_to(tmp_path / place))
    assert scheduler._free(link, tmp_path / "ours") is free


def test_own_prices_in_use_survive_a_second_copy(env: Env, windows: Windows) -> None:
    old = earlier(env)
    ensure_home(env.paths)
    assert legacy.copy(old, env.paths)  # and then the install was stopped, with its program already active
    (env.paths.home / "runtime-20260202-000000").mkdir()
    (env.paths.home / "runtime-20260202-000000" / "READY").touch()
    env.paths.pricing_override.write_text("{}", encoding="utf-8")
    (old / "runtime-20260101-000000").rename(old / "runtime-20260303-000000")
    assert legacy.copy(old, env.paths) and env.paths.pricing_override.exists()


def test_a_shortcut_cut_off_while_it_was_written_is_restored(env: Env, windows: Windows) -> None:
    ensure_home(env.paths)
    link = windows.folder / scheduler.SHORTCUT
    link.write_bytes(link_to(env.paths.home))
    scheduler._snapshot(env.paths.home, False, True)
    link.write_bytes(b"")
    assert scheduler._free(link, env.paths.home)
    scheduler._recover(env.paths.home)
    assert link.read_bytes() == link_to(env.paths.home)


def test_the_old_folder_cannot_be_the_new_one(env: Env, windows: Windows) -> None:
    old = earlier(env)
    assert scheduler.install(Paths.at(old), tray=False, shortcut=False) == 1


def test_an_earlier_folder_elsewhere_is_found(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    moved = env.src.parent / "moved"
    earlier(env).rename(moved)
    assert legacy.find() is None
    monkeypatch.setenv(legacy.ENV_HOME, str(moved))
    assert legacy.find() == moved


def test_the_old_command_reaches_the_new_program(env: Env, windows: Windows) -> None:
    old = earlier(env)
    paths = Paths.at(Path.home() / ".berkut-token-report")
    assert scheduler.install(paths, tray=False, shortcut=False) == 0
    text = (old / "tokenraporu.cmd").read_bytes()
    assert text == b'@"%~dp0..\\.berkut-token-report\\berkut-token-report.cmd" %*\r\n'


class TwoJobs(FakeLaunchd):
    """The old job beside the one this program loads."""

    def __init__(self) -> None:
        super().__init__()
        self.old = True

    def __call__(self, *args: str) -> subprocess.CompletedProcess[str]:
        if args[-1].endswith(legacy.LAUNCHD_LABEL) and args[0] in ("print", "bootout"):
            code = 0 if self.old else launchd.NOT_FOUND
            self.old = self.old and args[0] != "bootout"
            return subprocess.CompletedProcess(list(args), code, "", "")
        return super().__call__(*args)


def test_the_mac_job_moves(env: Env, mac: FakeLaunchd, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    jobs = TwoJobs()
    monkeypatch.setattr(launchd, "_launchctl", jobs)
    scans: list[Path] = []

    def scan(_paths: Paths, python: Path) -> int:
        scans.append(python)
        return 0

    monkeypatch.setattr(scheduler, "full_scan", scan)
    old = earlier(env)
    plist = launchd.plist_path(legacy.LAUNCHD_LABEL)
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(
        plistlib.dumps({"Label": legacy.LAUNCHD_LABEL, "ProgramArguments": ["python", "--home", str(old), "collect"]})
    )
    paths = Paths.at(Path.home() / ".berkut-token-report")
    assert scheduler.install(paths, tray=False, shortcut=False) == 0
    assert jobs.loaded and not jobs.old and not plist.exists() and launchd.plist_path().exists()
    assert scans  # the copied archive is read again in full, like after every update
    conn = db.connect(paths.db, readonly=True)
    assert conn.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 3
    conn.close()
    assert (old / "tokenraporu").read_text(encoding="utf-8").startswith("#!/bin/sh\n")
