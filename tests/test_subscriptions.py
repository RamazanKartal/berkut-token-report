"""Monthly payments: an assumed amount until the user says otherwise, and only their own entry changes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import options, settings_link
from berkut_token_report.config import Paths, SettingsError, load_settings

BY_KEY = {option.key: option for option in options.OPTIONS}
CLAUDE = BY_KEY["subscriptions.claude"]
MAX = {"name": "Claude Max", "provider": "claude", "monthly_usd": 100, "from": "2026-01-01"}
OTHER = {"name": "Diğer", "provider": "baska", "monthly_usd": 5}


def stored(paths: Paths) -> Any:
    return json.loads(paths.settings.read_text(encoding="utf-8"))["subscriptions"]


def write(paths: Paths, subscriptions: Any) -> None:
    paths.settings.write_text(json.dumps({"subscriptions": subscriptions}), encoding="utf-8")


def test_twenty_dollars_is_assumed_until_the_user_chooses(tmp_path: Path) -> None:
    paths = Paths.at(tmp_path)
    assert [(s["provider"], s["monthly_usd"], s["assumed"]) for s in load_settings(paths).subscriptions] == [
        ("claude", 20, True), ("codex", 20, True), ("antigravity", 20, True),
    ]  # fmt: skip
    options.change(paths, CLAUDE, 20)  # the same amount, but now the user said so
    assert [(s["provider"], s.get("assumed")) for s in stored(paths)] == [
        ("claude", None), ("codex", True), ("antigravity", True),
    ]  # fmt: skip


def test_an_empty_list_means_no_subscription(tmp_path: Path) -> None:
    paths = Paths.at(tmp_path)
    write(paths, [])
    assert load_settings(paths).subscriptions == []
    assert options.current(load_settings(paths), CLAUDE) == 0


def test_a_plan_name_stays_only_with_its_amount(tmp_path: Path) -> None:
    paths = Paths.at(tmp_path)
    write(paths, [OTHER, MAX])
    options.change(paths, CLAUDE, 100)
    assert stored(paths) == [OTHER, MAX]
    options.change(paths, CLAUDE, 200)
    assert stored(paths) == [OTHER, {"provider": "claude", "monthly_usd": 200}]
    options.change(paths, CLAUDE, 0)
    assert stored(paths) == [OTHER]


def test_two_entries_are_shown_as_one_sum(tmp_path: Path) -> None:
    paths = Paths.at(tmp_path)
    write(paths, [MAX, OTHER, {**MAX, "monthly_usd": 19.99}, {"provider": "codex"}])
    rows = {row["key"]: row for row in settings_link.listing(paths)}
    assert (rows[CLAUDE.key]["value"], rows[CLAUDE.key]["count"]) == (119.99, 2)
    assert (rows["subscriptions.codex"]["value"], rows["subscriptions.codex"]["count"]) == (0, 1)
    options.change(paths, CLAUDE, 19.99)
    assert stored(paths) == [{"provider": "claude", "monthly_usd": 19.99}, OTHER, {"provider": "codex"}]


@pytest.mark.parametrize("value", [-1, 10_001, float("nan"), float("inf"), True, "20", None])
def test_an_amount_that_cannot_be_is_refused(value: object) -> None:
    assert not options.offers(CLAUDE, value)


def test_typed_amounts() -> None:
    typed = {"20": 20, "19,99": 19.99, "19.99": 19.99, "yok": 0, "-1": None, "nan": None, "abc": None}
    assert {text: options.parse(CLAUDE, text) for text in typed} == typed
    assert options.shown(CLAUDE, 19.99) == "19.99 dolar" and options.shown(CLAUDE, 0) == "yok"


def test_something_else_than_a_list_is_reported(tmp_path: Path) -> None:
    paths = Paths.at(tmp_path)
    write(paths, {"claude": 20})
    with pytest.raises(SettingsError, match="subscriptions"):
        load_settings(paths)
