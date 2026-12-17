"""Folder, command, task and file names are English in every language. Only legacy.py knows the earlier ones."""

from __future__ import annotations

import re
from pathlib import Path

from berkut_token_report import cli, scheduler
from berkut_token_report.config import DEFAULT_SETTINGS
from conftest import Env
from helpers import claude_line, write_jsonl

ROOT = Path(__file__).resolve().parents[1]
EARLIER = re.compile(
    r"(?i:token.?raporu|toplayici|ayarlar\.json|ayar-baglantisi|fiyat-ek|rapor\.html|rapor-|arsiv|durum\.json)"
    r"|\bTAMAM\b|\bDURAKLATILDI\b",
    re.ASCII,  # or "i" would also match the dotless i of the Turkish texts
)
# Turkish words as they were written in names, without their own letters.
WORDS = re.compile(
    r"(?<![a-z])(ayar\w*|rapor\w*|arsiv\w*|durum\w*|fiyat\w*|yedek\w*|kilit\w*|toplayici|gunluk|surum\w*|duraklat\w*"
    r"|tanilama|yarim|onbellek|bozuk|sema\d*|oncesi|kota|saglik|maliyet|modeller|projeler|ajanlar|oturumlar)(?![a-z])",
    re.IGNORECASE,
)
PROGRAM = [
    p for p in (ROOT / "src").rglob("*") if p.suffix in (".py", ".html", ".ps1", ".json") and p.name != "legacy.py"
]
ENGLISH = [ROOT / "README.md", ROOT / "SECURITY.md", *(ROOT / "docs").glob("*.md")]
SCRIPTS = [ROOT / "install.ps1", ROOT / "install.sh", ROOT / "pyproject.toml"]


def found(pattern: re.Pattern[str], files: list[Path]) -> list[str]:
    return [
        f"{path.name}:{number}: {match.group()}"
        for path in files
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "1.0.0b2" not in line  # the sentence that tells users of the earlier versions what changed
        for match in pattern.finditer(line)
    ]


def names_only(files: list[Path]) -> list[Path]:
    return [p for p in files if p.suffix == ".py"]


def test_no_earlier_name_is_left() -> None:
    # In the Turkish texts "TAMAM" and "DURAKLATILDI" are words for people, not names.
    program = [line for line in found(EARLIER, PROGRAM) if not re.match(r"tr\.json:\d+: (TAMAM|DURAKLATILDI)$", line)]
    assert program + found(EARLIER, [*ENGLISH, *SCRIPTS, ROOT / "README.tr.md"]) == []


def test_the_program_and_the_english_documents_use_no_turkish_names() -> None:
    assert found(WORDS, [*names_only(PROGRAM), *ENGLISH, *SCRIPTS]) == []


def test_every_file_in_the_data_folder_has_an_english_name(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-17T10:00:00Z", inp=10, out=5)])
    assert env.collect() == 0
    for command in (["backup"], ["pause"], ["pause", "--off"], ["shadow"]):
        cli.main(command)
    scheduler.write_launcher(env.paths, env.paths.home / "runtime-20260101-000000" / "Scripts" / "pythonw.exe")
    names = sorted(p.relative_to(env.paths.home).as_posix() for p in env.paths.home.rglob("*"))
    assert {"archive.db", "report.html", "report-data.js", "settings.json", "status.json"} <= set(names)
    assert "berkut-token-report.cmd" in names
    assert [name for name in names if EARLIER.search(name) or WORDS.search(name)] == []


def test_commands_tasks_and_settings_are_english(env: Env) -> None:
    shown = [scheduler.TASK_COLLECT, scheduler.TASK_SHADOW, scheduler.TASK_TRAY, scheduler.LAUNCHD_LABEL]
    shown += [
        scheduler.LAUNCHER,
        scheduler.LAUNCHER_POSIX,
        scheduler.INSTALL_HINT,
        scheduler.command(env.paths, "doctor"),
    ]
    shown += list(DEFAULT_SETTINGS)
    assert [text for text in shown if EARLIER.search(text.replace(str(env.paths.home), "")) or WORDS.search(text)] == []


def test_every_tab_that_is_linked_exists() -> None:
    page = (ROOT / "src" / "berkut_token_report" / "dashboard" / "template.html").read_text(encoding="utf-8")
    tabs = set(re.findall(r"^TABFN\.(\w+) = ", page, re.MULTILINE))
    listed = next(line for line in page.splitlines() if line.startswith("const TABS = "))
    assert set(re.findall(r"\['(\w+)', tr", listed)) == tabs
    program = "".join(path.read_text(encoding="utf-8") for path in PROGRAM if path.suffix == ".py")
    linked = re.findall(r"href: '#(\w+)'", page) + re.findall(r'open_report\((?:tab: str = )?"(\w+)"\)', program)
    assert linked and set(linked) <= tabs
