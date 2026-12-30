"""The log file is shared by the tray, the scheduled collector and commands."""

import logging
import os
from pathlib import Path

from berkut_token_report.collector import SharedLog


def logger(path: Path, name: str) -> tuple[logging.Logger, SharedLog]:
    handler = SharedLog(path, maxBytes=200, backupCount=2, encoding="utf-8", delay=True)
    one = logging.getLogger(name)
    one.propagate = False
    one.addHandler(handler)
    one.setLevel(logging.INFO)
    return one, handler


def test_a_long_running_writer_does_not_keep_the_file_open(tmp_path: Path) -> None:
    path = tmp_path / "collector.log"
    tray, _ = logger(path, "test.tray")
    tray.info("tray started")
    path.rename(tmp_path / "moved.log")  # Windows refuses this while a handle is open
    (tmp_path / "moved.log").rename(path)


def test_two_writers_rotate_the_file(tmp_path: Path) -> None:
    path = tmp_path / "collector.log"
    tray, _ = logger(path, "test.tray2")
    collector, _ = logger(path, "test.collector2")
    tray.info("tray started")
    for number in range(30):
        collector.info("run %d: ok, a line that is long enough to fill the file", number)
    assert (tmp_path / "collector.log.1").exists()
    assert "run 29" in path.read_text(encoding="utf-8")


def test_a_blocked_rotation_keeps_the_record(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "collector.log"
    writer, handler = logger(path, "test.blocked")
    writer.info("x" * 300)

    def refuse(*_args: object) -> None:
        raise PermissionError(32, "being used by another process")

    monkeypatch.setattr(os, "rename", refuse)
    monkeypatch.setattr(handler, "rotator", None)
    writer.info("kept")
    assert "kept" in path.read_text(encoding="utf-8")
