# Berkut Token Report: Claude Code statusLine wrapper. `berkut-token-report install` keeps this copy current.
# Saves only numeric quota fields, then forwards the original status line input in memory.
# Pure ASCII on purpose: non-ASCII bytes in a .ps1 break parsing on Windows.
# Claude Code sends UTF-8 JSON even when the process starts with a legacy console code page.
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$raw = [Console]::In.ReadToEnd()
$file = Join-Path $PSScriptRoot 'claude-quota.json'
$tmp = "$file.$PID.tmp"
try {
    $limits = ($raw | ConvertFrom-Json -ErrorAction Stop).rate_limits
    $sample = @{}
    foreach ($name in 'five_hour','seven_day') {
        # One malformed window must not cost the other one, and a bad reset time must not cost
        # the percentage. Only real JSON numbers count: PowerShell would turn true into 1.
        $win = $limits.$name
        if ($null -eq $win -or $null -eq $win.used_percentage) { continue }
        $used = $win.used_percentage
        if ($used -isnot [ValueType] -or $used -is [bool]) {
            [Console]::Error.WriteLine("Berkut Token Report: Claude's $name quota is not a number.")
            continue
        }
        $entry = @{used_percentage=[double]$used}
        $reset = $win.resets_at
        if ($null -ne $reset -and $reset -is [ValueType] -and $reset -isnot [bool]) {
            try { $entry.resets_at = [long]$reset } catch { }  # unusable reset time: kept unknown
        }
        $sample[$name] = $entry
    }
    if ($sample.Count) {
        $sample.ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000.0
        [IO.File]::WriteAllText($tmp, ($sample | ConvertTo-Json -Compress))
        # The collector may be reading the file at this moment: retry the replace briefly.
        for ($i = 0; $i -lt 5; $i++) {
            try { [IO.File]::Move($tmp, $file, $true); break }
            catch [IO.IOException] { if ($i -eq 4) { throw }; Start-Sleep -Milliseconds 50 }
        }
    }
} catch {
    [Console]::Error.WriteLine('Berkut Token Report: the Claude quota could not be saved.')
} finally {
    if (Test-Path -LiteralPath $tmp) { Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue }
}
[Console]::SetIn([IO.StringReader]::new($raw))
$next = Join-Path $HOME '.claude/statusline.ps1'
if (Test-Path -LiteralPath $next) { & $next }
