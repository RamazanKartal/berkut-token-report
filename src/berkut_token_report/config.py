"""Paths and user settings. Everything the collector writes lives under one data directory."""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from berkut_token_report import i18n
from berkut_token_report.i18n import mark, tr

ENV_HOME = "BERKUT_TOKEN_REPORT_HOME"
PROVIDER_NAMES = ("claude", "codex", "antigravity")
ENV_SOURCE_HOME = "BERKUT_TOKEN_REPORT_SOURCE_HOME"

# provider -> (setting, the variable the tool itself reads, folder below the home)
TOOL_DIRS = {
    "claude": ("claude_dir", "CLAUDE_CONFIG_DIR", ".claude"),
    "codex": ("codex_dir", "CODEX_HOME", ".codex"),
}

TASK_MINUTES = 5  # how often the background task starts
# Claude's usage endpoint refuses more frequent questions for about an hour.
MINUTES = {"collect_minutes": (TASK_MINUTES, 1440), "quota_minutes": (30, 1440)}

ASSUMED_USD = 20  # a month, for a provider whose subscription the user has not entered

DEFAULT_SETTINGS: dict[str, Any] = {
    # "en", "tr" or another file name in locales; empty means the language of the system.
    "language": "",
    # IANA name (for example "Europe/Istanbul"); empty means the system zone.
    "timezone": "",
    # How often the records are read and the quota is asked. The background task starts every 5 minutes and
    # steps aside until this much time has passed, so a change needs no new install.
    "collect_minutes": 5,
    "quota_minutes": 30,
    # A provider that has not been read successfully for this long is flagged.
    "stale_after_minutes": 15,
    # What the user really pays; shown next to the API-equivalent figure, never mixed with it.
    # Example entry: {"name": "Claude Max", "provider": "claude", "monthly_usd": 200, "from": "2026-01-01"}
    # None: nothing was said yet, so every provider gets ASSUMED_USD, marked as assumed. []: no subscription.
    "subscriptions": None,
    # `agy usage --json` asks Google's backend; off until the user turns it on.
    "agy_quota_command": False,
    "claude_quota_command": True,
    # While Claude's usage endpoint refuses questions, read the quota with one very small model request
    # (at most every 30 minutes). It uses a little of the quota, so it is off until the owner turns it on.
    "claude_quota_model_fallback": False,
    # Asks OpenAI through the installed Codex CLI; without it Codex quota is known only after Codex was used.
    "codex_quota_command": True,
    "notifications": {"errors": False, "quota": False},
    # Where Claude Code and Codex keep their records, if they were moved. Empty: the folder named by
    # CLAUDE_CONFIG_DIR or CODEX_HOME, else ~/.claude and ~/.codex. `install` writes the variable's value
    # here, because a scheduled task may not see it.
    "claude_dir": "",
    "codex_dir": "",
    "providers": {"claude": True, "codex": True, "antigravity": True},
    # Daily verified copy of the archive. Put it on another disk: a copy next to the original does not
    # survive the loss of that disk. Empty means <data home>/backups.
    "backup_dir": "",
    "backup_keep": 14,
}


@dataclass(frozen=True)
class Paths:
    home: Path
    db: Path
    report_html: Path
    report_data: Path
    status: Path
    lock: Path
    pause_flag: Path
    settings: Path
    logs: Path
    backups: Path
    shadow: Path
    pricing_override: Path

    @classmethod
    def at(cls, home: Path) -> Paths:
        return cls(
            home=home,
            db=home / "archive.db",
            report_html=home / "report.html",
            report_data=home / "report-data.js",
            status=home / "status.json",
            lock=home / "collector.lock",
            pause_flag=home / "PAUSED",
            settings=home / "settings.json",
            logs=home / "logs",
            backups=home / "backups",
            shadow=home / "shadow",
            pricing_override=home / "prices.json",
        )


def data_home() -> Path:
    override = os.environ.get(ENV_HOME)
    return Path(override) if override else Path.home() / ".berkut-token-report"


def source_home() -> Path:
    """Where the agents keep their records; overridable so tests never touch real data."""
    override = os.environ.get(ENV_SOURCE_HOME)
    return Path(override) if override else Path.home()


