import json
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Never

import pytest

from berkut_token_report import quotas, tray
from berkut_token_report.config import Settings
from berkut_token_report.dashboard.build import _quota, collect_data, collect_status
from berkut_token_report.storage import db
from conftest import Env
from helpers import CodexSession, write_jsonl


def agy() -> dict[str, object]:
    return {
        "command": {
            "data": {
                "groups": [
                    {
                        "buckets": [
                            {"id": "gemini-5h", "window": "5h", "remaining_fraction": 1},
                            {
                                "id": "3p-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.4,
                                "reset_time": "2027-01-01T00:00:00Z",
                            },
                        ]
                    }
                ]
            }
        }
    }


def test_provider_limits() -> None:
    data = quotas.parse_agy(agy())
    assert data["antigravity"]["primary"]["used_percent"] == 0
    assert data["antigravity_3p"]["secondary"]["used_percent"] == 60
    assert data["antigravity_3p"]["secondary"]["resets_at"] == 1798761600
    assert quotas.parse_claude({"five_hour": {"used_percentage": 100}})["primary"]["used_percent"] == 100
    for v in [None, False, -1, 101, "100", float("nan")]:
        with pytest.raises(ValueError):
            quotas.parse_claude({"five_hour": {"used_percentage": v}})


def test_history_and_throttle(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def query(dropped: list[str] | None = None) -> dict[str, dict[str, Any]]:
        calls.append(1)
        return quotas.parse_agy(agy())

    monkeypatch.setattr(quotas, "query_agy", query)
    env.collect()
    assert not calls
    settings = Settings()
    settings.raw["agy_quota_command"] = True
    data = {"ts": time.time(), "seven_day": {"used_percentage": 12, "session": "private"}}
    (env.paths.home / "claude-quota.json").write_text(json.dumps(data))
    with env.db() as conn:
        for _ in range(2):
            quotas.refresh(conn, env.paths, settings)
        out = _quota(conn)
        assert len(out["claude"]["history"]) == 1 and "private" not in json.dumps(out)
        assert len(calls) == 1 and "antigravity_3p" in out
        # The run 30 minutes later starts a few seconds short of 1800 s after the stamp: it must query.
        conn.execute("UPDATE meta SET value=? WHERE key='agy_checked'", (str(time.time() - 1797),))
        conn.commit()
        quotas.refresh(conn, env.paths, settings)
        assert len(calls) == 2
        assert _quota(conn)["claude"] == out["claude"]
        out = _quota(conn)
        conn.execute("DELETE FROM meta WHERE key='agy_checked'")
        conn.commit()

        def fail(dropped: list[str] | None = None) -> Never:
            raise subprocess.TimeoutExpired("agy", 1)

        monkeypatch.setattr(quotas, "query_agy", fail)
        quotas.refresh(conn, env.paths, settings)
        assert _quota(conn) == out


def test_alert_limits() -> None:
    sent: set[str] = set()
    messages: list[str] = []

    class Icon:
        def notify(self, text: str, title: str) -> None:
            messages.append(text)

    status = {
        "quota": {
            k: {
                "ts": time.time(),
                "latest": {"primary": {"used_percent": 92}, "secondary": {"used_percent": 95, "resets_at": 1}},
            }
            for k in tray.QUOTA_NAMES
        }
    }
    for _ in range(2):
        tray._notify(Icon(), status, {"quota": True}, sent)
    assert len(messages) == 4
    groups = tray.summary_groups(status, False)
    assert len(groups.usage) == 4 and len(groups.quota) == 4
    assert all("%8" in row and "eski ölçüm" in row for row in groups.quota)


# --- Quota reading: odd answers and stale values ---


def test_agy_throttle_survives_a_clock_that_went_back() -> None:
    now = 1_800_000_000.0
    assert quotas.throttled(str(now - 100), now)
    assert quotas.throttled(str(now - 1500), now)  # the run 25 minutes later
    assert not quotas.throttled(str(now - 1741), now)
    assert not quotas.throttled(str(now + 7200), now)  # stamp written before NTP moved the clock back
    assert not quotas.throttled("bozuk", now)
    assert not quotas.throttled(None, now)


def test_one_bad_agy_reset_time_keeps_every_bucket() -> None:
    data = agy()
    buckets = data["command"]["data"]["groups"][0]["buckets"]  # type: ignore[index]
    buckets[1]["reset_time"] = "not a time"
    buckets.append({"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.5, "reset_time": 12})
    out = quotas.parse_agy(data)
    assert out["antigravity_3p"]["secondary"] == {"used_percent": 60, "window_minutes": 10080, "resets_at": None}
    assert out["antigravity"]["secondary"]["used_percent"] == 50


def test_an_old_quota_error_is_cleared_when_nothing_is_read(env: Env) -> None:
    env.collect()
    settings = Settings()
    with env.db() as conn:
        for key in ("quota_error:claude", "quota_error:antigravity"):
            conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES(?,?)", (key, "JSONDecodeError"))
        conn.commit()
        quotas.refresh(conn, env.paths, settings)  # no claude-quota.json, agy command not enabled
        left = conn.execute("SELECT key FROM meta WHERE key LIKE 'quota_error:%' AND value!=''").fetchall()
        assert left == []


def _status(**extra: Any) -> dict[str, Any]:
    now = time.time()
    latest = {
        "primary": {"used_percent": 99.6, "window_minutes": 300},
        "secondary": {"used_percent": 100, "window_minutes": 10080},
    }
    status: dict[str, Any] = {
        "last_run": {"status": "failed"},
        "providers": {},
        "quota": {k: {"ts": now, "latest": json.loads(json.dumps(latest))} for k in tray.QUOTA_NAMES},
    }
    status.update(extra)
    return status


def test_tooltip_stays_within_the_windows_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tray, "__version__", "2.0.10")
    monkeypatch.setattr(tray, "APP_TITLE", "Berkut Token Report v2.0.10")
    text = tray.tooltip(_status(), False)
    assert len(text.encode("utf-16-le")) // 2 <= tray.TOOLTIP_LIMIT
    # A surrogate pair at the boundary is dropped whole, never split.
    cut = tray.cap_tooltip("a" * 126 + "\U0001f600" + "b")
    assert cut == "a" * 126 and len(cut.encode("utf-16-le")) // 2 <= tray.TOOLTIP_LIMIT


def test_tray_treats_agy_quota_as_off_when_its_command_is_off() -> None:
    status = _status(agy_quota_command=False)
    assert "— AGY Gemini kapalı" in tray.tooltip(status, False)
    lines = tray.summary_groups(status, False).quota
    assert not any(line.startswith("AGY") for line in lines)
    messages: list[str] = []

    class Icon:
        def notify(self, text: str, title: str) -> None:
            messages.append(text)

    tray._notify(Icon(), status, {"quota": True}, set())
    assert messages and not any("AGY" in m for m in messages)
    assert "Codex  ·  5 sa: %<1  |  7 gün: doldu" in lines  # spent, though no reset time is known


def test_tray_labels_and_freshness() -> None:
    status = _status()
    status["quota"]["codex"]["latest"]["primary"]["window_minutes"] = 1440
    assert tray.window_label(status, "codex", "primary") == "1 günlük"
    assert tray.window_label(status, "claude", "primary") == "5 saatlik"
    del status["quota"]["claude"]["ts"]
    assert tray.quota_state(status, "claude", "primary") == (99.6, True)  # no time: never current
    assert tray.remaining_text(99.6) == "%<1" and tray.remaining_text(40) == "%60"


def _settings_line(command: str) -> None:
    folder = Path.home() / ".claude"
    folder.mkdir(exist_ok=True)
    (folder / "settings.json").write_text(
        json.dumps({"statusLine": {"type": "command", "command": command}}), encoding="utf-8"
    )


def test_status_line_script_lifecycle(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: name)  # pwsh is not on every machine
    target = env.paths.home / quotas.STATUS_SCRIPT
    # Never switched on: install leaves the folder alone, uninstall has nothing to say.
    assert quotas.sync_status_script(env.paths) is None and not target.exists()
    assert quotas.uninstall_notice(env.paths) is None and quotas.status_line_problems(env.paths) == []
    _settings_line(f"pwsh -NoProfile -File {str(target).replace(chr(92), '/')}")
    # Switched on but the copy is gone: doctor says the status line is broken; install restores it.
    assert any("dosya yok" in p for p in quotas.status_line_problems(env.paths))
    assert quotas.sync_status_script(env.paths) is not None
    assert target.read_bytes() == quotas.packaged_status_script()
    assert quotas.sync_status_script(env.paths) is None  # already current
    target.write_bytes(b"# old version\n")
    assert any("farklı" in p for p in quotas.status_line_problems(env.paths))
    assert quotas.sync_status_script(env.paths) is not None and quotas.status_line_problems(env.paths) == []
    notice = quotas.uninstall_notice(env.paths)
    assert notice is not None and "statusLine" in notice
    (Path.home() / ".claude" / "settings.json").write_text("{bozuk", encoding="utf-8")
    assert "okunamadı" in (quotas.uninstall_notice(env.paths) or "")


def test_status_line_script_is_ascii() -> None:
    assert all(b < 128 for b in quotas.packaged_status_script())


def _run_wrapper(folder: Path, payload: bytes) -> subprocess.CompletedProcess[bytes]:
    script = folder / quotas.STATUS_SCRIPT
    script.write_bytes(quotas.packaged_status_script())
    return subprocess.run(
        ["pwsh", "-NoProfile", "-File", str(script)], input=payload, capture_output=True, timeout=60, check=False
    )


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh yok")
def test_status_line_script_keeps_a_good_window_and_leaves_no_temp_file(tmp_path: Path) -> None:
    payload = {
        "session_id": "private",
        "rate_limits": {
            "five_hour": {"used_percentage": 7, "resets_at": 1797267000},
            "seven_day": {"used_percentage": 5, "resets_at": "yarin"},
        },
    }
    done = _run_wrapper(tmp_path, json.dumps(payload).encode())
    assert done.returncode == 0, done.stderr
    saved = json.loads((tmp_path / "claude-quota.json").read_text(encoding="utf-8-sig"))
    assert saved["five_hour"] == {"used_percentage": 7.0, "resets_at": 1797267000}
    # A bad reset time costs only the reset time, never the percentage.
    assert saved["seven_day"] == {"used_percentage": 5.0} and "private" not in json.dumps(saved)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["claude-quota.json", quotas.STATUS_SCRIPT]


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh yok")
def test_status_line_script_rejects_non_numbers(tmp_path: Path) -> None:
    payload = {"rate_limits": {"five_hour": {"used_percentage": True}, "seven_day": {"used_percentage": "12"}}}
    done = _run_wrapper(tmp_path, json.dumps(payload).encode())
    assert done.returncode == 0, done.stderr
    assert not (tmp_path / "claude-quota.json").exists()  # true would have become 1 %
    assert sorted(p.name for p in tmp_path.iterdir()) == [quotas.STATUS_SCRIPT]


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh yok")
def test_status_line_script_forwards_the_exact_input(tmp_path: Path) -> None:
    # The previous status line reads [Console]::In; it must receive the same text, Turkish included.
    received = tmp_path / "received.txt"
    nxt = Path.home() / ".claude" / "statusline.ps1"
    nxt.parent.mkdir(exist_ok=True)
    nxt.write_text(
        f"[IO.File]::WriteAllText('{received}', [Console]::In.ReadToEnd(), [Text.UTF8Encoding]::new($false))\n"
        "Write-Output 'NEXT-OK'\n",
        encoding="ascii",
    )
    payload = json.dumps({"workspace": {"current_dir": "D:/Çalışma/ığüşöç"}, "rate_limits": {}}, ensure_ascii=False)
    done = _run_wrapper(tmp_path, payload.encode("utf-8"))
    assert done.returncode == 0, done.stderr
    assert b"NEXT-OK" in done.stdout
    assert received.read_text(encoding="utf-8") == payload


# --- Quota reading: more odd answers ---


def test_a_present_but_unusable_window_is_reported_not_lost(env: Env) -> None:
    env.collect()
    data = {"ts": time.time(), "five_hour": {"used_percentage": 10}, "seven_day": {"used_percentage": 101}}
    (env.paths.home / "claude-quota.json").write_text(json.dumps(data), encoding="utf-8")
    with env.db() as conn:
        quotas.refresh(conn, env.paths, Settings())
        assert (
            conn.execute("SELECT value FROM meta WHERE key='quota_error:claude'").fetchone()[0] == "missing: seven_day"
        )
        assert list(_quota(conn)["claude"]["latest"]) == ["primary"]
    dropped: list[str] = []
    quotas.parse_claude({"five_hour": {"used_percentage": 3}}, dropped)
    assert dropped == []  # an absent window is not an error


def test_malformed_agy_buckets_cost_only_themselves() -> None:
    data = agy()
    buckets = data["command"]["data"]["groups"][0]["buckets"]  # type: ignore[index]
    buckets += ["junk", {"window": "5h"}, {"id": "3p-5h", "window": "5h", "remaining_fraction": "x"}]
    data["command"]["data"]["groups"].append({"no": "buckets"})  # type: ignore[index]
    dropped: list[str] = []
    out = quotas.parse_agy(data, dropped)
    assert dropped == ["3p-5h"] and out["antigravity"]["primary"]["used_percent"] == 0


def test_an_agy_failure_is_recorded(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.collect()
    settings = Settings()
    settings.raw["agy_quota_command"] = True

    def fail(dropped: list[str] | None = None) -> Never:
        raise subprocess.TimeoutExpired("agy", 25)

    monkeypatch.setattr(quotas, "query_agy", fail)
    with env.db() as conn:
        quotas.refresh(conn, env.paths, settings)
        assert (
            conn.execute("SELECT value FROM meta WHERE key='quota_error:antigravity'").fetchone()[0] == "TimeoutExpired"
        )


def test_a_missing_agy_is_named_and_says_how_to_stop_asking(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing() -> str:
        raise FileNotFoundError("agy")

    monkeypatch.setattr(quotas, "agy_executable", missing)
    env.collect()
    settings = Settings()
    settings.raw["agy_quota_command"] = True
    with env.db() as conn:
        outcomes = quotas.refresh(conn, env.paths, settings)
        stored = conn.execute("SELECT value FROM meta WHERE key='quota_error:antigravity'").fetchone()[0]
    assert outcomes["antigravity"] == quotas.FAILED
    assert stored == "Antigravity CLI not found"
    assert quotas.reason_text(stored) == "Antigravity CLI bulunamadı"
    assert '"agy_quota_command": false' in quotas.missing_cli_hint(stored)


def test_agy_found_on_path_when_not_in_the_usual_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: "X:/tools/agy.exe" if name == "agy" else None)
    assert quotas.agy_executable() == "X:/tools/agy.exe"
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(FileNotFoundError):
        quotas.agy_executable()


def test_future_records_and_a_zero_reset_are_never_current() -> None:
    now = time.time()
    future = {"quota": {"codex": {"ts": now + 3600, "latest": {"primary": {"used_percent": 95}}}}}
    assert tray.quota_state(future, "codex", "primary") == (95, True)
    skew = {"quota": {"codex": {"ts": now + 60, "latest": {"primary": {"used_percent": 95}}}}}
    assert tray.quota_state(skew, "codex", "primary") == (95, False)  # small skew tolerated
    zero = {"quota": {"codex": {"ts": now, "latest": {"primary": {"used_percent": 50, "resets_at": 0}}}}}
    assert tray.quota_state(zero, "codex", "primary") == (50, True)
    for bad in (float("nan"), float("inf"), True, "1"):
        odd = {"quota": {"codex": {"ts": bad, "latest": {"primary": {"used_percent": 50}}}}}
        assert tray.quota_state(odd, "codex", "primary")[1] is True


def test_doctor_names_a_missing_status_line_shell(env: Env) -> None:
    target = env.paths.home / quotas.STATUS_SCRIPT
    _settings_line(f"no-such-shell-xyz -File {str(target).replace(chr(92), '/')}")
    quotas.sync_status_script(env.paths)
    problems = quotas.status_line_problems(env.paths)
    assert problems == [
        "Claude Code statusLine 'no-such-shell-xyz' ile çalışıyor ama 'no-such-shell-xyz' bulunamadı; kota ölçülemez"
    ]


def test_only_a_literal_true_switches_agy_quota_on(env: Env) -> None:
    env.collect()
    settings = Settings()
    settings.raw["agy_quota_command"] = "yes"
    conn = db.connect(env.paths.db)  # the dashboard reads rows by column name
    try:
        assert collect_status(conn, settings)["agy_quota_command"] is False
        assert collect_data(conn, env.paths, settings)["settings"]["agy_quota_command"] is False
    finally:
        conn.close()


# --- Limits run out: a normal state ---


def _limit_hit(ts: str, total: dict[str, int]) -> dict[str, Any]:
    """What Codex writes when a turn fails with usage_limit_exceeded: a credits-only record, no windows."""
    limits = {"limit_id": "premium", "primary": None, "secondary": None, "credits": {"has_credits": False}}
    info = {"total_token_usage": total, "last_token_usage": total}
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {"type": "token_count", "info": info, "rate_limits": limits},
    }


def _two_windows(session: CodexSession, primary: float, secondary: float, reset: int) -> None:
    session.lines[-1]["payload"]["rate_limits"] = {
        "limit_id": "codex",
        "primary": {"used_percent": primary, "window_minutes": 300, "resets_at": reset - 3600},
        "secondary": {"used_percent": secondary, "window_minutes": 10080, "resets_at": reset},
    }


def test_codex_limit_hit_marks_the_spent_window(env: Env) -> None:
    reset = int(time.time()) + 3 * 86400
    s = CodexSession("A", "2026-12-14T17:00:00Z").call("2026-12-14T17:44:00Z", 100, 0, 10, used=1.0)
    _two_windows(s, 77.0, 99.0, reset)
    s.lines.append(_limit_hit("2026-12-14T17:49:40Z", s.total))
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect(report=False)  # folded while storing, not only by the report run's quota refresh
    with env.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0] == 1  # no marker row left
        latest = _quota(conn)["codex"]["latest"]
    assert latest["secondary"]["full"] is True and "full" not in latest["primary"]
    assert latest["limit_reached_at"] > 0
    status = {"quota": {"codex": {"ts": time.time() - 86400, "latest": latest}}}  # a day without readings
    assert tray.full_until(status, "codex", "secondary") == reset
    assert tray.quota_state(status, "codex", "secondary") == (99.0, False)  # spent, not "eski veri"
    assert "Codex doldu" in tray.tooltip(status, False)
    assert any(
        "7 gün: doldu," in line and line.startswith("Codex") for line in tray.summary_groups(status, False).quota
    )


def test_old_marker_rows_are_repaired(env: Env) -> None:
    env.collect()
    now = time.time()
    reading = {"primary": {"used_percent": 98.0, "window_minutes": 300, "resets_at": now + 600},
               "secondary": {"used_percent": 86.0, "window_minutes": 10080, "resets_at": now + 86400}}  # fmt: skip
    old = {"plan_type": "plus", "limit_name": None, "credits": {"has_credits": False}}  # what 0.x stored
    with env.db() as conn:
        conn.execute(
            "INSERT INTO quota_snapshots(provider,ts,detail) VALUES('codex',?,?)", (now - 90, json.dumps(reading))
        )
        conn.execute("INSERT INTO quota_snapshots(provider,ts,detail) VALUES('codex',?,?)", (now - 5, json.dumps(old)))
        conn.commit()
        assert _quota(conn)["codex"]["latest"]["primary"]["used_percent"] == 98.0  # marker never shown
        quotas.refresh(conn, env.paths, Settings())
        rows = conn.execute("SELECT detail FROM quota_snapshots").fetchall()
        assert len(rows) == 1 and json.loads(rows[0][0])["primary"]["full"] is True
        with db.transaction(conn):
            assert quotas.fold_limit_hits(conn, "codex") == 0  # idempotent


def test_a_window_that_already_reset_is_not_marked() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.execute("CREATE TABLE quota_snapshots(id INTEGER PRIMARY KEY, provider TEXT, ts REAL, detail TEXT)")
    reading = {
        "primary": {"used_percent": 100.0, "resets_at": 50.0},
        "secondary": {"used_percent": 40.0, "resets_at": 900.0},
    }
    conn.execute("INSERT INTO quota_snapshots(provider,ts,detail) VALUES('codex',10,?)", (json.dumps(reading),))
    conn.execute("INSERT INTO quota_snapshots(provider,ts,detail) VALUES('codex',60,'{}')")
    assert quotas.fold_limit_hits(conn, "codex") == 1
    detail = json.loads(conn.execute("SELECT detail FROM quota_snapshots").fetchone()[0])
    assert detail["secondary"]["full"] is True and "full" not in detail["primary"]


def test_window_label_accepts_codex_float_minutes() -> None:
    status = {
        "quota": {"codex": {"latest": {"primary": {"window_minutes": 300.0}, "secondary": {"window_minutes": 10080.0}}}}
    }
    assert tray.window_label(status, "codex", "primary") == "5 saatlik"
    assert tray.window_label(status, "codex", "secondary") == "haftalık"
    odd = {"quota": {"codex": {"latest": {"primary": {"window_minutes": 90.5}}}}}
    assert tray.window_label(odd, "codex", "primary") == "kısa pencere"


def test_full_window_rules() -> None:
    now = 1000.0
    assert quotas.full_until({"used_percent": 100, "resets_at": 2000}, now) == 2000
    assert quotas.full_until({"used_percent": 99, "full": True, "resets_at": 2000}, now) == 2000
    assert quotas.full_until({"used_percent": 99, "resets_at": 2000}, now) is None
    assert quotas.full_until({"used_percent": 100, "resets_at": 900}, now) is None  # reset passed
    assert quotas.full_until({"used_percent": 100}, now) is None  # no reset time: normal staleness applies
    assert quotas.full_until({"used_percent": 100, "resets_at": True}, now) is None


def test_full_and_reset_notifications() -> None:
    messages: list[str] = []

    class Icon:
        def notify(self, text: str, title: str) -> None:
            messages.append(text)

    sent: set[str] = set()
    spent = {"used_percent": 99.0, "full": True, "window_minutes": 10080, "resets_at": time.time() + 3600}
    status: dict[str, Any] = {"quota": {"codex": {"ts": time.time() - 7200, "latest": {"secondary": spent}}}}
    for _ in range(2):
        tray._notify(Icon(), status, {"quota": True}, sent)
    assert len(messages) == 1 and messages[0].startswith("Codex haftalık kotası doldu;")
    spent["resets_at"] = time.time() - 1
    tray._notify(Icon(), status, {"quota": True}, sent)
    assert messages[1] == "Codex haftalık kotası sıfırlandı; yeniden kullanılabilir." and len(messages) == 2


# --- Quota work never touches token accounting ---


def _accounting(conn: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
    """Every table except quota_snapshots, and meta without the quota keys."""
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    out = {}
    for name in names:
        if name == "quota_snapshots":
            continue
        rows = conn.execute(f'SELECT * FROM "{name}" ORDER BY 1').fetchall()  # noqa: S608 - names from sqlite_master
        if name == "meta":
            rows = [r for r in rows if not str(r[0]).startswith(("quota_error:", "agy_checked", "agy_retry"))]
        out[name] = rows
    return out


def test_quota_work_leaves_token_accounting_untouched(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    s = CodexSession("A", "2026-12-14T10:00:00Z").call("2026-12-14T10:00:05Z", 1000, 400, 50, used=12.0)
    s.lines.append(_limit_hit("2026-12-14T10:00:09Z", s.total))
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect()
    settings = Settings()
    settings.raw["agy_quota_command"] = True
    source = env.paths.home / "claude-quota.json"
    with env.db() as conn:
        before = _accounting(conn)
        assert before["events"], "the test needs token events"
        for claude in ({"ts": time.time(), "five_hour": {"used_percentage": 30}}, {"ts": "bozuk"}, None):
            if claude is None:
                source.write_text("{bozuk", encoding="utf-8")
            else:
                source.write_text(json.dumps(claude), encoding="utf-8")
            monkeypatch.setattr(quotas, "query_agy", lambda dropped=None: quotas.parse_agy(agy()))
            conn.execute("DELETE FROM meta WHERE key='agy_checked'")
            conn.commit()
            quotas.refresh(conn, env.paths, settings)

            def timeout(dropped: list[str] | None = None) -> Never:
                raise subprocess.TimeoutExpired("agy", 25)

            monkeypatch.setattr(quotas, "query_agy", timeout)
            conn.execute("DELETE FROM meta WHERE key='agy_checked'")
            conn.commit()
            quotas.refresh(conn, env.paths, settings)
        with db.transaction(conn):
            quotas.fold_limit_hits(conn, "codex")
        assert _accounting(conn) == before


# --- Claude: the refusal record in the transcript (desktop app has no status line) ---


def _claude_refusal(ts: str, kind: str, reset: float, status: str = "rejected") -> dict[str, Any]:
    return {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": "s1",
        "isApiErrorMessage": True,
        "error": "rate_limit",
        "quotaLimits": {"status": status, "resetsAt": reset, "rateLimitType": kind, "isUsingOverage": False},
        "message": {"id": "m-err", "model": "<synthetic>", "role": "assistant", "content": [], "usage": {}},
    }


def test_claude_refusal_shows_the_spent_window(env: Env) -> None:
    week = time.time() + 86400
    lines = [
        _claude_refusal("2026-12-14T14:20:00Z", "seven_day", week - 3600),
        _claude_refusal("2026-12-14T14:26:56Z", "seven_day_overage_included", week),
        _claude_refusal("2026-12-14T14:27:00Z", "seven_day_opus", week + 5),  # not the plan window: counted only
        _claude_refusal("2026-12-14T14:28:00Z", "five_hour", week, status="allowed_warning"),
    ]
    write_jsonl(env.claude / "proj" / "s1.jsonl", lines)
    env.collect(report=False)
    with env.db() as conn:
        rows = conn.execute("SELECT detail FROM quota_snapshots WHERE provider='claude'").fetchall()
        assert len(rows) == 1
        latest = _quota(conn)["claude"]["latest"]
    assert latest["secondary"] == {"used_percent": 100.0, "window_minutes": 10080, "resets_at": week, "full": True}
    assert "primary" not in latest  # an old 5-hour figure is never re-stamped with the refusal's time
    status = {"quota": {"claude": {"ts": time.time() - 7200, "latest": latest}}}
    assert "Claude doldu" in tray.tooltip(status, False)
    env.collect(report=False)  # a second run adds nothing
    with env.db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM quota_snapshots WHERE provider='claude'").fetchone()[0] == 1


def test_status_line_reading_after_a_refusal_wins(env: Env) -> None:
    env.collect()
    later = time.time()
    with env.db() as conn:
        marker = {"limit_hit": True, "limit_window": "five_hour", "resets_at": later + 600}
        conn.execute(
            "INSERT INTO quota_snapshots(provider,ts,detail) VALUES('claude',?,?)", (later - 60, json.dumps(marker))
        )
        odd = {"limit_hit": True, "limit_window": "weird", "resets_at": later + 600}
        conn.execute(
            "INSERT INTO quota_snapshots(provider,ts,detail) VALUES('claude',?,?)", (later - 50, json.dumps(odd))
        )
        conn.commit()
        data = {"ts": later, "five_hour": {"used_percentage": 4}}
        (env.paths.home / "claude-quota.json").write_text(json.dumps(data), encoding="utf-8")
        quotas.refresh(conn, env.paths, Settings())
        out = _quota(conn)["claude"]
    assert out["latest"]["primary"]["used_percent"] == 4  # the newer real reading is current
    assert [h[1] for h in out["history"]] == [100.0, 4]  # the refusal stays in history; the odd one is gone


def test_claude_refusal_rules_in_the_scanner() -> None:
    from berkut_token_report.models import ScanResult
    from berkut_token_report.providers import claude

    result = ScanResult()
    claude._limit_hit(_claude_refusal("2026-12-14T14:00:00Z", "seven_day", 2000.0), result)
    claude._limit_hit(_claude_refusal("2026-12-14T15:00:00Z", "seven_day", 1000.0), result)  # older window
    claude._limit_hit(_claude_refusal("2026-12-14T15:00:00Z", "seven_day_opus", 3000.0), result)
    assert result.extra["quota_limit_hits"] == {
        "seven_day": {"ts": result.extra["quota_limit_hits"]["seven_day"]["ts"], "resets_at": 2000.0}
    }
    assert result.stats["quota_limit_other"] == 1


def test_unknown_refusal_window_leaves_no_row(env: Env) -> None:
    env.collect()
    with env.db() as conn:
        odd = {"limit_hit": True, "limit_window": "weird", "resets_at": time.time() + 600}
        conn.execute(
            "INSERT INTO quota_snapshots(provider,ts,detail) VALUES('claude',?,?)", (time.time(), json.dumps(odd))
        )
        conn.commit()
        with db.transaction(conn):
            quotas.fold_limit_hits(conn, "claude")
        assert conn.execute("SELECT COUNT(*) FROM quota_snapshots").fetchone()[0] == 0
