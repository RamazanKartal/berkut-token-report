"""Claude Code accounting. Expected values are computed by hand in the comments."""

from __future__ import annotations

from conftest import Env
from helpers import claude_line, iteration, write_jsonl


def test_roadmap_example_counts_once_and_keeps_identical_real_requests(env: Env) -> None:
    # 1,000 total input of which 800 cache read -> input 200 + read 800; 100 output of which 60 thinking.
    # Total 200 + 800 + 100 = 1,100. Thinking is inside output and must not be added again.
    line = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=200, read=800, out=100, thinking=60)
    write_jsonl(env.claude / "p" / "a.jsonl", [line, line])  # the same request written twice
    env.collect()
    assert env.total("claude") == 1_100
    # An independent request with identical numbers is a second real request: 2,200.
    write_jsonl(
        env.claude / "p" / "a.jsonl",
        [claude_line("m2", "r2", "2026-12-01T10:05:00Z", inp=200, read=800, out=100, thinking=60)],
        append=True,
    )
    env.collect()
    assert env.total("claude") == 2_200
    with env.db() as conn:
        assert conn.execute("SELECT SUM(thinking_tokens), SUM(output_tokens) FROM events").fetchone() == (120, 200)


def test_streaming_partials_keep_the_final_counts(env: Env) -> None:
    # Content-block lines: output 2, 2, then the final 500. Input 10, read 1,000, 1-hour write 200.
    # Request total = 10 + 1,000 + 200 + 500 = 1,710, counted once.
    lines = [
        claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=10, read=1000, w1h=200, out=2, stop=None),
        claude_line("m1", "r1", "2026-12-01T10:00:01Z", inp=10, read=1000, w1h=200, out=2, stop=None),
        claude_line("m1", "r1", "2026-12-01T10:00:02Z", inp=10, read=1000, w1h=200, out=500, stop="tool_use"),
    ]
    write_jsonl(env.claude / "p" / "s.jsonl", lines)
    env.collect()
    assert env.total("claude") == 1_710
    assert env.count("claude") == 1
    with env.db() as conn:
        row = conn.execute("SELECT cache_write_1h_tokens, cache_write_5m_tokens, ts FROM events").fetchone()
    assert row[0] == 200 and row[1] == 0
    assert row[2] == 1796119200.0  # the earliest line dates the request


def test_resumed_copy_with_zeroed_counters_and_subagent_copy_do_not_add(env: Env) -> None:
    full = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, read=300, out=40)
    # A resumed session copies the line with zeroed top-level counters; iterations keep the real ones.
    zeroed = claude_line("m1", "r1", "2026-12-02T09:00:00Z", iterations=[iteration("message", inp=5, read=300, out=40)])
    side = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, read=300, out=40, sidechain=True)
    write_jsonl(env.claude / "p" / "copy.jsonl", [zeroed])  # the copy is read first
    write_jsonl(env.claude / "p" / "orig.jsonl", [full])
    write_jsonl(env.claude / "p" / "x" / "subagents" / "agent-1.jsonl", [side])
    env.collect()
    assert env.total("claude") == 345
    assert env.count("claude") == 1
    with env.db() as conn:
        # the main-transcript copy decides that it was not a sub-agent request; the earliest time wins
        assert tuple(conn.execute("SELECT is_subagent, local_day FROM events").fetchone()) == (0, "2026-12-01")


def test_fallback_iteration_is_a_separate_uncertain_event(env: Env) -> None:
    # Top-level usage equals the last (fallback) call only. Main event: 2 + 198 + 270,000 (1h write) = 270,200.
    # The first attempt (2 + 2 + 290,000 write) = 290,004 is kept apart as uncertain.
    line = claude_line(
        "m1", "r1", "2026-12-01T10:00:00Z", inp=2, out=198, w1h=270_000, model="claude-opus-4-8",
        iterations=[iteration("message", inp=2, out=2, w1h=290_000, model="claude-fable-5"),
                    iteration("fallback_message", inp=2, out=198, w1h=270_000, model="claude-opus-4-8")],
    )  # fmt: skip
    write_jsonl(env.claude / "p" / "f.jsonl", [line])
    env.collect()
    assert env.total("claude") == 270_200
    assert env.total("claude", where="confidence='uncertain'") == 290_004
    with env.db() as conn:
        assert conn.execute("SELECT model FROM events WHERE confidence='uncertain'").fetchone()[0] == "claude-fable-5"


def test_partial_and_corrupt_lines(env: Env) -> None:
    path = env.claude / "p" / "live.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=9)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"assistant","usage" BROKEN\n')
        handle.write('{"type": "assistant", "timestamp": "2026-12-01T10:01:00Z", "usage"')  # still being written
    env.collect()
    assert env.total("claude") == 10
    with env.db() as conn:
        stats = conn.execute("SELECT stats FROM sources").fetchone()[0]
    assert '"bad_lines": 1' in stats
    # Finish the half-written line: the next incremental scan reads it exactly once.
    with path.open("a", encoding="utf-8") as handle:
        handle.write(': {"input_tokens": 0}}\n')
    write_jsonl(path, [claude_line("m2", "r2", "2026-12-01T10:02:00Z", inp=1, out=4)], append=True)
    env.collect()
    assert env.total("claude") == 15


def test_synthetic_and_missing_request_id(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "x.jsonl",
        [
            claude_line("m0", "r0", "2026-12-01T10:00:00Z", out=0, model="<synthetic>"),
            claude_line("m1", None, "2026-12-01T10:00:00Z", inp=3, out=7),
            claude_line("m1", None, "2026-12-01T10:00:00Z", inp=3, out=7),
        ],
    )
    env.collect()
    assert env.total("claude") == 10
    assert env.count("claude") == 1


def test_no_content_is_stored(env: Env) -> None:
    write_jsonl(
        env.claude / "p" / "x.jsonl", [claude_line("msg-hidden", "req-hidden", "2026-12-01T10:00:00Z", inp=3, out=7)]
    )
    env.collect()
    data = env.written()
    assert b"claude-opus-5-5" in data
    for secret in (b"SECRET", b"msg-hidden", b"req-hidden"):
        assert secret not in data
