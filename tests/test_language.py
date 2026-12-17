"""Two languages: what is chosen, that nothing is left untranslated, and that a change reaches the page."""

from __future__ import annotations

import ast
import io
import json
import re
import string
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from berkut_token_report import cli, collector, i18n, options, quotas, settings_link, tray
from berkut_token_report.config import SettingsError, load_settings
from conftest import Env

SOURCE = Path(i18n.__file__).parent
TEMPLATE = SOURCE / "dashboard" / "template.html"
OTHERS = [code for code in i18n.languages() if code != "en"]


@pytest.fixture
def free(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Without the variable that keeps the other tests in Turkish; the system speaks English."""
    monkeypatch.delenv(i18n.ENV_LANGUAGE)
    monkeypatch.setattr(i18n, "system_language", lambda: "en")
    yield monkeypatch
    i18n.use("")


def program_texts() -> set[str]:
    found = set()
    for file in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("tr", "mark"):
                first = node.args[0]
                if isinstance(first, ast.Constant) and isinstance(first.value, str):
                    found.add(first.value)
    return found


def _template_key(text: str, at: int) -> str:
    """The key of the tagged template that starts at `at`, just after its backtick."""
    key, number = "", 0
    while text[at] != "`":
        if text[at] == "\\":
            key, at = key + text[at + 1], at + 2
        elif text.startswith("${", at):
            key, number, depth, at = key + f"{{{number}}}", number + 1, 1, at + 2
            while depth:
                if text[at] in "'`":  # a string or a template inside the expression
                    at = _skip(text, at)
                    continue
                depth += {"{": 1, "}": -1}.get(text[at], 0)
                at += 1
        else:
            key, at = key + text[at], at + 1
    return key


def _skip(text: str, at: int) -> int:
    quote, at = text[at], at + 1
    while text[at] != quote:
        if text[at] == "\\":
            at += 2
        elif quote == "`" and text.startswith("${", at):
            depth, at = 1, at + 2
            while depth:
                if text[at] in "'`":
                    at = _skip(text, at)
                    continue
                depth += {"{": 1, "}": -1}.get(text[at], 0)
                at += 1
        else:
            at += 1
    return at + 1


def page_texts() -> set[str]:
    html = TEMPLATE.read_text(encoding="utf-8")
    script = html[html.index("<script>\n(function") :]
    found = {re.sub(r"\\(.)", r"\1", m[1]) for m in re.finditer(r"\btr\('((?:[^'\\]|\\.)*)'", script)}
    found |= {_template_key(script, m.end()) for m in re.finditer(r"\btr`", script)}
    markup = re.sub(r"<svg.*?</svg>", "", html[html.index("<body>") : html.index('<script id="veri-js"')], flags=re.S)
    shown = re.findall(r">([^<>]+)<", markup) + re.findall(r'(?:title|aria-label)="([^"]+)"', markup)
    return found | {text.strip() for text in shown if re.search(r"[^\W\d_]{2}", text)}


# --- The translations ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("code", OTHERS)
@pytest.mark.parametrize("part", ["program", "page"])
def test_every_text_is_translated_and_no_translation_is_left_over(code: str, part: str) -> None:
    used = program_texts() if part == "program" else page_texts()
    assert len(used) > 300  # the search itself works
    assert set(i18n.languages()[code][part]) == used


@pytest.mark.parametrize("code", OTHERS)
def test_a_translation_keeps_the_places_for_values(code: str) -> None:
    for part in ("program", "page"):
        for text, translated in i18n.languages()[code][part].items():
            assert translated.strip(), text
            if part == "program":
                # A text without a place is never formatted, so its braces and % are plain characters.
                assert sorted(set(_fields(text))) == sorted(set(_fields(translated))), text
                assert text.count("%s") == translated.count("%s") and text.count("%d") == translated.count("%d"), text
            else:
                assert set(re.findall(r"\{\d+\}", text)) == set(re.findall(r"\{\d+\}", translated)), text


def _fields(text: str) -> list[tuple[str | None, str | None, str | None]]:
    return [(name, spec, conv) for _, name, spec, conv in string.Formatter().parse(text) if name is not None]


def test_no_turkish_is_left_in_the_code() -> None:
    """A new text written in Turkish would stay Turkish for everyone."""
    letters = re.compile("[çğıöşüÇĞİÖŞÜ]")
    typed = {"açık", "kapalı"}  # words the `settings` command accepts
    for file in SOURCE.rglob("*.py"):
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value not in typed:
                assert not letters.search(node.value), f"{file.name}:{node.lineno}"
    assert not letters.search(TEMPLATE.read_text(encoding="utf-8"))


def test_every_command_help_can_be_translated() -> None:
    """ASCII Turkish such as "tanilama" has none of the letters looked for above."""
    for node in ast.walk(ast.parse((SOURCE / "cli.py").read_text(encoding="utf-8"))):
        if isinstance(node, ast.keyword) and node.arg == "help":
            assert not isinstance(node.value, ast.Constant), f"cli.py:{node.value.lineno}"


def test_turkish_is_written_with_its_own_letters() -> None:
    plain = re.compile(
        r"\b(acik|arsiv\w*|ayrinti|baska|basarisiz|bulunamadi|calis\w*|degil|dogrula\w*|gecersiz|gorev\w*|gunluk|henuz|"
        r"hicbir|icin|kapali|kayit\w*|klasor\w*|kullanim\w*|okunamadi|once|saglayici\w*|sonuc|surum\w*|yazilamadi)\b"
    )
    for text, translated in i18n.languages()["tr"]["program"].items():
        lower = re.sub(r"\b[A-Z]{2,}\b", "", translated).lower()  # OKUNAMADI is right in capitals
        assert not plain.search(lower), text


def test_redirected_output_survives_a_western_code_page(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(i18n.ENV_LANGUAGE, "tr")
    raw = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(raw, encoding="cp1252"))
    with pytest.raises(SystemExit) as done:
        cli.main(["--help"])
    print("Arşiv: C:\\Yeni Kişi\\a.db\nışık")
    sys.stdout.flush()
    text = raw.getvalue().decode("cp1252")
    assert done.value.code == 0 and "son durum özeti" in text and "arsivi bir yedekten geri yükle" in text
    # Plain letters in a sentence; a path keeps the code, because "Kisi" would be another folder.
    assert "Arsiv: C:\\Yeni Ki\\u015fi\\a.db" in text and text.rstrip().endswith("isik")


# --- The choice ----------------------------------------------------------------------------------------------


def test_the_system_decides_until_the_user_chooses(env: Env, free: pytest.MonkeyPatch) -> None:
    load_settings(env.paths)
    assert i18n.language() == "en"
    free.setattr(i18n, "system_language", lambda: "tr")
    assert i18n.language() == "tr"
    env.paths.settings.parent.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text('{"language": "en"}', encoding="utf-8")
    load_settings(env.paths)
    assert i18n.language() == "en"


@pytest.mark.parametrize(("name", "code"), [("tr_TR.UTF-8", "tr"), ("de_DE.UTF-8", "en"), ("C", "en"), ("", "en")])
def test_a_system_without_a_translation_gets_english(monkeypatch: pytest.MonkeyPatch, name: str, code: str) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    for variable in ("LC_ALL", "LC_MESSAGES"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("LANG", name)
    i18n.system_language.cache_clear()
    try:
        assert i18n.system_language() == code
    finally:
        i18n.system_language.cache_clear()


@pytest.mark.parametrize("value", ["xx", 5, None, ["en"]])
def test_an_unknown_language_is_named_in_the_error(env: Env, free: pytest.MonkeyPatch, value: object) -> None:
    env.paths.settings.parent.mkdir(parents=True, exist_ok=True)
    env.paths.settings.write_text(json.dumps({"language": value}), encoding="utf-8")
    with pytest.raises(SettingsError, match="'language' must be empty or one of these: en, tr"):
        load_settings(env.paths)


def test_the_command_changes_the_language(
    env: Env, free: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["settings", "language"]) == 0
    assert capsys.readouterr().out.strip() == "system"
    assert cli.main(["settings", "language", "tr"]) == 0
    assert cli.main(["settings", "claude_quota_command", "off"]) == 0  # English words work in every language
    assert "claude_quota_command: kapalı" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["--help"])
    assert "tüm kaynakları" not in (text := capsys.readouterr().out) and "son durum özeti" in text
    assert cli.main(["settings", "language", "system"]) == 0
    assert load_settings(env.paths).raw["language"] == ""
    assert cli.main(["settings", "language", "xx"]) == 2


def test_the_settings_page_offers_the_languages_by_name(env: Env, free: pytest.MonkeyPatch) -> None:
    row = next(row for row in settings_link.listing(env.paths) if row["key"] == "language")
    assert row["names"] == [("", "Same as the system"), ("en", "English"), ("tr", "Türkçe")] and row["value"] == ""
    option = next(o for o in options.OPTIONS if o.key == "language")
    assert options.offers(option, "tr") and not options.offers(option, "xx") and not options.offers(option, 1)


# --- What the user sees --------------------------------------------------------------------------------------


def test_english_everywhere_after_a_run(env: Env, free: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["collect"]) == collector.EXIT_OK
    out = capsys.readouterr().out
    assert "Result      : complete" in out and "Dashboard   : " in out
    page = env.paths.report_html.read_text(encoding="utf-8")
    assert '"lang": "en"' in page and "Genel Bak" not in page
    status = tray.read_status(env.paths)
    assert "Weekly usage" in tray.tooltip(status, False)
    assert tray.summary_groups(status, True).updated.endswith(" · Tracking is paused")
    assert tray.compact(1.25e9) == "1.25 B" and tray.compact(12_000) == "12 K" and tray.remaining_text(40) == "60%"


def test_a_new_language_rewrites_the_page(env: Env, free: pytest.MonkeyPatch) -> None:
    env.collect()
    option = next(o for o in options.OPTIONS if o.key == "language")
    options.change(env.paths, option, "tr")
    env.collect()
    page = env.paths.report_html.read_text(encoding="utf-8")
    assert '"lang": "tr"' in page and '"Overview": "Genel Bakış"' in page
    assert '"language":"tr"' in env.paths.report_data.read_text(encoding="utf-8")


def test_the_number_before_it_chooses_the_word(free: pytest.MonkeyPatch) -> None:
    assert i18n.tr("{0}: {1} [record|records] could not be read and [was|were] not archived", "x", 1).endswith(
        "1 record could not be read and was not archived"
    )
    assert "2 records could not be read and were" in i18n.tr(
        "{0}: {1} [record|records] could not be read and [was|were] not archived", "x", 2
    )


def test_the_page_does_the_same() -> None:
    html = TEMPLATE.read_text(encoding="utf-8")
    code = html[html.index("const L10N =") : html.index("function translateMarkup")]
    script = code + (
        "const say = n => tr`The usage of ${n} [project|projects] has no price; they are not in the ranking and stay "
        'in the table as "no price".`;\n'
        "console.log(JSON.stringify([say('1'), say('1,234'), tr('day##column'), tr`${'$&'} min`]))"
    )
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    one, many, note, raw = json.loads(done.stdout)
    assert "1 project has" in one and "1,234 projects has" in many and note == "day" and raw == "$& min"


@pytest.mark.parametrize("code", ["en", "tr"])
def test_a_stored_quota_reason_is_shown_in_the_language_of_the_user(monkeypatch: pytest.MonkeyPatch, code: str) -> None:
    monkeypatch.setenv(i18n.ENV_LANGUAGE, code)
    shown = [
        quotas.reason_text(stored)
        for stored in (
            "asked too often (429); will ask again after 14:05", "missing: primary", "Claude CLI not found", "timed out",
            "TimeoutExpired", "KeyError",
        )
    ]  # fmt: skip
    assert shown == {
        "en": ["asked too often (429); will ask again after 14:05", "missing: primary", "Claude CLI not found",
               "timed out", "timed out", "KeyError"],
        "tr": ["çok sık soruldu (429); 14:05 sonrası yeniden sorulacak", "eksik: primary", "Claude CLI bulunamadı",
               "zaman aşımı", "zaman aşımı", "KeyError"],
    }[code]  # fmt: skip


@pytest.mark.parametrize("code", ["en", "tr"])
def test_the_tray_reads_the_result_in_every_language(
    env: Env, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], code: str
) -> None:
    monkeypatch.setenv(i18n.ENV_LANGUAGE, code)
    env.collect()
    with env.db() as conn:
        quotas.print_outcomes(conn, load_settings(env.paths), {"claude": quotas.ASKED, "codex": quotas.WAITING})
    printed = capsys.readouterr().out
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, printed, ""))
    text = tray.update_now()
    asked, waits = {
        "en": ("Quota asked: Claude.", "asked too often; the last reading stays: Codex."),
        "tr": ("Kota soruldu: Claude.", "son ölçüm duruyor: Codex."),
    }[code]
    assert asked in text and waits in text
