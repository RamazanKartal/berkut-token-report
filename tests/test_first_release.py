"""What a first user saw wrong (2026-12-16): a switched-off quota query, and failures without a reason."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from berkut_token_report import collector, diagnostics, shadow
from conftest import Env
from helpers import claude_line, write_jsonl

TEMPLATE = Path(collector.__file__).parent / "dashboard" / "template.html"


@pytest.mark.skipif(shutil.which("node") is None, reason="node runs the page's own functions")
def test_a_switched_off_query_promises_no_reading() -> None:
    page = TEMPLATE.read_text(encoding="utf-8")
    start, end = page.index("const quotaOff ="), page.index("// Same rule as quotas.is_full")
    settings = {"providers": {}, "claude_quota_command": False, "codex_quota_command": True, "agy_quota_command": True}
    script = f"const X = {{ST: {json.dumps(settings)}}};\nconst tr = (s, ...v) => typeof s === 'string' ? s : String.raw(s, ...v);\n{page[start:end]}\nconsole.log(JSON.stringify(['claude','codex','antigravity_3p'].map(quotaHint)))"
    done = subprocess.run(["node", "-e", script], capture_output=True, text=True, encoding="utf-8", check=True)
    claude, codex, agy = json.loads(done.stdout)
    assert "claude_quota_command" in claude and "the first reading comes by itself" not in claude
    assert "the first reading comes by itself" in codex and "the first reading comes by itself" in agy


def test_a_provider_has_one_colour_everywhere() -> None:
    tints = re.findall(r'\[data-quota="(\w+)"\]\{--tint:([^}]+)\}', TEMPLATE.read_text(encoding="utf-8"))
    assert dict(tints) == {
        "codex": "var(--s-codex)",
        "claude": "var(--s-claude)",
        "antigravity": "var(--s-antigravity)",
        "antigravity_3p": "var(--s-antigravity)",
    }


def test_a_failed_check_says_that_a_file_could_not_be_read(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=1)])
    broken = env.agy / "antigravity-cli" / "conversations" / "bozuk.db"
    broken.parent.mkdir(parents=True)
    broken.write_bytes(b"bu bir veritabani degil")
    assert shadow.run(env.paths) == 1
    assert "arşiv ile tam tarama aynı; ama en az bir kaynak okunamadı" in capsys.readouterr().out
    shadow.report(env.paths)
    assert "neden: arşiv ile tam tarama aynı" in capsys.readouterr().out
    diagnostics.run(env.paths)
    assert "KALDI (arşiv ile tam tarama aynı" in capsys.readouterr().out


def test_a_failed_check_names_the_difference(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    write_jsonl(env.claude / "p" / "a.jsonl", [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=1)])
    env.collect()
    with env.db() as conn:
        conn.execute("UPDATE events SET input_tokens=6")
        conn.commit()
    assert shadow.run(env.paths) == 1
    out = capsys.readouterr().out
    assert "Neden: 1 kayıt farklı" in out and "okunamadı" not in out


def test_doctor_keeps_showing_lines_that_could_not_be_used(env: Env, capsys: pytest.CaptureFixture[str]) -> None:
    path = env.claude / "p" / "a.jsonl"
    write_jsonl(path, [claude_line("m1", "r1", "2026-12-01T10:00:00Z", inp=5, out=1)])
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"type":"assistant","message":{"usage":{"input_tokens":\n')
    assert [env.collect(), env.collect()] == [collector.EXIT_PARTIAL, collector.EXIT_OK]
    capsys.readouterr()
    diagnostics.run(env.paths)
    assert "1 bozuk kayıt okunamadı; toplamlarda yok" in capsys.readouterr().out
