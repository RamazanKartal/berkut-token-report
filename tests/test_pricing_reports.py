"""Prices, dashboard totals, tray text and the shadow check."""

from __future__ import annotations

import json
import time

import pytest

from berkut_token_report import shadow, tray
from berkut_token_report.core import pricing
from conftest import TOK, Env
from helpers import CodexSession, claude_line, report_payload, write_jsonl


@pytest.fixture
def catalog() -> pricing.Catalog:
    return pricing.Catalog.load()


def test_list_price_arithmetic(catalog: pricing.Catalog) -> None:
    # Opus 5.5: 1M input $4, 100k output $2, 10M read $2, 200k 5m write $1, 100k 1h write $0.80 -> $9.80
    q = catalog.quote("claude", "claude-opus-5-5", "2026-12-01", input_tokens=1_000_000, cache_read=10_000_000,
                      write_5m=200_000, write_1h=100_000, output=100_000)  # fmt: skip
    assert q is not None and q.cost == pytest.approx(9.80)
    # Haiku 5.5 over 100k prompt tokens (50k input + 60k read = 110k): 0.025 + 0.003 + 10k*2.5/1M=0.025 -> $0.053
    q = catalog.quote("claude", "claude-haiku-5-5", "2026-12-01", input_tokens=50_000, cache_read=60_000, write_5m=0,
                      write_1h=0, output=10_000)  # fmt: skip
    assert q is not None and q.cost == pytest.approx(0.053) and q.price_id.endswith("+long")
    # GPT-6 Sol above 272k prompt: 200k*4 + 100k read*0.40 (scaled) + 10k*15 -> 0.8 + 0.04 + 0.15 = $0.99
    q = catalog.quote(
        "codex",
        "gpt-6-sol",
        "2026-12-01",
        input_tokens=200_000,
        cache_read=100_000,
        write_5m=0,
        write_1h=0,
        output=10_000,
    )
    assert q is not None and q.cost == pytest.approx(0.99)
    # Fast mode on a model without a fast price, and an unknown model: no price at all, never $0.
    assert (
        catalog.quote(
            "claude",
            "claude-sonnet-5",
            "2026-12-01",
            input_tokens=1,
            cache_read=0,
            write_5m=0,
            write_1h=0,
            output=1,
            speed="fast",
        )
        is None
    )
    assert (
        catalog.quote(
            "antigravity", "gemini-4-neon", "2026-12-01", input_tokens=1, cache_read=0, write_5m=0, write_1h=0, output=1
        )
        is None
    )


def test_unknown_model_and_price_change_reprice(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [
        claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1_000_000, out=0, model="claude-opus-5-5"),
        claude_line("m2", "r2", "2026-12-01T10:00:00Z", inp=1_000_000, out=0, model="claude-yeni-9"),
    ])  # fmt: skip
    env.collect()
    with env.db() as conn:
        assert dict(conn.execute("SELECT model, cost_usd FROM events").fetchall()) == {
            "claude-opus-5-5": 4.0,
            "claude-yeni-9": None,
        }
    # The user adds a price for the new model and a dated change for Opus 5.5 from 2026-12-01.
    env.paths.pricing_override.write_text(json.dumps({"entries": [
        {"id": "local/yeni-9", "provider": "claude", "models": ["claude-yeni-9"], "input": 3, "output": 15},
        {"id": "local/opus-5.5-dec", "provider": "claude", "models": ["claude-opus-5-5"], "input": 5, "output": 25, "from": "2026-12-01"},
    ]}), encoding="utf-8")  # fmt: skip
    env.collect()
    with env.db() as conn:
        assert dict(conn.execute("SELECT model, cost_usd FROM events").fetchall()) == {
            "claude-opus-5-5": 5.0,
            "claude-yeni-9": 3.0,
        }


def test_dashboard_tables_add_up(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [
            claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=10, read=100, cwd="C:\\work\\Alpha"),
            claude_line("m2", "r2", "2026-12-02T10:00:00Z", inp=1, out=2, sidechain=True, cwd="/x/Beta"),
        ],
    )
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 40, 10, 4)
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect()
    data = report_payload(env.paths.report_data)
    daily = sum(sum(r[5:10]) + r[12] for r in data["daily"] if r[3] != "u")
    assert daily == env.total() == 115 + 3 + 110
    assert sum(r[4] for r in data["projects"]) == daily
    assert sum(r[5] for r in data["agents"]) == daily
    assert sum(r[3] for r in data["hourly"]) == daily
    assert sum(r[6] for r in data["sessions"]) == daily
    assert {r[2] for r in data["projects"]} == {"Alpha", "Beta", "proj"}
    status = json.loads(env.paths.status.read_text(encoding="utf-8"))
    assert status["usage"]["claude"]["month"] == 118


def test_tray_text_flags_stale_and_failed_sources() -> None:
    now = time.time()
    status = {
        "usage": {"claude": {"today": 1_500_000, "month": 2_000_000_000}},
        "providers": {"claude": {"last_ok": now, "error": None}, "codex": {"last_ok": now - 3600, "error": None},
                      "antigravity": {"last_ok": now, "error": "kilitli"}},
        "quota": {"codex": {"ts": now, "latest": {"primary": {"used_percent": 30}}}},
        "last_run": {"finished": now},
        "stale_after_minutes": 15,
    }  # fmt: skip
    groups = tray.summary_groups(status, paused=False)
    assert groups.usage[0] == "Bugün 1,5 M · Bu ay 2,00 Mr"
    assert "(GÜNCEL DEĞİL)" in groups.usage[2] and "(HATA)" in groups.usage[3]
    assert groups.quota == ["Codex  ·  kısa pencere: %70"]
    assert tray.summary_groups(None, paused=False).usage == ["Henüz veri yok"]


