"""Source files that are rewritten, copied, moved, forked or lost, and what the archive keeps of them."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from berkut_token_report import collector, shadow
from berkut_token_report.core import pricing
from berkut_token_report.providers.antigravity import AntigravityProvider
from conftest import TOK, Env
from helpers import (
    CodexSession,
    agy_db,
    agy_usage,
    claude_line,
    codex_ctx,
    codex_meta,
    codex_usage,
    report_payload,
    write_jsonl,
)


def test_same_size_rewrite_beyond_the_first_64k_is_reread(env: Env) -> None:
    path = env.claude / "p" / "big.jsonl"
    filler = [claude_line(f"f{i:04d}", f"q{i:04d}", "2026-12-01T09:00:00Z", inp=1, out=1) for i in range(150)]
    write_jsonl(path, [*filler, claude_line("mA", "rA", "2026-12-01T10:00:00Z", inp=5, out=5)])
    assert path.stat().st_size > 65_536
    env.collect()
    # The last line is replaced by a line of exactly the same length (new ids, same digits).
    write_jsonl(path, [*filler, claude_line("mB", "rB", "2026-12-01T10:00:00Z", inp=5, out=5)])
    env.collect()
    assert env.count("claude") == 152  # the old request stays in the archive, the new one is added


def test_codex_keys_survive_a_rewritten_file(env: Env) -> None:
    s = (
        CodexSession("A", "2026-12-01T10:00:00Z")
        .call("2026-12-01T10:00:05Z", 100, 0, 10)
        .call("2026-12-01T10:00:09Z", 300, 100, 20)
    )
    path = env.codex / "sessions" / "rollout-a.jsonl"
    write_jsonl(path, s.lines)
    env.collect()
    # The same rollout rewritten with an extra non-usage line near the top: line numbers shift.
    write_jsonl(path, [s.lines[0], codex_ctx("2026-12-01T10:00:01Z", "gpt-6-sol"), *s.lines[1:]])
    env.collect()
    assert env.count("codex") == 2 and env.total("codex") == 430


def test_codex_fork_copy_outside_the_time_window_is_still_excluded(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:10Z", 1000, 0, 10)
    fork = CodexSession("C", "2026-12-01T11:00:00Z", fork="P")
    fork.replay("2026-12-01T11:00:07Z", parent.token_counts())  # a slow replay, 7 s after the start
    # A genuine first call within the replay window, with the same last usage as the parent's call:
    # its running total differs, so it is a different request and must count.
    fork.call("2026-12-01T11:00:08Z", 1000, 0, 10)
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", parent.lines)
    write_jsonl(env.codex / "sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    assert env.total("codex") == 1010 + 1010
    assert env.count("codex", where="excluded='fork_copy'") == 1


def test_later_response_record_names_the_model(env: Env) -> None:
    path = env.codex / "sessions" / "rollout-a.jsonl"
    s = CodexSession("A", "2026-12-01T10:00:00Z", model="gpt-6-sol").call("2026-12-01T10:00:05Z", 100, 0, 10)
    write_jsonl(path, s.lines)
    env.collect()
    record = {"timestamp": "2026-12-01T10:00:06Z", "type": "token_usage_record",
              "payload": {"model": "gpt-6-luna", "response_id": "x", "usage": codex_usage(100, 0, 10)}}  # fmt: skip
    write_jsonl(path, [record], append=True)
    env.collect(full=True)
    with env.db() as conn:
        assert conn.execute("SELECT model, model_source FROM events").fetchone() == ("gpt-6-luna", "response")


def test_claude_cache_write_without_ttl_is_not_added_to_the_stated_one(env: Env) -> None:
    flat = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=1)
    flat["message"]["usage"]["cache_creation_input_tokens"] = 100
    del flat["message"]["usage"]["cache_creation"]
    stated = claude_line("m1", "r1", "2026-12-01T10:00:01Z", inp=1, out=1, w1h=100)
    write_jsonl(env.claude / "p" / "a.jsonl", [flat])
    write_jsonl(env.claude / "p" / "b.jsonl", [stated])
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT cache_write_5m_tokens, cache_write_1h_tokens FROM events").fetchone() == (0, 100)


def test_provisional_antigravity_value_is_replaced_by_the_cross_checked_one(env: Env) -> None:
    db = env.agy / "antigravity-cli" / "conversations" / "c.db"
    t = "2026-11-01T10:00:05Z"
    agy_db(db, steps=[(agy_usage("R", inp=5, read=0, think=0, visible=5), t)])
    env.collect()
    assert env.total("antigravity") == 10
    db.unlink()
    agy_db(db, gens=[(agy_usage("R", inp=5, read=0, think=5, visible=10), "gemini-4-neon", t)],
           steps=[(agy_usage("R", inp=5, read=0, think=5, visible=10), t)])  # fmt: skip
    env.collect()
    assert env.total("antigravity") == 20
    with env.db() as conn:
        assert conn.execute("SELECT confidence FROM events").fetchone()[0] == "verified"


def test_antigravity_file_changing_during_every_read_is_an_error_not_data(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    agy_db(env.agy / "antigravity" / "conversations" / "c.db",
           gens=[(agy_usage("R", inp=5, read=0, think=0, visible=5), "gemini-4-neon", "2026-11-01T10:00:05Z")])  # fmt: skip
    counter = iter(range(10_000))
    monkeypatch.setattr(AntigravityProvider, "_stamp", staticmethod(lambda path: [next(counter)]))
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.count("antigravity") == 0
    with env.db() as conn:
        row = conn.execute("SELECT last_ok, error FROM provider_status WHERE provider='antigravity'").fetchone()
    assert row[0] is None and "okunamadı" in row[1]


def test_shadow_fails_on_surplus_events_while_the_source_still_exists(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=10)])
    env.collect()
    with env.db() as conn:
        conn.execute(
            """INSERT INTO events(provider,event_key,ts,local_day,local_hour,tz_offset_min,model,model_source,session_key,
                input_tokens,cache_read_tokens,cache_write_5m_tokens,cache_write_1h_tokens,output_tokens,confidence,
                data_source,source_id) SELECT provider,'surplus',ts,local_day,local_hour,tz_offset_min,model,model_source,
                session_key,1,0,0,0,1,confidence,data_source,source_id FROM events LIMIT 1"""
        )
    assert TOK
    assert shadow.run(env.paths) == 1
    result = json.loads(sorted(env.paths.shadow.glob("*.json"))[-1].read_text(encoding="utf-8"))
    assert result["only_in_archive_source_present"]["events"] == 1


def test_timezone_change_moves_existing_events(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-31T22:30:00Z", inp=1, out=1)])
    env.paths.home.mkdir(parents=True)
    env.paths.settings.write_text(json.dumps({"timezone": "UTC"}), encoding="utf-8")
    env.collect()
    (env.claude / "p" / "a.jsonl").unlink()  # the source is gone; only the archive knows the event
    env.paths.settings.write_text(json.dumps({"timezone": "Europe/Istanbul"}), encoding="utf-8")
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT local_day, local_hour FROM events").fetchone() == ("2027-01-01", 1)


def test_missing_rate_means_no_price_and_scaled_rates_are_marked() -> None:
    catalog = pricing.Catalog([{"entries": [
        {"id": "x", "provider": "codex", "models": ["m"], "input": 2, "output": 10, "cache_read": 0.2,
         "long": {"over_prompt_tokens": 100, "input": 4, "output": 15}},
    ]}])  # fmt: skip
    assert (
        catalog.quote("codex", "m", "2026-12-01", write_5m=5, input_tokens=10, cache_read=0, write_1h=0, output=1)
        is None
    )  # cache write has no listed rate
    q = catalog.quote("codex", "m", "2026-12-01", input_tokens=100, cache_read=50, write_5m=0, write_1h=0, output=1)
    assert q is not None and q.price_id == "x+long~tahmini"
    q = catalog.quote("codex", "m", "2026-12-01", input_tokens=200, cache_read=0, write_5m=0, write_1h=0, output=1)
    assert q is not None and q.price_id == "x+long"


def test_daily_backup_goes_to_the_configured_folder_and_is_rotated(env: Env, tmp_path: Path) -> None:
    target = tmp_path / "baska-disk"
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=1)])
    env.paths.home.mkdir(parents=True)
    env.paths.settings.write_text(json.dumps({"backup_dir": str(target), "backup_keep": 2}), encoding="utf-8")
    target.mkdir()
    for day in ("20260101", "20260102", "20260103"):
        (target / f"archive-{day}.db").write_bytes(b"")
    assert shadow.run(env.paths) == 0
    kept = sorted(p.name for p in target.glob("archive-*.db"))
    assert len(kept) == 2 and kept[0] == "archive-20260103.db"
    check = sqlite3.connect(target / kept[1])
    assert check.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 1
    check.close()


def test_meta_and_model_helpers_exist() -> None:
    assert codex_meta("2026-12-01T10:00:00Z", "A")["payload"]["id"] == "A"


# ---------- copies, conflicts and hostile files ----------
from helpers import iteration, pb  # noqa: E402


def _fallback_line(ts: str, *, zeroed: bool) -> dict[str, object]:
    its = [iteration("message", inp=2, out=2, w1h=290_259, model="claude-fable-5"),
           iteration("fallback_message", inp=2, out=187, w1h=270_624, model="claude-opus-4-8")]  # fmt: skip
    if zeroed:
        return claude_line("m1", "r1", ts, model="claude-opus-4-8", iterations=its)
    return claude_line("m1", "r1", ts, inp=2, out=187, w1h=270_624, model="claude-opus-4-8", iterations=its)


@pytest.mark.parametrize("files", [("orig",), ("orig", "copy"), ("copy",)])
def test_fallback_request_is_the_same_from_the_original_and_from_a_resumed_copy(
    env: Env, files: tuple[str, ...]
) -> None:
    if "orig" in files:
        write_jsonl(env.claude / "p" / "a.jsonl", [_fallback_line("2026-12-01T10:00:00Z", zeroed=False)])
    if "copy" in files:
        write_jsonl(env.claude / "p" / "b.jsonl", [_fallback_line("2026-12-02T10:00:00Z", zeroed=True)])
    env.collect()
    assert env.total("claude") == 270_813
    assert env.total("claude", where="confidence='uncertain'") == 290_263
    with env.db() as conn:
        assert conn.execute("SELECT model FROM events WHERE confidence='verified'").fetchone()[0] == "claude-opus-4-8"


def test_zeroed_copy_without_iterations_is_not_a_zero_token_request(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z")])
    env.collect()
    assert env.count("claude") == 0


def test_cache_write_only_copy_is_kept_as_uncertain_until_a_full_copy_lifts_it(env: Env) -> None:
    # Cache writes of a copy whose other counters were zeroed were dropped.
    copy = claude_line("m1", "r1", "2026-12-01T10:00:00Z", w1h=647)
    write_jsonl(env.claude / "p" / "a.jsonl", [copy])
    env.collect()
    assert env.total("claude", where="confidence='uncertain'") == 647
    full = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=10, w1h=647)
    write_jsonl(env.claude / "p" / "b.jsonl", [full])
    env.collect()
    for _ in range(2):  # incremental (copy stored first) and a fresh full scan agree
        assert env.count("claude") == 1
        assert env.total("claude", where="confidence='verified'") == 662
        with env.db() as conn:
            assert conn.execute("SELECT note FROM events").fetchone()[0] is None
        env.collect(full=True)


def test_conflict_found_inside_one_batch_stays_a_conflict(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    a = agy_usage("R1", inp=5, read=0, think=0, visible=5)
    b = agy_usage("R1", inp=6, read=0, think=0, visible=5)
    agy_db(env.agy / "antigravity" / "conversations" / "c.db", gens=[(a, "gemini-4-neon", t)], steps=[(a, t)])
    agy_db(env.agy / "antigravity-ide" / "conversations" / "c.db", gens=[(b, "gemini-4-neon", t)], steps=[(b, t)])
    env.collect()
    env.collect(full=True)
    env.collect(full=True)
    with env.db() as conn:
        assert conn.execute("SELECT confidence FROM events").fetchone()[0] == "uncertain"
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 1


def test_codex_gap_event_is_not_repeated_by_a_fork(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    jump = {**codex_usage(100 + 5_000 + 100, 0, 20), "total_tokens": 110 + 5_000 + 110}
    parent.lines.append(
        {"timestamp": "2026-12-01T10:00:09Z", "type": "event_msg",
         "payload": {"type": "token_count", "info": {"total_token_usage": jump, "last_token_usage": codex_usage(100, 0, 10)}}}
    )  # fmt: skip
    fork = CodexSession("C", "2026-12-01T11:00:00Z", fork="P").replay("2026-12-01T11:00:00.1Z", parent.token_counts())
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", parent.lines)
    write_jsonl(env.codex / "sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    assert env.count("codex", where="excluded IS NULL AND data_source='codex_total_gap'") == 1


def test_incremental_merge_equals_full_scan_on_speed_agent_and_cost(env: Env, tmp_path: Path) -> None:
    side = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1000, out=10, sidechain=True)
    side["attributionAgent"] = "explorer"
    del side["message"]["usage"]["speed"]
    main = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1000, out=10, model="claude-opus-5-5")
    main["message"]["usage"]["speed"] = "fast"
    write_jsonl(env.claude / "p" / "x" / "subagents" / "a.jsonl", [side])
    env.collect()
    write_jsonl(env.claude / "p" / "main.jsonl", [main])
    env.collect()
    from berkut_token_report.config import Paths

    fresh = Paths.at(tmp_path / "fresh")
    collector.run(full=True, paths=fresh)
    cols = "speed, agent, is_subagent, cost_usd, price_id"
    with env.db() as conn:
        live = conn.execute(f"SELECT {cols} FROM events").fetchone()
    check = sqlite3.connect(fresh.db)
    try:
        assert live == check.execute(f"SELECT {cols} FROM events").fetchone()
    finally:
        check.close()
    assert live[0] == "fast" and live[2] == 0


def test_split_generation_with_a_steps_row_counts_once(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    a1 = agy_usage("A1", inp=5, read=0, think=0, visible=6)  # 11
    a2 = agy_usage("A2", inp=10, read=0, think=0, visible=12)  # 22
    primary = agy_usage("P", inp=15, read=0, think=0, visible=18)  # 33 = 11 + 22
    inner = pb((3, 1533), (4, primary), (17, pb((2, a1))), (17, pb((2, a2))), (19, "gemini-4-neon"))
    db = env.agy / "antigravity" / "conversations" / "s.db"
    agy_db(db, steps=[(primary, t)])
    conn = sqlite3.connect(db)
    conn.execute("INSERT INTO gen_metadata VALUES(0, ?, 0)", (pb((1, inner)),))
    conn.commit()
    conn.close()
    env.collect()
    assert env.total("antigravity") + env.total("antigravity", where="confidence='uncertain'") == 33


def test_dashboard_cache_follows_a_model_rename(env: Env) -> None:
    path = env.codex / "sessions" / "rollout-a.jsonl"
    from helpers import codex_tc

    write_jsonl(path, [codex_meta("2026-12-01T10:00:00Z", "A"),
                       codex_tc("2026-12-01T10:00:05Z", codex_usage(100, 0, 10), codex_usage(100, 0, 10))])  # fmt: skip
    env.collect()
    write_jsonl(path, [codex_ctx("2026-12-01T10:01:00Z", "gpt-7xx")], append=True)
    env.collect()
    assert {row[2] for row in report_payload(env.paths.report_data)["daily"]} == {"gpt-7xx"}


def test_codex_discovery_prefers_the_active_plain_file(env: Env) -> None:
    s = CodexSession("A", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    write_jsonl(env.codex / "archived_sessions" / "rollout-x.jsonl", s.lines)
    s.call("2026-12-01T10:00:09Z", 50, 0, 5)
    write_jsonl(env.codex / "sessions" / "2026" / "rollout-x.jsonl", s.lines)
    env.collect()
    assert env.total("codex") == 165


def test_codex_rollouts_without_session_meta_do_not_collide(env: Env) -> None:
    from helpers import codex_tc

    for name in ("a", "b"):
        write_jsonl(env.codex / "sessions" / f"rollout-{name}.jsonl",
                    [codex_tc("2026-12-01T10:00:05Z", codex_usage(100, 0, 10), codex_usage(100, 0, 10))])  # fmt: skip
    env.collect()
    assert env.total("codex") == 220


def test_crafted_antigravity_file_names_and_views_are_refused(env: Env) -> None:
    folder = env.agy / "antigravity" / "conversations"
    agy_db(
        folder / "ok.db",
        gens=[(agy_usage("R", inp=1, read=0, think=0, visible=1), "gemini-4-neon", "2026-11-01T10:00:05Z")],
    )
    weird = folder / "x%2F..%2Fescaped#.db"
    agy_db(weird, gens=[(agy_usage("W", inp=1, read=0, think=0, visible=1), "gemini-4-neon", "2026-11-01T10:00:05Z")])
    viewdb = folder / "view.db"
    conn = sqlite3.connect(viewdb)
    conn.executescript(
        "CREATE TABLE gen_metadata(idx INTEGER, data BLOB, size INTEGER); CREATE TABLE steps(idx INTEGER, metadata BLOB);"
        "CREATE VIEW trajectory_metadata_blob AS SELECT 1 AS id, NULL AS data;"
    )
    conn.close()
    before = sorted(p.name for p in env.agy.rglob("*"))
    env.collect()
    assert sorted(p.name for p in env.agy.rglob("*")) == before  # nothing created anywhere
    assert env.count("antigravity") == 2  # ok.db and the oddly named (but genuine) file
    with env.db() as conn2:
        err = conn2.execute("SELECT error FROM sources WHERE path LIKE '%view.db'").fetchone()[0]
    assert "tablo" in err


def test_over_long_line_is_skipped_without_reading_it_whole(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from berkut_token_report.providers import jsonl

    monkeypatch.setattr(jsonl, "MAX_LINE", 1024)
    path = env.claude / "p" / "a.jsonl"
    path.parent.mkdir(parents=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write('{"x": "' + "a" * 5000 + '"}\n')
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)], append=True)
    env.collect()
    assert env.total("claude") == 3
    with env.db() as conn:
        assert json.loads(conn.execute("SELECT stats FROM sources").fetchone()[0])["oversized_lines"] == 1


# ---------- genuine calls that look like copies, late records, vanished folders ----------
import os  # noqa: E402
import threading  # noqa: E402
import time as _time  # noqa: E402

from berkut_token_report import backups  # noqa: E402


def test_genuine_fork_call_equal_to_a_later_parent_call_is_kept(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    fork = CodexSession("C", "2026-12-01T11:00:00Z", fork="P").replay("2026-12-01T11:00:00.1Z", parent.token_counts())
    parent.call("2026-12-01T12:00:00Z", 100, 0, 10)  # both continue with an identical call
    fork.call("2026-12-01T12:05:00Z", 100, 0, 10)
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", parent.lines)
    write_jsonl(env.codex / "sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    assert env.total("codex") == 330
    assert env.count("codex", where="excluded='fork_copy'") == 1


def test_aggregate_generation_is_superseded_when_its_calls_appear(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    db = env.agy / "antigravity" / "conversations" / "g.db"
    primary = agy_usage("P", inp=100, read=0, think=0, visible=0)
    agy_db(db, gens=[(primary, "gemini-4-neon", t)])
    env.collect()
    assert env.total("antigravity") == 100
    a = agy_usage("A", inp=40, read=0, think=0, visible=0)
    b = agy_usage("B", inp=60, read=0, think=0, visible=0)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM gen_metadata")
    inner = pb((3, 1533), (4, primary), (17, pb((2, a))), (17, pb((2, b))), (19, "gemini-4-neon"))
    conn.execute("INSERT INTO gen_metadata VALUES(0, ?, 0)", (pb((1, inner)),))
    conn.commit()
    conn.close()
    env.collect()
    assert env.total("antigravity") == 100
    assert env.count("antigravity", where="excluded='split_generation'") == 1


def test_complete_last_record_without_newline_is_read_once_the_file_is_stable(env: Env) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)], final_newline=False)
    env.collect()
    assert env.total("claude") == 0  # may still be growing
    old = _time.time() - 7200
    os.utime(path, (old, old))
    env.collect()
    assert env.total("claude") == 3
    write_jsonl(path, [{}], append=True)  # appended later: a newline and an empty object follow
    env.collect()
    assert env.total("claude") == 3


def test_cache_write_copies_are_chosen_not_summed(env: Env) -> None:
    flat = claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=1)
    flat["message"]["usage"]["cache_creation_input_tokens"] = 100
    del flat["message"]["usage"]["cache_creation"]
    bare = claude_line("m1", "r1", "2026-12-01T10:00:01Z", inp=10, out=1)
    bare["message"]["usage"]["cache_creation_input_tokens"] = 0
    del bare["message"]["usage"]["cache_creation"]
    write_jsonl(env.claude / "p" / "a.jsonl", [flat])
    write_jsonl(env.claude / "p" / "b.jsonl", [bare])
    split_a = claude_line("m2", "r2", "2026-12-01T10:00:00Z", inp=1, out=1, w5m=100)
    split_b = claude_line("m2", "r2", "2026-12-01T10:00:01Z", inp=1, out=1, w1h=100)
    write_jsonl(env.claude / "p" / "c.jsonl", [split_a, split_b])
    env.collect()
    with env.db() as conn:
        rows = conn.execute("SELECT cache_write_5m_tokens + cache_write_1h_tokens FROM events ORDER BY ts").fetchall()
    assert sorted(r[0] for r in rows) == [100, 100]


def test_a_vanished_source_folder_stays_a_warning(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)])
    assert env.collect() == collector.EXIT_OK
    with env.db() as conn:
        first_ok = conn.execute("SELECT last_ok FROM provider_status WHERE provider='claude'").fetchone()[0]
    env.claude.rename(env.src / ".claude" / "projects-moved")
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.collect() == collector.EXIT_PARTIAL  # still degraded on the next run
    with env.db() as conn:
        last_ok, error = conn.execute("SELECT last_ok, error FROM provider_status WHERE provider='claude'").fetchone()
    assert last_ok == first_ok and "kaynak klasörü" in error
    assert env.total("claude") == 3  # history kept


def test_shadow_lock_waits_for_a_running_collector(env: Env) -> None:
    env.paths.home.mkdir(parents=True)
    released = threading.Event()

    def hold() -> None:
        with collector.single_instance(env.paths.lock):
            released.wait(1.5)

    worker = threading.Thread(target=hold)
    worker.start()
    _time.sleep(0.3)
    with pytest.raises(collector.Busy), collector.single_instance(env.paths.lock):
        pass
    with collector.single_instance(env.paths.lock, wait_seconds=10):
        pass  # acquired once the other run finished
    worker.join()


def test_collector_takes_the_daily_backup_itself(env: Env, tmp_path: Path) -> None:
    target = tmp_path / "yedek"
    env.paths.home.mkdir(parents=True)
    env.paths.settings.write_text(json.dumps({"backup_dir": str(target)}), encoding="utf-8")
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)])
    env.collect()
    assert len(list(target.glob("archive-*.db"))) == 1
    from berkut_token_report.config import load_settings

    assert not backups.due(env.paths, load_settings(env.paths))


# ---------- the edges of a fork replay, stable tails ----------


def test_fork_call_two_seconds_after_the_replay_is_not_a_copy(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:00Z", 100, 0, 10)
    parent.call("2026-12-01T10:00:10Z", 100, 0, 10)
    fork = CodexSession("C", "2026-12-01T10:00:20Z", fork="P")
    fork.replay("2026-12-01T10:00:20Z", parent.token_counts()[:1])
    fork.call("2026-12-01T10:00:22Z", 100, 0, 10)  # same counters as the parent's second call
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", parent.lines)
    write_jsonl(env.codex / "sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    assert env.total("codex") == 330


def test_copy_of_a_missing_original_does_not_end_the_replay(env: Env) -> None:
    parent = CodexSession("P", "2026-12-01T10:00:00Z").call("2026-12-01T10:00:05Z", 100, 0, 10)
    parent.call("2026-12-01T10:00:09Z", 200, 0, 20)
    fork = CodexSession("C", "2026-12-01T11:00:00Z", fork="P").replay("2026-12-01T11:00:00.1Z", parent.token_counts())
    # The archive only ever saw the parent's second call: drop the first from the parent file.
    trimmed = [line for line in parent.lines if line not in parent.token_counts()[:1]]
    write_jsonl(env.codex / "sessions" / "rollout-p.jsonl", trimmed)
    write_jsonl(env.codex / "sessions" / "rollout-c.jsonl", fork.lines)
    env.collect()
    assert env.count("codex", where="excluded='fork_copy'") == 1
    assert env.total("codex") == 110 + 220  # first call recovered from the copy, second counted once


def test_attempt_that_reuses_the_primary_id_replaces_the_stored_aggregate(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    db = env.agy / "antigravity" / "conversations" / "g.db"
    primary = agy_usage("P", inp=100, read=0, think=0, visible=0)
    agy_db(db, gens=[(primary, "gemini-4-neon", t)], steps=[(primary, t)])
    env.collect()
    p40 = agy_usage("P", inp=40, read=0, think=0, visible=0)
    b60 = agy_usage("B", inp=60, read=0, think=0, visible=0)
    conn = sqlite3.connect(db)
    conn.execute("DELETE FROM gen_metadata")
    inner = pb((3, 1533), (4, primary), (17, pb((2, p40))), (17, pb((2, b60))), (19, "gemini-4-neon"))
    conn.execute("INSERT INTO gen_metadata VALUES(0, ?, 0)", (pb((1, inner)),))
    conn.commit()
    conn.close()
    env.collect()
    assert env.total("antigravity") == 100
    assert env.total("antigravity", where="confidence='uncertain'") == 0


def test_stable_tail_is_read_without_any_change_to_the_file(env: Env) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)], final_newline=False)
    env.collect()
    assert env.total("claude") == 0
    old = _time.time() - 7200
    os.utime(path, (old, old))
    # The cursor recorded this size and mtime? No: utime changed mtime. Make the cursor match it.
    with env.db() as conn:
        cursor = json.loads(conn.execute("SELECT cursor FROM sources").fetchone()[0])
        cursor["mtime_ns"] = path.stat().st_mtime_ns
        conn.execute("UPDATE sources SET cursor=?", (json.dumps(cursor),))
    env.collect()
    assert env.total("claude") == 3


def test_an_emptied_source_folder_stays_a_warning(env: Env) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)])
    env.collect()
    (env.claude / "p" / "a.jsonl").unlink()
    (env.claude / "p").rmdir()
    assert env.collect() == collector.EXIT_PARTIAL
    assert env.collect() == collector.EXIT_PARTIAL


def test_shadow_scan_never_writes_into_the_real_backup_folder(
    env: Env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "yedek"
    env.paths.home.mkdir(parents=True)
    env.paths.settings.write_text(json.dumps({"backup_dir": str(target)}), encoding="utf-8")
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=1, out=2)])
    calls: list[bool] = []
    real = collector.run

    def spy(**kw: object) -> int:
        calls.append(bool(kw.get("backup", True)))
        return real(**kw)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr(collector, "run", spy)
        shadow.run(env.paths)
    assert calls == [False]
    assert len(list(target.glob("archive-*.db"))) == 1
