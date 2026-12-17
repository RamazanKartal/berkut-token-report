"""System tray icon. It never opens the archive for writing and never collects by itself.

"Update now" starts the collector with `--now`, which also asks the providers for their quota; the
collector's file lock makes a second concurrent run impossible. Everything shown here comes from
status.json, which the collector rewrites after each successful run.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from datetime import datetime
from importlib import resources
from typing import Any, NamedTuple, TypeGuard

from berkut_token_report import __version__, collector, i18n, options, quotas, scheduler, settings_link
from berkut_token_report.config import Paths, SettingsError, load_settings
from berkut_token_report.i18n import tr

APP_TITLE = f"Berkut Token Report v{__version__}"
REFRESH_SECONDS = 30
NAMES = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}


def compact(value: float | None) -> str:
    if value is None:
        return "-"
    for limit, text, digits in ((1e9, tr("{0} B"), 2), (1e6, tr("{0} M"), 1), (1e3, tr("{0} K"), 0)):
        if value >= limit:
            return text.format(i18n.decimal(f"{value / limit:.{digits}f}"))
    return f"{value:.0f}"


def read_status(paths: Paths) -> dict[str, Any] | None:
    try:
        loaded = json.loads(paths.status.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None  # not written yet, or caught mid-replace: the next refresh reads it
    return loaded if isinstance(loaded, dict) else None


def disabled(status: dict[str, Any] | None) -> set[str]:
    """Providers switched off in settings.json: never read, so never "stale"."""
    return set((status or {}).get("disabled_providers") or [])


def unhealthy(status: dict[str, Any], name: str, health: dict[str, Any] | None, now: float | None = None) -> bool:
    """An error, or no successful read for longer than the limit. Judged against the clock, so a
    collector that stopped running turns the provider stale even though status.json never changes."""
    if name in disabled(status):
        return False
    if health is None:
        return True
    limit = status.get("stale_after_minutes", 15) * 60
    last_ok = health.get("last_ok")
    return bool(health.get("error")) or not last_ok or (now or time.time()) - last_ok > limit


def tooltip(status: dict[str, Any] | None, paused: bool) -> str:
    """Keep the Windows notification tooltip within 127 UTF-16 characters."""
    if paused:
        return APP_TITLE + tr("\nTracking is paused")
    if not status:
        return APP_TITLE + tr("\nNo data yet")
    last = (status.get("last_run") or {}).get("status")
    warning = {"partial": tr("Scan incomplete"), "failed": tr("Scan failed")}.get(last or "")
    if not warning and provider_alert(status, False):
        warning = tr("Data warning")
    # A tooltip holds 127 characters: the short name leaves room for four quota rows. The menu has the full one.
    rows = [f"Berkut v{__version__}", tr("Weekly usage")]
    for name, label in QUOTA_NAMES.items():
        record = status.get("quota", {}).get(name) or {}
        latest = record.get("latest") or {}
        key = next(
            (k for k in ("secondary", "primary") if (latest.get(k) or {}).get("window_minutes") == 10080), "secondary"
        )
        item = latest.get(key) or {}
        used, stale = quota_state(status, name, key)
        if quota_unasked(status, name):
            rows.append(tr("— {0} off", label))
        elif item.get("window_minutes") in (None, 10080) and window_full(status, name, key):
            rows.append(
                tr("● {0} used up", label)
            )  # short: four full rows with a bar each would pass the tooltip limit
        elif used is None or item.get("window_minutes") not in (None, 10080):
            rows.append(tr("— {0} no data", label))
        elif stale:
            rows.append(tr("— {0} old data", label))
        else:
            value = max(0.0, min(100.0, used))
            pct = "<1" if 0 < value < 1 else str(min(99, round(value)) if value < 100 else 100)
            filled = int(value * 6 / 100 + 0.5)
            rows.append("■" * filled + "□" * (6 - filled) + f" {label} " + tr("{0}%", pct))
    if warning:
        rows[:2] = [f"{warning} · v{__version__}", tr("7-day usage")]
    return cap_tooltip("\n".join(rows))


TOOLTIP_LIMIT = 127  # NOTIFYICONDATAW.szTip holds 128 UTF-16 units including the terminator


def cap_tooltip(text: str) -> str:
    """Cut at 127 UTF-16 code units (not characters) without splitting a surrogate pair."""
    units = text.encode("utf-16-le")
    if len(units) <= TOOLTIP_LIMIT * 2:
        return text
    return units[: TOOLTIP_LIMIT * 2].decode("utf-16-le", errors="ignore")


QUOTA_NAMES = {"codex": "Codex", "claude": "Claude", "antigravity": "AGY Gemini", "antigravity_3p": "AGY Claude/GPT"}


def quota_off(status: dict[str, Any], name: str) -> bool:
    """Quota not tracked: the provider is off, or (AGY) the quota command is not enabled."""
    if name.removesuffix("_3p") in disabled(status):
        return True
    return name.startswith("antigravity") and status.get("agy_quota_command") is False


def quota_unasked(status: dict[str, Any], name: str) -> bool:
    """Off, or (Claude, Codex) the query is switched off and no current reading came another way: Codex also
    writes its quota into its records, Claude into its status line."""
    if quota_off(status, name):
        return True
    if status.get(f"{name}_quota_command") is not False:
        return False
    readings = (quota_state(status, name, key) for key in ("primary", "secondary"))
    return all(used is None or stale for used, stale in readings)


def quota_state(status: dict[str, Any], provider: str, key: str) -> tuple[float | None, bool]:
    record = status.get("quota", {}).get(provider) or {}
    item = (record.get("latest") or {}).get(key) or {}
    now = time.time()
    if quotas.full_until(item, now):
        # A spent window stays spent until it resets; no new reading arrives meanwhile, which is normal.
        return item.get("used_percent"), False
    reset = item.get("resets_at")
    expired = _is_time(reset) and now >= reset
    ts = record.get("ts")
    # A record without a usable time cannot be shown as current; nor can one from the future (the
    # clock was set back after it was stored), beyond a few minutes of tolerated skew.
    stale = not _is_time(ts) or now - ts > _fresh(status) or ts - now > FUTURE_SKEW
    return item.get("used_percent"), expired or stale


FUTURE_SKEW = 300


def _fresh(status: dict[str, Any]) -> float:
    return float(status.get("quota_fresh_seconds") or quotas.FRESH_SECONDS)


def full_until(status: dict[str, Any], provider: str, key: str) -> float | None:
    record = status.get("quota", {}).get(provider) or {}
    return quotas.full_until((record.get("latest") or {}).get(key) or {}, time.time())


def window_full(status: dict[str, Any], provider: str, key: str) -> bool:
    record = status.get("quota", {}).get(provider) or {}
    ts = record.get("ts")
    item = (record.get("latest") or {}).get(key) or {}
    return quotas.is_full(item, ts if _is_time(ts) else 0.0, time.time(), _fresh(status))


def clock(stamp: float) -> str:
    return datetime.fromtimestamp(stamp).strftime(tr("%d %b %H:%M"))


def _is_time(value: object) -> TypeGuard[float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def window_label(status: dict[str, Any], provider: str, key: str, short: bool = False) -> str:
    """The window's own length when known; Codex and others may report other windows."""
    record = status.get("quota", {}).get(provider) or {}
    minutes = ((record.get("latest") or {}).get(key) or {}).get("window_minutes")
    if minutes == 10080:
        return tr("7 days") if short else tr("weekly")
    # Codex stores whole minutes as floats (300.0); a bool is never a length.
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and math.isfinite(minutes):
        whole = int(minutes)
        if whole == minutes and whole > 0 and whole % 60 == 0:
            hours, days = whole // 60, whole // 1440
            if whole % 1440:
                return tr("{0} h", hours) if short else tr("{0}-hour", hours)
            return tr("{0} [day|days]", days) if short else tr("{0}-day", days)
    return tr("short window") if key == "primary" else tr("long window")


