"""The language of everything a user reads.

The English texts are in the code: `tr("Saved: {0}", name)`. A translation is one file, locales/<language>.json,
and a text it does not have stays English. A new file there is a new choice in the settings; see docs.

- `[file|files]` in a text is chosen by the number before it.
- `##` starts a note for translators that tells two equal English texts apart; it is never shown.
- `mark()` names a text that is translated only where it is shown: constants, and reasons kept in the archive.
"""

from __future__ import annotations

import ctypes
import json
import locale
import os
import re
import subprocess
import sys
from functools import cache
from importlib import resources
from typing import Any

ENV_LANGUAGE = "BERKUT_TOKEN_REPORT_LANGUAGE"
ENGLISH: dict[str, Any] = {"name": "English", "locale": "en-GB", "decimal": ".", "csv": ",", "program": {}, "page": {}}

_chosen = ""


@cache
def languages() -> dict[str, dict[str, Any]]:
    """Language code -> its file. English first: it needs no file."""
    found = {"en": ENGLISH}
    for entry in sorted(resources.files("berkut_token_report").joinpath("locales").iterdir(), key=lambda e: e.name):
        if entry.name.endswith(".json"):
            found[entry.name.removesuffix(".json")] = json.loads(entry.read_text(encoding="utf-8"))
    return found


@cache
def system_language() -> str:
    """The language of the user's system when there is a translation for it, else English."""
    name: str | None = None
    if sys.platform == "win32":
        name = locale.windows_locale.get(ctypes.windll.kernel32.GetUserDefaultUILanguage())
    else:
        name = next((v for k in ("LC_ALL", "LC_MESSAGES", "LANG") if (v := os.environ.get(k))), None)
        if sys.platform == "darwin" and (name or "C").startswith("C"):  # a background task has no LANG
            try:
                name = subprocess.run(
                    ["defaults", "read", "-g", "AppleLocale"], capture_output=True, text=True, check=False, timeout=5
                ).stdout.strip()
            except OSError, subprocess.SubprocessError:
                name = None
    code = re.split(r"[_.-]", name or "")[0].lower()
    return code if code in languages() else "en"


def use(chosen: str) -> None:
    """Called with the `language` setting each time the settings are read; empty follows the system."""
    global _chosen
    _chosen = chosen


def language() -> str:
    for code in (os.environ.get(ENV_LANGUAGE, ""), _chosen):
        if code in languages():
            return code
    return system_language()


def current() -> dict[str, Any]:
    return languages()[language()]


_CHOICE = re.compile(r"\[([^\[\]|]*)\|([^\[\]|]*)\]")
_NUMBER = re.compile(r"\{(\d+)[^{}]*\}")


def _with_number(text: str, args: tuple[object, ...]) -> str:
    def pick(match: re.Match[str]) -> str:
        before = _NUMBER.findall(text, 0, match.start()) or _NUMBER.findall(text)
        return match[1] if before and str(args[int(before[-1])]) == "1" else match[2]

    return _CHOICE.sub(pick, text)


def tr(text: str, *args: object) -> str:
    """The text in the user's language. {0}, {1} ... take the arguments, with the format of str.format."""
    found: str = current()["program"].get(text) or text.partition("##")[0]
    return _with_number(found, args).format(*args) if args else found


def mark(text: str) -> str:
    return text


def decimal(number: str) -> str:
    """A number formatted by Python, with the decimal sign of the language."""
    return number.replace(".", current()["decimal"])
