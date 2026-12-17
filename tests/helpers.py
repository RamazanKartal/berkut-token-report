"""Builders for synthetic source records. Every expected number in the tests is computed by hand."""

from __future__ import annotations

import json
import sqlite3
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any

import pytest

from berkut_token_report import collector


def pretend_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the Windows branch on any machine. Only the file lock stays the one of the real system: the
    module that Windows locks with does not exist elsewhere."""
    if sys.platform != "win32":
        import fcntl

        def lock(handle: IO[bytes]) -> None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        monkeypatch.setattr(collector, "_lock", lock)
    monkeypatch.setattr(sys, "platform", "win32")


# ---------- Claude ----------
def claude_line(
    mid: str, rid: str | None, ts: str, *, inp: int = 0, out: int = 0, read: int = 0, w5m: int = 0, w1h: int = 0,
    model: str = "claude-opus-5-5", session: str = "s1", cwd: str = "C:\\work\\Demo", thinking: int | None = None,
    sidechain: bool = False, iterations: list[dict[str, Any]] | None = None, stop: str | None = "end_turn",
) -> dict[str, Any]:  # fmt: skip
    usage: dict[str, Any] = {
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": w5m + w1h,
        "cache_creation": {"ephemeral_5m_input_tokens": w5m, "ephemeral_1h_input_tokens": w1h},
        "service_tier": "standard",
        "speed": "standard",
    }
    if thinking is not None:
        usage["output_tokens_details"] = {"thinking_tokens": thinking}
    if iterations is not None:
        usage["iterations"] = iterations
    entry: dict[str, Any] = {
        "type": "assistant",
        "timestamp": ts,
        "sessionId": session,
        "cwd": cwd,
        "isSidechain": sidechain,
        "uuid": f"u-{mid}-{ts}",
        "message": {
            "id": mid,
            "model": model,
            "usage": usage,
            "stop_reason": stop,
            "content": [{"type": "text", "text": "SECRET"}],
        },
    }
    if rid is not None:
        entry["requestId"] = rid
    return entry


def iteration(
    kind: str, *, inp: int = 0, out: int = 0, read: int = 0, w1h: int = 0, model: str | None = None
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": kind,
        "input_tokens": inp,
        "output_tokens": out,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": w1h,
        "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": w1h},
    }
    if model:
        item["model"] = model
    return item


def write_jsonl(path: Path, entries: list[dict[str, Any]], *, append: bool = False, final_newline: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(e) for e in entries) + ("\n" if final_newline and entries else "")
    with path.open("a" if append else "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


# ---------- Codex ----------
def codex_usage(inp: int, cached: int, out: int, reasoning: int = 0) -> dict[str, int]:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "cache_write_input_tokens": 0,
        "output_tokens": out,
        "reasoning_output_tokens": reasoning,
        "total_tokens": inp + out,
    }


def codex_meta(
    ts: str, sid: str, *, fork: str | None = None, cwd: str = "/home/u/proj", source: Any = "cli"
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": sid, "timestamp": ts, "cwd": cwd, "source": source, "cli_version": "0.177.1"}
    if fork:
        payload["forked_from_id"] = fork
    return {"timestamp": ts, "type": "session_meta", "payload": payload}


def codex_ctx(ts: str, model: str) -> dict[str, Any]:
    return {"timestamp": ts, "type": "turn_context", "payload": {"model": model, "cwd": "/home/u/proj"}}


def codex_tc(ts: str, total: dict[str, int], last: dict[str, int], used_percent: float | None = None) -> dict[str, Any]:
    limits = None
    if used_percent is not None:
        limits = {
            "plan_type": "pro",
            "primary": {"used_percent": used_percent, "window_minutes": 300, "resets_at": 1799999999},
        }
    return {
        "timestamp": ts,
        "type": "event_msg",
        "payload": {
            "type": "token_count",
            "info": {"total_token_usage": total, "last_token_usage": last},
            "rate_limits": limits,
        },
    }


class CodexSession:
    """Builds a rollout whose running total is kept consistent automatically."""

    def __init__(
        self, sid: str, start: str, model: str = "gpt-6-sol", fork: str | None = None, source: Any = "cli"
    ) -> None:
        self.lines: list[dict[str, Any]] = [codex_meta(start, sid, fork=fork, source=source), codex_ctx(start, model)]
        self.total = codex_usage(0, 0, 0)

    def call(
        self, ts: str, inp: int, cached: int, out: int, reasoning: int = 0, used: float | None = None
    ) -> CodexSession:
        last = codex_usage(inp, cached, out, reasoning)
        self.total = {k: self.total[k] + last[k] for k in self.total}
        self.lines.append(codex_tc(ts, dict(self.total), last, used))
        return self

    def replay(self, ts: str, events: list[dict[str, Any]]) -> CodexSession:
        """Copy another session's token_count events (as a fork does), with a new timestamp."""
        for event in events:
            copy = json.loads(json.dumps(event))
            copy["timestamp"] = ts
            self.lines.append(copy)
            self.total = dict(copy["payload"]["info"]["total_token_usage"])
        return self

    def token_counts(self) -> list[dict[str, Any]]:
        return [e for e in self.lines if e["type"] == "event_msg"]