def remaining_text(used: float) -> str:
    """Never "0%" while some quota is left (99.6 used)."""
    left = max(0.0, 100.0 - used)
    return tr("{0}%", "<1" if 0 < left < 1 else f"{left:.0f}")


class TraySummary(NamedTuple):
    usage: list[str]
    quota: list[str]
    updated: str


def summary_groups(status: dict[str, Any] | None, paused: bool) -> TraySummary:
    """Group tray rows in the order the native menu displays them."""
    if status is None:
        return TraySummary([tr("No data yet")], [], tr("Tracking is paused") if paused else "")
    usage = status.get("usage", {})
    today = sum(v.get("today", 0) for v in usage.values())
    month = sum(v.get("month", 0) for v in usage.values())
    usage_rows = [tr("Today {0} · This month {1}", compact(today), compact(month))]
    for key, label in NAMES.items():
        entry = usage.get(key, {})
        health = status.get("providers", {}).get(key)
        flag = ""
        if key in disabled(status):
            flag = tr(" (off)")
        elif health is None:
            flag = tr(" (never read)")
        elif health.get("error"):
            flag = tr(" (ERROR)")
        elif unhealthy(status, key, health):
            flag = tr(" (OUT OF DATE)")
        usage_rows.append(
            tr(
                "{0}: {1} today · {2} this month{3}",
                label,
                compact(entry.get("today", 0)),
                compact(entry.get("month", 0)),
                flag,
            )
        )
    quota_rows = []
    for name, label in QUOTA_NAMES.items():
        if quota_unasked(status, name):
            continue
        windows = []
        for key in ("primary", "secondary"):
            used, stale = quota_state(status, name, key)
            until = full_until(status, name, key)
            period = window_label(status, name, key, short=True)
            if until is not None:
                windows.append(tr("{0}: used up, resets {1}", period, clock(until)))
            elif window_full(status, name, key):
                windows.append(tr("{0}: used up", period))
            elif used is not None:
                value = tr("old reading") if stale else remaining_text(used)
                windows.append(f"{period}: {value}")
        if windows:
            quota_rows.append(f"{label}  ·  " + "  |  ".join(windows))
    last = status.get("last_run") or {}
    when = datetime.fromtimestamp(last["finished"]).strftime("%H:%M") if last.get("finished") else "-"
    updated = tr("Last update: {0}", when) + (tr(" · Tracking is paused") if paused else "")
    return TraySummary(usage_rows, quota_rows, updated)


