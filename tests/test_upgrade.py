"""Windows upgrade failures with fake tasks, links and runtimes only."""

import subprocess
import time
from pathlib import Path

import pytest

from helpers import pretend_windows
from tokenraporu import scheduler as sc
from tokenraporu.config import Paths


@pytest.mark.parametrize("failure", ["shadow", "tray", "shortcut", "start", "interrupt", "ok"])
def test_upgrade_restores_tasks_and_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str) -> None:
    paths = Paths.at(tmp_path)
    old = tmp_path / "runtime-old"
    old.mkdir()
    (old / "TAMAM").write_text("old")
    new = tmp_path / "runtime-new" / "Scripts" / "pythonw.exe"
    new.parent.mkdir(parents=True)
    desktop = tmp_path / sc.SHORTCUT
    desktop.write_bytes(b"old-link")
    startup = tmp_path / sc.STARTUP_SHORTCUT
    startup.write_bytes(b"old-startup")
    originals = {task: "old-" + task for task in (sc.TASK_COLLECT, sc.TASK_SHADOW, sc.TASK_TRAY)}
    tasks = originals.copy()
    calls: list[list[str]] = []

    def register(name: str, xml: str) -> bool:
        if not xml.startswith("old-"):
            if failure == "interrupt" and name == sc.TASK_SHADOW:
                raise KeyboardInterrupt
            if failure == "shadow" and name == sc.TASK_SHADOW or failure == "tray" and name == sc.TASK_TRAY:
                return False
        tasks[name] = xml
        return True

    def link(*args: object, **kwargs: object) -> bool:
        desktop.write_bytes(b"new")
        return failure != "shortcut"

    def sch(*args: str) -> subprocess.CompletedProcess[str]:
        bad = args[0] == "/Run" and failure == "start" and tasks != originals
        return subprocess.CompletedProcess(args, int(bad), "", "")

    def run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    pretend_windows(monkeypatch)
    monkeypatch.setattr(sc, "foreign_write_access", lambda targets: [])
    monkeypatch.setattr(sc, "acl_targets", lambda *args: [])
    monkeypatch.setattr(sc, "deploy_runtime", lambda paths: new)
    monkeypatch.setattr(sc, "_folder", lambda name: tmp_path)
    monkeypatch.setattr(sc, "_task_snapshot", lambda: tasks.copy())
    monkeypatch.setattr(sc, "_register", register)
    monkeypatch.setattr(sc, "_shortcut", link)
    monkeypatch.setattr(sc, "_schtasks", sch)
    monkeypatch.setattr(sc, "tray_problem", lambda python, home: None)
    monkeypatch.setattr(sc, "task_states", lambda: {sc.TASK_TRAY: "durum Running; son sonuç 0x00041301"})
    monkeypatch.setattr(sc, "task_xml", lambda *args, **kw: "new")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(subprocess, "run", run)
    paths.db.touch()
    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            sc.install(paths, tray=True, shortcut=True)
    else:
        assert sc.install(paths, tray=True, shortcut=True) == int(failure != "ok")
    assert (old / "TAMAM").read_text() == "old"
    assert not (tmp_path / "install.pending").exists()
    if failure in ("ok", "start"):  # a tray that does not start is reported, but the new collector stays
        assert set(tasks.values()) == {"new"}
        assert len(calls) == 1 and calls[0][-2:] == ["collect", "--full"]
        assert (new.parent.parent / "TAMAM").exists()
    else:
        assert not calls and tasks == originals
        assert desktop.read_bytes() == b"old-link"
        assert startup.read_bytes() == b"old-startup"
        assert not (new.parent.parent / "TAMAM").exists()


def test_recovery_retries_after_failed_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sc, "_task_snapshot", lambda: {sc.TASK_COLLECT: "old"})
    sc._snapshot(tmp_path, False, False)
    monkeypatch.setattr(sc, "_register", lambda *args: False)
    with pytest.raises(RuntimeError, match="eksik"):
        sc._recover(tmp_path)
    assert (tmp_path / "install.pending").exists()
    monkeypatch.setattr(sc, "_register", lambda *args: True)
    sc._recover(tmp_path)
    assert not (tmp_path / "install.pending").exists()
