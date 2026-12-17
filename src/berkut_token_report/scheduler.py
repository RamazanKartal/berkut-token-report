"""Background start: the private runtime, and the tasks of the Windows Task Scheduler. The macOS job is in launchd.py.

Windows tasks, all for the signed-in user, no administrator rights, no console window:
- BerkutTokenReport-Collector: at logon and every 5 minutes. A missed run (sleep, shutdown) is
  simply caught up by the next one, because the collector continues from its cursors.
  Task Scheduler does not start a second copy while one runs, and the collector's own file
  lock covers every other way of starting it.
- BerkutTokenReport-Check: once a day, compares the incremental archive with a fresh full scan.
- BerkutTokenReport-Tray (optional): the tray icon at logon.

The tasks never run code from the source tree: `install` builds a private runtime (a virtual
environment with the package installed as a copy) under the data home, which only the user can
write, and the tasks run `pythonw -m berkut_token_report` from there. A folder that other local accounts
can write (data drives often grant Modify to Authenticated Users) must not hold code that runs as
the user every five minutes. Run `install` again after changing the source to deploy the change.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from xml.sax.saxutils import escape

from berkut_token_report.config import TASK_MINUTES, Paths, atomic_write_text, data_home, remember_tool_dirs
from berkut_token_report.i18n import mark, tr

TASK_COLLECT = "BerkutTokenReport-Collector"
TASK_SHADOW = "BerkutTokenReport-Check"
TASK_TRAY = "BerkutTokenReport-Tray"
SHORTCUT = "Berkut Token Report.lnk"
STARTUP_SHORTCUT = "Berkut Token Report Tray.lnk"  # used only when the tray's logon task is refused
LAUNCHD_LABEL = "com.berkuttokenreport.collector"


def windowless_python(python: Path | None = None) -> Path:
    exe = python or Path(sys.executable)
    candidate = exe.with_name("pythonw.exe")
    return candidate if candidate.exists() else exe


def runtime_dir(paths: Paths) -> Path | None:
    """The runtime the tasks currently use: the newest complete `runtime-*` folder."""
    ready = sorted(
        p for p in paths.home.glob("runtime-*") if (p / "Scripts" / "pythonw.exe").exists() and (p / "READY").exists()
    )
    return ready[-1] if ready else None


# `install` writes this file into the data home and rewrites it on every update. The commands shown to
# the user go through it, so they stay right when the runtime folder changes.
LAUNCHER = "berkut-token-report.cmd"
LAUNCHER_POSIX = "berkut-token-report"  # written by launchd.py
INSTALL_HINT = mark("in the source folder you downloaded: .venv\\Scripts\\python.exe -m berkut_token_report install")
INSTALL_HINT_MACOS = mark(
    "run the install command again: curl -fsSL https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.sh | sh"
)


def write_launcher(paths: Paths, python: Path) -> None:
    runtime = python.parent.parent.name  # relative to the file: no user name, no code page question
    atomic_write_text(
        paths.home / LAUNCHER,
        f'@"%~dp0{runtime}\\Scripts\\python.exe" -m berkut_token_report --home "%~dp0." %*\r\n',
    )


def _launcher(paths: Paths) -> Path | None:
    windows = sys.platform == "win32"
    launcher = paths.home / (LAUNCHER if windows else LAUNCHER_POSIX)
    try:
        text = launcher.read_text(encoding="utf-8")
    except OSError:
        return None  # not installed yet
    found = re.search(r"runtime-[\w-]+" if windows else r"runtime-[\w-]+(?=/bin/python)", text)
    if found is None or not runtime_python(paths.home / found.group()).exists():
        return None
    return launcher


def runtime_python(runtime: Path) -> Path:
    """The interpreter of a runtime that can print (`pythonw.exe` cannot)."""
    return runtime / "bin" / "python" if sys.platform != "win32" else runtime / "Scripts" / "python.exe"


def command(paths: Paths, *args: str) -> str:
    """A command line for this data home that works when it is pasted (PowerShell, or a POSIX shell)."""
    windows = sys.platform == "win32"
    launcher = _launcher(paths)
    if launcher:
        parts = [os.path.abspath(launcher)]
    else:
        exe = Path(sys.executable)
        parts = [
            str(exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe),
            "-m",
            "berkut_token_report",
        ]
        if paths.home != Path.home() / ".berkut-token-report":
            parts += ["--home", os.path.abspath(paths.home)]
    parts += args
    if not windows:
        return shlex.join(parts)
    # PowerShell also ends a single-quoted text at the typographic quotes.
    quoted = [p if re.fullmatch(r"[\w-]+", p) else "'" + re.sub("(['\u2018-\u201b])", r"\1\1", p) + "'" for p in parts]
    return "& " + " ".join(quoted)


def deploy_runtime(paths: Paths) -> Path:
    """Build a new runtime next to the old one and return the interpreter for the tasks (on Windows the
    windowless one).

    A running tray or collector keeps the old runtime's files open, so the old folder is never
    rebuilt in place: a failed build leaves the working runtime untouched, and the tasks switch to
    the new folder only after a smoke test. The installer marks successful activation with READY."""
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError(tr("`uv` was not found; the runtime cannot be set up"))
    source = Path(__file__).resolve().parents[2]
    if not (source / "pyproject.toml").exists() or not (source / "uv.lock").exists():
        raise RuntimeError(
            tr("`install` must be run from the source tree (no pyproject.toml and uv.lock: {0})", source)
        )
    target = paths.home / f"runtime-{time.strftime('%Y%m%d-%H%M%S')}"
    if target.exists():
        raise RuntimeError(tr("The runtime folder already exists"))
    base = Path(getattr(sys, "_base_executable", sys.executable))
    python_exe = str(runtime_python(target))
    extras = ["--extra", "tray"] if sys.platform == "win32" else []  # there is no tray icon on macOS
    requirements = target / "locked-packages.txt"
    # Exactly the versions and hashes in uv.lock (--locked refuses a lock that no longer matches
    # pyproject.toml), the build backend included; the package itself is then built from the source
    # tree with that locked backend (no isolation: nothing unpinned is downloaded) and no dependencies.
    steps = [
        [uv, "venv", "--quiet", "--python", str(base), str(target)],
        [uv, "export", "--locked", "--no-dev", "--group", "build", *extras, "--no-emit-project", "--quiet",
         "--project", str(source), "-o", str(requirements)],
        [uv, "pip", "install", "--quiet", "--python", python_exe, "--require-hashes", "-r", str(requirements)],
        [uv, "pip", "install", "--quiet", "--python", python_exe, "--no-deps", "--no-build-isolation", str(source)],
    ]  # fmt: skip
    for step in steps:
        done = subprocess.run(
            step, capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, cwd=paths.home
        )
        if done.returncode != 0:
            shutil.rmtree(target, ignore_errors=True)
            raise RuntimeError(tr("the runtime could not be set up: {0}", (done.stderr or done.stdout).strip()[:400]))
    python = target / "Scripts" / "pythonw.exe" if sys.platform == "win32" else runtime_python(target)
    isolated = [] if sys.platform == "win32" else ["-I"]  # as the launchd job runs it
    check = subprocess.run(
        [python_exe, *isolated, "-m", "berkut_token_report", "--help"], capture_output=True, check=False
    )
    if not python.exists() or check.returncode != 0:
        shutil.rmtree(target, ignore_errors=True)
        raise RuntimeError(tr("{0} does not work; the old runtime stays in use", target))
    return python


# Accounts that may write where the tasks load code from, besides the user who installs. Any other
# account (a group such as Users or Everyone, another local user, a custom group) with write access is
# refused: it could change what the scheduled tasks run as this user.
TRUSTED_SIDS = {
    "S-1-5-18": "SYSTEM",
    "S-1-5-32-544": "Administrators",
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464": "TrustedInstaller",
    "S-1-3-0": "CREATOR OWNER",  # stands for whoever creates an object: that is this user here
}
# On the folder itself: write data, append/create folders, delete child, delete, change permissions,
# take ownership, generic all, generic write.
WRITE_MASK = 0x2 | 0x4 | 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000 | 0x40000000
# On a folder above it: what lets another account rename or replace a folder on the path (delete,
# delete child, change permissions, take ownership, generic all). Creating a new subfolder is not
# enough to replace an existing one.
ANCESTOR_MASK = 0x40 | 0x10000 | 0x40000 | 0x80000 | 0x10000000
INHERIT_ONLY = 2  # PropagationFlags.InheritOnly: the entry is a template for children, not a grant here


def quote_arg(value: Path | str) -> str:
    """One command-line argument in double quotes, as Windows (CommandLineToArgvW) reads it back: backslashes
    before the closing quote are doubled, so a folder such as `D:\\` does not escape the quote."""
    text = str(value)
    trailing = len(text) - len(text.rstrip("\\"))
    return '"' + text + "\\" * trailing + '"'


def acl_targets(home: Path, base_python: Path) -> list[tuple[Path, int]]:
    """Folders whose ACL decides who can change the code the tasks run: the data home (runtime) and the
    folder of the base Python the runtime links to, each with every folder above it."""
    targets: list[tuple[Path, int]] = []
    for folder in (home.resolve(), base_python.resolve()):
        targets.append((folder, WRITE_MASK))
        targets.extend((parent, ANCESTOR_MASK) for parent in folder.parents)
    seen: dict[Path, int] = {}
    for folder, mask in targets:
        seen[folder] = seen.get(folder, 0) | mask
    return list(seen.items())


def powershell_env(extra: dict[str, str]) -> dict[str, str]:
    """Environment for a Windows PowerShell 5.1 child. PSModulePath is left out: started from PowerShell 7,
    the child inherits 7's module folders and loads 7's Microsoft.PowerShell.Security, which 5.1 cannot use,
    so Get-Acl fails; without the variable 5.1 builds its own default path."""
    env = {key: value for key, value in os.environ.items() if key.upper() != "PSMODULEPATH"}
    return env | extra


def foreign_write_access(targets: list[tuple[Path, int]]) -> list[str]:
    """Other accounts that may write into (or replace) one of `targets` (Windows ACL, inherited entries
    included). Raises RuntimeError when an ACL cannot be read: the caller then refuses to install there."""
    script = (
        # UTF-8 without a BOM, so a path such as C:/Users/Örnek comes back exactly as it was sent.
        "[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false;"
        "'ME|'+[Security.Principal.WindowsIdentity]::GetCurrent().User.Value;"
        "foreach($p in ($env:TR2_PATHS -split [char]10)){if(-not $p){continue};$a=Get-Acl -LiteralPath $p;"
        "foreach($r in $a.Access){try{$s=$r.IdentityReference.Translate([Security.Principal.SecurityIdentifier]).Value}"
        "catch{$s=[string]$r.IdentityReference};"
        "'{0}|{1}|{2}|{3}|{4}|{5}' -f $p,$s,$r.IdentityReference,[int]$r.FileSystemRights,$r.AccessControlType,"
        "[int]$r.PropagationFlags}}"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False,
        env=powershell_env({"TR2_PATHS": "\n".join(str(folder) for folder, _mask in targets)}),
    )  # fmt: skip
    if done.returncode != 0 or not done.stdout.strip() or done.stderr.strip():
        raise RuntimeError(tr("folder permissions could not be read: {0}", (done.stderr or done.stdout).strip()[:300]))
    return parse_acl(done.stdout, {str(folder): mask for folder, mask in targets})


def parse_acl(text: str, masks: dict[str, int]) -> list[str]:
    """`folder: account` for every Allow entry that grants an untrusted account a right in that folder's mask."""
    lines = text.lstrip("\ufeff").splitlines()
    me = next((line[3:].strip() for line in lines if line.startswith("ME|")), "")
    if not me:
        raise RuntimeError(tr("the current user's identity could not be read"))
    found = []
    for line in lines:
        parts = line.strip().split("|")
        if len(parts) != 6 or parts[4] != "Allow" or parts[0] not in masks:
            continue
        folder, sid, name, rights, propagation = parts[0], parts[1], parts[2], int(parts[3]), int(parts[5])
        if propagation & INHERIT_ONLY or sid == me or sid in TRUSTED_SIDS:
            continue
        if (rights & 0xFFFFFFFF) & masks[folder]:
            found.append(f"{folder}: {name}")
    # Every folder has at least one entry (its owner, SYSTEM). A folder with none was not read back under
    # its own name (an encoding change, say): refused, never taken for a folder nobody else can write to.
    seen = {line.strip().split("|")[0] for line in lines if line.count("|") == 5}
    missing = sorted(set(masks) - seen)
    if missing:
        raise RuntimeError(tr("folder permissions could not be read: {0}", ", ".join(missing)[:300]))
    return sorted(set(found))


