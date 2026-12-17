"""Codex responses without a token_count of their own, and the count a guardian session inherits."""

from __future__ import annotations

import json
from compression import zstd
from typing import Any

from conftest import Env
from helpers import CodexSession, codex_tc, codex_usage, write_jsonl


def _record(ts: str, rid: str, usage: dict[str, int], model: str | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"response_id": rid, "usage": usage}
    if model:
        payload["model"] = model
    return {"timestamp": ts, "type": "token_usage_record", "payload": payload}


def _compacted(ts: str) -> dict[str, Any]:
    return {"timestamp": ts, "type": "compacted", "payload": {"message": ""}}


def _compacting_session() -> CodexSession:
    s = CodexSession("A", "2026-12-01T10:00:00Z")
    s.lines.append(_record("2026-12-01T10:00:05Z", "r1", codex_usage(100, 0, 10)))
    s.call("2026-12-01T10:00:05Z", 100, 0, 10)
    s.lines.append(_record("2026-12-01T10:01:00Z", "r2", codex_usage(5000, 4000, 70)))
    s.lines.append(_compacted("2026-12-01T10:01:01Z"))
    # After a compaction Codex repeats the running total, which never includes the compaction itself.
    s.lines.append(codex_tc("2026-12-01T10:01:02Z", dict(s.total), codex_usage(100, 0, 10)))
    s.lines.append(_record("2026-12-01T10:02:00Z", "r3", codex_usage(300, 0, 5)))
    return s.call("2026-12-01T10:02:00Z", 300, 0, 5)


def test_a_compaction_request_is_counted_once(env: Env) -> None:
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", _compacting_session().lines)
    env.collect()
    assert env.total("codex") == 110 + 5070 + 305
    with env.db() as conn:
        row = conn.execute(
            """SELECT input_tokens, cache_read_tokens, output_tokens, model, model_source, confidence
               FROM events WHERE data_source='codex_usage_record'"""
        ).fetchall()
    assert [tuple(r) for r in row] == [(1000, 4000, 70, "gpt-6-sol", "turn_context", "verified")]


def test_reading_line_by_line_gives_the_same_as_one_full_read(env: Env) -> None:
    path = env.codex / "sessions" / "rollout-a.jsonl"
    for line in _compacting_session().lines:
        write_jsonl(path, [line], append=True)
        env.collect()
    assert (env.total("codex"), env.count("codex")) == (5485, 3)
    env.collect(full=True)
    assert (env.total("codex"), env.count("codex")) == (5485, 3)


