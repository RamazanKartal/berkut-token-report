"""A spent quota is a normal state. The same rules for all four cards; AGY answers here are synthetic."""

import json
import time
from typing import Any

import pytest

from berkut_token_report import quotas, shadow, tray
from berkut_token_report.config import Settings
from berkut_token_report.dashboard.build import _quota
from berkut_token_report.storage import db
from conftest import Env

CARDS = list(tray.QUOTA_NAMES)
NOW = 1_000_000.0
RESET = NOW + 86400


def week(used: float, reset: float | None = RESET, **extra: Any) -> dict[str, Any]:
    return {"used_percent": used, "window_minutes": 10080, "resets_at": reset, **extra}


def latest(*readings: tuple[float, dict[str, Any]]) -> dict[str, Any]:
    return quotas.current_reading(list(readings))


SPENT = (NOW, {"secondary": week(100, full=True)})


def test_a_rounded_reading_after_the_refusal_stays_full() -> None:
    shown = latest(SPENT, (NOW + 600, {"secondary": week(99)}), (NOW + 1200, {"secondary": week(98, RESET + 30)}))
    assert quotas.full_until(shown["secondary"], NOW + 1200) == RESET + 30
    assert shown["secondary"]["used_percent"] == 98  # the measured figure itself is not changed


@pytest.mark.parametrize(
    "reading",
    [
        {"secondary": week(60)},  # more quota: a plan change
        {"secondary": week(99, RESET + 7 * 86400)},  # a new window: an early reset
        {"secondary": week(99), "allowed": True},  # the provider says use is allowed
        {"secondary": {**week(99), "window_minutes": 43200}},  # another kind of window
    ],
)
def test_a_quota_that_really_reopened_is_not_full(reading: dict[str, Any]) -> None:
    shown = latest(SPENT, (NOW + 600, reading), (NOW + 1200, {"secondary": week(99)}))
    assert quotas.full_until(shown["secondary"], NOW + 1200) is None


def test_full_ends_at_the_reset_whatever_is_read() -> None:
    shown = latest(SPENT, (RESET + 5, {"secondary": week(2, RESET + 7 * 86400)}))
    assert shown["secondary"]["used_percent"] == 2 and "full" not in shown["secondary"]
    lagging = latest(SPENT, (RESET + 5, {"secondary": week(99)}))  # the provider still reports the old window
    assert quotas.full_until(lagging["secondary"], RESET + 5) is None


def test_a_reading_without_the_spent_window_does_not_hide_it() -> None:
    shown = latest(SPENT, (NOW + 600, {"primary": {"used_percent": 5, "window_minutes": 300, "resets_at": NOW + 900}}))
    assert quotas.full_until(shown["secondary"], NOW + 600) == RESET and shown["primary"]["used_percent"] == 5


def test_a_refusal_after_the_query_counts_even_when_the_query_said_allowed() -> None:
    shown = latest((NOW, {"secondary": week(99, full=True), "allowed": True}), (NOW + 600, {"secondary": week(99)}))
    assert quotas.full_until(shown["secondary"], NOW + 600) == RESET


def status_of(item: dict[str, Any], age: float = 0, name: str = "codex") -> dict[str, Any]:
    return {"providers": {}, "quota": {name: {"ts": time.time() - age, "latest": {"secondary": item}}}}


class Icon:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def notify(self, text: str, title: str) -> None:
        self.messages.append(text)


@pytest.mark.parametrize("name", CARDS)
def test_every_card_shows_full_and_announces_it_once(name: str) -> None:
    reset = time.time() + 3600
    status = status_of(week(100, reset), 7200, name)
    label = tray.QUOTA_NAMES[name]
    assert f"{label} doldu" in tray.tooltip(status, False)
    assert tray.summary_groups(status, False).quota == [f"{label}  ·  7 gün: doldu, {tray.clock(reset)} sıfırlanır"]
    icon, sent = Icon(), set[str]()
    for _ in range(3):
        tray._notify(icon, status, {"quota": True}, sent)
    assert icon.messages == [f"{label} haftalık kotası doldu; {tray.clock(reset)} sıfırlanır."]


def test_four_spent_cards_fit_the_tooltip(monkeypatch: pytest.MonkeyPatch) -> None:
    reset = time.time() + 3600
    status = status_of(week(100, reset))
    status["quota"] = {n: {"ts": time.time(), "latest": {"secondary": week(100, reset)}} for n in CARDS}
    status["last_run"] = {"status": "failed"}
    text = tray.tooltip(status, False)
    assert len(text.encode("utf-16-le")) // 2 <= tray.TOOLTIP_LIMIT and text.count("doldu") == 4


def test_full_without_a_reset_time_lasts_only_while_it_is_fresh() -> None:
    data = {"command": {"data": {"groups": [{"buckets": [
        {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0, "reset_time": ""}]}]}}}  # fmt: skip
    item = quotas.parse_agy(data)["antigravity"]["secondary"]
    fresh = status_of(item, 0, "antigravity")
    assert "AGY Gemini doldu" in tray.tooltip(fresh, False)
    assert tray.summary_groups(fresh, False).quota == ["AGY Gemini  ·  7 gün: doldu"]
    icon, sent = Icon(), set[str]()
    tray._notify(icon, fresh, {"quota": True}, sent)
    assert icon.messages == ["AGY Gemini haftalık kotası doldu."]
    old = status_of(item, 3600, "antigravity")
    assert "AGY Gemini eski veri" in tray.tooltip(old, False)
    tray._notify(icon, old, {"quota": True}, sent)
    assert len(icon.messages) == 1  # an old reading is not news of a reset
    tray._notify(icon, status_of(week(3, None), 0, "antigravity"), {"quota": True}, sent)
    assert icon.messages[1:] == ["AGY Gemini haftalık kotası sıfırlandı; yeniden kullanılabilir."]


def test_almost_full_is_not_full() -> None:
    status = status_of(week(99.6, time.time() + 3600))
    assert tray.summary_groups(status, False).quota == ["Codex  ·  7 gün: %<1"]
    assert "%99" in tray.tooltip(status, False)


def test_order_of_storage_does_not_matter_and_shadow_is_untouched(env: Env) -> None:
    """A refusal read from a rollout after a later query was stored; then a whole shadow run."""
    env.collect()
    now = time.time()
    with env.db() as conn:
        for ts, detail in (
            (now - 60, {"secondary": week(99, now + 86400)}),  # the query, stored first
            (now - 300, {"secondary": week(99, now + 86400)}),
            (now - 200, {"limit_hit": True}),  # the refusal between them, found later
        ):
            conn.execute(
                "INSERT INTO quota_snapshots(provider,ts,detail) VALUES('codex',?,?)", (ts, json.dumps(detail))
            )
        conn.commit()
        with db.transaction(conn):
            quotas.fold_limit_hits(conn, "codex")
        shown = _quota(conn)["codex"]
        assert shown["ts"] == int(now - 60) and shown["latest"]["secondary"]["full"] is True
        quotas.refresh(conn, env.paths, Settings())
        assert not conn.execute("SELECT 1 FROM meta WHERE key LIKE 'quota_error:%' AND value!=''").fetchall()
    assert env.collect() == 0
    assert shadow.run(env.paths) == 0
