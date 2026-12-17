"""The pace and the other common settings, changed from the tray or the command line; one extra try after a timeout."""

from __future__ import annotations

import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import claude_usage, cli, codex_usage, collector, options, quotas, tray
from berkut_token_report.config import Settings, SettingsError, load_settings
from conftest import Env

BY_KEY = {option.key: option for option in options.OPTIONS}


def runs(env: Env) -> int:
    with env.db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])


def age(env: Env, minutes: float) -> None:
    """Move the last run, and the settings file before it, into the past."""
    stamp = time.time() - minutes * 60
    with env.db() as conn:
        conn.execute("UPDATE runs SET started=? WHERE id=(SELECT MAX(id) FROM runs)", (stamp,))
    os.utime(env.paths.settings, (stamp - 60, stamp - 60))


def test_the_background_task_keeps_the_chosen_pace(env: Env) -> None:
    env.collect()
    options.change(env.paths, BY_KEY["collect_minutes"], 15)
    for minutes, expected in ((5, 1), (10, 1), (14.9, 2)):
        age(env, minutes)
        assert env.collect(scheduled=True) == collector.EXIT_OK
        assert runs(env) == expected, minutes
    age(env, 5)
    env.collect()  # asked for by the user: never left out
    assert runs(env) == 3


def test_the_default_pace_leaves_no_start_out(env: Env) -> None:
    env.collect()
    age(env, 1)
    env.collect(scheduled=True)
    assert runs(env) == 2


def test_an_incomplete_run_or_a_changed_setting_does_not_wait(env: Env) -> None:
    env.collect()
    options.change(env.paths, BY_KEY["collect_minutes"], 60)
    age(env, 5)
    with env.db() as conn:
        conn.execute("UPDATE runs SET status='partial'")
    env.collect(scheduled=True)
    assert runs(env) == 2
    age(env, 5)
    options.change(env.paths, BY_KEY["notifications.quota"], True)
    env.collect(scheduled=True)
    assert runs(env) == 3


def test_a_slower_pace_does_not_look_like_an_outage() -> None:
    settings = Settings()
    assert (settings.stale_after_minutes, settings.quota_fresh_seconds) == (15, 2700)
    settings.raw.update(collect_minutes=60, quota_minutes=120)
    assert (settings.stale_after_minutes, settings.quota_fresh_seconds) == (125, 10800)
    status = {"quota": {"claude": {"ts": time.time() - 3600, "latest": {"primary": {"used_percent": 10}}}}}
    assert tray.quota_state(status, "claude", "primary") == (10, True)
    assert tray.quota_state({**status, "quota_fresh_seconds": 10800}, "claude", "primary") == (10, False)


@pytest.mark.parametrize("value", [4, 0, "5", 7.5, True, None])
def test_a_pace_that_cannot_work_is_refused(env: Env, value: object) -> None:
    env.collect()
    env.paths.settings.write_text(json.dumps({"collect_minutes": value}), encoding="utf-8")
    with pytest.raises(SettingsError, match="collect_minutes"):
        load_settings(env.paths)


def test_a_change_keeps_the_rest_of_the_file(env: Env) -> None:
    env.paths.home.mkdir()
    env.paths.settings.write_text('{"subscriptions": [{"name": "Ç"}], "notifications": {"errors": true}}', "utf-8")
    options.change(env.paths, BY_KEY["notifications.quota"], True)
    stored = json.loads(env.paths.settings.read_text(encoding="utf-8"))
    assert stored == {"subscriptions": [{"name": "Ç"}], "notifications": {"errors": True, "quota": True}}
    env.paths.settings.write_text("{bozuk", "utf-8")
    with pytest.raises(SettingsError):
        options.change(env.paths, BY_KEY["quota_minutes"], 60)
    assert env.paths.settings.read_text(encoding="utf-8") == "{bozuk"


