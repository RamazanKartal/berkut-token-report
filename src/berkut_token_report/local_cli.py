"""Finding, starting and stopping the command line tools the user has installed."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path

# A launchd job gets a short PATH without the folders where these tools (and the `node` some of them
# need) usually are.
_POSIX_FOLDERS = ("~/.local/bin", "/opt/homebrew/bin", "/usr/local/bin")


def search_path() -> str:
    current = os.environ.get("PATH", os.defpath)
    if sys.platform == "win32":
        return current
    return os.pathsep.join([current, *(os.path.expanduser(folder) for folder in _POSIX_FOLDERS)])


def find(name: str, usual: Path, *others: str) -> str:
    """The usual per-user install, else whatever is on PATH: `name` first, then the other names."""
    if usual.is_file():
        return str(usual)
    for candidate in (name, *others):
        if found := shutil.which(candidate, path=search_path()):
            return found
    raise FileNotFoundError(name)


def start(argv: list[str], work: Path, env: dict[str, str], *, stdin: int) -> subprocess.Popen[bytes]:
    """Without a window, and as a group of its own so that `stop` reaches its children too."""
    return subprocess.Popen(
        argv, cwd=work, env=env, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), start_new_session=sys.platform != "win32",
    )  # fmt: skip


def stop(process: subprocess.Popen[bytes]) -> None:
    if sys.platform == "win32":  # the whole tree: an npm install runs the tool below cmd.exe and node
        subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False,
                       creationflags=subprocess.CREATE_NO_WINDOW)  # fmt: skip
    elif process.poll() is None:
        os.killpg(process.pid, signal.SIGKILL)
    process.kill()
