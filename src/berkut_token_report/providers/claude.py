"""Claude Code transcripts: ~/.claude/projects/**/*.jsonl.

Rules, each checked against real records (docs/ACCOUNTING.md) and pinned by a test:
- One API request = one message id (always paired with exactly one request id). It appears on
  several lines (one per content block), in resumed/forked copies and in sub-agent files.
- Partial lines carry smaller output counts, and copies made on resume carry zeroed counters,
  so the per-field maximum over all lines is the request's usage.
- `output_tokens` includes thinking; `output_tokens_details.thinking_tokens` is the breakdown.
- `usage.iterations` lists the model calls behind one message. When a fallback happened, the
  top-level usage describes only the final call; the earlier attempt is kept as a separate
  event marked uncertain, because whether it was billed is not established.
- A fork copies earlier requests into its own file under its own `sessionId` and `cwd`; newer
  versions mark such a copy with `requestSessionId`, the session that made the request. Every copy
  of a request then belongs to that session, and the copy states no project: its `cwd` is the
  fork's, not the request's (a marked copy was never earlier than its
  original). Which labels an unmarked copy keeps is settled by storage.db.merge_max_into.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from berkut_token_report.config import tool_dir
from berkut_token_report.core.normalization import opaque, parse_ts, project_label
from berkut_token_report.i18n import tr
from berkut_token_report.models import MERGE_MAX, UNCERTAIN, VERIFIED, ScanResult, UsageEvent
from berkut_token_report.providers.discovery import find
from berkut_token_report.providers.jsonl import finish_cursor, is_final, plan_scan, read_complete_lines
from berkut_token_report.storage.db import PARTIAL_COPY, REQUEST_SESSION, TTL_UNKNOWN, merge_max_into

NAME = "claude"
Split = tuple[int, int, int, int, int]


def _int(value: Any) -> int:
    """A token count; a missing field is 0. Anything else that is not a count (negative, fractional, text,
    too large) raises ValueError and the whole line is skipped as bad, never stored with a guessed 0."""
    if value is None:
        return 0
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53:
        return value
    raise ValueError(tr("impossible counter"))


def _split(usage: dict[str, Any]) -> Split:
    """(input, output, cache read, 5-minute write, 1-hour write) of one usage object."""
    flat = _int(usage.get("cache_creation_input_tokens"))
    raw = usage.get("cache_creation")
    detail: dict[str, Any] = raw if isinstance(raw, dict) else {}
    w5m = _int(detail.get("ephemeral_5m_input_tokens"))
    w1h = _int(detail.get("ephemeral_1h_input_tokens"))
    if flat > w5m + w1h:
        # TTL not stated for the remainder: priced as the cheaper 5-minute write and marked, so a copy
        # that states the TTL replaces it instead of being added (storage.db._cache_writes).
        w5m += flat - w5m - w1h
    return (
        _int(usage.get("input_tokens")),
        _int(usage.get("output_tokens")),
        _int(usage.get("cache_read_input_tokens")),
        w5m,
        w1h,
    )


def _add(a: Split, b: Split) -> Split:
    return (a[0] + b[0], a[1] + b[1], a[2] + b[2], a[3] + b[3], a[4] + b[4])


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


# Claude Code writes `quotaLimits` on a request the plan limit refused, also in the desktop app where
# no status line runs (seen: five_hour, seven_day, seven_day_overage_included). Only the
# limits that are the plan's own 5-hour and weekly windows are mapped; others are counted.
LIMIT_WINDOWS = {"five_hour": "five_hour", "seven_day": "seven_day", "seven_day_overage_included": "seven_day"}


def _limit_hit(entry: dict[str, Any], result: ScanResult) -> None:
    """Keep, per window, the latest refusal (largest reset time, then latest line)."""
    info = entry.get("quotaLimits")
    if not isinstance(info, dict) or info.get("status") != "rejected":
        return
    window = LIMIT_WINDOWS.get(_text(info.get("rateLimitType")))
    reset = info.get("resetsAt")
    try:
        ts = parse_ts(entry["timestamp"])
    except KeyError, TypeError, ValueError:
        result.stats["bad_lines"] += 1
        return
    if window is None or not isinstance(reset, int | float) or isinstance(reset, bool) or not 0 < reset < 253402300799:
        result.stats["quota_limit_other"] += 1
        return
    hits: dict[str, dict[str, float]] = result.extra.setdefault("quota_limit_hits", {})
    known = hits.get(window)
    if known is None or (reset, ts) > (known["resets_at"], known["ts"]):
        hits[window] = {"ts": ts, "resets_at": float(reset)}


def _readable(usage: Any) -> bool:
    """Whether this is a usage block as this version knows it, whatever its counters say."""
    return isinstance(usage, dict) and any(key in usage for key in ("input_tokens", "output_tokens", "iterations"))


def _note_unread(entry: dict[str, Any], message: dict[str, Any], unread: dict[str, float]) -> None:
    """Remember a reply whose usage cannot be read (collector._unread_replies decides what that means)."""
    if "assistant" not in (entry.get("type"), message.get("role")) or message.get("model") == "<synthetic>":
        return
    try:
        ts = parse_ts(entry["timestamp"])
    except KeyError, TypeError, ValueError:
        return
    unread[_text(message.get("id")) or f"line {len(unread)}"] = ts


class ClaudeProvider:
    name = NAME

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or tool_dir(NAME) / "projects"
        self.unreadable_dirs: list[Path] = []

    def source_roots(self) -> list[Path]:
        return [self.root]

    def discover(self) -> list[Path]:
        found, self.unreadable_dirs = find(self.root, "*.jsonl")
        return sorted(found)

    def scan(self, path: Path, cursor: dict[str, Any] | None, full: bool) -> ScanResult | None:
        plan = plan_scan(path, cursor, full)
        if plan is None:
            return None
        result = ScanResult()
        result.stats[f"scan:{plan.reason}"] += 1
        events: dict[str, UsageEvent] = {}
        in_subagent_dir = "subagents" in path.parts
        offset = plan.start
        unread: dict[str, float] = {}  # replies without usage, one entry for all lines of a reply

        def broken_tail(raw: bytes) -> None:
            if b'"assistant"' in raw or b'"usage"' in raw:  # another line holds no usage to lose
                result.stats["broken_tail"] += 1

        for raw, offset in read_complete_lines(  # noqa: B007
            path, plan.start, final=is_final(plan), on_broken_tail=broken_tail
        ):
            if raw is None:
                result.stats["oversized_lines"] += 1
                continue
            limit_line = b'"quotaLimits"' in raw
            expected = b'"usage"' in raw or limit_line
            if not expected and b'"assistant"' not in raw:
                continue
            try:
                entry = json.loads(raw)
            except ValueError:
                result.stats["bad_lines"] += expected
                continue
            if limit_line and isinstance(entry, dict):
                _limit_hit(entry, result)
            message = entry.get("message") if isinstance(entry, dict) else None
            if not isinstance(message, dict):
                continue
            usage = message.get("usage")
            if not _readable(usage):
                _note_unread(entry, message, unread)
            if entry.get("type") != "assistant" or not isinstance(usage, dict):
                continue
            model = message.get("model")
            if model == "<synthetic>":
                result.stats["synthetic"] += 1
                continue
            try:
                ts = parse_ts(entry["timestamp"])
            except KeyError, TypeError, ValueError:
                result.stats["bad_lines"] += 1
                continue
            result.stats["usage_lines"] += 1
            try:
                produced = self._events(entry, message, usage, model, ts, in_subagent_dir)
            except ValueError:
                result.stats["bad_lines"] += 1  # an impossible counter: the line is not trusted at all
                continue
            if not produced:
                result.stats["zeroed_copies"] += 1
            for event in produced:
                known = events.get(event.event_key)
                if known is None:
                    events[event.event_key] = event
                else:
                    result.stats["duplicate_lines"] += 1
                    merge_max_into(known, event)
        result.events = list(events.values())
        result.stats["records"] += len(events)
        result.extra["unread"] = list(unread.values())
        result.cursor = finish_cursor(path, plan, offset, {})
        return result

    def _events(
        self,
        entry: dict[str, Any],
        message: dict[str, Any],
        usage: dict[str, Any],
        model: Any,
        ts: float,
        in_subagent_dir: bool,
    ) -> list[UsageEvent]:
        message_id = _text(message.get("id"))
        request_id = _text(entry.get("requestId"))
        session = _text(entry.get("sessionId"))
        origin = _text(entry.get("requestSessionId"))
        copied = bool(origin) and origin != session  # a fork's copy of a request made in session `origin`
        if copied:
            session = origin
        confidence, note = VERIFIED, None
        if message_id and request_id:
            key = opaque(NAME, message_id, request_id)
        elif message_id or request_id:
            # Without both ids the same id may be reused by a gateway: scope it to the session.
            key = opaque(NAME, message_id, request_id, session)
        else:
            key = opaque(NAME, "line", session, str(entry.get("uuid")))
            confidence, note = UNCERTAIN, "no_request_id"
        top = _split(usage)
        iterations = [i for i in usage.get("iterations") or [] if isinstance(i, dict)]
        parts = [(i.get("type"), i.get("model"), _split(i)) for i in iterations]
        # A fallback is recognised from the iteration list itself, so the original line and a resumed
        # copy with zeroed top-level counters produce exactly the same events.
        fallback = len(parts) > 1 and parts[-1][0] == "fallback_message"
        ttl_missing = _ttl_missing(usage)
        if fallback:
            top = parts[-1][2]  # the final call only; cache writes of the earlier attempt stay with that attempt
            ttl_missing = _ttl_missing(iterations[-1])
        elif not any(top[:3]) and parts:
            # A copied line with zeroed counters still carries the real values per iteration.
            total: Split = (0, 0, 0, 0, 0)
            message_parts = [
                i for i, (kind, _model, _split_) in zip(iterations, parts, strict=True) if kind == "message"
            ]
            for kind, _model, split in parts:
                if kind == "message":
                    total = _add(total, split)
            # Both describe the same cache writes: one observation is chosen, never a per-field maximum
            # (which could count the same tokens once as 5-minute and once as 1-hour writes). The larger
            # total wins; with equal totals, the side that states the TTL.
            iter_ttl_missing = any(_ttl_missing(i) for i in message_parts)
            top_writes, iter_writes = top[3] + top[4], total[3] + total[4]
            if iter_writes > top_writes or (iter_writes == top_writes and ttl_missing and not iter_ttl_missing):
                writes, ttl_missing = (total[3], total[4]), iter_ttl_missing
            else:
                writes = (top[3], top[4])
            top = (max(top[0], total[0]), max(top[1], total[1]), max(top[2], total[2]), *writes)
        if not any(top) and not fallback:
            return []  # every counter zero: a zeroed copy with no usage to read
        if any(top) and not any(top[:3]):
            # Only cache writes survived (no reply has zero output): a copy whose other counters were
            # zeroed. The writes are real, the rest is unknown: kept as uncertain until a full copy of the
            # same request turns up and replaces it (storage.db.merge_max_into). Not seen in real logs.
            confidence, note = UNCERTAIN, (note + "; " if note else "") + PARTIAL_COPY
        if ttl_missing:
            note = (note + "; " if note else "") + TTL_UNKNOWN
        if copied:
            note = (note + "; " if note else "") + REQUEST_SESSION
        details = usage.get("output_tokens_details")
        raw_thinking = details.get("thinking_tokens") if isinstance(details, dict) else None
        thinking = None if raw_thinking is None else min(_int(raw_thinking), top[1])  # a part of output
        request_model = model if isinstance(model, str) and model else "unknown"
        is_sub = bool(entry.get("isSidechain")) or in_subagent_dir
        agent = entry.get("attributionAgent") if isinstance(entry.get("attributionAgent"), str) else None
        base: dict[str, Any] = {
            "provider": NAME,
            "ts": ts,
            "session_key": opaque(NAME, session),
            "project": None
            if copied
            else project_label(entry.get("cwd") if isinstance(entry.get("cwd"), str) else None),
            "agent": agent or ("subagent" if is_sub else None),
            "is_subagent": is_sub,
            "speed": usage.get("speed") if isinstance(usage.get("speed"), str) else None,
            "merge": MERGE_MAX,
        }
        # A fallback whose final call left no counters has no request event, but its earlier attempts
        # (below) are still real usage.
        events: list[UsageEvent] = []
        if any(top):
            events.append(
                UsageEvent(
                    event_key=key,
                    model=request_model,
                    model_source="record" if isinstance(model, str) and model else "unknown",
                    input_tokens=top[0],
                    output_tokens=top[1],
                    cache_read_tokens=top[2],
                    cache_write_5m_tokens=top[3],
                    cache_write_1h_tokens=top[4],
                    thinking_tokens=thinking,
                    confidence=confidence,
                    data_source="claude_jsonl",
                    note=note,
                    **base,
                )
            )
        if fallback:
            # The final call is the request; earlier attempts are extra usage of unconfirmed billing.
            for index, (kind, part_model, split) in enumerate(parts[:-1]):
                if not any(split):
                    continue
                events.append(
                    UsageEvent(
                        event_key=opaque(NAME, key, "iteration", str(index)),
                        model=part_model if isinstance(part_model, str) and part_model else request_model,
                        model_source="iteration",
                        input_tokens=split[0],
                        output_tokens=split[1],
                        cache_read_tokens=split[2],
                        cache_write_5m_tokens=split[3],
                        cache_write_1h_tokens=split[4],
                        confidence=UNCERTAIN,
                        data_source="claude_jsonl_iteration",
                        note=f"iteration:{kind}" + (f"; {REQUEST_SESSION}" if copied else ""),
                        **base,
                    )
                )
        return events


def _ttl_missing(usage: dict[str, Any]) -> bool:
    raw = usage.get("cache_creation")
    detail: dict[str, Any] = raw if isinstance(raw, dict) else {}
    stated = _int(detail.get("ephemeral_5m_input_tokens")) + _int(detail.get("ephemeral_1h_input_tokens"))
    return _int(usage.get("cache_creation_input_tokens")) > stated
