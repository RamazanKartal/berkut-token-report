"""Seven distinct successful days since the most recent unusable result."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from berkut_token_report import shadow
from conftest import Env


def _result(folder: Path, day: date, suffix: str, passed: bool) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    zero = {"events": 0, "tokens": 0}
    data = {"date": day.isoformat(), "passed": passed, "archive": zero, "full_scan": zero,
            "missing_in_archive": zero, "different": zero, "only_in_archive": zero,
            "full_scan_seconds": 1}  # fmt: skip
    path = folder / f"{day.isoformat()}-{suffix}.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


@pytest.mark.parametrize("earlier", ["failed", "damaged"])
def test_seven_new_days_after_failure_complete_a_new_period(
    env: Env, earlier: str, capsys: pytest.CaptureFixture[str]
) -> None:
    first = date(2026, 12, 1)
    old = _result(env.paths.shadow, first, "090000", False)
    if earlier == "damaged":
        old.write_text("{", encoding="utf-8")
    for offset in range(1, 8):
        _result(env.paths.shadow, first + timedelta(days=offset), "090000", True)
    assert shadow.report(env.paths) == 0
    output = capsys.readouterr().out
    assert "2026-12-02" in output
    assert "7 / 7" in output


def test_new_failure_resets_period_and_same_day_does_not_add_a_day(env: Env) -> None:
    first = date(2026, 12, 1)
    for offset in range(7):
        _result(env.paths.shadow, first + timedelta(days=offset), "090000", True)
    assert shadow.report(env.paths) == 0
    _result(env.paths.shadow, first + timedelta(days=7), "090000", False)
    assert shadow.report(env.paths) == 1
    for offset in range(8, 14):
        _result(env.paths.shadow, first + timedelta(days=offset), "090000", True)
    _result(env.paths.shadow, first + timedelta(days=13), "130000", True)
    assert shadow.report(env.paths) == 1
    _result(env.paths.shadow, first + timedelta(days=14), "090000", True)
    assert shadow.report(env.paths) == 0
