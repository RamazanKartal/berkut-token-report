"""Codex accounting: cached/reasoning subsets, repeats, forks, archives, model naming."""

from __future__ import annotations

import shutil
from compression import zstd
from pathlib import Path

from conftest import Env
from helpers import CodexSession, codex_ctx, codex_meta, codex_tc, codex_usage, write_jsonl


def rollout(env: Env, name: str, folder: str = "sessions") -> Path:
    return env.codex / folder / "2026" / "12" / "01" / f"rollout-{name}.jsonl"


def test_cached_and_reasoning_are_subsets_and_repeats_are_ignored(env: Env) -> None:
    # input 1,000 incl. 800 cached, output 100 incl. 60 reasoning -> 200 + 800 + 100 = 1,100.
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 1000, 800, 100, 60)
    s.lines.append(s.lines[-1])  # a rate-limit refresh repeats the event with the same running total
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    assert env.total("codex") == 1_100
    with env.db() as conn:
        row = conn.execute(
            "SELECT input_tokens, cache_read_tokens, output_tokens, thinking_tokens, model FROM events"
        ).fetchone()
    assert tuple(row) == (200, 800, 100, 60, "gpt-6-sol")


def test_moved_rollout_updates_source_on_first_incremental(env: Env) -> None:
    session = CodexSession("move", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 1000, 800, 100, 60)
    original = rollout(env, "move")
    write_jsonl(original, session.lines)
    assert env.collect() == 0
    archived = rollout(env, "move", "archived_sessions")
    archived.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(original, archived)
    for _ in range(2):
        assert env.collect() == 0
        assert env.total("codex") == 1_100
        with env.db() as conn:
            source = conn.execute(
                "SELECT s.path FROM events e JOIN sources s ON s.id=e.source_id WHERE e.provider='codex'"
            ).fetchone()
            assert source[0] == str(archived)
    shutil.move(archived, original)
    assert env.collect() == 0
    assert env.total("codex") == 1_100
    with env.db() as conn:
        source = conn.execute(
            "SELECT s.path, s.missing_since FROM events e JOIN sources s ON s.id=e.source_id WHERE e.provider='codex'"
        ).fetchone()
        assert tuple(source) == (str(original), None)


