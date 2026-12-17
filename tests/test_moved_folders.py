"""Records in a folder the user moved (CLAUDE_CONFIG_DIR, CODEX_HOME, settings.json), and small display rules."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from berkut_token_report import claude_usage, collector, config, diagnostics, local_cli, quotas
from conftest import Env
from helpers import CodexSession, agy_db, agy_usage, claude_line, write_jsonl


def _set(env: Env, **values: object) -> None:
    config.ensure_home(env.paths)
    env.paths.settings.write_text(json.dumps(values), encoding="utf-8")


@pytest.fixture
def moved(env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    """Both tools moved; the variables are visible as on a user's computer."""
    claude, codex = tmp_path / "tasindi ğ" / "claude", tmp_path / "tasindi ğ" / "codex"
    write_jsonl(claude / "projects" / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=1)])
    codex_lines = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10).lines
    write_jsonl(codex / "sessions" / "rollout-a.jsonl", codex_lines)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    return env


def test_the_tools_own_variables_name_the_folder(moved: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    assert config.tool_dir("claude") == moved.src / ".claude"  # a test source home always wins
    monkeypatch.delenv("BERKUT_TOKEN_REPORT_SOURCE_HOME")
    assert config.tool_dir("claude") == Path(os.environ["CLAUDE_CONFIG_DIR"])
    assert config.tool_dir("codex") == Path(os.environ["CODEX_HOME"])


def test_install_remembers_the_folders_for_the_scheduled_task(moved: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    _set(moved, backup_keep=5)
    monkeypatch.delenv("BERKUT_TOKEN_REPORT_SOURCE_HOME")
    assert len(config.remember_tool_dirs(moved.paths)) == 2
    assert config.remember_tool_dirs(moved.paths) == []  # already there
    monkeypatch.setenv("BERKUT_TOKEN_REPORT_SOURCE_HOME", str(moved.src))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    monkeypatch.delenv("CODEX_HOME")
    moved.collect()
    assert (moved.total("claude"), moved.total("codex")) == (6, 110)
    assert config.load_settings(moved.paths).raw["backup_keep"] == 5
    # The quota tools started by this run look in the same place.
    assert os.environ["CLAUDE_CONFIG_DIR"].endswith("claude") and os.environ["CODEX_HOME"].endswith("codex")


def test_a_chosen_folder_without_records_is_reported(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    _set(env, claude_dir=str(tmp_path / "yanlis"))
    assert env.collect() == collector.EXIT_PARTIAL
    with env.db() as conn:
        assert "claude_dir" in conn.execute("SELECT error FROM provider_status WHERE provider='claude'").fetchone()[0]
    # Earlier usage from another folder does not hide it, on any later run.
    _set(env)
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=1)])
    assert env.collect() == collector.EXIT_OK
    _set(env, claude_dir=str(tmp_path / "yanlis"))
    assert [env.collect(), env.collect()] == [collector.EXIT_PARTIAL] * 2
    diagnostics.run(env.paths)
    assert "(klasör yok)" in capsys.readouterr().out


def test_a_relative_folder_is_refused(env: Env) -> None:
    _set(env, codex_dir="codex")
    with pytest.raises(config.SettingsError, match="codex_dir"):
        config.load_settings(env.paths)


def test_a_quoted_status_line_program_may_hold_spaces(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "claude"
    folder.mkdir()
    _set(env, claude_dir=str(folder))
    script = env.paths.home / quotas.STATUS_SCRIPT
    script.write_bytes(quotas.packaged_status_script())
    for start, missing in ((f'"{sys.executable}"', False), ('"C:/Yok Boyle/pwsh.exe"', True)):
        line = {"statusLine": {"command": f'{start} -File "{script}"'}}
        (folder / "settings.json").write_text(json.dumps(line), encoding="utf-8")
        found = quotas.status_line_problems(env.paths)
        assert any("bulunamadı" in text for text in found) is missing


@pytest.mark.skipif(sys.platform != "win32", reason="npm's .cmd starter")
def test_claude_installed_with_npm_is_found_and_gets_its_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "npm global"
    package = folder / "node_modules" / "@anthropic-ai" / "claude-code"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"version": "1"}', encoding="utf-8")
    (folder / "echo.py").write_text("import json, sys\nprint(json.dumps(sys.argv[1:]))", encoding="utf-8")
    starter = folder / "claude.cmd"
    starter.write_text(f'@echo off\n"{sys.executable}" "%~dp0\\echo.py" %*\n', encoding="utf-8")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "boş"))
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['SYSTEMROOT']}\\System32")
    exe, work = claude_usage._workplace(tmp_path)
    assert Path(exe).name.lower() == "claude.cmd"
    command = claude_usage._command(exe, tmp_path / "a b" / "log.txt")
    process = local_cli.start(command, work, dict(os.environ), stdin=subprocess.DEVNULL)
    assert json.loads(process.communicate(timeout=30)[0]) == command[1:]
    mark = claude_usage._version_mark(exe)
    (package / "package.json").write_text('{"version": "1.0.1"}', encoding="utf-8")
    assert claude_usage._version_mark(exe) != mark


def test_a_cost_with_an_unknown_cache_time_is_an_estimate(env: Env) -> None:
    line = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=1)
    line["message"]["usage"]["cache_creation_input_tokens"] = 100
    del line["message"]["usage"]["cache_creation"]
    write_jsonl(env.claude / "p" / "a.jsonl", [line])
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT price_id FROM events").fetchone()[0] == "anthropic/opus-5.5~tahmini"


def test_an_antigravity_request_without_a_time_is_an_estimate(env: Env) -> None:
    path = env.agy / "antigravity" / "conversations" / "c.db"
    usage = agy_usage("R", inp=5, read=0, think=0, visible=5)
    agy_db(path, gens=[(usage, "gemini-4-neon", "1970-01-01T00:00:00Z")], steps=[(usage, "1970-01-01T00:00:00Z")])
    env.collect()
    with env.db() as conn:
        row = conn.execute("SELECT confidence, note FROM events").fetchone()
    assert tuple(row) == ("single_source", "time_from_conversation_start")


def test_the_real_time_replaces_a_guessed_one(env: Env) -> None:
    usage = agy_usage("R", inp=5, read=0, think=0, visible=5)
    agy_db(env.agy / "antigravity" / "conversations" / "c.db",
           gens=[(usage, "gemini-4-neon", "1970-01-01T00:00:00Z")], steps=[(usage, "1970-01-01T00:00:00Z")])  # fmt: skip
    env.collect()
    t = "2026-11-05T10:00:05Z"
    agy_db(
        env.agy / "antigravity-cli" / "conversations" / "c.db", gens=[(usage, "gemini-4-neon", t)], steps=[(usage, t)]
    )
    for full in (False, True):
        env.collect(full=full)
        with env.db() as conn:
            row = conn.execute("SELECT local_day, confidence, note FROM events").fetchone()
        assert tuple(row) == ("2026-11-05", "verified", None)


def test_a_cost_below_one_cent_is_not_shown_as_zero(env: Env) -> None:
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    assert page.count("CENT(n) ? '<$' + nf(.01, 2)") == 2 and "S.exact ? fUsdX(n) : fUsdC(n)" in page