def test_an_interrupted_response_is_counted_when_the_next_task_starts(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    s.lines.append(_record("2026-12-01T10:01:00Z", "r2", codex_usage(50, 0, 7), "gpt-6-luna"))
    s.lines.append({"timestamp": "2026-12-01T10:05:00Z", "type": "event_msg", "payload": {"type": "task_started"}})
    s.call("2026-12-01T10:05:09Z", 200, 0, 1)
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect()
    assert env.total("codex") == 110 + 57 + 201
    with env.db() as conn:
        assert (
            conn.execute("SELECT model FROM events WHERE data_source='codex_usage_record'").fetchone()[0]
            == "gpt-6-luna"
        )


def test_a_count_that_comes_later_takes_the_place_of_its_record(env: Env) -> None:
    path = env.codex / "sessions" / "rollout-a.jsonl"
    s = CodexSession("A", "2026-12-01T10:00:00Z")
    s.lines.append(_record("2026-12-01T10:00:05Z", "r1", codex_usage(100, 0, 10)))
    write_jsonl(path, s.lines)
    env.collect()
    assert (env.total("codex"), env.count("codex")) == (110, 1)  # counted at once, whatever follows
    s.call("2026-12-01T10:00:05Z", 100, 0, 10)
    write_jsonl(path, s.lines[-1:], append=True)
    env.collect()
    assert (env.total("codex"), env.count("codex")) == (110, 1)


def test_a_file_read_by_an_older_version_is_read_again(env: Env) -> None:
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", _compacting_session().lines)
    env.collect()
    with env.db() as conn:
        conn.execute("DELETE FROM events WHERE data_source='codex_usage_record'")
        conn.execute("UPDATE sources SET cursor=json_remove(cursor, '$.state.v')")
        conn.commit()
    env.collect()
    assert env.total("codex") == 5485


def _guardian(sid: str, start: str) -> CodexSession:
    s = CodexSession(sid, start, source={"subagent": {"other": "guardian"}})
    s.lines[0]["payload"]["parent_thread_id"] = "MAIN"
    return s


def _two_guardians() -> tuple[CodexSession, CodexSession]:
    first = _guardian("G1", "2026-12-01T10:00:00Z")
    first.call("2026-12-01T10:00:05Z", 1000, 0, 10).call("2026-12-01T10:00:15Z", 2000, 1000, 20)
    second = _guardian("G2", "2026-12-01T11:00:00Z")
    second.lines.insert(1, _compacted("2026-12-01T11:00:00Z"))
    second.replay("2026-12-01T11:00:00Z", first.token_counts()[-1:])
    second.call("2026-12-01T11:00:09Z", 400, 0, 4)
    return first, second


def test_the_count_a_guardian_inherits_is_not_counted_again(env: Env) -> None:
    first, second = _two_guardians()
    write_jsonl(env.codex / "sessions" / "rollout-1.jsonl", first.lines)
    write_jsonl(env.codex / "sessions" / "rollout-2.jsonl", second.lines)
    env.collect()
    assert env.total("codex") == 1010 + 2020 + 404
    assert env.count("codex", where="excluded='fork_copy'") == 1


def test_an_inherited_count_without_its_original_is_kept_as_recovered(env: Env) -> None:
    first, second = _two_guardians()
    write_jsonl(env.codex / "sessions" / "rollout-2.jsonl", second.lines)
    env.collect()
    assert env.total("codex") == 2020 + 404
    assert env.count("codex", where="confidence='recovered'") == 1
    write_jsonl(env.codex / "sessions" / "rollout-1.jsonl", first.lines)  # the original turns up later
    env.collect()
    assert env.total("codex") == 1010 + 2020 + 404


def test_a_row_stored_before_the_rule_existed_is_corrected(env: Env) -> None:
    first, second = _two_guardians()
    write_jsonl(env.codex / "sessions" / "rollout-1.jsonl", first.lines)
    write_jsonl(env.codex / "sessions" / "rollout-2.jsonl", second.lines)
    env.collect()
    with env.db() as conn:
        conn.execute(
            "UPDATE events SET excluded=NULL, fork_burst=0, note=NULL, confidence='verified' WHERE excluded IS NOT NULL"
        )
        conn.execute("UPDATE sources SET cursor=json_remove(cursor, '$.state.v')")
        conn.commit()
    env.collect()
    assert env.total("codex") == 3434


def test_equal_first_requests_of_two_guardians_both_count(env: Env) -> None:
    for number, start in (("1", "10"), ("2", "11")):
        s = _guardian(f"G{number}", f"2026-12-01T{start}:00:00Z").call(f"2026-12-01T{start}:00:05Z", 1000, 0, 10)
        write_jsonl(env.codex / "sessions" / f"rollout-{number}.jsonl", s.lines)
    env.collect()
    assert env.total("codex") == 2020


def test_a_shorter_copy_does_not_count_a_response_again(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z")
    s.lines.append(_record("2026-12-01T10:00:05Z", "r1", codex_usage(100, 0, 10)))
    s.call("2026-12-01T10:00:05Z", 100, 0, 10)
    for name in ("archived_sessions", "sessions"):  # the shorter copy is read first, then last
        short, whole = env.codex / name / "rollout-a.jsonl.zst", env.codex / "sessions" / "x" / "rollout-a.jsonl"
        short.parent.mkdir(parents=True, exist_ok=True)
        short.write_bytes(zstd.compress("".join(json.dumps(x) + "\n" for x in s.lines[:-1]).encode()))
        write_jsonl(whole, s.lines)
        env.collect(full=True)
        assert (env.total("codex"), env.count("codex")) == (110, 1)


def test_a_fork_made_between_a_record_and_its_count(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z")
    parent.lines.append(_record("2026-12-01T10:00:05Z", "r1", codex_usage(100, 0, 10)))
    fork = CodexSession("C", "2026-12-01T10:30:00Z", fork="P")
    fork.lines.append(_record("2026-12-01T10:30:00Z", "r1", codex_usage(100, 0, 10)))
    fork.call("2026-12-01T10:30:09Z", 7, 0, 1)
    parent.call("2026-12-01T10:00:06Z", 100, 0, 10)
    write_jsonl(env.codex / "archived_sessions" / "rollout-c.jsonl", fork.lines)
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", parent.lines)
    env.collect()
    assert env.total("codex") == 118


def test_a_replayed_compaction_stays_with_its_own_session(env: Env) -> None:
    fork = CodexSession("C", "2026-12-03T10:00:00Z", fork="A")
    fork.lines += [
        _record("2026-12-03T10:00:00Z", "r2", codex_usage(5000, 4000, 70)),
        _compacted("2026-12-03T10:00:00Z"),
    ]
    write_jsonl(env.codex / "archived_sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", _compacting_session().lines)
    for full in (False, True):
        env.collect(full=full)
        with env.db() as conn:
            rows = conn.execute("SELECT local_day FROM events WHERE data_source='codex_usage_record'").fetchall()
        assert [r[0] for r in rows] == ["2026-12-01"]
        assert env.total("codex") == 5485


def test_an_interrupted_last_response_is_counted(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    s.lines.append(_record("2026-12-01T10:01:00Z", "r2", codex_usage(5000, 0, 70)))
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect()
    assert env.total("codex") == 5180


def test_equal_usage_of_two_responses_counts_twice_with_their_own_models(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z")
    s.lines.append(_record("2026-12-01T10:00:05Z", "r1", codex_usage(100, 0, 10), "gpt-6-sol"))
    s.call("2026-12-01T10:00:05Z", 100, 0, 10)
    s.lines.append(_record("2026-12-01T10:00:09Z", "r2", codex_usage(100, 0, 10), "gpt-6-luna"))
    s.lines.append(_compacted("2026-12-01T10:00:10Z"))
    write_jsonl(env.codex / "sessions" / "rollout-a.jsonl", s.lines)
    env.collect()
    assert env.total("codex") == 220
    with env.db() as conn:
        assert [r[0] for r in conn.execute("SELECT model FROM events ORDER BY ts")] == ["gpt-6-sol", "gpt-6-luna"]


def test_a_fork_of_an_inheriting_session(env: Env) -> None:
    first, second = _two_guardians()
    fork = CodexSession("F", "2026-12-01T12:00:00Z", fork="G2")
    fork.replay("2026-12-01T12:00:00Z", second.token_counts()).call("2026-12-01T12:00:09Z", 50, 0, 5)
    write_jsonl(env.codex / "sessions" / "rollout-2.jsonl", second.lines)
    write_jsonl(env.codex / "sessions" / "rollout-3.jsonl", fork.lines)
    env.collect()
    assert env.total("codex") == 2020 + 404 + 55
    write_jsonl(env.codex / "sessions" / "rollout-1.jsonl", first.lines)
    env.collect()
    assert env.total("codex") == 1010 + 2020 + 404 + 55
