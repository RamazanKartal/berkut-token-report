"""Measure a collector run in a child process: wall time, CPU time, peak memory, disk I/O.

    python tools/bench.py <data-home> [--full] [--label NAME] [-- extra args]

Writes one JSON line per run to tools/bench-results.jsonl and prints it.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import psutil

ROOT = Path(__file__).resolve().parents[1]


def measure(cmd: list[str], env: dict[str, str]) -> dict[str, object]:
    started = time.perf_counter()
    proc = psutil.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # A uv venv's python.exe is a launcher that starts the real interpreter as a child:
    # measure the whole process tree, keeping the last reading of every process seen.
    seen: dict[int, tuple[int, float, int, int]] = {}  # pid -> (peak memory, cpu s, read bytes, write bytes)
    while proc.poll() is None:
        try:
            tree = [proc, *proc.children(recursive=True)]
        except psutil.NoSuchProcess:
            break
        for member in tree:
            try:
                with member.oneshot():
                    info = member.memory_info()
                    times = member.cpu_times()
                    io = member.io_counters()
                peak = max(seen.get(member.pid, (0, 0.0, 0, 0))[0], getattr(info, "peak_wset", info.rss))
                seen[member.pid] = (peak, times.user + times.system, io.read_bytes, io.write_bytes)
            except psutil.NoSuchProcess, psutil.AccessDenied:
                continue
        time.sleep(0.05)
    out, err = proc.communicate()
    return {
        "exit": proc.returncode,
        "wall_s": round(time.perf_counter() - started, 2),
        "cpu_s": round(sum(v[1] for v in seen.values()), 2),
        "peak_mb": round(max((v[0] for v in seen.values()), default=0) / 1e6, 1),
        "read_mb": round(sum(v[2] for v in seen.values()) / 1e6, 1),
        "write_mb": round(sum(v[3] for v in seen.values()) / 1e6, 1),
        "processes": len(seen),
        "note": "son ornek: kapanmadan hemen onceki 50 ms icindeki is sayilmayabilir",
        "stderr": err.decode("utf-8", "replace")[-300:],
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("home")
    parser.add_argument("--full", action="store_true")
    parser.add_argument("--label", default="")
    args = parser.parse_args()
    env = os.environ.copy()
    env["BERKUT_TOKEN_REPORT_HOME"] = args.home
    env["PYTHONPATH"] = str(ROOT / "src")
    cmd = [sys.executable, "-m", "berkut_token_report", "collect"] + (["--full"] if args.full else [])
    label = args.label or ("tam tarama" if args.full else "artimli tarama")
    result = {"label": label, "when": time.strftime("%Y-%m-%d %H:%M:%S"), **measure(cmd, env)}
    line = json.dumps(result, ensure_ascii=False)
    with (ROOT / "tools" / "bench-results.jsonl").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