def apply_settings() -> None:
    """After a changed setting: write the dashboard from the archive first (about a second), then collect.

    A collection can take half a minute when it also asks for the quota, and it leaves at once when another
    one is running or tracking is paused. `report` waits for a running collection and does not look at the pause.
    """
    for command in ("report", "collect"):
        done = subprocess.run(
            [str(scheduler.windowless_python()), "-m", "berkut_token_report", command],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )  # fmt: skip
        if command == "report" and done.returncode != collector.EXIT_OK:
            # The collection that follows writes the dashboard as well.
            logging.getLogger("berkut_token_report").warning(
                tr("the dashboard was not rewritten after a settings change (exit code %s)"), done.returncode
            )


def update_now() -> str:
    """Run the collector as the user's own request and say in one notification what came of it."""
    done = subprocess.run(
        [str(scheduler.windowless_python()), "-m", "berkut_token_report", "collect", "--now"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf-8", i18n.ENV_LANGUAGE: i18n.language()},  # its lines are read below
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )  # fmt: skip
    if done.returncode == collector.EXIT_PAUSED:
        return tr("Tracking is paused; nothing was asked. Choose Resume tracking first.")
    if done.returncode == collector.EXIT_BUSY:
        return tr("Another update is still running; the request was not sent. Try again in a moment.")
    if done.returncode not in (collector.EXIT_OK, collector.EXIT_PARTIAL):
        # A known problem is named in the first line (problems.explain); after a crash that line is no help.
        reason = done.stderr.partition("\n")[0].strip() if done.returncode == collector.EXIT_FAILED else ""
        return tr("Update failed{0}; details under Diagnostics.", f" ({reason[:150]})" if reason else "")
    partial = done.returncode == collector.EXIT_PARTIAL
    text = tr("Update only partly complete; details under Diagnostics.") if partial else tr("Updated.")
    line = re.escape(tr("quota {0}: {1}", "@", "@")).replace("@", r"(\w+)")
    found = re.findall(rf"^{line}$", done.stdout, re.MULTILINE)
    for outcome, words in (
        (quotas.ASKED, tr("Quota asked")),
        (quotas.SKIPPED, tr("Not asked again, because it was asked less than a minute ago")),
        (quotas.WAITING, tr("The provider makes us wait because it was asked too often; the last reading stays")),
        (quotas.FAILED, tr("Quota could not be read; the last reading stays")),
    ):
        names = [{"codex": "Codex", "claude": "Claude"}.get(name, "AGY") for name, got in found if got == tr(outcome)]
        if names:
            text += f" {words}: {', '.join(names)}."
    return text if found else text + tr(" Quota queries are off.")


def _open_file(path: os.PathLike[str]) -> None:
    if sys.platform == "win32":
        os.startfile(path)  # noqa: S606
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(path)])


