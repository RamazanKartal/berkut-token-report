"""A source folder that cannot be listed is reported, and what it held is not taken for deleted."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from berkut_token_report import diagnostics, shadow
from berkut_token_report.collector import EXIT_OK, EXIT_PARTIAL
from berkut_token_report.providers.antigravity import AntigravityProvider
from berkut_token_report.providers.claude import ClaudeProvider
from berkut_token_report.providers.codex import CodexProvider
from conftest import Env
from helpers import CodexSession, agy_db, agy_usage, claude_line, write_jsonl

Deny = Callable[[Path], None]


@pytest.fixture
def deny(monkeypatch: pytest.MonkeyPatch) -> Deny:
    """Refuse to list chosen folders, on every platform (pathlib and os.walk end in os.scandir/os.listdir)."""
    denied: set[str] = set()

    def guard(real: Callable[..., Any]) -> Callable[..., Any]:
        def listing(path: Any = ".") -> Any:
            if str(path) in denied:
                raise PermissionError(errno.EACCES, "Access is denied", str(path))
            return real(path)

        return listing

    monkeypatch.setattr(os, "scandir", guard(os.scandir))
    monkeypatch.setattr(os, "listdir", guard(os.listdir))
    return lambda folder: denied.add(str(folder))


def _status(env: Env, provider: str) -> tuple[str, str | None]:
    with env.db() as conn:
        run = conn.execute("SELECT status FROM runs ORDER BY id DESC LIMIT 1").fetchone()[0]
        error = conn.execute("SELECT error FROM provider_status WHERE provider=?", (provider,)).fetchone()[0]
    return run, error


def _missing(env: Env) -> int:
    with env.db() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM sources WHERE missing_since IS NOT NULL").fetchone()[0])


def _two_claude_folders(env: Env) -> Path:
    write_jsonl(env.claude / "open" / "a.jsonl", [claude_line("m1", "r1", "2026-11-01T10:00:00Z", inp=100)])
    hidden = env.claude / "hidden"
    write_jsonl(hidden / "b.jsonl", [claude_line("m2", "r2", "2026-11-01T11:00:00Z", inp=10, session="s2")])
    return hidden


def test_an_unreadable_claude_folder_is_partial_and_its_files_are_not_gone(env: Env, deny: Deny) -> None:
    hidden = _two_claude_folders(env)
    assert env.collect() == EXIT_OK
    deny(hidden)
    write_jsonl(env.claude / "open" / "a.jsonl", [claude_line("m3", "r3", "2026-11-01T12:00:00Z", inp=5)], append=True)
    assert env.collect() == EXIT_PARTIAL
    run, error = _status(env, "claude")
    assert run == "partial"
    assert error is not None and "1 klasör" in error
    assert _missing(env) == 0
    assert env.total("claude") == 115  # the readable folder goes on, the history of the other one stays


def test_a_full_run_keeps_the_labels_of_an_unreadable_folder(env: Env, deny: Deny) -> None:
    """The original sits in the unreadable folder; the fork's copy must not take its labels over."""
    original = claude_line("m1", "r1", "2026-11-01T10:00:00Z", inp=100, session="aaa", cwd="C:\\work\\Asil")
    fork = claude_line("m1", "r1", "2026-11-01T10:00:00Z", inp=100, session="zzz", cwd="C:\\work\\Fork")
    write_jsonl(env.claude / "hidden" / "a.jsonl", [original])
    write_jsonl(env.claude / "open" / "b.jsonl", [fork])
    assert env.collect() == EXIT_OK
    deny(env.claude / "hidden")
    assert env.collect(full=True) == EXIT_PARTIAL
    with env.db() as conn:
        assert conn.execute("SELECT project FROM events").fetchall() == [("Asil",)]
    assert _missing(env) == 0


def test_the_shadow_fails_while_a_folder_is_unreadable(env: Env, deny: Deny) -> None:
    hidden = _two_claude_folders(env)
    assert env.collect() == EXIT_OK
    deny(hidden)
    assert shadow.run(env.paths) == 1
    result = shadow.load_result(shadow.result_files(env.paths)[-1])
    assert result["only_in_archive_source_present"]["events"] == 1  # not excused as a deleted file


def test_an_unreadable_codex_day_is_partial(env: Env, deny: Deny) -> None:
    for day, sid in (("01", "c1"), ("02", "c2")):
        session = CodexSession(sid, f"2026-11-{day}T10:00:00Z").call(f"2026-11-{day}T10:00:09Z", 100, 0, 10)
        write_jsonl(env.codex / "sessions" / "2026" / "11" / day / f"rollout-{sid}.jsonl", session.lines)
    assert env.collect() == EXIT_OK
    deny(env.codex / "sessions" / "2026" / "11" / "02")
    assert env.collect() == EXIT_PARTIAL
    assert _missing(env) == 0
    assert env.total("codex") == 220


def test_an_unreadable_agy_folder_is_partial_even_with_no_known_file(env: Env, deny: Deny) -> None:
    usage = agy_usage("r1", inp=10, read=0, think=0, visible=5)
    gens = [(usage, "gemini-4-neon", "2026-11-01T10:00:00Z")]
    agy_db(env.agy / "antigravity" / "conversations" / "a.db", gens=gens, steps=[(usage, "2026-11-01T10:00:00Z")])
    assert env.collect() == EXIT_OK
    ide = env.agy / "antigravity-ide" / "conversations"
    ide.mkdir(parents=True)
    deny(ide)
    assert env.collect() == EXIT_PARTIAL
    error = _status(env, "antigravity")[1]
    assert error is not None and "1 klasör" in error


def test_doctor_names_the_unreadable_folder(env: Env, deny: Deny, capsys: pytest.CaptureFixture[str]) -> None:
    hidden = _two_claude_folders(env)
    deny(hidden)
    assert env.collect() == EXIT_PARTIAL
    assert diagnostics.run(env.paths) == 1
    assert str(hidden) in capsys.readouterr().out


@pytest.fixture
def tree(tmp_path: Path) -> Iterator[Path]:
    """Names and shapes that a hand-written walk could treat differently from pathlib's rglob/glob."""
    root = tmp_path / "t"
    names = ["b.jsonl", "a.JSONL", ".gizli/x.jsonl", "a/b/c/y.jsonl", "a/rollout-1.jsonl", "a/rollout-2.jsonl.zst",
             "a/rollout-3.txt", "Z/rollout-4.jsonl", "z1.db", "a/no.db", "a/[x]/q.jsonl"]  # fmt: skip
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).touch()
    (root / "klasor.jsonl").mkdir()
    if sys.platform == "win32":
        target = tmp_path / "elsewhere"
        target.mkdir()
        (target / "j.jsonl").touch()
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(root / "junction"), str(target)], check=True, capture_output=True
        )
    yield root


def test_readable_trees_are_found_exactly_as_before(tree: Path, tmp_path: Path) -> None:
    assert ClaudeProvider(tree).discover() == sorted(tree.rglob("*.jsonl"))
    home = tmp_path / "codex"
    home.mkdir()
    tree.rename(home / "sessions")
    moved = home / "sessions"
    expected = sorted(p for p in moved.rglob("rollout-*") if p.name.endswith((".jsonl", ".jsonl.zst")))
    assert CodexProvider(home).discover() == expected
    assert len(expected) == 3
    assert AntigravityProvider([moved], scratch=tmp_path).discover() == sorted(moved.glob("*.db"))
