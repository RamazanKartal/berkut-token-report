"""The settings a user can change from the dashboard, the tray menu or with the `settings` command.

Every other setting stays in settings.json. A change is written there and nothing else in the file is touched.
"""

from __future__ import annotations

import json
import math
import threading
from typing import Any, NamedTuple

from berkut_token_report import i18n
from berkut_token_report.config import Paths, Settings, atomic_write_text, load_settings
from berkut_token_report.i18n import mark, tr


class Option(NamedTuple):
    key: str  # in settings.json; a dot separates the two levels
    label: str
    minutes: tuple[int, ...] = ()  # empty: on or off
    subscription: str = ""  # the provider whose monthly payment in US dollars this is; 0 means none
    languages: bool = False  # the value is the name of a language file, or "" for the language of the system
    menu: bool = True  # also in the tray menu, which holds only the most common ones


OPTIONS = (
    Option("language", mark("Language"), languages=True),
    Option("collect_minutes", mark("Count tokens every"), (5, 10, 15, 30, 60)),
    Option("quota_minutes", mark("Ask for quota every"), (30, 60, 120, 240)),
    Option("claude_quota_command", mark("Ask for Claude quota")),
    Option("codex_quota_command", mark("Ask for Codex quota")),
    Option("agy_quota_command", mark("Ask for Antigravity quota")),
    Option("claude_quota_model_fallback", mark("Small model request if Claude does not answer (uses a little quota)")),
    Option("notifications.errors", mark("Error notifications")),
    Option("notifications.quota", mark("Quota notifications")),
    Option("stale_after_minutes", mark("Warn when data is older than"), (15, 30, 60, 120), menu=False),
    Option("providers.claude", mark("Count Claude Code usage"), menu=False),
    Option("providers.codex", mark("Count Codex usage"), menu=False),
    Option("providers.antigravity", mark("Count Antigravity usage"), menu=False),
    Option("subscriptions.claude", mark("Claude subscription (monthly)"), subscription="claude", menu=False),
    Option("subscriptions.codex", mark("ChatGPT / Codex subscription (monthly)"), subscription="codex", menu=False),
    Option(
        "subscriptions.antigravity",
        mark("Google / Antigravity subscription (monthly)"),
        subscription="antigravity",
        menu=False,
    ),
)


MAX_USD = 10_000


def entries(settings: Settings, option: Option) -> list[dict[str, Any]]:
    """The subscriptions of the option's provider. settings.json may hold more than one."""
    return [entry for entry in settings.subscriptions if entry.get("provider") == option.subscription]


def current(settings: Settings, option: Option) -> Any:
    if option.subscription:
        amounts = [entry.get("monthly_usd") for entry in entries(settings, option)]
        return round(sum(n for n in amounts if isinstance(n, int | float)), 2)
    value: Any = settings.raw
    for part in option.key.split("."):
        value = value.get(part)
    return value if option.minutes or option.languages else value is True


def named() -> dict[str, str]:
    """The choices of the language setting: each language under its own name."""
    return {"": tr("Same as the system"), **{code: entry["name"] for code, entry in i18n.languages().items()}}


_CHANGING = threading.Lock()  # the tray menu and the dashboard change the same file


def offers(option: Option, value: object) -> bool:
    if option.minutes:
        return type(value) is int and value in option.minutes
    if option.languages:
        return value in named()
    if option.subscription:
        return type(value) in (int, float) and math.isfinite(value) and 0 <= value <= MAX_USD  # type: ignore[arg-type,operator]
    return isinstance(value, bool)


def change(paths: Paths, option: Option, value: float | bool | str) -> None:
    """Raises SettingsError, and writes nothing, when the file is broken."""
    with _CHANGING:
        settings = load_settings(paths)
        stored = json.loads(paths.settings.read_text(encoding="utf-8-sig")) if paths.settings.exists() else {}
        if option.subscription:
            stored["subscriptions"] = _with_payment(settings, option, float(value))
        else:
            *parents, last = option.key.split(".")
            target = stored
            for part in parents:
                target = target.setdefault(part, {})
            target[last] = value
        atomic_write_text(paths.settings, json.dumps(stored, indent=2, ensure_ascii=False) + "\n")


def _with_payment(settings: Settings, option: Option, usd: float) -> list[Any]:
    """The whole list with one payment for this provider. Other providers' entries stay as they are."""
    before = entries(settings, option)
    stored = settings.subscriptions if settings.raw["subscriptions"] is None else settings.raw["subscriptions"]
    if not usd:
        return [entry for entry in stored if entry not in before]
    # A plan name and its start date belong to the amount they were entered with.
    same = len(before) == 1 and before[0].get("monthly_usd") == usd
    new = {key: value for key, value in before[0].items() if key != "assumed"} if same else {}
    new = {**new, "provider": option.subscription, "monthly_usd": round(usd, 2)}
    at = stored.index(before[0]) if before else len(stored)
    rest = [entry for entry in stored if entry not in before]
    return [*rest[:at], new, *rest[at:]]


# Typed words: the English ones work in every language.
NONE, SYSTEM = ("none", "yok"), ("system", "sistem")
SWITCH = {"on": True, "off": False, "acik": True, "açık": True, "kapali": False, "kapalı": False}


def parse(option: Option, text: str) -> float | bool | str | None:
    """The value a user typed, or None when the option does not offer it."""
    if option.languages:
        code = "" if text.lower() in SYSTEM else text.lower()
        return code if code in named() else None
    if option.subscription:
        try:
            usd = 0 if text.lower() in NONE else float(text.replace(",", "."))
        except ValueError:
            return None
        return usd if offers(option, usd) else None
    if option.minutes:
        return int(text) if text.isascii() and text.isdigit() and int(text) in option.minutes else None
    return SWITCH.get(text.lower())


def choices(option: Option) -> str:
    if option.languages:
        return ", ".join(code or tr("system") for code in named())
    if option.subscription:
        return tr("none, or dollars a month, for example 20")
    return ", ".join(map(str, option.minutes)) if option.minutes else tr("on, off")


def shown(option: Option, value: Any) -> str:
    if option.languages:
        return str(value) or tr("system")
    if option.subscription:
        return tr("{0:g} dollars", value) if value else tr("none")
    return tr("{0} minutes", value) if option.minutes else (tr("on") if value else tr("off"))
