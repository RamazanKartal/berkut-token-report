"""Every way a shadow run can end leaves a result: passed, failed, skipped, or cut short."""

from __future__ import annotations

import json
from datetime import date, timedelta
from typing import Any

import pytest

from berkut_token_report import collector, diagnostics, shadow
from conftest import Env


def _results(env: Env) -> list[dict[str, Any]]:
    return [json.loads(p.read_text(encoding="utf-8")) for p in shadow.result_files(env.paths)]


def _day(env: Env, day: date, **fields: Any) -> None:
    """A result as earlier versions wrote it, unless `fields` say otherwise."""
    env.paths.shadow.mkdir(parents=True, exist_ok=True)
    zero = {"events": 0, "tokens": 0}
    data = {"date": day.isoformat(), "passed": True, "archive": zero, "full_scan": zero, "missing_in_archive": zero,
            "different": zero, "only_in_archive": zero, "full_scan_seconds": 1} | fields  # fmt: skip
    (env.paths.shadow / f"{day.isoformat()}-090000.json").write_text(json.dumps(data), encoding="utf-8")


def _crash(*_args: object, **_kw: object) -> int:
    raise RuntimeError("disk kapandı")


def test_a_crash_is_a_failed_result_and_is_logged(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:  # fmt: skip
    for offset in range(7, 0, -1):
        _day(env, date.today() - timedelta(days=offset))
    assert shadow.report(env.paths) == 0
    with monkeypatch.context() as patch:
        patch.setattr(collector, "run_locked", _crash)
        with pytest.raises(RuntimeError):
            shadow.run(env.paths)
    assert len(_results(env)) == 8
    last = _results(env)[-1]
    assert last["passed"] is False and "disk kapandı" in last["reason"]
    assert "disk kapandı" in caplog.text  # the logger that writes logs/collector.log
    capsys.readouterr()
    assert shadow.report(env.paths) == 1
    out = capsys.readouterr().out
    assert "0 / 7" in out and "disk kapandı" in out


def test_a_collector_that_reports_failure_is_a_failed_result(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(collector, "run_locked", lambda *a, **k: collector.EXIT_FAILED)
    assert shadow.run(env.paths) == collector.EXIT_FAILED
    assert [r["passed"] for r in _results(env)] == [False]


def test_paused_and_busy_runs_are_shown_as_skipped(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.collect() == 0
    env.paths.pause_flag.touch()
    assert shadow.run(env.paths) == collector.EXIT_PAUSED
    env.paths.pause_flag.unlink()

    def busy(*_args: object, **_kw: object) -> None:
        raise collector.Busy("başka bir toplayıcı çalışıyor")

    with monkeypatch.context() as patch:
        patch.setattr(collector, "single_instance", busy)
        assert shadow.run(env.paths) == collector.EXIT_BUSY
    capsys.readouterr()
    assert shadow.report(env.paths) == 1
    out = capsys.readouterr().out
    assert out.count("ATLANDI") == 2 and "0 / 7" in out
    assert "kalan/okunamayan: 0" in out  # skipped is neither a pass nor a failure


def test_a_skipped_day_neither_counts_nor_resets(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    first = date.today() - timedelta(days=9)
    for offset in range(9):
        if offset == 3:
            skipped = {"date": (first + timedelta(days=3)).isoformat(), "outcome": "skipped", "passed": False,
                       "reason": "takip duraklatıldı"}  # fmt: skip
            name = f"{skipped['date']}-133000.json"
            (env.paths.shadow / name).write_text(json.dumps(skipped), encoding="utf-8")
        elif offset != 5:
            _day(env, first + timedelta(days=offset))
    assert shadow.report(env.paths) == 0  # seven distinct passing days
    out = capsys.readouterr().out
    assert "7 / 7" in out
    gaps = next(line for line in out.splitlines() if "sonucu olmayan gün" in line)
    assert ": 2 " in gaps  # the skipped day and the day without any file
    assert all((first + timedelta(days=d)).isoformat() in gaps for d in (3, 5))


def test_a_run_that_was_killed_is_recorded_by_the_next_one(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, bytes] = {}

    def working(_paths: object) -> int:
        seen.update({p.name: p.read_bytes() for p in env.paths.shadow.iterdir()})
        return 0

    monkeypatch.setattr(shadow, "_run_locked", working)
    assert shadow.run(env.paths) == 0
    assert len(seen) == 1 and _results(env) == []  # a run that is still going is not a result yet
    for name, data in seen.items():  # what a kill in the middle would have left on the disk
        (env.paths.shadow / name).write_bytes(data)
    assert shadow.run(env.paths) == 0
    assert [(r["outcome"], r["passed"]) for r in _results(env)] == [("failed", False)]
    assert "yarıda" in _results(env)[0]["reason"]


def test_doctor_reports_a_failure_also_when_a_later_run_was_skipped(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert env.collect() == 0
    _day(env, date.today() - timedelta(days=1), passed=False)
    env.paths.pause_flag.touch()
    shadow.run(env.paths)
    env.paths.pause_flag.unlink()
    capsys.readouterr()
    assert diagnostics.run(env.paths) == 1
    out = capsys.readouterr().out
    assert "son shadow karşılaştırması kaldı" in out and "atlandı" in out


def test_the_report_says_what_seven_days_do_not_prove(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    for offset in range(7):
        _day(env, date.today() - timedelta(days=offset))
    assert shadow.report(env.paths) == 0
    assert "faturasıyla eşitlik demek değildir" in capsys.readouterr().out
