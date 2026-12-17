"""Turn the archive into the dashboard's data file and the tray's status file.

report.html is a static page; its numbers live in report-data.js beside it, rewritten
atomically after every successful run. An open page re-reads that file on its own, so the
dashboard updates without a server. If a run fails, the previous files stay as they were.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
import time
from datetime import UTC, datetime
from importlib import resources
from typing import Any

from berkut_token_report import SCHEMA_VERSION, __released__, __version__, i18n, quotas, release, scheduler
from berkut_token_report.config import PROVIDER_NAMES, Paths, Settings, atomic_write_text
from berkut_token_report.core import pricing
from berkut_token_report.i18n import tr

TOK = "(input_tokens+output_tokens+cache_read_tokens+cache_write_5m_tokens+cache_write_1h_tokens+unsplit_tokens)"
CLASS = "CASE confidence WHEN 'verified' THEN 'v' WHEN 'uncertain' THEN 'u' ELSE 'e' END"
LIVE = "excluded IS NULL"
COUNTED = "excluded IS NULL AND confidence!='uncertain'"


def _rows(conn: sqlite3.Connection, sql: str, args: tuple[Any, ...] = ()) -> list[list[Any]]:
    return [list(row) for row in conn.execute(sql, args)]


def collect_data(conn: sqlite3.Connection, paths: Paths, settings: Settings) -> dict[str, Any]:
    now = datetime.now(UTC).astimezone(settings.tz)
    catalog = pricing.Catalog.load(paths.pricing_override)
    data: dict[str, Any] = {
        "generated": now.isoformat(timespec="seconds"),
        "today": now.date().isoformat(),
        "version": __version__,
        "release": {"day": __released__, "page": release.PAGE, "old_after_days": release.OLD_AFTER_DAYS},
        "language": i18n.language(),
        "schema": SCHEMA_VERSION,
        "timezone": str(settings.tz) if settings.tz else tr("system"),
    }
    data.update(_aggregates(conn, paths, catalog.version, str(settings.tz)))
    data["pricing"] = {
        "version": catalog.version,
        "label": catalog.label,
        "problem": catalog.problem,
        "entries": [
            {k: e.get(k) for k in ("id", "provider", "models", "input", "output", "cache_read", "cache_write_5m",
                                   "cache_write_1h", "long", "fast", "source", "verified", "confidence", "history")}
            for e in catalog.entries
        ],
        "unpriced": data.pop("unpriced"),
    }  # fmt: skip
    data["quota"] = _quota(conn)
    data["quota_errors"] = dict(
        conn.execute("SELECT substr(key,13),value FROM meta WHERE key LIKE 'quota_error:%' AND value!=''")
    )
    data["health"] = _health(conn, paths, settings)
    data["settings"] = {
        "subscriptions": settings.subscriptions,
        "stale_after_minutes": settings.stale_after_minutes,
        "collect_minutes": settings.collect_minutes,
        "quota_minutes": settings.quota_minutes,
        "quota_fresh_seconds": settings.quota_fresh_seconds,
        "notifications": settings.raw.get("notifications", {}),
        "providers": settings.raw.get("providers", {}),
        # The same test as quotas.refresh: only a literal true switches the AGY quota query on.
        "agy_quota_command": settings.raw.get("agy_quota_command") is True,
        "claude_quota_command": settings.raw.get("claude_quota_command") is True,
        "claude_quota_model_fallback": settings.raw.get("claude_quota_model_fallback") is True,
        "codex_quota_command": settings.raw.get("codex_quota_command") is True,
        "quota_unasked": quotas.unasked(),  # why the two above are not asked on this machine, if so
        "has_tray": sys.platform == "win32",  # `install` sets up the tray icon only there
        "command": scheduler.command(paths),
        "paths": {
            "home": str(paths.home),
            "settings": str(paths.settings),
            "pricing_override": str(paths.pricing_override),
        },
    }
    return data


# Grouping the whole archive costs about two seconds on 160k events. When no event changed since
# the last report (the usual case every 5 minutes), the previous result is reused.
FINGERPRINT = "SELECT value FROM meta WHERE key='events_rev'"  # bumped by a trigger on every event change
AGG_FORMAT = 2  # the shape of the cached aggregates; raise it whenever a query below changes


def _aggregates(conn: sqlite3.Connection, paths: Paths, price_version: str, tz: str) -> dict[str, Any]:
    rev = conn.execute(FINGERPRINT).fetchone()
    key = json.dumps([rev[0] if rev else None, price_version, tz, SCHEMA_VERSION, AGG_FORMAT])
    cache = paths.home / "report-cache.json"
    if cache.exists():
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
        except ValueError:
            stored = {}  # a damaged cache is rebuilt below; it holds nothing that is not in the archive
        # Any other shape (a list, a missing or non-object "data") is damage too, not a crash.
        if isinstance(stored, dict) and stored.get("key") == key and isinstance(stored.get("data"), dict):
            return dict(stored["data"])
    out: dict[str, Any] = {}
    # day, provider, model, class(v/e/u), requests, input, output, cache read, write 5m, write 1h,
    # thinking, output of requests whose thinking is known, unsplit, cost, tokens that have a price
    out["daily"] = _rows(
        conn,
        f"""SELECT local_day, provider, model, {CLASS}, COUNT(*), SUM(input_tokens), SUM(output_tokens),
            SUM(cache_read_tokens), SUM(cache_write_5m_tokens), SUM(cache_write_1h_tokens),
            SUM(COALESCE(thinking_tokens,0)), SUM(CASE WHEN thinking_tokens IS NOT NULL THEN output_tokens ELSE 0 END),
            SUM(unsplit_tokens), ROUND(SUM(cost_usd),6), SUM(CASE WHEN cost_usd IS NOT NULL THEN {TOK} ELSE 0 END)
            FROM events WHERE {LIVE} GROUP BY 1,2,3,4 ORDER BY 1,2,3,4""",
    )
    out["hourly"] = _rows(
        conn,
        f"""SELECT local_day, local_hour, provider, SUM({TOK}), COUNT(*), {CLASS}
            FROM events WHERE {LIVE} GROUP BY 1,2,3,6 ORDER BY 1,2,3,6""",
    )
    out["projects"] = _rows(
        conn,
        f"""SELECT local_day, provider, COALESCE(project,''), COUNT(*), SUM({TOK}), ROUND(SUM(cost_usd),6), {CLASS},
            SUM(CASE WHEN cost_usd IS NOT NULL THEN {TOK} ELSE 0 END)
            FROM events WHERE {LIVE} GROUP BY 1,2,3,7 ORDER BY 1,2,3,7""",
    )
    out["agents"] = _rows(
        conn,
        f"""SELECT local_day, provider, is_subagent, COALESCE(agent,''), COUNT(*), SUM({TOK}), ROUND(SUM(cost_usd),6),
            {CLASS}, SUM(CASE WHEN cost_usd IS NOT NULL THEN {TOK} ELSE 0 END)
            FROM events WHERE {LIVE} GROUP BY 1,2,3,4,8 ORDER BY 1,2,3,4,8""",
    )
    # hourly:   day, hour, provider, tokens, requests, class
    # projects: day, provider, project, requests, tokens, cost, class, tokens that have a price
    # agents:   day, provider, is sub-agent, agent, requests, tokens, cost, class, tokens that have a price
    # sessions (verified + estimated only): provider, session pseudonym, project, first ts, last ts, requests,
    #           tokens, cost, is sub-agent, models, tokens that have a price, first and last local day
    #           (in the report's time zone, so the session filter matches every other view)
    out["sessions"] = _rows(
        conn,
        f"""SELECT provider, session_key, COALESCE(MAX(project),''), CAST(MIN(ts) AS INTEGER), CAST(MAX(ts) AS INTEGER), COUNT(*),
            SUM({TOK}), ROUND(SUM(cost_usd),6), MAX(is_subagent), GROUP_CONCAT(DISTINCT model),
            SUM(CASE WHEN cost_usd IS NOT NULL THEN {TOK} ELSE 0 END), MIN(local_day), MAX(local_day)
            FROM events WHERE {COUNTED} GROUP BY 1,2""",
    )
    out["unpriced"] = _rows(
        conn,
        f"""SELECT provider, model, COUNT(*), SUM({TOK}) FROM events
            WHERE {COUNTED} AND cost_usd IS NULL GROUP BY 1,2 ORDER BY 4 DESC""",
    )
    atomic_write_text(cache, json.dumps({"key": key, "data": out}, ensure_ascii=False, separators=(",", ":")))
    return out


def _quota(conn: sqlite3.Connection) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for (provider,) in conn.execute("SELECT DISTINCT provider FROM quota_snapshots").fetchall():
        rows = conn.execute(
            "SELECT ts, detail FROM quota_snapshots WHERE provider=? ORDER BY ts DESC LIMIT 400", (provider,)
        ).fetchall()
        history = []
        readings = []
        # A row without windows is a "limit reached" marker not folded yet, never a reading.
        rows = [(ts, d) for ts, d in rows if '"primary"' in d or '"secondary"' in d]
        if not rows:
            continue
        for ts, detail in reversed(rows):
            parsed = json.loads(detail)
            readings.append((ts, parsed))
            history.append(
                [
                    int(ts),
                    (parsed.get("primary") or {}).get("used_percent"),
                    (parsed.get("secondary") or {}).get("used_percent"),
                ]
            )
        out[provider] = {"ts": int(rows[0][0]), "latest": quotas.current_reading(readings), "history": history}
    return out


REPORTED_COUNTERS = {
    "claude": ("usage_lines", "records", "duplicate_lines", "bad_lines", "oversized_lines", "broken_tail", "synthetic",
               "zeroed_copies"),
    "codex": ("records", "repeat_events", "rate_limit_only", "total_gaps", "bad_lines", "oversized_lines", "broken_tail"),
    "antigravity": ("gen_rows", "step_rows", "records", "bad_records", "table_conflicts", "multi_attempt_rows",
                    "split_generation_steps", "no_timestamp", "wal_snapshots"),
}  # fmt: skip


def _health(conn: sqlite3.Connection, paths: Paths, settings: Settings) -> dict[str, Any]:
    providers = {}
    for row in conn.execute("SELECT * FROM provider_status"):
        providers[row["provider"]] = {
            "last_scan": row["last_scan"],
            "last_ok": row["last_ok"],
            "last_event": row["last_event_ts"],
            "error": row["error"],
            "last_run": json.loads(row["stats"]) if row["stats"] else {},
            "cumulative": {},
            "sources": 0,
            "sources_gone": 0,
            "source_errors": 0,
        }
    for row in conn.execute("SELECT provider, stats, missing_since, error FROM sources"):
        entry = providers.setdefault(
            row["provider"], {"cumulative": {}, "sources": 0, "sources_gone": 0, "source_errors": 0}
        )
        entry["sources"] += 1
        entry["sources_gone"] += row["missing_since"] is not None
        entry["source_errors"] += row["error"] is not None
        for key, value in (json.loads(row["stats"]) if row["stats"] else {}).items():
            if not key.startswith("scan:"):
                entry["cumulative"][key] = entry["cumulative"].get(key, 0) + value
    # Counters a provider reports: an absent one means zero, so it is written as 0, not left out.
    for name, entry in providers.items():
        if entry["sources"]:
            for key in REPORTED_COUNTERS.get(name, ()):
                entry["cumulative"].setdefault(key, 0)
    runs = _rows(conn, "SELECT id, started, mode, status, duration_ms, error FROM runs ORDER BY id DESC LIMIT 120")
    ok = conn.execute("SELECT MAX(finished) FROM runs WHERE status='ok'").fetchone()[0]
    size = sum(p.stat().st_size for p in (paths.db, paths.db.with_name(paths.db.name + "-wal")) if p.exists())
    return {
        "providers": providers,
        "runs": runs,
        "last_ok_run": ok,
        "db_bytes": size,
        "events": _rows(
            conn,
            f"SELECT provider, confidence, COUNT(*), SUM({TOK}) FROM events WHERE {LIVE} GROUP BY 1,2 ORDER BY 1,2",
        ),
        "excluded": _rows(
            conn, f"SELECT provider, excluded, COUNT(*), SUM({TOK}) FROM events WHERE excluded IS NOT NULL GROUP BY 1,2"
        ),
        "uncertain_notes": _rows(
            conn,
            f"""SELECT provider, COALESCE(note,''), COUNT(*), SUM({TOK}) FROM events
                WHERE {LIVE} AND confidence='uncertain' GROUP BY 1,2 ORDER BY 4 DESC""",
        ),
        "sources_by_kind": _rows(conn, "SELECT provider, data_source, COUNT(*) FROM events GROUP BY 1,2 ORDER BY 1,2"),
        "conflicts": conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0],
        "conflict_samples": _rows(conn, "SELECT provider, detail, ts FROM conflicts ORDER BY id DESC LIMIT 20"),
        "model_sources": _rows(conn, f"SELECT provider, model_source, COUNT(*) FROM events WHERE {LIVE} GROUP BY 1,2"),
        "stale_after_minutes": settings.stale_after_minutes,
    }


def collect_status(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    """The few numbers the tray shows."""
    now = datetime.now(UTC).astimezone(settings.tz)
    today, month = now.date().isoformat(), now.date().isoformat()[:8] + "01"
    per = {}
    for row in conn.execute(
        f"""SELECT provider, SUM(CASE WHEN local_day=? THEN {TOK} ELSE 0 END), SUM({TOK}),
            SUM(CASE WHEN local_day=? THEN cost_usd END), SUM(cost_usd)
            FROM events WHERE {COUNTED} AND local_day>=? GROUP BY 1""",
        (today, today, month),
    ):
        per[row[0]] = {"today": row[1] or 0, "month": row[2] or 0, "today_usd": row[3], "month_usd": row[4]}
    status = {
        r["provider"]: {"last_ok": r["last_ok"], "error": r["error"]}
        for r in conn.execute("SELECT * FROM provider_status")
    }
    last = conn.execute("SELECT status, finished, duration_ms FROM runs ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "generated": time.time(),
        "today": today,
        "usage": per,
        "providers": status,
        "last_run": {"status": last[0], "finished": last[1], "duration_ms": last[2]} if last else None,
        "quota": {k: {"ts": v["ts"], "latest": v["latest"]} for k, v in _quota(conn).items()},
        "stale_after_minutes": settings.stale_after_minutes,
        "quota_fresh_seconds": settings.quota_fresh_seconds,
        # switched off in settings.json: not read, so the tray and `doctor` never call them stale
        "disabled_providers": sorted(name for name in PROVIDER_NAMES if not settings.provider_enabled(name)),
        # AGY quota is read only when this is on; the tray shows "off" instead of "no data".
        "agy_quota_command": settings.raw.get("agy_quota_command") is True,
        "claude_quota_command": settings.raw.get("claude_quota_command") is True,
        "codex_quota_command": settings.raw.get("codex_quota_command") is True,
    }


def page() -> str:
    """The dashboard with the translation for the user's language in the place the template keeps for it."""
    template = resources.files("berkut_token_report.dashboard").joinpath("template.html").read_text(encoding="utf-8")
    logo = base64.b64encode(resources.files("berkut_token_report").joinpath("logo.png").read_bytes()).decode("ascii")
    template = template.replace("/*LOGO*/", f"data:image/png;base64,{logo}")
    chosen = i18n.current()
    texts = {"lang": i18n.language(), "locale": chosen["locale"], "csv": chosen["csv"], "text": chosen["page"]}
    before, _english, after = template.split("/*L10N*/")
    return before + json.dumps(texts, ensure_ascii=False, sort_keys=True).replace("</", "<\\/") + after


def write_report(conn: sqlite3.Connection, paths: Paths, settings: Settings) -> None:
    data = collect_data(conn, paths, settings)
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    # The page first: a data file in a new language makes an open page load itself again.
    html = page()
    if not paths.report_html.exists() or paths.report_html.read_text(encoding="utf-8") != html:
        atomic_write_text(paths.report_html, html)
    # The payload appears once: the file is re-read every minute and can be several megabytes.
    atomic_write_text(
        paths.report_data,
        f"window.__TR_DATA__={payload};window.__TR_UPDATE__&&window.__TR_UPDATE__(window.__TR_DATA__);\n",
    )
    atomic_write_text(paths.status, json.dumps(collect_status(conn, settings), ensure_ascii=False))
