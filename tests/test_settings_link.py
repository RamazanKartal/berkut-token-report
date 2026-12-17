"""Changing settings from the dashboard: only the page itself may do it, and only the offered values."""

from __future__ import annotations

import contextlib
import http.client
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import options, settings_link
from berkut_token_report.config import Paths, load_settings


@pytest.fixture
def changes() -> list[int]:
    return []


@pytest.fixture
def link(tmp_path: Path, changes: list[int]) -> Iterator[settings_link.SettingsLink]:
    started = settings_link.start(Paths.at(tmp_path), lambda: changes.append(1))
    assert started
    yield started
    started.stop()


def ask(link: settings_link.SettingsLink, body: Any, method: str = "POST", **headers: str) -> tuple[int, Any, Any]:
    sent = {"Host": link.host, "Origin": "null", settings_link.KEY_HEADER: link.key}
    sent.update({name.replace("_", "-"): value for name, value in headers.items()})
    conn = http.client.HTTPConnection("127.0.0.1", link.server_address[1], timeout=5)
    try:
        conn.request(method, "/", body if isinstance(body, str) else json.dumps(body), sent)
        answer = conn.getresponse()
        text = answer.read()
        return answer.status, json.loads(text) if text else None, answer.headers
    finally:
        conn.close()


def test_the_page_reads_and_changes_settings(
    link: settings_link.SettingsLink, tmp_path: Path, changes: list[int]
) -> None:
    code, answer, headers = ask(link, {})
    assert code == 200 and headers["Access-Control-Allow-Origin"] == "null"
    assert [row["key"] for row in answer["settings"]] == [o.key for o in options.OPTIONS]
    assert changes == []

    code, answer, _ = ask(link, {"key": "quota_minutes", "value": 60})
    assert code == 200 and {"quota_minutes": 60}.items() <= {r["key"]: r["value"] for r in answer["settings"]}.items()
    assert ask(link, {"key": "providers.codex", "value": False})[0] == 200
    settings = load_settings(Paths.at(tmp_path))
    assert settings.raw["quota_minutes"] == 60 and settings.raw["providers"]["codex"] is False
    assert settings.raw["providers"]["claude"] is True
    deadline = time.monotonic() + 5  # the tray hears of a change after the page got its answer
    while len(changes) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(changes) == 2


@pytest.mark.parametrize(
    "headers",
    [
        {"X_Berkut_Token_Report": "yanlis"},
        {"X_Berkut_Token_Report": ""},
        {"Origin": "https://example.com"},
        {"Host": "example.com"},
    ],
)
def test_anyone_else_is_refused(link: settings_link.SettingsLink, tmp_path: Path, headers: dict[str, str]) -> None:
    code, answer, _ = ask(link, {"key": "quota_minutes", "value": 60}, **headers)
    assert code == 403 and "settings" not in answer
    assert not (tmp_path / "settings.json").exists()


def test_a_web_site_gets_no_permission_from_the_browser_check(link: settings_link.SettingsLink) -> None:
    code, _, headers = ask(link, "", "OPTIONS", Origin="https://example.com")
    assert code == 403 and "Access-Control-Allow-Origin" not in headers
    assert ask(link, "", "OPTIONS")[0] == 204


@pytest.mark.parametrize(
    "body",
    [
        {"key": "quota_minutes", "value": 5},
        {"key": "quota_minutes", "value": True},
        {"key": "quota_minutes", "value": "60"},
        {"key": "claude_quota_command", "value": 1},
        {"key": "backup_dir", "value": "x"},
        {"key": ["quota_minutes"], "value": 60},
        {"value": 60},
        [],
        "bozuk",
    ],
)
def test_only_the_offered_values_are_written(
    link: settings_link.SettingsLink, tmp_path: Path, changes: list[int], body: Any
) -> None:
    assert ask(link, body)[0] == 400
    assert not (tmp_path / "settings.json").exists() and changes == []


def test_a_request_that_is_too_long_is_refused_unread(
    link: settings_link.SettingsLink, tmp_path: Path, changes: list[int]
) -> None:
    # Windows may reset a connection that is closed with unread data, before the answer arrives.
    with contextlib.suppress(ConnectionError):
        assert ask(link, " " * 2000)[0] == 400
    assert not (tmp_path / "settings.json").exists() and changes == []


def test_a_broken_settings_file_is_reported_and_kept(link: settings_link.SettingsLink, tmp_path: Path) -> None:
    (tmp_path / "settings.json").write_text("{bozuk", encoding="utf-8")
    code, answer, _ = ask(link, {"key": "quota_minutes", "value": 60})
    assert code == 409 and "settings.json" in answer["error"]
    assert (tmp_path / "settings.json").read_text(encoding="utf-8") == "{bozuk"


def test_the_address_file_goes_away_with_the_tray(tmp_path: Path) -> None:
    link = settings_link.start(Paths.at(tmp_path), lambda: None)
    assert link and link.server_address[0] == "127.0.0.1"
    text = (tmp_path / settings_link.LINK_FILE).read_text(encoding="utf-8")
    assert link.key in text and link.host in text
    link.stop()
    assert not (tmp_path / settings_link.LINK_FILE).exists()


def test_the_tray_works_when_the_link_cannot_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any) -> None:
        raise PermissionError("engellendi")

    monkeypatch.setattr(settings_link, "atomic_write_text", refuse)
    assert settings_link.start(Paths.at(tmp_path), lambda: None) is None