def acl_advice(shared: list[str], home: Path, base_python: Path) -> str:
    """What to do about each folder foreign_write_access() named. Moving helps only for a folder that the
    default data folder or a per-user Python would not lie in as well."""
    default = Path.home() / ".berkut-token-report"
    needed = {default.resolve(), *default.resolve().parents}
    folders = {Path(line.rpartition(": ")[0]) for line in shared}
    movable = folders - needed
    advice = []
    if movable & {base_python.resolve(), *base_python.resolve().parents}:
        advice.append(
            tr(
                "Python is in a folder that other accounts can write to. Install it for your own account (winget install --id Python.Python.3.14 -e), delete the .venv folder in the source folder, and run `uv sync --extra tray` and `install` again."
            )
        )
    if movable & {home.resolve(), *home.resolve().parents}:
        advice.append(
            tr(
                "Leave the data folder at its default place ({0}): do not use BERKUT_TOKEN_REPORT_HOME or --home.",
                default,
            )
        )
    for folder in sorted(folders & needed):
        advice.append(
            tr(
                '{0}: its permissions are wider than Windows\' default, and choosing another folder does not solve this. The administrator of the computer must remove the modify permission of the account above. To see the permissions: icacls "{1}"',
                folder,
                folder,
            )
        )
    return "\n".join(advice)


