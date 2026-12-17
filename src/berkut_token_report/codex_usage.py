"""Read the plan quota from the installed Codex CLI, with the user's own sign-in.

`codex app-server` speaks JSON lines over stdin/stdout. Three messages are ever sent: `initialize`,
`initialized` and `account/rateLimits/read`. No thread or turn is started, so no model runs and Codex writes
no rollout. The server asks OpenAI on every read and answers with an error when it cannot (checked with
codex-cli 0.177.3: nothing cached is returned), so a reading's time is the time of the answer.

The interface is marked experimental. Whatever goes wrong here costs one reading: the rollout records stay
the second source.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import threading
from pathlib import Path
from typing import IO, Any

from berkut_token_report import __version__, local_cli
from berkut_token_report.i18n import mark

TIMEOUT_SECONDS = 20


class CodexUsageError(OSError):
    """A fixed, short reason. Codex's own message can hold addresses and is not repeated."""


def command() -> list[str]:
    found = local_cli.find("codex", Path.home() / "AppData/Local/Programs/OpenAI/Codex/bin/codex.exe")
    # Without plugins the server does not start git to refresh its plugin marketplace at every start.
    return [found, "app-server", "-c", "features.plugins=false"]


def _answer(stdout: IO[bytes], request: int) -> dict[str, Any]:
    for line in stdout:
        message = json.loads(line)
        # Notifications, and requests the server sends to us, have a "method"; they are never answered.
        if isinstance(message, dict) and message.get("id") == request and "method" not in message:
            if "error" in message:
                signed_out = "authentication" in str(message["error"]).lower()
                raise CodexUsageError(mark("not signed in") if signed_out else mark("no answer"))
            result = message.get("result")
            if not isinstance(result, dict):
                raise CodexUsageError(mark("unexpected answer"))
            return result
    raise CodexUsageError(mark("closed early"))


def query(work: Path, timeout: float = TIMEOUT_SECONDS) -> dict[str, Any]:
    """The raw answer of `account/rateLimits/read`."""
    env = dict(os.environ, PATH=local_cli.search_path())
    process = local_cli.start(command(), work, env, stdin=subprocess.PIPE)
    assert process.stdin is not None and process.stdout is not None
    expired = threading.Event()

    def give_up() -> None:
        expired.set()
        local_cli.stop(process)

    watchdog = threading.Timer(timeout, give_up)
    watchdog.start()

    def send(message: dict[str, Any]) -> None:
        assert process.stdin is not None
        process.stdin.write(json.dumps(message).encode() + b"\n")
        process.stdin.flush()

    try:
        client = {"name": "berkut-token-report", "version": __version__}
        send({"id": 1, "method": "initialize", "params": {"clientInfo": client}})
        _answer(process.stdout, 1)
        send({"method": "initialized"})
        # The details of reset credits are a second lookup that a background read does not need.
        send({"id": 2, "method": "account/rateLimits/read", "params": {"excludeResetCreditDetails": True}})
        return _answer(process.stdout, 2)
    except (OSError, ValueError) as exc:
        if expired.is_set():
            raise CodexUsageError(mark("timed out")) from exc
        raise
    finally:
        watchdog.cancel()
        with contextlib.suppress(OSError):  # it is already gone
            process.stdin.close()  # the server ends by itself when its input closes
        try:
            process.wait(3)
        except subprocess.TimeoutExpired:
            local_cli.stop(process)
            process.wait(5)
        process.stdout.close()