@dataclass
class Settings:
    raw: dict[str, Any] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_SETTINGS)))

    @property
    def tz(self) -> ZoneInfo | None:
        name = self.raw.get("timezone") or ""
        return ZoneInfo(name) if name else None

    @property
    def stale_after_minutes(self) -> int:
        """Never shorter than two collections, or a slower pace would look like an outage."""
        limit, pace = int(self.raw.get("stale_after_minutes", 15)), self.collect_minutes
        return limit if pace <= TASK_MINUTES else max(limit, 2 * pace + 5)

    @property
    def collect_minutes(self) -> int:
        return int(self.raw["collect_minutes"])

    @property
    def quota_minutes(self) -> int:
        return int(self.raw["quota_minutes"])

    @property
    def quota_fresh_seconds(self) -> int:
        """Longer than the pace of the questions, or every reading would look old just before the next one."""
        return max(self.quota_minutes, self.collect_minutes) * 90

    @property
    def subscriptions(self) -> list[dict[str, Any]]:
        stored = self.raw["subscriptions"]
        if stored is None:
            return [{"provider": name, "monthly_usd": ASSUMED_USD, "assumed": True} for name in PROVIDER_NAMES]
        return [entry for entry in stored if isinstance(entry, dict)]

    def backup_dir(self, paths: Paths) -> Path:
        configured = self.raw.get("backup_dir") or ""
        return Path(configured) if configured else paths.backups

    def provider_enabled(self, name: str) -> bool:
        return bool(self.raw.get("providers", {}).get(name, True))


BACKSLASH_HINT = mark('In a Windows path every backslash is written twice: "D:\\\\Backup"')


def chosen_tool_dir(name: str, settings: Settings | None = None) -> Path | None:
    """The folder the user moved this tool's records to; None when nothing says they were moved."""
    key, variable, _folder = TOOL_DIRS[name]
    value = settings.raw.get(key) if settings else ""
    if not value and not os.environ.get(ENV_SOURCE_HOME):
        value = os.environ.get(variable)
    return Path(value).expanduser().absolute() if value else None


def tool_dir(name: str, settings: Settings | None = None) -> Path:
    return chosen_tool_dir(name, settings) or source_home() / TOOL_DIRS[name][2]


def export_tool_dirs(settings: Settings) -> None:
    """Let the command line tools this process starts (quota queries) use the same folders."""
    for name, (key, variable, _folder) in TOOL_DIRS.items():
        if settings.raw.get(key):
            os.environ[variable] = str(tool_dir(name, settings))


def remember_tool_dirs(paths: Paths) -> list[str]:
    """On install: write folders that only an environment variable names into settings.json."""
    settings = load_settings(paths)
    found = {}
    for name, (key, variable, _folder) in TOOL_DIRS.items():
        folder = chosen_tool_dir(name, settings)
        if folder is not None and not settings.raw.get(key):
            found[key] = (variable, str(folder))
    if found:
        stored = json.loads(paths.settings.read_text(encoding="utf-8-sig")) if paths.settings.exists() else {}
        stored.update({key: folder for key, (_variable, folder) in found.items()})
        atomic_write_text(paths.settings, json.dumps(stored, indent=2, ensure_ascii=False) + "\n")
    return [tr("{0} is set: {1} = {2}", variable, key, folder) for key, (variable, folder) in found.items()]


class SettingsError(ValueError):
    """settings.json cannot be used; the message names the file and the place."""

    def __init__(self, path: Path, short: str) -> None:
        super().__init__(tr("Invalid settings file: {0}, {1}\n  File: {2}", path.name, short, path))