def task_xml(
    arguments: str, *, logon: bool, every_minutes: int | None, daily_at: str | None, limit: str, description: str,
    python: Path | None = None, workdir: Path | None = None, home: Path | None = None,
) -> str:  # fmt: skip
    # The data home travels on the command line, so a task uses the same archive as the install that
    # registered it even when BERKUT_TOKEN_REPORT_HOME was set only in that shell.
    arguments = (f"--home {quote_arg(home)} " if home else "") + arguments
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}".strip("\\")
    repetition = (
        f"<Repetition><Interval>PT{every_minutes}M</Interval><StopAtDurationEnd>false</StopAtDurationEnd></Repetition>"
        if every_minutes
        else ""
    )
    triggers = ""
    if logon:
        # Logon runs once; the time trigger below repeats every few minutes.
        triggers += f"<LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>"
    if every_minutes:
        triggers += f"<TimeTrigger><StartBoundary>2026-01-01T00:00:00</StartBoundary><Enabled>true</Enabled>{repetition}</TimeTrigger>"
    if daily_at:
        triggers += (
            f"<CalendarTrigger><StartBoundary>2026-01-01T{daily_at}:00</StartBoundary><Enabled>true</Enabled>"
            "<ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay></CalendarTrigger>"
        )
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>{escape(description)}</Description></RegistrationInfo>
  <Triggers>{triggers}</Triggers>
  <Principals><Principal id="Author"><UserId>{escape(user)}</UserId><LogonType>InteractiveToken</LogonType><RunLevel>LeastPrivilege</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
  </Settings>
  <Actions Context="Author"><Exec>
    <Command>{escape(str(windowless_python(python)))}</Command>
    <Arguments>-m berkut_token_report {escape(arguments)}</Arguments>
    <WorkingDirectory>{escape(str(workdir or Path.home()))}</WorkingDirectory>
  </Exec></Actions>
