"""`install` must work when it is started from PowerShell 7. The Windows PowerShell 5.1 child that reads
folder ACLs inherited 7's PSModulePath, could not load Get-Acl, and the install was refused."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from berkut_token_report import scheduler


def test_powershell_child_does_not_inherit_the_module_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PSModulePath", r"C:\Program Files\PowerShell\Modules")
    monkeypatch.setenv("TR2_KEEP", "1")
    env = scheduler.powershell_env({"TR2_PATHS": "x"})
    assert not any(key.upper() == "PSMODULEPATH" for key in env)
    assert (env["TR2_KEEP"], env["TR2_PATHS"]) == ("1", "x")


@pytest.mark.skipif(sys.platform != "win32" or not shutil.which("pwsh"), reason="needs Windows and PowerShell 7")
def test_acl_check_works_when_started_from_powershell_7(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # The folder that breaks 5.1 is PowerShell 7's own $PSHOME\Modules (a Store install lives under WindowsApps,
    # so `which pwsh` only finds an alias); pwsh itself cleans the path for a child it starts, Python does not.
    pshome = subprocess.run(
        ["pwsh", "-NoProfile", "-Command", "$PSHOME"], capture_output=True, text=True, check=True
    ).stdout.strip()
    monkeypatch.setenv("PSModulePath", f"{pshome}\\Modules;C:\\WINDOWS\\system32\\WindowsPowerShell\\v1.0\\Modules")
    # Raises "klasor izinleri okunamadi" with the inherited path; returns the foreign writers otherwise.
    assert isinstance(scheduler.foreign_write_access([(tmp_path, scheduler.WRITE_MASK)]), list)