def load_settings(paths: Paths) -> Settings:
    """Read settings.json over the defaults. A broken file is an error, not a silent reset."""
    settings = Settings()
    if paths.settings.exists():
        try:
            loaded = json.loads(paths.settings.read_text(encoding="utf-8-sig"))  # some editors add a BOM
        except json.JSONDecodeError as exc:
            hint = f". {tr(BACKSLASH_HINT)}" if "escape" in exc.msg else ""
            raise SettingsError(
                paths.settings, tr("line {0}, column {1} ({2}){3}", exc.lineno, exc.colno, exc.msg, hint)
            ) from exc
        except UnicodeDecodeError as exc:
            raise SettingsError(paths.settings, tr("not saved as UTF-8")) from exc
        except OSError as exc:
            raise SettingsError(paths.settings, tr("cannot be read ({0})", type(exc).__name__)) from exc
        if not isinstance(loaded, dict):
            raise SettingsError(paths.settings, tr("expected a JSON object"))
        chosen = loaded.get("language")
        i18n.use(chosen if isinstance(chosen, str) else "")  # the errors below use it
        for key, value in loaded.items():
            if isinstance(settings.raw.get(key), dict):
                if not isinstance(value, dict):
                    # e.g. "providers": null would otherwise break every reader later, far from the cause
                    raise SettingsError(paths.settings, tr("'{0}' must be a JSON object", key))
                settings.raw[key].update(value)
            else:
                settings.raw[key] = value
        _check_values(paths, settings)
    return settings


def _check_values(paths: Paths, settings: Settings) -> None:
    """The values that would otherwise fail later, far from the file they come from."""
    if settings.raw["language"] not in ("", *i18n.languages()):
        known = ", ".join(i18n.languages())
        raise SettingsError(paths.settings, tr("'language' must be empty or one of these: {0}", known))
    try:
        _ = settings.tz
    except (KeyError, ValueError, TypeError, OSError) as exc:  # ZoneInfoNotFoundError is a KeyError
        raise SettingsError(paths.settings, tr("'timezone' is not a known time zone")) from exc
    for key in ("stale_after_minutes", "backup_keep"):
        try:
            int(settings.raw[key])
        except (TypeError, ValueError) as exc:
            raise SettingsError(paths.settings, tr("'{0}' must be a number", key)) from exc
    for key, (least, most) in MINUTES.items():
        value = settings.raw[key]
        if not isinstance(value, int) or isinstance(value, bool) or not least <= value <= most:
            raise SettingsError(paths.settings, tr("'{0}' must be a whole number from {1} to {2}", key, least, most))
    for key, _variable, _folder in TOOL_DIRS.values():
        value = settings.raw[key] or ""
        if not isinstance(value, str) or (value and not Path(value).expanduser().is_absolute()):
            raise SettingsError(paths.settings, tr("'{0}' must be a full folder path", key))
    if not isinstance(settings.raw["subscriptions"], list | None):
        raise SettingsError(paths.settings, tr("'subscriptions' must be a list"))
    if not isinstance(settings.raw["backup_dir"] or "", str):
        raise SettingsError(paths.settings, tr("'backup_dir' must be a folder path"))
    if any(ord(char) < 32 for char in settings.raw["backup_dir"] or ""):  # "D:\backup" is read as D:, backspace, ...
        raise SettingsError(paths.settings, tr("'backup_dir' is not a folder path. {0}", tr(BACKSLASH_HINT)))


def ensure_home(paths: Paths) -> None:
    for folder in (paths.home, paths.logs, paths.backups, paths.shadow):
        folder.mkdir(parents=True, exist_ok=True)
    if not paths.settings.exists():
        atomic_write_text(paths.settings, json.dumps(DEFAULT_SETTINGS, indent=2, ensure_ascii=False) + "\n")


REPLACE_ATTEMPTS = 6


def _replace(tmp: Path, path: Path) -> None:
    """os.replace, retried briefly: on Windows a reader (the open dashboard, the tray, a virus scanner)
    holding the target without delete sharing makes it fail for a moment with a sharing violation."""
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == REPLACE_ATTEMPTS - 1:
                raise
            time.sleep(0.05 * 2**attempt)  # 0.05 s ... 0.8 s, about 1.5 s in all


def atomic_write_text(path: Path, text: str) -> None:
    """Write through a sibling temp file so a crash never leaves a half-written file behind."""
    data = text.encode("utf-8")
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{os.urandom(4).hex()}.tmp")  # never shared by two writers
    try:
        with tmp.open("wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        _replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)  # e.g. disk full: the previous file stays as it was
        raise
