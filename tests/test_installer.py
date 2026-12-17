"""The one-command installs. Running install.ps1 is tested by hand in Windows Sandbox; install.sh runs here on a
Mac with stand-ins for uv, brew and the program."""

import os
import re
import subprocess
import sys
import tarfile
from importlib import resources
from pathlib import Path

import pytest

from berkut_token_report import __version__, scheduler
from berkut_token_report.dashboard import build

ROOT = Path(__file__).parent.parent
SCRIPT = ROOT / "install.ps1"


def test_the_script_is_pure_ascii() -> None:
    SCRIPT.read_bytes().decode("ascii")  # Windows PowerShell 5.1 reads it in the ANSI code page


def test_it_names_the_shortcut_that_install_creates() -> None:
    assert f'"{scheduler.SHORTCUT.removesuffix(".lnk")}"' in SCRIPT.read_text(encoding="ascii")


@pytest.mark.parametrize("readme", ["README.md", "README.tr.md"])
def test_the_readme_command_downloads_this_script(readme: str) -> None:
    text = (ROOT / readme).read_text(encoding="utf-8")
    repo = re.search(r"github\.com/([\w-]+/[\w-]+)/archive", SCRIPT.read_text(encoding="ascii"))
    assert repo and f"irm https://raw.githubusercontent.com/{repo[1]}/main/install.ps1 | iex" in text


@pytest.mark.skipif(sys.platform != "win32", reason="needs Windows PowerShell")
def test_windows_powershell_can_parse_it() -> None:
    script = (
        "$e=$null;[void][Management.Automation.Language.Parser]::ParseFile($env:TR2_FILE,[ref]$null,[ref]$e);"
        "$e | ForEach-Object Message"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, encoding="utf-8", check=True,
        env=scheduler.powershell_env({"TR2_FILE": str(SCRIPT)}),
    )  # fmt: skip
    assert done.stdout.strip() == ""


def test_the_logo_is_packaged_and_inside_the_page() -> None:
    package = resources.files("berkut_token_report")
    assert package.joinpath("logo.ico").read_bytes()[:4] == b"\0\0\1\0"
    page = build.page()
    assert "/*LOGO*/" not in page and page.count("data:image/png;base64,") == 2


@pytest.mark.parametrize(("script", "ending"), [("install.ps1", "zip"), ("install.sh", "tar.gz")])
def test_the_scripts_download_the_release_of_this_version(script: str, ending: str) -> None:
    """A fixed tag, never a branch. A new version has to change both scripts with it."""
    addresses = re.findall(r"github\.com/[\w-]+/[\w-]+/archive/(\S+?)'", (ROOT / script).read_text(encoding="ascii"))
    assert addresses == [f"refs/tags/v{__version__}.{ending}"]


# ---------- install.sh (macOS) ----------
SHELL_SCRIPT = ROOT / "install.sh"
on_a_mac = pytest.mark.skipif(sys.platform != "darwin", reason="the script runs on macOS only")


@pytest.mark.parametrize("readme", ["README.md", "README.tr.md"])
def test_the_mac_command_is_the_same_everywhere(readme: str) -> None:
    script = SHELL_SCRIPT.read_bytes().decode("ascii")
    assert "\r" not in script and script.startswith("#!/bin/sh\n")
    command = re.search(r"curl -fsSL https://raw\.githubusercontent\.com/\S+/main/install\.sh \| sh", script)
    assert command and command[0] in (ROOT / readme).read_text(encoding="utf-8")
    assert command[0] in scheduler.INSTALL_HINT_MACOS


def test_a_download_that_was_cut_off_runs_nothing() -> None:
    lines = SHELL_SCRIPT.read_text(encoding="ascii").splitlines()
    assert lines[-1] == 'main "$@"'
    outside, inside = [], False
    for line in lines[:-1]:
        if re.match(r"\w+\(\) \{", line):
            inside = not line.endswith("}")
        elif inside:
            inside = line != "}"
        elif line and not line.startswith("#"):
            outside.append(line)
    assert all(re.match(r"\w+=('[^']*'$|\$0 )", line) for line in outside), outside