# "This file was blocked by policy": software restriction (1260) and the App Control family (4550-4559),
# which Smart App Control uses as well. Python reports only the Windows text of the code, not the code.
BLOCKED_CODES = (1260, *range(4550, 4560))


def _blocked_by_windows(error: ImportError) -> bool:
    if sys.platform != "win32":
        return False
    known = (ctypes.FormatError(code).strip() for code in BLOCKED_CODES)
    return any(text in str(error) for text in known if text and text != "<no description>")


def dependency_problem() -> str | None:
    """Why the icon's packages do not load, or None. Loading them is the only real test: a package can be
    installed and still be refused when Windows opens its unsigned native file."""
    try:
        import pystray  # noqa: F401
        from PIL import Image, ImageDraw  # noqa: F401
    except ModuleNotFoundError as exc:
        return tr("the tray package is not installed ({0}). Run `uv sync --extra tray` in the source folder.", exc.name)
    except ImportError as exc:
        if _blocked_by_windows(exc):
            return tr(
                "Windows blocked an unsigned file that the tray icon uses (Smart App Control or a company policy). The packages are installed; installing again does not change this. Collection and the dashboard are not affected: open the dashboard with the desktop shortcut or the `open` command. Details: {0}",
                exc,
            )
        return tr("the tray packages are installed but could not be loaded: {0}", exc)
    return None


def check() -> int:
    """`tray --check`: `install` and `doctor` run it inside the installed runtime."""
    problem = dependency_problem()
    if problem:
        print(problem, file=sys.stderr)
    return 1 if problem else 0


def option_values(paths: Paths) -> tuple[Any, ...]:
    """What the settings menu marks; nothing while settings.json is broken."""
    try:
        settings = load_settings(paths)
    except SettingsError:
        return (None,) * len(options.OPTIONS)
    return tuple(options.current(settings, option) for option in options.OPTIONS)


def settings_menu(pystray: Any, paths: Paths, changed: Callable[[Any, str], None]) -> Any:
    """The common settings. `changed` gets the icon and what went wrong, if anything."""

    def choose(option: options.Option, value: int | str | None) -> Callable[[Any, Any], None]:
        def act(icon: Any, _item: Any) -> None:
            try:
                new = not options.current(load_settings(paths), option) if value is None else value
                options.change(paths, option, new)
            except (SettingsError, OSError) as exc:
                logging.getLogger("berkut_token_report").error(tr("the setting could not be changed: %s"), exc)
                changed(icon, tr("The setting could not be changed: {0}", exc))
                return
            changed(icon, "")

        return act

    def marked(index: int, value: int | bool | str) -> Callable[[Any], bool]:
        return lambda _item: bool(option_values(paths)[index] == value)

    items = []
    for index, option in enumerate(options.OPTIONS):
        if not option.menu:
            continue
        offered: dict[Any, str] = {n: tr("{0} minutes", n) for n in option.minutes}
        if option.languages:
            offered = options.named()
        if offered:
            rows = [
                pystray.MenuItem(text, choose(option, value), checked=marked(index, value), radio=True)
                for value, text in offered.items()
            ]
            items.append(pystray.MenuItem(tr(option.label), pystray.Menu(*rows)))
        else:
            items.append(pystray.MenuItem(tr(option.label), choose(option, None), checked=marked(index, True)))
    items += [
        pystray.Menu.SEPARATOR,
        pystray.MenuItem(tr("All settings (file)"), lambda _i, _t: _open_file(paths.settings)),
    ]
    return pystray.Menu(*items)