# ---------- Antigravity ----------
def _varint(value: int) -> bytes:
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def pb(*fields: tuple[int, int | bytes | str]) -> bytes:
    out = bytearray()
    for number, value in fields:
        if isinstance(value, int):
            out += _varint(number << 3) + _varint(value)
        else:
            raw = value.encode() if isinstance(value, str) else value
            out += _varint(number << 3 | 2) + _varint(len(raw)) + raw
    return bytes(out)


def pb_ts(iso: str) -> bytes:
    stamp = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(UTC)
    return pb((1, int(stamp.timestamp())), (2, stamp.microsecond * 1000))


def agy_usage(rid: str, *, enum: int = 1533, inp: int, read: int, think: int, visible: int) -> bytes:
    return pb((1, enum), (2, inp), (3, think + visible), (5, read), (6, 24), (9, think), (10, visible), (11, rid))


AGY_TABLES = """
CREATE TABLE battle_mode_infos(idx INTEGER, data BLOB);
CREATE TABLE executor_metadata(idx INTEGER, data BLOB);
CREATE TABLE gen_metadata(idx INTEGER, data BLOB, size INTEGER);
CREATE TABLE parent_references(idx INTEGER, data BLOB);
CREATE TABLE steps(idx INTEGER, step_type INTEGER, status INTEGER, has_subtrajectory numeric, metadata BLOB, error_details BLOB,
  permissions BLOB, task_details BLOB, render_info BLOB, step_payload BLOB, step_format INTEGER);
CREATE TABLE trajectory_meta(trajectory_id TEXT, cascade_id TEXT, trajectory_type INTEGER, source INTEGER);
CREATE TABLE trajectory_metadata_blob(id TEXT, data BLOB);
"""


def agy_db(
    path: Path, *, gens: Sequence[tuple[bytes, str, str]] = (), steps: Sequence[tuple[bytes, str]] = (),
    created: str = "2026-11-01T10:00:00Z", workspace: str = "file:///c:/work/Demo", wal: bool = False,
) -> sqlite3.Connection | None:  # fmt: skip
    """gens: (usage blob, model name, generation time); steps: (usage blob, step time).

    With wal=True the data stays in an un-checkpointed WAL and the open connection is returned.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    if wal:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.executescript(AGY_TABLES)
    conn.execute(
        "INSERT INTO trajectory_metadata_blob VALUES(?,?)", ("t", pb((1, pb((1, workspace))), (2, pb_ts(created))))
    )
    for idx, (usage, name, ts) in enumerate(gens):
        enum = None
        inner = (
            pb((3, 1533), (4, usage), (9, pb((4, pb_ts(ts)))), (19, name))
            if name
            else pb((3, 1533), (4, usage), (9, pb((4, pb_ts(ts)))))
        )
        del enum
        conn.execute("INSERT INTO gen_metadata VALUES(?,?,?)", (idx, pb((1, inner)), 0))
    for idx, (usage, ts) in enumerate(steps):
        conn.execute(
            "INSERT INTO steps(idx, step_type, status, metadata) VALUES(?,?,?,?)",
            (idx, 15, 3, pb((1, pb_ts(ts)), (8, pb_ts(ts)), (9, usage))),
        )
    conn.commit()
    if wal:
        return conn
    conn.close()
    return None


# ---------- Report ----------
def report_payload(path: Path) -> Any:
    """The data object inside report-data.js (`window.__TR_DATA__=<json>;window.__TR_UPDATE__...`)."""
    text = path.read_text(encoding="utf-8")
    body = text.split("window.__TR_DATA__=", 1)[1]
    return json.loads(body.split(";window.__TR_UPDATE__", 1)[0])
