from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from berkut_token_report import collector, launchd  # noqa: E402
from berkut_token_report.config import Paths  # noqa: E402

TOK = "input_tokens+output_tokens+cache_read_tokens+cache_write_5m_tokens+cache_write_1h_tokens+unsplit_tokens"


@pytest.fixture(autouse=True)
def isolated_agent_homes(tmp_path: Path) -> Iterator[Path]:
    """A separate patcher survives a test's monkeypatch.undo() and fails closed if env is cleared."""
    root = tmp_path.parent / f"{tmp_path.name}-isolated-agent-home"
    root.mkdir()
    guard = pytest.MonkeyPatch()
    guard.setattr(Path, "home", classmethod(lambda cls: root))
    for name, value in (
        ("BERKUT_TOKEN_REPORT_HOME", root / "data"),
        ("BERKUT_TOKEN_REPORT_SOURCE_HOME", root / "sources"),
        ("USERPROFILE", root),
        ("HOME", root),
        ("BERKUT_TOKEN_REPORT_LANGUAGE", "tr"),  # the texts asserted in most tests; test_language.py tests the rest
    ):
        guard.setenv(name, str(value))
    # launchd knows one job by its name, wherever its file lies: a test must never reach the real one.
    guard.setattr(launchd, "_launchctl", lambda *args: pytest.fail(f"real launchctl: {args}"))
    try:
        yield root
    finally:
        guard.undo()


@dataclass
class Env:
    src: Path
    paths: Paths

    @property
    def claude(self) -> Path:
        return self.src / ".claude" / "projects"

    @property
    def codex(self) -> Path:
        return self.src / ".codex"

    @property
    def agy(self) -> Path:
        return self.src / ".gemini"

    def collect(self, **kw: object) -> int:
        return collector.run(paths=self.paths, **kw)  # type: ignore[arg-type]

    def written(self) -> bytes:
        """Every byte the program wrote: archive (with its WAL), dashboard data, backups and logs."""
        return b"".join(p.read_bytes() for p in sorted(self.paths.home.rglob("*")) if p.is_file())

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        """Commit and CLOSE (sqlite3's own context manager only commits; an open handle locks the file on Windows)."""
        conn = sqlite3.connect(self.paths.db)
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def total(self, provider: str | None = None, where: str = "excluded IS NULL AND confidence!='uncertain'") -> int:
        with self.db() as conn:
            sql = f"SELECT COALESCE(SUM({TOK}),0) FROM events WHERE {where}" + (" AND provider=?" if provider else "")
            return int(conn.execute(sql, (provider,) if provider else ()).fetchone()[0])

    def count(self, provider: str | None = None, where: str = "excluded IS NULL") -> int:
        with self.db() as conn:
            sql = f"SELECT COUNT(*) FROM events WHERE {where}" + (" AND provider=?" if provider else "")
            return int(conn.execute(sql, (provider,) if provider else ()).fetchone()[0])


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Env]:
    src = tmp_path / "src-home"
    home = tmp_path / "data-home"
    src.mkdir()
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_SOURCE_HOME", str(src))
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_HOME", str(home))
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_BUSY_MS", "300")
    yield Env(src=src, paths=Paths.at(home))
