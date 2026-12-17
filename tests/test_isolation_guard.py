"""The test process must never fall back to the user's agent or archive roots."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from tokenraporu import collector, config


def test_isolation_survives_fixture_undo_and_missing_overrides(
    isolated_agent_homes: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TOKEN_RAPORU_HOME", str(isolated_agent_homes / "temporary"))
    monkeypatch.undo()
    for name in ("TOKEN_RAPORU_HOME", "TOKEN_RAPORU_SOURCE_HOME", "USERPROFILE", "HOME"):
        os.environ.pop(name, None)
    assert config.data_home() == isolated_agent_homes / ".token-raporu"
    assert config.source_home() == isolated_agent_homes
    assert collector.run(report=False, backup=False) == collector.EXIT_OK
