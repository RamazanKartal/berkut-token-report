"""The Codex quota query, against a fake app-server process. Nothing here starts the real Codex."""

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Never

import pytest

from berkut_token_report import claude_usage, codex_usage, quotas
from berkut_token_report.config import ENV_SOURCE_HOME, Settings
from berkut_token_report.dashboard.build import _quota
from conftest import Env
from helpers import CodexSession, write_jsonl

# Writes every method it receives to a file, then answers the quota read with `ANSWER`.
SERVER = """
import json, pathlib, subprocess, sys, time
seen = pathlib.Path(sys.argv[1]); answer = json.loads(sys.argv[2])
for line in sys.stdin:
    m = json.loads(line)
    with seen.open("a") as f: f.write(json.dumps(m) + "\\n")
    if m["method"] == "initialize":
        print(json.dumps({"method": "remoteControl/status/changed", "params": {}}), flush=True)
        print(json.dumps({"id": m["id"], "result": {}}), flush=True)
    if m["method"] == "account/rateLimits/read":
        if answer == "hang":
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
            seen.with_suffix(".pid").write_text(str(child.pid)); time.sleep(60)
        if answer == "die": sys.exit(1)
        print(json.dumps({"id": 99, "method": "attestation/generate", "params": {}}), flush=True)
        print(json.dumps({"id": m["id"], **answer}), flush=True)
"""


def limits(primary: float | None, secondary: float | None, **extra: Any) -> dict[str, Any]:
    now = int(time.time())
    return {
        "limitId": "codex",
        "planType": "plus",
        "primary": None
        if primary is None
        else {"usedPercent": primary, "windowDurationMins": 300, "resetsAt": now + 3600},
        "secondary": None
        if secondary is None
        else {"usedPercent": secondary, "windowDurationMins": 10080, "resetsAt": now + 86400},
        "credits": {"hasCredits": False, "unlimited": False, "balance": "0"},
        **extra,
    }


def answer(primary: float | None, secondary: float | None, allowed: bool | None = True, **extra: Any) -> dict[str, Any]:
    codex = limits(primary, secondary, **extra)
    other = {**limits(1, 2), "limitId": "premium"}
    return {
        "accountId": "gizli-hesap",
        "ordinaryUsageAllowed": allowed,
        "rateLimits": other,
        "rateLimitsByLimitId": {"codex": codex, "premium": other},
    }


def serve(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reply: object) -> Path:
    script, seen = tmp_path / "server.py", tmp_path / "seen.jsonl"
    script.write_text(SERVER, encoding="utf-8")
    monkeypatch.setattr(codex_usage, "command", lambda: [sys.executable, str(script), str(seen), json.dumps(reply)])
    return seen


def test_only_the_handshake_and_the_quota_read_are_sent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = serve(monkeypatch, tmp_path, {"result": answer(12, 34)})
    result = codex_usage.query(tmp_path)
    sent = [json.loads(line) for line in seen.read_text().splitlines()]
    assert [m["method"] for m in sent] == ["initialize", "initialized", "account/rateLimits/read"]
    assert sent[2]["params"] == {"excludeResetCreditDetails": True}
    detail = quotas.parse_codex(result)
    assert (detail["primary"]["used_percent"], detail["secondary"]["used_percent"]) == (12, 34)
    assert detail["primary"]["window_minutes"] == 300 and "gizli" not in json.dumps(detail)


@pytest.mark.parametrize(
    "reply, reason",
    [
        ({"error": {"code": -32603, "message": "failed to fetch codex rate limits: https://x"}}, "no answer"),
        (
            {"error": {"code": -32600, "message": "codex account authentication required to read rate limits"}},
            "not signed in",
        ),
        ("die", "closed early"),
    ],
)
def test_a_refused_read_is_an_error_with_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reply: object, reason: str
) -> None:
    serve(monkeypatch, tmp_path, reply)
    with pytest.raises(codex_usage.CodexUsageError, match=reason) as caught:
        codex_usage.query(tmp_path)
    assert "https" not in str(caught.value)


def test_a_silent_server_is_stopped_with_its_children(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = serve(monkeypatch, tmp_path, "hang")
    started = time.monotonic()
    with pytest.raises(codex_usage.CodexUsageError, match="timed out"):
        codex_usage.query(tmp_path, timeout=3)
    assert time.monotonic() - started < 15
    if sys.platform == "win32":
        pid = seen.with_suffix(".pid").read_text()
        listed = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, check=True)
        assert "python" not in listed.stdout.lower()