</Task>
"""


def _schtasks(*args: str) -> subprocess.CompletedProcess[str]:
    # schtasks writes in the console's code page; a letter that does not decode must not stop the install.
    encoding = "oem" if sys.platform == "win32" else None
    return subprocess.run(
        ["schtasks", *args], capture_output=True, text=True, encoding=encoding, errors="replace", check=False
    )


def _register(name: str, xml: str) -> bool:
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "task.xml"
        path.write_bytes(xml.encode("utf-16"))
        done = _schtasks("/Create", "/TN", name, "/XML", str(path), "/F")
    if done.returncode != 0:
        print(tr("{0}: could not be installed: {1}", name, (done.stderr or done.stdout).strip()), file=sys.stderr)
        return False
    print(tr("{0}: installed", name))
    return True


def _shortcut(target_args: str, python: Path, workdir: Path, *, folder: str = "Desktop", name: str = SHORTCUT) -> bool:
    root = _folder(folder)
    if root is None:
        print(tr("The shortcut could not be created: {0} folder not found", folder), file=sys.stderr)
        return False
    # Values travel as environment variables, never pasted into the script text. The shell's own link object
    # is used on an empty file: WScript.Shell turns letters outside the ANSI code page into similar ones
    # ("Kişi" becomes "Kisi" on a western Windows) and the shortcut then points nowhere.
    script = (
        "$ErrorActionPreference='Stop';[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false;"
        "$p=Join-Path $env:TR2_FOLDER $env:TR2_NAME;[IO.File]::WriteAllBytes($p,(New-Object byte[] 0));"
        "$s=(New-Object -ComObject Shell.Application).NameSpace($env:TR2_FOLDER).ParseName($env:TR2_NAME).GetLink;"
        "$s.Path=$env:TR2_TARGET;$s.Arguments=$env:TR2_ARGS;"
        "$s.WorkingDirectory=$env:TR2_DIR;$s.Description='Berkut Token Report';"
        "if(Test-Path -LiteralPath $env:TR2_ICON){$s.SetIconLocation($env:TR2_ICON,0)};$s.Save($p)"
    )
    env = powershell_env(
        {
            "TR2_NAME": name,
            "TR2_FOLDER": str(root),
            "TR2_TARGET": str(windowless_python(python)),
            "TR2_ARGS": f"-m berkut_token_report --home {quote_arg(workdir)} {target_args}",
            "TR2_DIR": str(workdir),
            "TR2_ICON": str(python.parent.parent / "Lib" / "site-packages" / "berkut_token_report" / "logo.ico"),
        }
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, encoding="utf-8",
        errors="replace", check=False, env=env,
    )  # fmt: skip
    if done.returncode != 0:
        print(tr("The shortcut could not be created: {0}", done.stderr.strip()), file=sys.stderr)
        return False
    where = tr("Desktop") if folder == "Desktop" else tr("Startup folder")
    print(tr("{0} shortcut: {1}", where, name))
    return True


def _folder(name: str) -> Path | None:
    # UTF-8: in the console's code page "C:/Users/Örnek" came back as another name, and install stopped.
    script = f"[Console]::OutputEncoding=New-Object Text.UTF8Encoding $false;[Environment]::GetFolderPath('{name}')"
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, env=powershell_env({}),
    )  # fmt: skip
    found = done.stdout.lstrip("\ufeff").strip()
    return Path(found) if done.returncode == 0 and found else None


def _task_snapshot(names: tuple[str, ...] = (TASK_COLLECT, TASK_SHADOW, TASK_TRAY)) -> dict[str, str]:
    """Read root tasks in one call. A failed query must never mean 'no tasks'."""
    script = r"""
    $ErrorActionPreference='Stop'
    [Console]::OutputEncoding=New-Object Text.UTF8Encoding $false
    $service=New-Object -ComObject Schedule.Service
    $service.Connect()
    $result=@{}
    foreach($t in $service.GetFolder('\').GetTasks(1)){
        if($t.Name -in ($env:TR2_NAMES -split ',')){ $result[$t.Name]=$t.Xml }
    }
    ConvertTo-Json -InputObject $result -Compress
    """
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        encoding="utf-8",
        check=True,
        env=powershell_env({"TR2_NAMES": ",".join(names)}),
    )
    data = json.loads(done.stdout)
    if not isinstance(data, dict) or not all(isinstance(v, str) and "<Task" in v for v in data.values()):
        raise RuntimeError(tr("The task backup could not be read"))
    return {str(k): str(v) for k, v in data.items()}


def _links(tray: bool, shortcut: bool) -> list[Path]:
    links = []
    for enabled, folder, name in ((tray, "Startup", STARTUP_SHORTCUT), (shortcut, "Desktop", SHORTCUT)):
        if enabled:
            root = _folder(folder)
            if not root or not root.is_dir():
                raise RuntimeError(tr("{0} folder not found", folder))
            links.append(root / name)
    return links


def _snapshot(home: Path, tray: bool, shortcut: bool) -> Path:
    tasks = _task_snapshot()
    saved = home / f"install-backup-{time.time_ns()}"
    saved.mkdir()
    for name in (TASK_COLLECT, TASK_SHADOW, TASK_TRAY):
        if name in tasks:
            (saved / (name + ".xml")).write_bytes(tasks[name].encode("utf-16"))
    for link in _links(tray, shortcut):
        if link.exists():
            shutil.copy2(link, saved / link.name)
    (saved / "options.json").write_text(json.dumps([tray, shortcut]), encoding="utf-8")
    marker = home / "install.pending"
    tmp = saved / "marker"
    tmp.write_text(saved.name, encoding="ascii")
    tmp.replace(marker)
    return saved


def _recover(home: Path) -> None:
    marker = home / "install.pending"
    if not marker.exists():
        return
    name = marker.read_text(encoding="ascii")
    if not re.fullmatch(r"install-backup-[0-9]+", name):
        raise RuntimeError(tr("Invalid install backup"))
    saved = home / name
    tray, shortcut = json.loads((saved / "options.json").read_text(encoding="utf-8"))
    current = _task_snapshot()
    errors = []
    for task in (TASK_COLLECT, TASK_SHADOW, *([TASK_TRAY] if tray else [])):
        xml = saved / (task + ".xml")
        try:
            if task == TASK_TRAY and task in current:
                _schtasks("/End", "/TN", task)
            if xml.exists():
                if not _register(task, xml.read_text(encoding="utf-16")):
                    errors.append(task)
            elif task in current and _schtasks("/Delete", "/TN", task, "/F").returncode:
                errors.append(task)
        except OSError as exc:
            errors.append(f"{task}: {exc}")
    for link in _links(tray, shortcut):
        try:
            if link.exists() and link.stat().st_size and not belongs_to(link, home):
                continue  # not written by that install: it is as it was, or another program's
            if (saved / link.name).exists():
                shutil.copy2(saved / link.name, link)
            else:
                link.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"{link.name}: {exc}")
    if tray and (saved / (TASK_TRAY + ".xml")).exists() and _schtasks("/Run", "/TN", TASK_TRAY).returncode:
        errors.append(tr("the tray could not be restarted"))
    if errors:
        raise RuntimeError(tr("Incomplete rollback ({0}): {1}", saved, errors))
    marker.unlink()
    print(tr("The previous task and shortcuts were restored."))


def unfinished_install(paths: Paths) -> bool:
    """An `install` was cut off while it switched the tasks, and none is running now."""
    if not (paths.home / "install.pending").exists():
        return False
    from berkut_token_report import collector

    try:
        with collector.single_instance(paths.home / "install.lock"):
            return (paths.home / "install.pending").exists()
    except collector.Busy:
        return False


def install(paths: Paths, *, tray: bool, shortcut: bool) -> int:
    if sys.platform == "darwin":
        from berkut_token_report import launchd

        return launchd.install(paths, tray=tray)
    if sys.platform != "win32":
        print(
            tr("There is no automatic install for this platform; run `berkut-token-report collect` every 5 minutes."),
            file=sys.stderr,
        )
        return 1
    try:
        paths.home.mkdir(parents=True, exist_ok=True)
        base_python = Path(getattr(sys, "_base_executable", sys.executable)).parent
        shared = foreign_write_access(acl_targets(paths.home, base_python))
        if shared:
            raise RuntimeError(
                tr("Other accounts can write to the code the scheduled tasks would run; nothing was installed:\n  ")
                + "\n  ".join(shared)
                + "\n"
                + acl_advice(shared, paths.home, base_python)
            )
        from berkut_token_report import collector, legacy

        with collector.single_instance(paths.home / "install.lock"):
            with collector.single_instance(paths.lock, wait_seconds=60), legacy.hold(paths) as old:
                cut_off = (paths.home / "install.pending").exists()
                _recover(paths.home)
                _links(tray, shortcut)  # a missing folder is found before the runtime is built
                python = deploy_runtime(paths)
                try:
                    moved = legacy.copy(old, paths, cut_off=cut_off)
                    _snapshot(paths.home, tray, shortcut)
                    if _activate(paths, python, tray, shortcut, old):
                        raise RuntimeError(tr("Installing the task or the shortcut failed"))
                    (python.parent.parent / "READY").write_text(time.strftime("%Y-%m-%d %H:%M:%S\n"), encoding="utf-8")
                    (paths.home / "install.pending").unlink()
                except BaseException:
                    _recover(paths.home)
                    # Only after a complete way back: nothing uses the new runtime any more.
                    shutil.rmtree(python.parent.parent, ignore_errors=True)
                    raise
                if old and moved:
                    legacy.finish(old, paths)  # before the tray starts: the old icon has to close
            print(tr("Runtime: {0}", python.parent.parent))
            refresh_files(paths, python)
            # Only now: a tray that cannot open must not roll back a working collector.
            tray_failure = _start_tray(paths, python) if tray else None
            code = full_scan(paths, python)
            if tray_failure:  # last, so the scan's output does not push it out of sight
                print(
                    tr(
                        "THE TRAY DID NOT START: {0}\nThe collector and the dashboard are installed and not affected.",
                        tray_failure,
                    ),
                    file=sys.stderr,
                )
                code = code or collector.EXIT_PARTIAL
            remove_old_runtimes(paths, python)  # last: a tray of the version before has closed by now
            return code
    except (RuntimeError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


def _full_scan_note(code: int) -> str:
    from berkut_token_report import collector

    if code == collector.EXIT_PARTIAL:
        return tr("The install is complete. The full scan left something out; the reason is above and in `doctor`.")
    return tr("The install is complete, but the full scan failed. Run collect --full again.")


def _running(runtime: Path) -> bool:
    """Whether a program still runs from this runtime. Windows refuses to open such a file for writing (it
    would let the folder be renamed); elsewhere a running program survives the removal of its files."""
    if sys.platform != "win32":
        return False
    for exe in (runtime / "Scripts").glob("*.exe"):
        try:
            exe.open("r+b").close()
        except OSError:
            return True
    return False


def _in_use_text(paths: Paths) -> str:
    """What starts the program by itself or on a click, as text that names the runtime it uses."""
    if sys.platform == "darwin":
        from berkut_token_report import launchd

        return launchd.plist_path().read_text(encoding="utf-8")
    texts = list(_task_snapshot().values())
    launcher = paths.home / LAUNCHER
    if launcher.exists():
        texts.append(launcher.read_text(encoding="utf-8"))
    texts += [text for _link, text in _link_texts()]
    return "\n".join(texts)


def _link_text(link: Path) -> str:
    """The bytes of a shortcut as text: the target is in one or both of these encodings, the arguments in UTF-16."""
    data = link.read_bytes()
    return "\n".join(
        (data.decode("latin-1"), data.decode("utf-16-le", "ignore"), data[1:].decode("utf-16-le", "ignore"))
    )


def _link_texts() -> list[tuple[Path, str]]:
    """The shortcuts that exist, each with its text."""
    found = []
    for folder, name in (("Startup", STARTUP_SHORTCUT), ("Desktop", SHORTCUT)):
        root = _folder(folder)
        if root is None:  # a shortcut that cannot be read may still use an old copy
            raise RuntimeError(tr("{0} folder not found", folder))
        if (root / name).exists():
            found.append((root / name, _link_text(root / name)))
    return found


def same_folder(one: Path, other: Path) -> bool:
    return os.path.normcase(os.path.realpath(one)) == os.path.normcase(os.path.realpath(other))


def _link_homes(text: str) -> list[Path]:
    """The data folders that a shortcut of this family names. Only its arguments are read: they are kept in UTF-16,
    while Windows replaces letters in the ANSI copy of the target by similar ones."""
    return [Path(home) for home in dict.fromkeys(re.findall(r'--home "([^\x00-\x1f"]+)"', text))]


def belongs_to(link: Path, *homes: Path | None) -> bool:
    """Every folder the shortcut names is one of `homes`. Another program of this family uses the same shortcut
    names; a shortcut that names no folder, or also another one, is not ours to change."""
    named = _link_homes(_link_text(link))
    return bool(named) and all(any(home and same_folder(one, home) for home in homes) for one in named)


def _free(link: Path, *homes: Path | None) -> bool:
    """Whether `install` may write this shortcut: there is none, it is ours, or the folder it names was deleted.
    A drive that is not connected does not count as deleted."""
    if not link.exists() or not link.stat().st_size or belongs_to(link, *homes):  # empty: cut off while written
        return True
    named = _link_homes(_link_text(link))
    others = [home for home in named if not any(h and same_folder(home, h) for h in homes)]
    return bool(named) and all(home.parent.is_dir() and not home.exists() for home in others)


def _own_shortcut(
    arguments: str, python: Path, home: Path, old: Path | None, *, folder: str = "Desktop", name: str = SHORTCUT
) -> bool:
    root = _folder(folder)
    if root and not _free(root / name, home, old):
        print(tr("{0} belongs to another program and was left as it is", root / name))
        return True
    return _shortcut(arguments, python, home, folder=folder, name=name)


def remove_old_runtimes(paths: Paths, python: Path) -> None:
    """After an update: keep the new runtime, the one before it, and any that a task or a shortcut names or
    that is running. Called under the install lock, so no runtime is being built. Never stops an install."""
    current = python.parent.parent
    try:
        used = _in_use_text(paths)
        runtimes = sorted(p for p in paths.home.glob("runtime-*") if re.fullmatch(r"runtime-\d{8}-\d{6}", p.name))
        done = [p for p in runtimes if p != current and (p / "READY").exists()]
        old = [p for p in runtimes if p != current and p not in done[-1:] and p.name not in used and not _running(p)]
        saved = [p for p in paths.home.glob("install-backup-*") if re.fullmatch(r"install-backup-\d+", p.name)]
        old += sorted(saved, key=lambda p: int(p.name.rpartition("-")[2]))[:-1]
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(tr("WARNING: old program copies could not be removed: {0}", exc), file=sys.stderr)
        return
    removed = 0
    for folder in old:
        if folder.is_symlink() or folder.is_junction():
            continue
        try:
            (folder / "READY").unlink(missing_ok=True)  # first: a half-removed copy must not pass for a whole one
            shutil.rmtree(folder)
        except OSError as exc:  # the others still go; the next update tries this one again
            print(tr("WARNING: old program copies could not be removed: {0}", exc), file=sys.stderr)
        else:
            removed += folder.name.startswith("runtime-")
    if removed:
        print(tr("Old program [copy|copies] removed: {0}", removed))


def refresh_files(paths: Paths, python: Path) -> None:
    """What an install brings up to date beside the tasks. They are active already, so nothing here stops it."""
    try:
        for line in remember_tool_dirs(paths):
            print(line)
    except (OSError, ValueError) as exc:  # the tasks are active; a broken settings file is theirs to report
        print(tr("WARNING: the record folders could not be written to the settings: {0}", exc), file=sys.stderr)
    launcher = LAUNCHER if sys.platform == "win32" else LAUNCHER_POSIX
    try:
        if sys.platform == "win32":
            write_launcher(paths, python)
        else:
            from berkut_token_report import launchd

            launchd.write_launcher(paths, python)
    except OSError as exc:  # the tasks are active; only the commands shown on the page are longer
        print(tr("WARNING: {0} could not be written: {1}", launcher, exc), file=sys.stderr)
    from berkut_token_report import quotas

    try:
        synced = quotas.sync_status_script(paths)
    except (OSError, ValueError) as exc:
        # The tasks are already active; a stale wrapper is reported by `doctor` too.
        print(
            tr("WARNING: the Claude quota script could not be updated: {0}: {1}", type(exc).__name__, exc),
            file=sys.stderr,
        )
    else:
        if synced:
            print(synced)


def full_scan(paths: Paths, python: Path) -> int:
    """Read everything again with the new version, if there is an archive and tracking is not paused."""
    if not paths.db.exists() or paths.pause_flag.exists():
        return 0
    result = subprocess.run(
        [
            str(runtime_python(python.parent.parent)),
            "-m",
            "berkut_token_report",
            "--home",
            str(paths.home),
            "collect",
            "--full",
        ],
        cwd=paths.home,
        check=False,
    )
    if result.returncode:
        print(_full_scan_note(result.returncode), file=sys.stderr)
    return result.returncode


def _activate(paths: Paths, python: Path, tray: bool, shortcut: bool, old: Path | None = None) -> int:
    common = {"python": python, "workdir": paths.home, "home": paths.home}
    collect_text = tr("Berkut Token Report: adds local usage records to the archive every 5 minutes.")
    ok = _register(
        TASK_COLLECT,
        task_xml(
            "collect --scheduled",
            logon=True,
            every_minutes=TASK_MINUTES,
            daily_at=None,
            limit="PT15M",
            description=collect_text,
            **common,
        ),
    )
    if not ok:
        # Some systems refuse a logon trigger without elevation; the 5-minute trigger alone is enough.
        ok = _register(
            TASK_COLLECT,
            task_xml("collect --scheduled", logon=False, every_minutes=TASK_MINUTES, daily_at=None, limit="PT15M", description=collect_text,
                     **common),
        )  # fmt: skip
    if not ok:
        return 1
    ok = _register(
        TASK_SHADOW,
        task_xml("shadow", logon=False, every_minutes=None, daily_at="13:30", limit="PT1H",
                 description=tr("Berkut Token Report: daily backup, and comparison of the incremental archive with a full scan."), **common),
    ) and ok  # fmt: skip
    if not ok:
        return 1
    if tray:
        if _register(
            TASK_TRAY,
            task_xml("tray", logon=True, every_minutes=None, daily_at=None, limit="PT0S",
                     description=tr("Berkut Token Report system tray."), **common),
        ):  # fmt: skip
            startup = _folder("Startup")
            link = startup / STARTUP_SHORTCUT if startup else None
            if link and link.exists() and belongs_to(link, paths.home, old):
                link.unlink()  # left by an earlier fallback; the task starts it now
        else:
            if TASK_TRAY in _task_snapshot():
                return 1
            # A logon trigger can be refused by policy. The Startup folder starts the icon at sign-in instead.
            ok = _own_shortcut("tray", python, paths.home, old, folder="Startup", name=STARTUP_SHORTCUT) and ok
    if shortcut:
        ok = _own_shortcut("open", python, paths.home, old) and ok
    return 0 if ok else 1


def tray_problem(python: Path, home: Path) -> str | None:
    """Why the tray cannot load in that runtime, or None. Asked of the runtime itself: Windows may refuse
    a file there that loads from the source tree."""
    try:
        done = subprocess.run(
            [str(python.with_name("python.exe")), "-m", "berkut_token_report", "--home", str(home), "tray", "--check"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=60, cwd=home,
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired) as exc:
        return tr("the tray check could not be run: {0}", exc)
    if done.returncode == 0:
        return None
    return done.stderr.strip() or tr("the tray check ended with code {0}", done.returncode)


def installed_tray_problem(paths: Paths, state: str) -> str | None:
    """For `doctor`: the same explanation, whenever no icon is open. The task's last result is not enough:
    `install` never starts a tray that Windows blocks, so its task has no failed run to show."""
    runtime = runtime_dir(paths)
    if not runtime:
        return None
    if state == NOT_INSTALLED:
        startup = _folder("Startup")
        if not startup or not (startup / STARTUP_SHORTCUT).exists():
            return None  # the tray was never asked for
    elif re.search(r"\b(Running|Disabled)\b", state):
        return None
    return tray_problem(runtime / "Scripts" / "pythonw.exe", paths.home)


TRAY_START_SECONDS = 8  # a tray that cannot load its packages is gone well within this


def _start_tray(paths: Paths, python: Path) -> str | None:
    """Open the icon and see that it stays open. Returns why it is not open, or None."""
    _schtasks("/End", "/TN", TASK_TRAY)  # an icon from the previous version
    problem = tray_problem(python, paths.home)
    if problem:
        return problem
    if task_states()[TASK_TRAY] == NOT_INSTALLED:
        print(tr("The tray icon will open at the next logon."))  # the Startup shortcut opens it
        return None
    time.sleep(2)
    started = _schtasks("/Run", "/TN", TASK_TRAY)
    if started.returncode:
        return tr("the task could not be started: {0}", started.stderr.strip())
    time.sleep(TRAY_START_SECONDS)
    state = task_states()[TASK_TRAY]
    if re.search(r"\bRunning\b", state):
        print(tr("{0}: started, the icon is on", TASK_TRAY))
    elif "0x00000003" in state:  # collector.EXIT_BUSY
        print(tr("{0}: another tray icon is already open", TASK_TRAY))
    else:
        return tr("started, but not seen running ({0}). Details: {1}", state, paths.logs / "collector.log")
    return None


def uninstall() -> int:
    if sys.platform == "darwin":
        from berkut_token_report import launchd

        return launchd.uninstall()
    if sys.platform != "win32":
        return 1
    for name in (TASK_COLLECT, TASK_SHADOW, TASK_TRAY):
        if _schtasks("/Query", "/TN", name).returncode != 0:
            continue
        _schtasks("/End", "/TN", name)  # stops a running tray icon or collector first
        done = _schtasks("/Delete", "/TN", name, "/F")
        print(
            f"{name}: {tr('removed') if done.returncode == 0 else tr('could not be removed: ') + done.stderr.strip()}"
        )
    for folder, name in (("Desktop", SHORTCUT), ("Startup", STARTUP_SHORTCUT)):
        base = _folder(folder)
        link = base / name if base else None
        if link and link.exists() and belongs_to(link, data_home()):
            link.unlink()
            print(tr("{0}: removed", name))
    print(tr("The archive, the dashboard and the runtime ({0}\\runtime-*) were left in place.", data_home()))
    from berkut_token_report import quotas

    notice = quotas.uninstall_notice(Paths.at(data_home()))
    if notice:
        print(notice)
    return 0


NOT_INSTALLED = mark("not installed")


def task_states() -> dict[str, str]:
    """Status of each task, for diagnostics. Read as JSON from the ScheduledTasks module, so the text
    does not depend on the Windows display language (schtasks prints translated, OEM-encoded labels)."""
    if sys.platform != "win32":
        return {}
    script = (
        "$r=@{};foreach($n in $env:TR2_TASKS.Split(',')){$t=Get-ScheduledTask -TaskName $n -ErrorAction SilentlyContinue;"
        "if(-not $t){$r[$n]=$null;continue};$i=$t|Get-ScheduledTaskInfo;"
        "$r[$n]=@{state=[string]$t.State;last=$(if($i.LastRunTime -and $i.LastRunTime.Year -gt 2000){$i.LastRunTime.ToString('s')}else{''});"
        "result=$i.LastTaskResult;next=$(if($i.NextRunTime){$i.NextRunTime.ToString('s')}else{''})}};"
        "$r|ConvertTo-Json -Compress"
    )
    names = (TASK_COLLECT, TASK_SHADOW, TASK_TRAY)
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True, check=False,
        env=powershell_env({"TR2_TASKS": ",".join(names)}),
    )  # fmt: skip
    if done.returncode != 0:
        return {name: tr("could not be read: {0}", (done.stderr or done.stdout).strip()[:200]) for name in names}
    return format_task_states(done.stdout, names)


# LastTaskResult values that are not a failure: ready, running, never run yet, queued.
# Task Scheduler states that are not failures, plus the collector's own busy (3) and paused (4) exits.
TASK_RESULTS_OK = {0, 3, 4, 0x41300, 0x41301, 0x41303, 0x41325}


def task_failure(state: str) -> str | None:
    """The problem in one line of task_states(), or None: a task that could not be read, or whose last
    run ended with an error code (the collector exits non-zero for a partial or failed run)."""
    if state.startswith(tr("could not be read: {0}", "")):
        return state
    match = re.search(r"\b0x([0-9A-F]{8})", state)
    if match and int(match.group(1), 16) not in TASK_RESULTS_OK:
        return tr("the last run ended with an error code (0x{0})", match.group(1))
    return None


def format_task_states(text: str, names: tuple[str, ...]) -> dict[str, str]:
    try:
        data = json.loads(text) if text.strip() else {}
    except ValueError:
        return {name: tr("could not be read: {0}", text.strip()[:200]) for name in names}
    states = {}
    for name in names:
        info = data.get(name) if isinstance(data, dict) else None
        if not isinstance(info, dict):
            states[name] = NOT_INSTALLED
            continue
        result = info.get("result")
        result_text = (
            "-" if result is None else (tr("0 (success)") if result == 0 else f"0x{int(result) & 0xFFFFFFFF:08X}")
        )
        states[name] = tr(
            "state {0}; last run {1}; last result {2}; next {3}",
            info.get("state") or "-",
            info.get("last") or "-",
            result_text,
            info.get("next") or "-",
        )
    return states