def run(paths: Paths) -> int:
    collector.setup_logging(paths)  # pythonw has no console: errors go to logs/collector.log
    problem = dependency_problem()
    if problem:
        logging.getLogger("berkut_token_report").error(tr("the tray could not start: %s"), problem)
        print(tr("The tray could not start: {0}", problem), file=sys.stderr)
        return 1
    import pystray
    from PIL import Image, ImageDraw

    try:
        guard = collector.single_instance(paths.home / "tray.lock")
        guard.__enter__()
    except collector.Busy:
        print(tr("The tray app is already running."), file=sys.stderr)
        return collector.EXIT_BUSY

    with resources.files("berkut_token_report").joinpath("logo.png").open("rb") as file:
        logo = Image.open(file).convert("RGBA").resize((64, 64))

    def image(alert: bool) -> Any:
        canvas = logo.copy()
        if alert:  # a large dot, still visible at 16 pixels
            ImageDraw.Draw(canvas).ellipse(
                (34, 34, 63, 63), fill=(240, 90, 30, 255), outline=(255, 255, 255, 255), width=3
            )
        return canvas

    state: dict[str, Any] = {"status": read_status(paths), "notified": set()}

    def alert() -> bool:
        return provider_alert(state["status"], paths.pause_flag.exists())

    def summary() -> TraySummary:
        return summary_groups(state["status"], paths.pause_flag.exists())

    def toggle_pause(_icon: Any, _item: Any) -> None:
        if paths.pause_flag.exists():
            paths.pause_flag.unlink(missing_ok=True)
        else:
            paths.pause_flag.write_text("paused\n", encoding="utf-8")

    def diagnose(_icon: Any, _item: Any) -> None:
        def work() -> None:  # off the menu thread: `doctor` checks the whole archive and the tasks
            try:
                target = paths.logs / "diagnostics.txt"
                with target.open("w", encoding="utf-8") as handle:
                    subprocess.run([sys.executable, "-m", "berkut_token_report", "doctor"], stdout=handle, stderr=subprocess.STDOUT,
                                   env={**os.environ, "PYTHONIOENCODING": "utf-8"}, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))  # fmt: skip
                _open_file(target)
            except Exception:
                logging.getLogger("berkut_token_report").exception(tr("diagnostics could not be run"))

        threading.Thread(target=work, daemon=True).start()

    updating = threading.Lock()

    def update(icon: Any, _item: Any) -> None:
        def work() -> None:  # off the menu thread: asking every provider takes seconds
            if not updating.acquire(blocking=False):
                icon.notify(tr("An update is already running."), APP_TITLE)
                return
            try:
                message = update_now()
                state["status"] = read_status(paths) or state["status"]
                icon.update_menu()
                icon.notify(message, APP_TITLE)
            except Exception:
                logging.getLogger("berkut_token_report").exception(tr("the manual update could not be run"))
                icon.notify(tr("The update could not be started; details in logs/collector.log."), APP_TITLE)
            finally:
                updating.release()

        threading.Thread(target=work, daemon=True).start()

    def open_report(tab: str = "overview") -> None:
        webbrowser.open(f"{paths.report_html.resolve().as_uri()}#{tab}")

    def settings_changed(icon: Any, problem: str) -> None:
        if problem:
            icon.notify(problem[:250], APP_TITLE)
        else:
            collect_soon()

    def collect_soon() -> None:
        threading.Thread(target=apply_settings, daemon=True).start()

    def menu_items() -> tuple[Any, ...]:
        # Built anew each time the menu is updated, so that a new language shows at once.
        actions = (
            pystray.MenuItem(tr("Open dashboard"), lambda _i, _t: open_report(), default=True),
            pystray.MenuItem(tr("Update now"), update),
            pystray.MenuItem(
                lambda _item: tr("Resume tracking") if paths.pause_flag.exists() else tr("Pause tracking"), toggle_pause
            ),
            pystray.MenuItem(tr("Settings"), settings_menu(pystray, paths, settings_changed)),
            pystray.MenuItem(tr("Diagnostics"), diagnose),
            pystray.MenuItem(tr("Quit"), lambda icon, _t: icon.stop()),
        )
        rows = summary()
        sep = pystray.Menu.SEPARATOR
        items = [pystray.MenuItem(APP_TITLE, None, enabled=False), sep]
        if state["status"] is not None:
            items.append(pystray.MenuItem(tr("Token usage"), lambda _i, _t: open_report()))
        items.extend(pystray.MenuItem(line, None, enabled=False) for line in rows.usage)
        if rows.quota:
            items.extend((sep, pystray.MenuItem(tr("Quota left"), lambda _i, _t: open_report("quota"))))
            items.extend(pystray.MenuItem(line, None, enabled=False) for line in rows.quota)
        if rows.updated:
            items.extend((sep, pystray.MenuItem(rows.updated, None, enabled=False)))
        return (*items, sep, *actions)

    icon = pystray.Icon("berkut_token_report", image(alert()), APP_TITLE, pystray.Menu(menu_items))

    def refresh() -> None:
        settings_error = ""
        shown: tuple[Any, ...] = (state["status"], alert(), summary(), option_values(paths), i18n.language())
        while not stopped.wait(REFRESH_SECONDS):
            try:
                fresh = read_status(paths)
                if fresh is not None:
                    state["status"] = fresh
                # Re-judged on every tick, not only when status.json changes: a collector that stopped
                # leaves the file as it was, and only the clock shows that it went stale.
                now_shown = (state["status"], alert(), summary(), option_values(paths), i18n.language())
                if now_shown != shown:
                    shown = now_shown
                    icon.icon = image(now_shown[1])
                    icon.title = tooltip(state["status"], paths.pause_flag.exists())
                    icon.update_menu()
                if state["status"]:
                    _notify(
                        icon, state["status"], load_settings(paths).raw.get("notifications", {}), state["notified"],
                        paused=paths.pause_flag.exists(),
                    )  # fmt: skip
                settings_error = ""
            except SettingsError as exc:
                if str(exc) != settings_error:  # once, not on every tick until the user has fixed the file
                    logging.getLogger("berkut_token_report").error(tr("tray: %s"), exc)
                settings_error = str(exc)
            except Exception:  # pythonw has no console: logged to logs/collector.log, the icon stays alive
                logging.getLogger("berkut_token_report").exception(tr("the tray could not be refreshed"))

    def changed_on_the_page() -> None:
        load_settings(paths)  # the language may be new
        icon.update_menu()
        collect_soon()

    link = settings_link.start(paths, changed_on_the_page)
    icon.title = tooltip(state["status"], paths.pause_flag.exists())
    stopped = threading.Event()
    threading.Thread(target=refresh, daemon=True).start()
    try:
        icon.run()
    finally:
        stopped.set()
        if link:
            link.stop()
        guard.__exit__(None, None, None)
    return 0