def test_the_settings_command(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    def run(*args: str) -> int:
        return cli.main(["--home", str(env.paths.home), "settings", *args])

    assert run() == 0
    shown = capsys.readouterr().out
    assert all(option.key in shown for option in options.OPTIONS)
    assert run("quota_minutes", "60") == 0 and load_settings(env.paths).quota_minutes == 60
    assert run("codex_quota_command", "kapalı") == 0
    assert load_settings(env.paths).raw["codex_quota_command"] is False
    capsys.readouterr()
    assert run("quota_minutes") == 0 and capsys.readouterr().out == "60 dakika\n"
    assert run("quota_minutes", "10") == 2 and "30, 60, 120, 240" in capsys.readouterr().err
    assert run("yok") == 2 and "Böyle bir ayar yok" in capsys.readouterr().err
    assert load_settings(env.paths).quota_minutes == 60


def test_the_tray_menu_shows_and_changes_the_settings(env: Env) -> None:
    pystray = pytest.importorskip("pystray")
    env.collect()
    problems: list[str] = []
    menu = tray.settings_menu(pystray, env.paths, lambda _icon, problem: problems.append(problem))
    items = {item.text: item for item in menu.items}

    def marked(label: str) -> list[str]:
        return [row.text for row in items[label].submenu.items if row.checked]

    assert marked("Kota sorgusu sıklığı") == ["30 dakika"]
    next(row for row in items["Kota sorgusu sıklığı"].submenu.items if row.text == "60 dakika")(None)
    assert marked("Kota sorgusu sıklığı") == ["60 dakika"] and load_settings(env.paths).quota_minutes == 60
    assert items["Claude kotasını sor"].checked is True
    items["Claude kotasını sor"](None)
    assert items["Claude kotasını sor"].checked is False
    env.paths.settings.write_text("{bozuk", encoding="utf-8")
    items["Claude kotasını sor"](None)
    assert problems[:2] == ["", ""] and "Ayar dosyası geçersiz" in problems[2]
    assert marked("Kota sorgusu sıklığı") == []


def late(calls: list[str], name: str, error: Exception) -> Any:
    def ask(*_args: object, **_kw: object) -> Any:
        calls.append(name)
        raise error

    return ask


@pytest.mark.parametrize("name", ["claude", "codex", "antigravity"])
def test_a_timeout_is_tried_once_more_by_the_next_run(env: Env, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    env.collect()
    calls: list[str] = []
    monkeypatch.setattr(quotas, "unasked", lambda: "")
    monkeypatch.setattr(claude_usage, "query", late(calls, "claude", claude_usage.ClaudeUsageError("timed out")))
    monkeypatch.setattr(codex_usage, "query", late(calls, "codex", codex_usage.CodexUsageError("timed out")))
    monkeypatch.setattr(quotas, "query_agy", late(calls, "antigravity", subprocess.TimeoutExpired("agy", 25)))
    settings = Settings()
    settings.raw.update(claude_quota_command=False, codex_quota_command=False, agy_quota_command=False)
    settings.raw[f"{'agy' if name == 'antigravity' else name}_quota_command"] = True
    now = time.time()
    asked_at = []
    with env.db() as conn:
        for minute in range(0, 75, 5):
            monkeypatch.setattr(time, "time", lambda at=now + minute * 60: at)
            before = len(calls)
            quotas.refresh(conn, env.paths, settings)
            if len(calls) > before:
                asked_at.append(minute)
    assert asked_at == [0, 5, 35, 40, 70] and set(calls) == {name}


def test_another_failure_waits_for_the_usual_pace(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    calls: list[str] = []
    monkeypatch.setattr(quotas, "unasked", lambda: "")
    monkeypatch.setattr(
        claude_usage, "query", late(calls, "claude", claude_usage.ClaudeUsageError("unexpected answer"))
    )
    settings = Settings()
    settings.raw["codex_quota_command"] = False
    now = time.time()
    with env.db() as conn:
        for minute in (0, 5, 10):
            monkeypatch.setattr(time, "time", lambda at=now + minute * 60: at)
            quotas.refresh(conn, env.paths, settings)
    assert calls == ["claude"]


def test_the_installed_task_starts_as_scheduled() -> None:
    source = Path(collector.__file__).with_name("scheduler.py").read_text(encoding="utf-8")
    assert source.count('"collect --scheduled"') == 2  # macOS: test_launchd.py