def test_shadow_passes_on_a_clean_archive_and_catches_a_lost_event(env: Env) -> None:
    old = "2026-12-01T10:00:00Z"
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [claude_line("m1", "r1", old, inp=5, out=10), claude_line("m2", "r2", old, inp=1, out=1)],
    )
    assert shadow.run(env.paths) == 0
    first = json.loads(next(env.paths.shadow.glob("*.json")).read_text(encoding="utf-8"))
    assert first["passed"] and first["archive"]["tokens"] == first["full_scan"]["tokens"] == 17
    with env.db() as conn:
        conn.execute("DELETE FROM events WHERE input_tokens=1")  # an incremental bug that lost a request
    assert shadow.run(env.paths) == 1  # the incremental run does not re-read unchanged files
    result = json.loads(shadow.result_files(env.paths)[-1].read_text(encoding="utf-8"))  # newest run
    assert result["missing_in_archive"] == {"events": 1, "tokens": 2}
    assert shadow.report(env.paths) == 1  # never claims seven days


def test_tok_constant_matches_model_total() -> None:
    from berkut_token_report.models import UsageEvent

    event = UsageEvent("claude", "k", 0.0, "m", "s", 1, 2, 3, 4, 5, None, 6)
    assert event.total_tokens == 21
    assert TOK.count("+") == 5


def _report_total(env: Env) -> int:
    return sum(sum(r[5:10]) + r[12] for r in report_payload(env.paths.report_data)["daily"] if r[3] != "u")


def test_report_cache_follows_every_kind_of_change(env: Env) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1_000_000, out=0)])
    env.collect()
    assert _report_total(env) == 1_000_000
    env.collect()  # nothing changed: served from the cache, same numbers
    assert _report_total(env) == 1_000_000
    write_jsonl(path, [claude_line("m2", "r2", "2026-12-01T10:01:00Z", inp=5, out=5)], append=True)
    env.collect()
    assert _report_total(env) == 1_000_010
    # A price change alters only costs: the cached tables must still be rebuilt.
    env.paths.pricing_override.write_text(
        json.dumps(
            {"entries": [{"id": "x", "provider": "claude", "models": ["claude-opus-5-5"], "input": 1, "output": 1}]}
        ),
        encoding="utf-8",
    )
    env.collect()
    assert sum(r[13] for r in report_payload(env.paths.report_data)["daily"]) == pytest.approx(1.00001)


def test_tray_tooltip_shows_version_usage_and_state() -> None:
    from berkut_token_report import __version__

    now = time.time()
    status = {
        "usage": {"claude": {"today": 36_200_000, "month": 5_300_000_000}},
        "providers": {k: {"last_ok": now} for k in tray.NAMES},
        "last_run": {"finished": now, "status": "ok"},
    }
    title = tray.tooltip(status, False)
    assert title.startswith(f"Berkut v{__version__}")
    assert "Haftalık kullanım" in title and "Bugün:" not in title and "uyarı" not in title
    assert "Claude veri yok" in title
    assert tray.summary_groups(status, False).usage[0] == "Bugün 36,2 M · Bu ay 5,30 Mr"

    def weekly(used: int) -> dict[str, dict[str, object]]:
        return {
            k: {"ts": now, "latest": {"secondary": {"used_percent": used, "window_minutes": 10080}}}
            for k in tray.QUOTA_NAMES
        }

    status["quota"] = weekly(0)
    empty = tray.tooltip(status, False)
    assert empty.count("□□□□□□") == 4 and empty.count("%0") == 4
    status["quota"] = weekly(100)
    full = tray.tooltip(status, False)
    assert full.count("● ") == 4 and full.count(" doldu") == 4
    assert len(full.encode("utf-16-le")) <= 254
    varied = dict(
        status,
        quota={
            # A record without "ts" is never current (quota_state), so the fresh ones carry one.
            "codex": {"ts": now, "latest": {"secondary": {"used_percent": 75, "window_minutes": 10080}}},
            "claude": {"ts": now, "latest": {"secondary": {"used_percent": 100}}},
            "antigravity": {"ts": now - 2800, "latest": {"secondary": {"used_percent": 20}}},
            "antigravity_3p": {"ts": now, "latest": {"secondary": {"used_percent": 50, "resets_at": now - 1}}},
        },
    )
    tip = tray.tooltip(varied, False)
    assert "■■■■■□ Codex %75" in tip and "● Claude doldu" in tip
    assert tip.count("eski veri") == 2
    assert "duraklatıldı" in tray.tooltip(status, True)
    assert "Henüz veri yok" in tray.tooltip(None, False)
    for state, expected in (("failed", "başarısız"), ("partial", "eksik"), ("ok", "Veri uyarısı")):
        tip = tray.tooltip(dict(status, providers={}, last_run={"finished": now, "status": state}), False)
        assert expected in tip and len(tip.encode("utf-16-le")) <= 254