def test_parse_marks_the_window_that_blocks_use() -> None:
    blocked = quotas.parse_codex(answer(40, 99, False, rateLimitReachedType="rate_limit_reached"))
    assert blocked["secondary"]["full"] is True and "full" not in blocked["primary"]
    # Blocked for another reason (workspace credits): neither window ran out, so none is called full.
    other = quotas.parse_codex(answer(40, 50, False, rateLimitReachedType="workspace_member_credits_depleted"))
    assert "full" not in other["primary"] and "full" not in other["secondary"]
    assert quotas.parse_codex(answer(None, None, False)) == {"limit_hit": True}  # folded onto the last reading
    with pytest.raises(ValueError):
        quotas.parse_codex(answer(None, None, True))


@pytest.fixture
def live(env: Env, monkeypatch: pytest.MonkeyPatch) -> Env:
    """An archive whose Codex command may run (the isolated source folder normally switches it off)."""
    write_jsonl(
        env.codex / "sessions" / "rollout-a.jsonl",
        CodexSession("A", "2026-12-14T10:00:00Z").call("2026-12-14T10:00:05Z", 1000, 400, 50, used=12.0).lines,
    )
    env.collect()
    monkeypatch.delenv(ENV_SOURCE_HOME)
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(claude_usage, "query", lambda *args: pytest.fail("Claude is off in these tests"))
    return env


def settings(**extra: Any) -> Settings:
    out = Settings()
    out.raw.update({"claude_quota_command": False, **extra})
    return out


def test_query_adds_a_reading_and_a_failure_keeps_the_last_one(live: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_usage, "query", lambda work: answer(20, 30))
    with live.db() as conn:
        quotas.refresh(conn, live.paths, settings())
        good = _quota(conn)["codex"]
        assert good["latest"]["primary"]["used_percent"] == 20 and time.time() - good["ts"] < 5
        assert [h[1] for h in good["history"]] == [12.0, 20]  # the rollout reading stays, in time order
        conn.execute("UPDATE meta SET value='0' WHERE key='codex_checked'")
        conn.commit()

        def fail(work: Path) -> Never:
            raise codex_usage.CodexUsageError("no answer")

        monkeypatch.setattr(codex_usage, "query", fail)
        quotas.refresh(conn, live.paths, settings())
        assert _quota(conn)["codex"] == good  # same value, same time
        reason = conn.execute("SELECT value FROM meta WHERE key='quota_error:codex'").fetchone()[0]
        assert reason == "no answer"


def test_query_stays_off_when_it_should(live: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(codex_usage, "query", lambda work: pytest.fail("must not ask"))
    with live.db() as conn:
        quotas.refresh(conn, live.paths, settings(codex_quota_command=False))
        quotas.refresh(conn, live.paths, settings(providers={"claude": True, "codex": False, "antigravity": True}))
        monkeypatch.setenv(ENV_SOURCE_HOME, str(live.src))
        quotas.refresh(conn, live.paths, settings())


def test_a_missing_cli_is_an_error_only_where_codex_is_used(live: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    def missing(work: Path) -> Never:
        raise FileNotFoundError("codex")

    monkeypatch.setattr(codex_usage, "query", missing)
    read = "SELECT value FROM meta WHERE key='quota_error:codex'"
    with live.db() as conn:
        quotas.refresh(conn, live.paths, settings())
        assert conn.execute(read).fetchone()[0] == "Codex CLI not found"
        conn.execute("DELETE FROM sources WHERE provider='codex'")
        conn.execute("DELETE FROM meta WHERE key='codex_checked'")
        conn.commit()
        quotas.refresh(conn, live.paths, settings())
        assert conn.execute(read).fetchone()[0] == ""


def test_a_spent_quota_is_no_error_and_survives_a_failed_query(live: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    """Refused without naming a window, then no answer at all. AGY is still asked each time."""
    agy: list[int] = []

    def query_agy(dropped: list[str] | None = None) -> dict[str, dict[str, Any]]:
        agy.append(1)
        return {"antigravity": {"secondary": quotas.window(100, 10080, time.time() + 3600)}}

    monkeypatch.setattr(quotas, "query_agy", query_agy)
    replies: list[dict[str, Any] | None] = [answer(40, 99, None), answer(None, None, False), None]

    def query(work: Path) -> dict[str, Any]:
        reply = replies.pop(0)
        if reply is None:
            raise codex_usage.CodexUsageError("no answer")
        return reply

    monkeypatch.setattr(codex_usage, "query", query)
    errors = []
    with live.db() as conn:
        for _ in range(3):
            conn.execute("DELETE FROM meta WHERE key LIKE '%_checked'")
            conn.commit()
            quotas.refresh(conn, live.paths, settings(agy_quota_command=True))
            errors.append(conn.execute("SELECT value FROM meta WHERE key='quota_error:codex'").fetchone()[0])
        shown = _quota(conn)
    assert errors == ["", "", "no answer"] and len(agy) == 3
    assert shown["codex"]["latest"]["secondary"]["full"] is True
    assert quotas.full_until(shown["antigravity"]["latest"]["secondary"], time.time())
