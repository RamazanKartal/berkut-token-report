"""Codex rollouts: ~/.codex/sessions and ~/.codex/archived_sessions (.jsonl and .jsonl.zst).

Rules, each checked against real records (docs/ACCOUNTING.md) and pinned by a test:
- A `token_count` event carries the last response's usage and a running total. An event whose
  running total did not move is a rate-limit refresh, not a request.
- `input_tokens` includes cached input; `output_tokens` includes reasoning (total = input +
  output held for every surveyed event with reasoning).
- A forked session starts by replaying its parent's token_count events, with new timestamps
  but identical counters (running total AND last usage). Every event of a forked session is
  flagged `fork_burst`; the collector keeps, per session family, one event for each
  (running total, last usage) pair: the earliest. Because the running total is part of the
  pair, two genuine requests with equal usage never collide (their running totals differ).
  Events written in the first 2 s of a forked file are additionally noted `replay_window`:
  if the parent file is gone, those are the only record of the parent's usage ("recovered").
- The event key is (session, counter pair, occurrence), not a line number, so a rewritten or
  re-ordered file maps to the same keys.
- An event with a total but no input/output breakdown is a carried-over baseline, not a
  request: kept as uncertain. A running total that jumps by more than the reported usage is
  kept as an uncertain gap.
- Newer versions write a `token_usage_record` for every response, before its `token_count`. A
  compaction and an interrupted response get no `token_count`, and the running total never includes
  them: such a record is an event of its own, keyed by its response id (measured 2026-12-16:
  about one record in a thousand). A record at the end of a scan counts at once; when its token_count comes
  later, or stands in another copy, the pair is remembered (`codex_paired`) and that row goes.
- A guardian session can start from the compacted state of the previous guardian: its first
  `token_count` then repeats that session's last one, and no `forked_from_id` says so. It is marked
  `inherited` and counted only when its original is not in the archive.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from compression import zstd
from pathlib import Path
from typing import Any

from berkut_token_report.config import tool_dir
from berkut_token_report.core.normalization import file_identity, opaque, parse_ts, project_label
from berkut_token_report.i18n import tr
from berkut_token_report.models import INHERITED, UNCERTAIN, USAGE_RECORD, VERIFIED, ScanResult, UsageEvent, model_rank
from berkut_token_report.providers.discovery import find
from berkut_token_report.providers.jsonl import (
    JsonlPlan,
    bounded_lines,
    finish_cursor,
    is_final,
    plan_scan,
    read_complete_lines,
)

NAME = "codex"
BURST_SECONDS = 2.0
FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)
_WANTED = (b'"token_count"', b'"turn_context"', b'"session_meta"', b'"token_usage_record"', b'"compacted"',
           b'"task_started"')  # fmt: skip
# Raised when the parser learns to read something it skipped: a file read by an older one is read again.
STATE_VERSION = 3


def _usage(block: Any) -> tuple[int, ...]:
    """Counters of one usage block; a missing field is 0. Raises ValueError for a value that cannot be a
    token count (negative, fractional, text, too large): the whole line is then skipped as bad, never
    stored with a guessed 0."""
    block = block if isinstance(block, dict) else {}
    values = []
    for name in FIELDS:
        value = block.get(name)
        if value is None:
            values.append(0)
        elif isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**53:
            values.append(value)
        else:
            raise ValueError(tr("impossible counter {0}", name))
    return tuple(values)


def _has(block: Any, name: str) -> bool:
    return isinstance(block, dict) and block.get(name) is not None


def _zst_lines(path: Path) -> Iterator[tuple[bytes | None, int]]:
    """Lines of a finished archive. A last line without a newline is still complete here.
    Over-long lines come back empty (see jsonl.bounded_lines)."""
    with zstd.open(path, "rb") as handle:
        position = 0
        for raw, length, _terminated in bounded_lines(handle):  # type: ignore[arg-type]
            position += length
            yield (None if raw is None else raw.rstrip(b"\n")), position


def _fill(event: UsageEvent, usage: tuple[int, ...], reasoning_known: bool, moved: int) -> None:
    """The counters of one usage block. `moved`: how far the running total went, if nothing else says."""
    inp, cached, cache_write, out, reasoning, reported = usage
    if inp == 0 and out == 0:
        # No breakdown: a baseline carried into this file, or usage we cannot attribute.
        event.unsplit_tokens = reported or max(moved, 0)
        event.confidence = UNCERTAIN
        event.note = (event.note + "; " if event.note else "") + "total_only"
        return
    cached = min(cached, inp)
    cache_write = min(cache_write, inp - cached)
    event.input_tokens = inp - cached - cache_write
    event.cache_read_tokens = cached
    event.cache_write_5m_tokens = cache_write
    event.output_tokens = max(out, reported - inp)  # the reported total settles whether reasoning is inside output
    event.thinking_tokens = min(reasoning, event.output_tokens) if reasoning_known else None
    event.confidence = VERIFIED
    if cache_write:
        event.note = (event.note + "; " if event.note else "") + "codex_cache_write"


class CodexProvider:
    name = NAME

    def __init__(self, home: Path | None = None) -> None:
        self.home = home or tool_dir(NAME)
        self.unreadable_dirs: list[Path] = []

    def source_roots(self) -> list[Path]:
        return [self.home / "sessions", self.home / "archived_sessions"]

    def discover(self) -> list[Path]:
        # Every copy of a rollout is read (active, archived, plain or .zst). Copies of one session give
        # the same event keys, so a shared event is stored once, and requests that only one copy holds
        # (a longer archived copy, say) are not lost to a choice of file.
        found: list[Path] = []
        self.unreadable_dirs = []
        for base in self.source_roots():
            files, unreadable = find(base, "rollout-*")
            found.extend(path for path in files if path.name.endswith((".jsonl", ".jsonl.zst")))
            self.unreadable_dirs.extend(unreadable)
        return sorted(found)

    def scan(self, path: Path, cursor: dict[str, Any] | None, full: bool) -> ScanResult | None:
        compressed = path.suffix == ".zst"
        if cursor and (cursor.get("state") or {}).get("v") != STATE_VERSION:
            cursor = None
        plan: JsonlPlan | None = None
        result = ScanResult()

        def broken_tail(raw: bytes) -> None:
            if b'"token_count"' in raw or b'"token_usage_record"' in raw:  # another line holds no usage to lose
                result.stats["broken_tail"] += 1

        if compressed:
            file_id, size, mtime_ns = file_identity(path)
            if cursor and not full and cursor.get("size") == size and cursor.get("mtime_ns") == mtime_ns:
                return None
            lines: Iterator[tuple[bytes | None, int]] = _zst_lines(path)
            state: dict[str, Any] = {}
            reason = "archive"
        else:
            plan = plan_scan(path, cursor, full)
            if plan is None:
                return None
            lines = read_complete_lines(path, plan.start, final=is_final(plan), on_broken_tail=broken_tail)
            state = {} if plan.reset else dict((cursor or {}).get("state") or {})
            reason = plan.reason
        result.stats[f"scan:{reason}"] += 1
        parser = _Rollout(state, result, path.name.removesuffix(".zst"))
        offset = plan.start if plan is not None else 0
        try:
            for raw, offset in lines:  # noqa: B007
                parser.feed(raw)
            parser.emit_waiting()
        except (zstd.ZstdError, EOFError) as exc:
            raise OSError(tr("compressed record could not be read: {0}: {1}", path.name, exc)) from exc
        if compressed:
            result.cursor = {"size": size, "mtime_ns": mtime_ns, "file_id": file_id, "state": parser.state}
        else:
            assert plan is not None
            result.cursor = finish_cursor(path, plan, offset, parser.state)
        return result


class _Rollout:
    """Line-by-line state machine; `state` is JSON-serialisable so a later scan can continue it."""

    def __init__(self, state: dict[str, Any], result: ScanResult, file_name: str = "") -> None:
        self.file_name = file_name
        self.state = state
        self.result = result
        state.setdefault("seen", {})  # counter pair -> occurrences in this session
        state.setdefault("model", None)
        state.setdefault("prev", None)
        state.setdefault("t0", None)
        state.setdefault("meta", None)
        state.setdefault("burst_open", True)
        state.setdefault("pending", [])  # keys of events seen before any model was announced
        state.setdefault("last", None)  # [key, usage, paired] of the newest event, to pair with a later usage record
        state.setdefault("record", None)  # a usage record whose token_count has not come (yet)
        state.setdefault("compacted_start", False)  # a compaction came before any usage of this session
        state["v"] = STATE_VERSION
        self.by_key: dict[str, UsageEvent] = {}

    def _patch_model(self, key: str, model: str, origin: str) -> None:
        """Name the model of an event from this scan, or of one an earlier scan already stored."""
        event = self.by_key.get(key)
        if event is not None:
            if model_rank(origin) >= model_rank(event.model_source):  # a weaker source never overwrites
                event.model, event.model_source = model, origin
        else:
            self.result.extra.setdefault("model_patches", []).append([key, model, origin])

    def feed(self, raw: bytes | None) -> None:
        state = self.state
        if raw is None:
            self.result.stats["oversized_lines"] += 1
            return
        if not raw.strip():
            return
        wanted = state["t0"] is None or any(token in raw for token in _WANTED)
        if not wanted and b'"assistant"' not in raw:
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            self.result.stats["bad_lines"] += wanted
            return
        if not isinstance(entry, dict):
            return
        raw_payload = entry.get("payload")
        payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
        stamp = entry.get("timestamp")
        try:
            ts = parse_ts(stamp) if isinstance(stamp, str) else None
        except ValueError:
            ts = None
        if state["t0"] is None and ts is not None:
            state["t0"] = ts
        kind = entry.get("type")
        if kind == "session_meta" and state["meta"] is None:
            self._meta(payload)
        elif kind == "response_item" and payload.get("role") == "assistant":
            if ts is not None:  # cleared by the usage that follows it (collector._unread_replies)
                self.result.extra.setdefault("unread", []).append(ts)
        elif kind == "turn_context":
            self.settle()
            if isinstance(payload.get("model"), str):
                self._set_model(payload["model"], "turn_context")
        elif kind == "compacted":
            if state["prev"] is None and state["record"] is None and not state["seen"]:
                state["compacted_start"] = True
            self.settle()
        elif kind == "event_msg" and payload.get("type") == "task_started":
            self.settle()
        elif kind == "token_usage_record":
            self.settle()
            try:
                usage = list(_usage(payload.get("usage")))
            except ValueError:
                self.result.stats["bad_lines"] += 1
                return
            model = payload.get("model")
            model = model if isinstance(model, str) and model else None
            response = payload.get("response_id")
            last = state["last"]
            if last and last[1] == usage and last[2:] != [True]:  # written after its token_count
                state["last"] = [*last[:2], True]
                if isinstance(response, str) and response:
                    self._paired(opaque(NAME, "response", response))
                if model:
                    self._patch_model(last[0], model, "response")
            elif ts is None:
                self.result.stats["bad_lines"] += 1
            else:
                known = isinstance(payload.get("usage"), dict) and _has(payload["usage"], "reasoning_output_tokens")
                named = isinstance(response, str) and response
                identity = [response] if named else [self._session()["session"], str(ts), *map(str, usage)]
                key = opaque(NAME, "response", *map(str, identity))
                state["record"] = {"usage": usage, "model": model, "ts": ts, "key": key, "reasoning": known}
        elif kind == "event_msg" and payload.get("type") == "token_count":
            if "info" in payload and payload["info"] is None:
                self.result.extra.pop("unread", None)  # the server reported no usage: known, not a new format
            if ts is None:
                self.result.stats["bad_lines"] += 1  # usage without a usable time is counted, never placed
                return
            try:
                self._token_count(payload, ts)
            except ValueError:
                self.result.stats["bad_lines"] += 1

    def _meta(self, payload: dict[str, Any]) -> None:
        source = payload.get("source")
        sub_kind = next(iter(source), None) if isinstance(source, dict) else None
        detail = source.get(sub_kind) if isinstance(source, dict) and sub_kind else None
        role = payload.get("agent_role") or payload.get("agent_nickname")
        if not role and isinstance(detail, dict):
            role = detail.get("other") or detail.get("agent_role")
            if not role and isinstance(detail.get("thread_spawn"), dict):
                role = detail["thread_spawn"].get("agent_role") or "thread_spawn"
        raw_id = payload.get("id")
        session_id = raw_id if isinstance(raw_id, str) else ""
        raw_fork = payload.get("forked_from_id")
        fork = raw_fork if isinstance(raw_fork, str) and raw_fork else None
        self.state["meta"] = {
            "session": opaque(NAME, session_id),
            "parent": opaque(NAME, fork) if fork else None,
            "project": project_label(payload.get("cwd") if isinstance(payload.get("cwd"), str) else None),
            "subagent": isinstance(source, dict),
            "agent": role if isinstance(role, str) and role else ("subagent" if isinstance(source, dict) else None),
        }
        self.result.extra.setdefault("sessions", []).append(
            {"session_key": self.state["meta"]["session"], "parent_key": self.state["meta"]["parent"]}
        )

    def _set_model(self, model: str, origin: str) -> None:
        self.state["model"] = model
        for key in self.state["pending"]:
            self._patch_model(key, model, f"{origin}_later")
        self.state["pending"] = []

    def _session(self) -> dict[str, Any]:
        return self.state["meta"] or {
            # No session_meta line: the rollout's own file name identifies the session.
            "session": opaque(NAME, "file", self.file_name),
            "parent": None,
            "project": None,
            "subagent": False,
            "agent": None,
        }

    def _paired(self, key: str) -> None:
        self.result.extra.setdefault("paired", []).append(key)

    def settle(self) -> None:
        """The waiting usage record gets no token_count: it is the only record of its response."""
        self.emit_waiting()
        self.state["record"] = None

    def emit_waiting(self) -> None:
        """Count the waiting record. It keeps waiting: a token_count that still comes takes its place."""
        record = self.state["record"]
        if not record or record.get("emitted"):
            return
        record["emitted"] = True
        inp, _cached, _write, out, _reasoning, reported = record["usage"]
        if inp == 0 and out == 0 and reported == 0:
            return
        meta = self._session()
        model = record["model"] or self.state["model"]
        event = UsageEvent(
            provider=NAME,
            event_key=record["key"],
            ts=record["ts"],
            model=model or "unknown",
            model_source="response" if record["model"] else "turn_context" if model else "unknown",
            session_key=meta["session"],
            project=meta["project"],
            agent=meta["agent"],
            is_subagent=bool(meta["subagent"]),
            data_source=USAGE_RECORD,
        )
        _fill(event, tuple(record["usage"]), record["reasoning"], 0)
        self.result.events.append(event)
        self.result.stats["records"] += 1
        self.result.stats["records_without_count"] += 1
        self.by_key[event.event_key] = event
        if not model and len(self.state["pending"]) < 2000:
            self.state["pending"].append(event.event_key)

    def _token_count(self, payload: dict[str, Any], ts: float) -> None:
        state = self.state
        limits = payload.get("rate_limits")
        if isinstance(limits, dict):
            if isinstance(limits.get("primary"), dict) or isinstance(limits.get("secondary"), dict):
                self.result.extra["quota"] = {"ts": ts, "detail": _quota(limits)}
            else:
                # Codex writes a record without windows (limit_id "premium", credits only) exactly when a
                # turn fails with usage_limit_exceeded (seen both ways in real logs). It
                # is the "limit reached" signal, not a quota reading: it must not replace the last one.
                hit = self.result.extra.get("quota_limit_hit")
                self.result.extra["quota_limit_hit"] = ts if hit is None else max(hit, ts)
        info = payload.get("info")
        if not isinstance(info, dict):
            self.result.stats["rate_limit_only"] += 1
            return
        total, last = _usage(info.get("total_token_usage")), _usage(info.get("last_token_usage"))
        # A record without a reasoning count says nothing about thinking: unknown, not zero.
        reasoning_known = _has(info.get("last_token_usage"), "reasoning_output_tokens")
        record = state["record"]
        paired = bool(record) and record["usage"] == list(last)
        if record and not paired:
            self.settle()
        elif record and (state["prev"] is None or list(total) != state["prev"]):
            self._paired(record["key"])
        prev = tuple(state["prev"]) if state["prev"] else None
        if prev is not None and total == prev:
            self.result.stats["repeat_events"] += 1
            return
        state["prev"] = list(total)
        meta = self._session()
        forked = bool(meta["parent"])
        in_window = forked and state["burst_open"] and state["t0"] is not None and ts - state["t0"] <= BURST_SECONDS
        if not in_window:
            state["burst_open"] = False
        sig = opaque(*map(str, total), *map(str, last))
        occurrence = state["seen"].get(sig, 0)
        state["seen"][sig] = occurrence + 1
        model = state["model"]
        if paired and record["model"]:
            model, model_source = record["model"], "response"
        else:
            model_source = "turn_context" if model else "unknown"
        state["record"] = None
        # The first count of a session that starts from another one's compacted state and has used nothing
        # itself: a running total larger than the usage it names is history carried over, not a request.
        inherited = (
            prev is None and not forked and not paired and state["compacted_start"] and total[5] > last[5] > 0
        )  # fmt: skip
        event = UsageEvent(
            provider=NAME,
            event_key=opaque(NAME, meta["session"], sig, str(occurrence)),
            ts=ts,
            model=model or "unknown",
            model_source=model_source,
            session_key=meta["session"],
            project=meta["project"],
            agent=meta["agent"],
            is_subagent=bool(meta["subagent"]),
            data_source="codex_token_count",
            sig=sig,
            fork_burst=forked or inherited,
            note="replay_window" if in_window else INHERITED if inherited else None,
        )
        inp, out, reported = last[0], last[3], last[5]
        delta_total = total[5] - prev[5] if prev is not None else None
        _fill(event, last, reasoning_known, delta_total or 0)
        if event.total_tokens == 0:
            return
        self.result.events.append(event)
        self.result.stats["records"] += 1
        self.by_key[event.event_key] = event
        state["last"] = [event.event_key, list(last), paired]
        if not model and len(state["pending"]) < 2000:
            state["pending"].append(event.event_key)
        if (
            delta_total is not None
            and inp + out > 0
            and delta_total > max(reported, inp + out)
            and prev is not None
            and all(a >= b for a, b in zip(total, prev, strict=True))
        ):
            # The running total moved further than this response explains.
            self.result.events.append(
                UsageEvent(
                    provider=NAME,
                    event_key=opaque(NAME, meta["session"], sig, str(occurrence), "gap"),
                    ts=ts,
                    model=model or "unknown",
                    model_source=model_source,
                    session_key=meta["session"],
                    project=meta["project"],
                    agent=meta["agent"],
                    is_subagent=bool(meta["subagent"]),
                    unsplit_tokens=delta_total - max(reported, inp + out),
                    confidence=UNCERTAIN,
                    data_source="codex_total_gap",
                    note="total_jump",
                    sig=opaque(sig, "gap"),  # resolved like its event, so a fork's replay does not repeat it
                    fork_burst=forked,
                )
            )
            self.result.stats["total_gaps"] += 1


def _number(value: Any) -> float | None:
    return float(value) if isinstance(value, int | float) and not isinstance(value, bool) else None


def _label(value: Any) -> str | None:
    return value[:40] if isinstance(value, str) else None


def _quota(limits: dict[str, Any]) -> dict[str, Any]:
    """Only the numbers a quota panel needs, validated; account identifiers are not copied."""
    out: dict[str, Any] = {"plan_type": _label(limits.get("plan_type")), "limit_name": _label(limits.get("limit_name"))}
    for name in ("primary", "secondary"):
        window = limits.get(name)
        if isinstance(window, dict):
            out[name] = {k: _number(window.get(k)) for k in ("used_percent", "window_minutes", "resets_at")}
    credits = limits.get("credits")
    if isinstance(credits, dict):
        out["credits"] = {
            "has_credits": credits.get("has_credits") if isinstance(credits.get("has_credits"), bool) else None,
            "unlimited": credits.get("unlimited") if isinstance(credits.get("unlimited"), bool) else None,
            "balance": _number(credits.get("balance")),
        }
    return out