def provider_alert(status: dict[str, Any] | None, paused: bool) -> bool:
    """Whether the icon shows a problem. Every known provider counts, also one status.json has no entry for
    (never read); a paused tracker is not a stale one."""
    if not status or paused:
        return False
    providers = status.get("providers", {})
    return any(unhealthy(status, name, providers.get(name)) for name in NAMES)


def problem_text(status: dict[str, Any], name: str, health: dict[str, Any] | None) -> str:
    """What is wrong with one provider, in the words the user should read."""
    label = NAMES.get(name, name)
    if health is None or not health.get("last_ok") and not health.get("error"):
        return tr("{0} has never been read successfully.", label)
    if health.get("error"):
        return tr("{0} cannot be read: {1}", label, str(health["error"])[:150])
    return tr("{0} has not been readable for more than {1} minutes.", label, status.get("stale_after_minutes", 15))


def _notify(icon: Any, status: dict[str, Any], wanted: dict[str, Any], sent: set[str], paused: bool = False) -> None:
    """Optional notifications, each condition announced once until it clears."""
    providers = status.get("providers", {})
    for name in NAMES:
        key = f"stale:{name}"
        health = providers.get(name)
        bad = not paused and unhealthy(status, name, health)
        if bad and wanted.get("errors") and key not in sent:
            icon.notify(problem_text(status, name, health), "Berkut Token Report")
            sent.add(key)
        elif not bad:
            sent.discard(key)
    if paused or not wanted.get("quota"):
        return
    for name, label in QUOTA_NAMES.items():
        if quota_off(status, name):
            continue
        for key in ("primary", "secondary"):
            period = window_label(status, name, key)
            until = full_until(status, name, key)
            full = f"quota-full:{name}:{key}"
            if window_full(status, name, key):
                if full not in sent:
                    when = tr("; resets {0}", clock(until)) if until is not None else ""
                    icon.notify(tr("{0} {1} quota is used up{2}.", label, period, when), APP_TITLE)
                    sent.update({full, f"quota:{name}:{key}"})  # the 90 % notice adds nothing now
                continue
            used, stale = quota_state(status, name, key)
            if full in sent:
                reset = ((status["quota"].get(name) or {}).get("latest") or {}).get(key, {}).get("resets_at")
                if stale and not (_is_time(reset) and time.time() >= reset):
                    continue  # the reading only grew old: that is not news of a reset
                sent.discard(full)
                icon.notify(tr("{0} {1} quota was reset; you can use it again.", label, period), APP_TITLE)
            marker = f"quota:{name}:{key}"
            if stale or used is None or used < 90:
                sent.discard(marker)
            elif marker not in sent:
                icon.notify(tr("{0} {1} quota is {2:.1f}% used.", label, period, used), APP_TITLE)
                sent.add(marker)
