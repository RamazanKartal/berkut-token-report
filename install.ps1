# Installs or updates Berkut Token Report for the signed-in Windows user. No administrator rights are needed.
#
#   irm https://raw.githubusercontent.com/RamazanKartal/berkut-token-report/main/install.ps1 | iex
#
# What it does, in this order:
#   1. Looks for uv and Python 3.14. If one is missing, it asks before installing it with winget.
#   2. Downloads the source of one fixed release (the tag in -Archive below) from GitHub into a temporary
#      folder. Inside a clone it uses the clone.
#   3. Runs the program's own `install`: a private runtime in %USERPROFILE%\.berkut-token-report, scheduled tasks
#      for this user, a desktop shortcut and the tray icon.
#   4. Reads your records for the first time, deletes the temporary folder and opens the dashboard.
#
# Keep this file pure ASCII: Windows PowerShell 5.1 reads it in the ANSI code page.

param(
    [switch]$NoTray,   # leave out the tray icon
    [switch]$NoOpen,   # do not open the dashboard at the end
    [string]$Archive = 'https://github.com/RamazanKartal/berkut-token-report/archive/refs/tags/v1.0.0b3.zip'
)

function Install-BerkutTokenReport([bool]$Tray, [bool]$Open, [string]$Archive, [string]$Here) {
    $ErrorActionPreference = 'Stop'
    $ProgressPreference = 'SilentlyContinue'   # the progress bar makes downloads very slow in PowerShell 5.1
    if ($env:OS -ne 'Windows_NT') { throw 'This installer is for Windows 10/11.' }

    function Update-SearchPath {
        # A program installed a moment ago is in the stored PATH, not yet in this window's.
        $stored = 'Machine', 'User' | ForEach-Object { [Environment]::GetEnvironmentVariable('Path', $_) }
        $env:Path = (@($env:Path) + $stored | Where-Object { $_ }) -join ';'
    }
    function Test-Uv { [bool](Get-Command uv -CommandType Application -ErrorAction SilentlyContinue) }
    function Test-Python {
        # Only the exit code is used: a path with letters such as O-umlaut would be read back wrong. `cmd` hides
        # the message of a failed search, which PowerShell 5.1 would turn into an error.
        cmd /d /c 'uv python find --no-project --system 3.14 >nul 2>nul'
        $LASTEXITCODE -eq 0
    }
    function Install-Missing([string]$Name, [string]$Id, [string]$Page) {
        if (-not (Get-Command winget -ErrorAction SilentlyContinue)) {
            throw "$Name is missing and winget was not found. Install it from $Page, then run this again."
        }
        $answer = Read-Host "$Name is missing. Install it now with winget ($Id)? [Y/n]"
        if ($answer -and $answer -notmatch '^\s*y') { throw "$Name is needed. See $Page" }
        winget install --id $Id --exact --source winget | Out-Host
        Update-SearchPath
    }

    $env:UV_PYTHON_DOWNLOADS = 'never'   # uv must not fetch another, unsigned Python by itself
    Write-Host 'Berkut Token Report: checking uv and Python 3.14 ...'
    if (-not (Test-Uv)) { Update-SearchPath }
    if (-not (Test-Uv)) { Install-Missing 'uv' 'astral-sh.uv' 'https://docs.astral.sh/uv/getting-started/installation/' }
    if (-not (Test-Uv)) { throw 'uv was still not found. Close PowerShell, open it again and repeat the command.' }
    if (-not (Test-Python)) { Install-Missing 'Python 3.14' 'Python.Python.3.14' 'https://www.python.org/downloads/windows/' }
    if (-not (Test-Python)) { throw 'Python 3.14 was still not found. Close PowerShell, open it again and repeat the command.' }

    $temp = Join-Path ([IO.Path]::GetTempPath()) ('berkut-token-report-' + [Guid]::NewGuid().ToString('N').Substring(0, 8))
    $data = if ($env:BERKUT_TOKEN_REPORT_HOME) { $env:BERKUT_TOKEN_REPORT_HOME } else { Join-Path $env:USERPROFILE '.berkut-token-report' }
    $launcher = Join-Path $data 'berkut-token-report.cmd'
    $oldEnvironment = $env:UV_PROJECT_ENVIRONMENT
    New-Item -ItemType Directory $temp | Out-Null
    try {
        if ($Here -and (Test-Path -LiteralPath (Join-Path $Here 'uv.lock'))) {
            $source = $Here
        } else {
            Write-Host "Downloading $Archive ..."
            $zip = Join-Path $temp 'source.zip'
            Invoke-WebRequest -UseBasicParsing -Uri $Archive -OutFile $zip
            Expand-Archive -LiteralPath $zip -DestinationPath (Join-Path $temp 's')
            $source = Get-ChildItem -LiteralPath (Join-Path $temp 's') -Recurse -Filter uv.lock | Select-Object -First 1 |
                ForEach-Object { $_.DirectoryName }
            if (-not $source) { throw 'The download does not contain the program.' }
        }

        Write-Host 'Installing (about a minute) ...'
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $temp 'venv'   # used for this install only
        $started = Get-Date
        $arguments = @('run', '--project', $source, '--locked', '--no-dev', '--python', '3.14', 'python', '-m', 'berkut_token_report', 'install')
        if ($Tray) { $arguments += '--tray' }
        & uv @arguments | Out-Host
        $code = $LASTEXITCODE
        # `install` also ends with 1 when only the tray icon was refused. A finished runtime tells the two apart.
        $ready = Get-ChildItem -Path (Join-Path $data 'runtime-*\READY') -ErrorAction SilentlyContinue |
            Where-Object { $_.LastWriteTime -ge $started.AddSeconds(-2) }
        if (-not $ready) { throw "The install failed (code $code). The reason is in the lines above." }
    } finally {
        $env:UV_PROJECT_ENVIRONMENT = $oldEnvironment
        Remove-Item -LiteralPath $temp -Recurse -Force -ErrorAction SilentlyContinue
    }

    Write-Host 'Reading your records. The first time can take a few minutes ...'
    for ($try = 0; $try -lt 60; $try++) {
        & $launcher collect | Out-Null   # its "new records" would be 0: the task has often read them already
        if ($LASTEXITCODE -ne 3) { break }   # 3: the scheduled task is already reading them
        Start-Sleep -Seconds 10
    }
    if ($LASTEXITCODE -notin 0, 1, 4) { throw "The records could not be read (code $LASTEXITCODE). Run: & '$launcher' doctor" }

    Write-Host ''
    Write-Host 'Installed. Open the dashboard with the desktop shortcut "Berkut Token Report" or with:' -ForegroundColor Green
    Write-Host "  & '$launcher' open"
    Write-Host 'To update, run the same install command again. To remove the tasks and the shortcut:'
    Write-Host "  & '$launcher' uninstall"
    if ($Open) { & $launcher open | Out-Host }
}

try {
    Install-BerkutTokenReport -Tray (-not $NoTray) -Open (-not $NoOpen) -Archive $Archive -Here $PSScriptRoot
} catch {
    Write-Host "Not installed: $($_.Exception.Message)" -ForegroundColor Red
    if ($PSCommandPath) { exit 1 }   # run as a file; with `iex`, exit would close the user's window
}