class Mac:
    """The script with stand-ins for uv and brew, piped into sh like `curl ... | sh`."""

    def __init__(self, tmp_path: Path) -> None:
        self.home, self.bin, self.temp = tmp_path / "home", tmp_path / "bin", tmp_path / "temp"
        self.log, self.data = tmp_path / "log", tmp_path / "home" / ".berkut-token-report"
        for folder in (self.home, self.bin, self.temp):
            folder.mkdir()
        self.log.touch()
        # This machine's own uv must not be found.
        self.script = tmp_path / "script"
        text = SHELL_SCRIPT.read_text(encoding="ascii")
        self.script.write_text(text.replace(" /opt/homebrew/bin /usr/local/bin;", ";"), encoding="ascii")
        self.archive = tmp_path / "source.tar.gz"
        with tarfile.open(self.archive, "w:gz") as tar:
            tar.add(ROOT / "uv.lock", "berkut-token-report-main/uv.lock")

    def program(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(
            f'#!/bin/sh\necho "{name} $*${{UV_PYTHON_DOWNLOADS:+ downloads=$UV_PYTHON_DOWNLOADS}}" >>"{self.log}"\n{body}\n',
            encoding="utf-8",
        )
        path.chmod(0o755)

    def uv(self, *, installs: bool = True, collect: str = "exit 0") -> None:
        made = f"{self.data}/runtime-20260101-000001"
        launcher = f'#!/bin/sh\\necho "launcher $*" >>"{self.log}"\\ncase $1 in collect) {collect} ;; esac\\n'
        done = f"mkdir -p {made}; touch {made}/READY; printf '{launcher}' >{self.data}/berkut-token-report; chmod +x {self.data}/berkut-token-report"
        self.program("uv", f"case $1 in run) {done if installs else 'exit 1'} ;; esac")

    def run(self, *args: str, answers: str | None = None, as_file: list[str] | None = None) -> tuple[int, str]:
        env = {"HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "TMPDIR": str(self.temp)}
        command = ["/bin/sh", "-c", f'/bin/cat "{self.script}" | /bin/sh -s -- "$@"', "sh", *args]
        if as_file:
            command = [*as_file, *args]
        if answers is None:  # no terminal at all
            done = subprocess.run(
                command, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True,
                timeout=60, check=False,
            )  # fmt: skip
            return done.returncode, done.stdout
        if sys.platform == "win32":
            raise RuntimeError("no pseudo terminal there")
        import pty

        pid, terminal = pty.fork()
        if pid == 0:
            os.execve(command[0], command, env)
        os.write(terminal, answers.encode())
        out = b""
        while True:
            try:
                part = os.read(terminal, 4096)
            except OSError:  # Linux ends this way, macOS with an empty read
                break
            if not part:
                break
            out += part
        return os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), out.decode()

    def calls(self) -> str:
        return self.log.read_text(encoding="utf-8")


@on_a_mac
def test_the_whole_way_with_another_address(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv()
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 0, out
    assert "--locked --no-dev --python 3.14 python -P -m berkut_token_report install" in mac.calls()
    assert mac.calls().endswith("launcher collect\nlauncher open\n")
    assert list(mac.temp.iterdir()) == []
    assert mac.run("--archive", mac.archive.as_uri(), "--no-open")[0] == 0
    assert mac.calls().endswith("launcher collect\n")


@on_a_mac
def test_a_failed_install_says_so_and_cleans_up(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv(installs=False)
    (mac.data / "runtime-20250101-000000").mkdir(parents=True)
    (mac.data / "runtime-20250101-000000" / "READY").touch()  # an earlier version is not this install
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 1 and "Not installed: the install failed (code 1)" in out
    assert "launcher" not in mac.calls() and list(mac.temp.iterdir()) == []
    code, out = mac.run("--archive", (tmp_path / "nothing.tar.gz").as_uri())
    assert code == 1 and "could not be downloaded" in out and list(mac.temp.iterdir()) == []
    mac.archive.write_bytes(mac.archive.read_bytes()[:200])
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 1 and "not complete" in out


@on_a_mac
def test_without_a_terminal_nothing_is_installed(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.program("brew", "")
    code, out = mac.run()
    assert code == 1 and "uv is missing, and there is no terminal" in out and "brew install uv" in out
    assert mac.calls() == "" and not mac.data.exists()


@on_a_mac
def test_the_answer_comes_from_the_terminal(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    ready = tmp_path / "ready"
    mac.program("uv.new", f'case $1 in python) test -e "{ready}" ;; *) exit 1 ;; esac')
    mac.program("brew", f'case $2 in uv) mv "{mac.bin}/uv.new" "{mac.bin}/uv" ;; python@3.14) touch "{ready}" ;; esac')
    code, out = mac.run(answers="n\n")
    assert code == 1 and "uv is needed" in out and mac.calls() == ""
    code, out = mac.run(answers="y\nno\n")
    assert code == 1 and "Python 3.14 is needed" in out
    assert "brew install uv" in mac.calls() and "python@3.14" not in mac.calls()
    code, out = mac.run("--archive", mac.archive.as_uri(), answers="\n")  # only Python is missing now
    assert code == 1 and "brew install python@3.14" in mac.calls() and "the install failed" in out


@on_a_mac
def test_wrong_options_do_nothing(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv()
    assert mac.run("--archive")[0] == mac.run("--nope")[0] == 1
    code, out = mac.run("--help")
    assert code == 0 and "--no-open" in out and mac.calls() == ""


@on_a_mac
def test_a_data_folder_behind_a_link_is_installed(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv()
    (tmp_path / "other disk").mkdir()
    mac.data.symlink_to(tmp_path / "other disk")
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 0, out


@on_a_mac
@pytest.mark.parametrize("shell", [[], ["/bin/sh"], ["/bin/dash"], ["/bin/zsh"]])
def test_inside_a_clone_the_clone_is_used(tmp_path: Path, shell: list[str]) -> None:
    mac = Mac(tmp_path)
    mac.uv()
    clone = tmp_path / "a clone"
    (clone / "src" / "berkut_token_report").mkdir(parents=True)
    (clone / "src" / "berkut_token_report" / "__init__.py").touch()
    (clone / "uv.lock").touch()
    script = clone / "install.sh"
    script.write_bytes(mac.script.read_bytes())
    script.chmod(0o755)
    code, out = mac.run(as_file=[*shell, str(script)])
    assert code == 0 and "Downloading" not in out, out
    assert f"--project {clone.resolve()} " in mac.calls()
    assert "Downloading" in mac.run("--archive", mac.archive.as_uri(), as_file=[*shell, str(script)])[1]


@on_a_mac
def test_the_first_read_waits_for_the_background_task(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.program("sleep", "")
    mac.uv(collect=f"test $(grep -c launcher {mac.log}) -ge 3 || exit 3")
    code, out = mac.run("--archive", mac.archive.as_uri(), "--no-open")
    assert code == 0 and mac.calls().count("launcher collect") == 3 and mac.calls().count("sleep 5") == 2, out


@on_a_mac
def test_records_that_cannot_be_read_are_reported(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv(collect="echo broken >&2; exit 2")
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 1 and "broken" in out and "could not be read (code 2)" in out and "doctor" in out
    assert "launcher open" not in mac.calls()


@on_a_mac
def test_an_unfinished_switch_is_not_called_safe(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv(installs=False)
    mac.data.mkdir()
    (mac.data / "install.pending").touch()
    assert "was not put back. Run this command again" in mac.run("--archive", mac.archive.as_uri())[1]


@on_a_mac
def test_root_is_refused_and_uv_downloads_no_python_by_itself(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.uv()
    assert mac.run("--archive", mac.archive.as_uri())[0] == 0
    assert "python find --no-project --system 3.14 downloads=never" in mac.calls()
    mac.program("id", "echo 0")
    code, out = mac.run("--archive", mac.archive.as_uri())
    assert code == 1 and "without sudo" in out


@on_a_mac
def test_a_stopped_script_leaves_no_temporary_folder(tmp_path: Path) -> None:
    mac = Mac(tmp_path)
    mac.program("uv", "case $1 in run) kill -TERM $PPID; /bin/sleep 1 ;; esac")
    code, _out = mac.run("--archive", mac.archive.as_uri())
    assert code == 143 and list(mac.temp.iterdir()) == []
