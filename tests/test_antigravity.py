"""Antigravity decoding: model enum is not a token count, thinking is inside output, folder copies."""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

from conftest import Env
from helpers import agy_db, agy_usage


def test_tables_folders_and_field_semantics(env: Env) -> None:
    a = agy_usage(
        "R1", inp=100, read=900, think=30, visible=20
    )  # 100 + 900 + 50 = 1,050 (enum 1533 is not a token count)
    b = agy_usage("R2", inp=10, read=0, think=0, visible=5)  # 15, only in steps -> single source
    c = agy_usage("R3", inp=7, read=0, think=0, visible=3)  # 10 in gen, 20 in steps -> conflict -> uncertain
    c_steps = agy_usage("R3", inp=14, read=0, think=0, visible=6)
    t = "2026-11-01T10:00:05Z"
    desktop = env.agy / "antigravity" / "conversations" / "conv1.db"
    agy_db(desktop, gens=[(a, "gemini-4-neon", t), (c, "gemini-4-neon", t)], steps=[(a, t), (b, t), (c_steps, t)])
    # The IDE keeps a copy of the same conversation: nothing may be added.
    agy_db(env.agy / "antigravity-ide" / "conversations" / "conv1.db", gens=[(a, "gemini-4-neon", t)], steps=[(a, t)])
    env.collect()
    assert env.total("antigravity") == 1_050 + 15
    assert env.total("antigravity", where="confidence='uncertain'") == 10
    with env.db() as conn:
        rows = dict(conn.execute("SELECT data_source, confidence FROM events").fetchall())
        assert conn.execute(
            "SELECT output_tokens, thinking_tokens, model, project FROM events WHERE input_tokens=100"
        ).fetchone() == (50, 30, "gemini-4-neon", "Demo")
        assert conn.execute("SELECT COUNT(*) FROM conflicts").fetchone()[0] == 0  # disagreement is noted on the event
    assert rows["agy_steps"] == "single_source"


def test_step_only_record_gets_model_name_from_enum_map(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    agy_db(
        env.agy / "antigravity-cli" / "conversations" / "a.db",
        gens=[(agy_usage("R1", inp=1, read=0, think=0, visible=1), "gemini-4-neon", t)],
    )
    agy_db(
        env.agy / "antigravity-cli" / "conversations" / "b.db",
        steps=[(agy_usage("R9", inp=2, read=0, think=0, visible=2), t)],
    )
    env.collect()
    with env.db() as conn:
        assert conn.execute("SELECT model, model_source FROM events WHERE input_tokens=2").fetchone() == (
            "gemini-4-neon",
            "enum_map",
        )


def test_wal_database_is_read_without_touching_the_source(env: Env) -> None:
    folder = env.agy / "antigravity-ide" / "conversations"
    t = "2026-11-01T10:00:05Z"
    live = agy_db(
        folder / "live.db", gens=[(agy_usage("R1", inp=5, read=0, think=0, visible=5), "gemini-4-neon", t)], wal=True
    )
    assert live is not None
    try:
        before = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir()}
        assert (folder / "live.db-wal").stat().st_size > 0
        env.collect()
        after = {p.name: (p.stat().st_size, p.stat().st_mtime_ns) for p in folder.iterdir()}
        assert after == before  # no new files, no writes next to a live conversation
        assert env.total("antigravity") == 10
        # More data lands in the WAL only: the next scan sees it.
        live.execute("INSERT INTO steps(idx, metadata) SELECT 9, metadata FROM steps WHERE 0")
        live.commit()
    finally:
        live.close()


def test_source_mtime_unchanged(env: Env) -> None:
    db = env.agy / "antigravity" / "conversations" / "x.db"
    agy_db(db, gens=[(agy_usage("R1", inp=5, read=0, think=0, visible=5), "gemini-4-neon", "2026-11-01T10:00:05Z")])
    os.utime(db, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
    env.collect()
    assert db.stat().st_mtime_ns == 1_700_000_000_000_000_000


def test_no_content_is_stored(env: Env) -> None:
    t = "2026-11-01T10:00:05Z"
    usage = agy_usage("response-hidden", inp=5, read=0, think=0, visible=5)
    path = env.agy / "antigravity" / "conversations" / "x.db"
    agy_db(path, gens=[(usage, "gemini-4-neon", t)], steps=[(usage, t)])
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("INSERT INTO trajectory_meta VALUES('trajectory-hidden','cascade-hidden',1,1)")
        conn.execute("UPDATE steps SET step_payload=?, task_details=?, error_details=?", (b"SECRET",) * 3)
        conn.execute("INSERT INTO executor_metadata VALUES(0,?)", (b"SECRET",))
        conn.commit()
    env.collect()
    assert env.total("antigravity") == 10
    data = env.written()
    assert b"gemini-4-neon" in data
    for secret in (b"SECRET", b"response-hidden", b"trajectory-hidden", b"cascade-hidden"):
        assert secret not in data