def test_similar_session_labels_do_not_transfer_unrelated_event_source(env: Env) -> None:
    first = rollout(env, "first")
    other = rollout(env, "other")
    write_jsonl(first, CodexSession("first", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 10, 0, 1).lines)
    write_jsonl(other, CodexSession("other", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:06Z", 20, 0, 2).lines)
    assert env.collect() == 0
    archived = rollout(env, "first", "archived_sessions")
    archived.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(first, archived)
    assert env.collect() == 0
    assert env.total("codex") == 33
    with env.db() as conn:
        rows = conn.execute(
            "SELECT e.input_tokens, s.path FROM events e JOIN sources s ON s.id=e.source_id WHERE e.provider='codex'"
        ).fetchall()
    assert {tuple(row) for row in rows} == {(10, str(archived)), (20, str(other))}


def _parent_and_fork(env: Env, write_parent: bool = True) -> tuple[CodexSession, CodexSession]:
    parent = CodexSession("P", "2026-12-01T10:00:00Z")
    parent.call("2026-12-01T10:00:10Z", 1000, 0, 10).call("2026-12-01T10:00:20Z", 2000, 1000, 20).call(
        "2026-12-01T10:00:30Z", 3000, 2000, 30
    )
    fork = CodexSession("C", "2026-12-01T11:00:00Z", fork="P")
    fork.replay("2026-12-01T11:00:00.100Z", parent.token_counts()[:2])  # history copied in one burst
    fork.call("2026-12-01T11:00:15Z", 500, 0, 5)
    # A real later request with exactly the parent's first counters: must count.
    fork.call("2026-12-01T11:00:30Z", 1000, 0, 10)
    if write_parent:
        write_jsonl(rollout(env, "p"), parent.lines)
    write_jsonl(rollout(env, "c"), fork.lines)
    return parent, fork


def test_fork_history_is_counted_once(env: Env) -> None:
    _parent_and_fork(env)
    env.collect()
    # parent 1,010 + 2,020 + 3,030 = 6,060; fork's own 505 + 1,010 = 1,515 -> 7,575.
    assert env.total("codex") == 7_575
    assert env.count("codex", where="excluded='fork_copy'") == 2


def test_fork_with_missing_parent_then_parent_returns(env: Env) -> None:
    _, fork = _parent_and_fork(env, write_parent=False)
    env.collect()
    # The two copies are the only record of the parent's first two requests: 1,010 + 2,020 kept once,
    # marked recovered, plus the fork's own 1,515 -> 4,545.
    assert env.total("codex") == 4_545
    assert env.count("codex", where="confidence='recovered' AND excluded IS NULL") == 2
    # The parent's file appears (for example restored from a backup): nothing may be counted twice.
    parent = CodexSession("P", "2026-12-01T10:00:00Z")
    parent.call("2026-12-01T10:00:10Z", 1000, 0, 10).call("2026-12-01T10:00:20Z", 2000, 1000, 20).call(
        "2026-12-01T10:00:30Z", 3000, 2000, 30
    )
    write_jsonl(rollout(env, "p"), parent.lines)
    env.collect()
    assert env.total("codex") == 7_575
    assert env.count("codex", where="excluded='fork_copy'") == 2


def test_compressed_archive_and_moves_count_once(env: Env) -> None:
    s = (
        CodexSession("A", "2026-12-01T10:00:00Z")
        .call("2026-12-01T10:00:05Z", 100, 0, 10)
        .call("2026-12-01T10:00:09Z", 300, 100, 20)
    )
    plain = rollout(env, "a")
    write_jsonl(plain, s.lines)
    env.collect()
    assert env.total("codex") == 430
    # Codex compresses old rollouts to .zst and later moves them to archived_sessions.
    archived = rollout(env, "a", "archived_sessions")
    archived.parent.mkdir(parents=True, exist_ok=True)
    with zstd.open(str(archived) + ".zst", "wb") as handle:
        handle.write(plain.read_bytes())
    plain.unlink()
    env.collect()
    assert env.total("codex") == 430
    # Plain and compressed copy side by side: the plain file is read, the total does not change.
    shutil.copy(str(archived) + ".zst", str(rollout(env, "a")) + ".zst")
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    assert env.total("codex") == 430


def test_counter_reset_total_only_and_late_model(env: Env) -> None:
    lines = [
        codex_meta("2026-12-01T10:00:00Z", "A"),
        # A carried-over total without a breakdown: uncertain, not counted in the main total.
        codex_tc(
            "2026-12-01T10:00:00Z",
            {**codex_usage(0, 0, 0), "total_tokens": 999},
            {**codex_usage(0, 0, 0), "total_tokens": 999},
        ),
        # Model not announced yet: named later by turn_context.
        codex_tc(
            "2026-12-01T10:00:05Z", {**codex_usage(1000, 0, 10), "total_tokens": 999 + 110}, codex_usage(100, 0, 10)
        ),
        codex_ctx("2026-12-01T10:00:06Z", "gpt-6-luna"),
        # The running total drops (reset after compaction): the event still counts by its own usage.
        codex_tc("2026-12-01T10:00:09Z", codex_usage(50, 0, 5), codex_usage(50, 0, 5)),
    ]
    write_jsonl(rollout(env, "a"), lines)
    env.collect()
    assert env.total("codex") == 110 + 55
    assert env.total("codex", where="confidence='uncertain'") == 999
    with env.db() as conn:
        assert {r[0] for r in conn.execute("SELECT model FROM events WHERE unsplit_tokens=0")} == {"gpt-6-luna"}


def test_model_named_in_a_later_scan(env: Env) -> None:
    path = rollout(env, "a")
    write_jsonl(
        path,
        [
            codex_meta("2026-12-01T10:00:00Z", "A"),
            codex_tc("2026-12-01T10:00:05Z", codex_usage(100, 0, 10), codex_usage(100, 0, 10)),
        ],
    )
    env.collect()
    write_jsonl(path, [codex_ctx("2026-12-01T10:01:00Z", "gpt-6-luna")], append=True)
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT model, model_source FROM events").fetchone() == ("gpt-6-luna", "turn_context_later")


def test_quota_snapshot_is_stored(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10, used=42.0)
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    with env.db() as conn:
        assert '"used_percent": 42.0' in conn.execute("SELECT detail FROM quota_snapshots").fetchone()[0]


def test_no_content_is_stored(env: Env) -> None:
    s = CodexSession("session-hidden", "2026-12-01T10:00:00Z")
    s.lines[0]["payload"]["instructions"] = "SECRET"
    for role in ("user", "assistant"):
        message = {"type": "message", "id": "msg-hidden", "role": role, "content": [{"type": "text", "text": "SECRET"}]}
        s.lines.append({"timestamp": "2026-12-01T10:00:01Z", "type": "response_item", "payload": message})
    call = {"type": "function_call_output", "call_id": "call-hidden", "output": "SECRET"}
    s.lines.append({"timestamp": "2026-12-01T10:00:02Z", "type": "response_item", "payload": call})
    s.lines.append(
        {
            "timestamp": "2026-12-01T10:00:03Z",
            "type": "event_msg",
            "payload": {"type": "user_message", "message": "SECRET"},
        }
    )
    s.call("2026-12-01T10:00:05Z", 100, 0, 10)
    write_jsonl(rollout(env, "a"), s.lines)
    env.collect()
    assert env.total("codex") == 110
    data = env.written()
    assert b"gpt-6-sol" in data
    for secret in (b"SECRET", b"session-hidden", b"msg-hidden", b"call-hidden"):
        assert secret not in data
