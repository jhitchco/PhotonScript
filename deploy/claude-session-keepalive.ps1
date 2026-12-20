# PS-318: keep the scope Claude session ("scope pc - image the sky") alive.
#
# Run every 5 minutes in jeremy's interactive session by the "PhotonScript
# Claude Keepalive" task (deploy\install-claude-keepalive.ps1). Each run:
#
#   1. Looks for a claude.exe whose command line has --remote-control and the
#      session name. Found = up.
#   2. Not found: opens a PowerShell window in -ClaudeDir running
#        claude --continue --remote-control "scope pc - image the sky"
#      (no --continue when that folder has no conversation yet), the same
#      launch as reboot-recovery.ps1. At most -MaxLaunchesPerHour launches
#      in any hour; past that it only reports, so a claude that dies at once
#      cannot open a window every 5 minutes.
#   3. Down longer than -AlertAfterMin (15 min): one Pushover alert through
#      `photonscript notify`, then none until it has been up again.
#   4. Writes <data_dir>\claude_session\status.json, which GET
#      /api/claude-session serves to the desktop (`photonscript scope
#      claude-status`).
#
# A file <data_dir>\claude_session\HOLD pauses steps 2 and 3 (status is still
# written): create it before closing the session on purpose.
#
# Claude's own sign-in on this PC is used; nothing here reads or passes a
# token or a password.
#
# By hand:
#   powershell -ExecutionPolicy Bypass -File C:\astro\PhotonScript\deploy\claude-session-keepalive.ps1 -DryRun
#
# Log: <data_dir>\logs\claude-session.log. Exit 0 always (a scheduled task
# that fails every 5 minutes helps nobody); the status file says what happened.

param(
    [switch]$DryRun,
    [string]$Repo = "C:\astro\PhotonScript",
    [string]$Exe = "C:\astro\venv\Scripts\photonscript.exe",
    [string]$ClaudeSessionName = "scope pc - image the sky",
    # Empty = -Repo
    [string]$ClaudeDir = "",
    # Empty = claude on PATH, else %USERPROFILE%\.local\bin\claude.exe
    [string]$ClaudeExe = "",
    [int]$MaxLaunchesPerHour = 3,
    [int]$AlertAfterMin = 15
)

$ErrorActionPreference = "Stop"

# ---------------------------------------------------------------- paths, log
$dataDir = Join-Path $env:USERPROFILE ".photonscript"
$envFile = Join-Path $Repo ".env"
if (Test-Path $envFile) {
    $m = Select-String -Path $envFile -Pattern '^\s*PS_DATA_DIR\s*=\s*(.+?)\s*$' | Select-Object -First 1
    if ($m) { $dataDir = $m.Matches[0].Groups[1].Value.Trim('"', "'") }
}
$logDir = Join-Path $dataDir "logs"
$stDir = Join-Path $dataDir "claude_session"
New-Item -ItemType Directory -Force -Path $logDir, $stDir | Out-Null
$log = Join-Path $logDir "claude-session.log"
if ((Test-Path $log) -and ((Get-Item $log).Length -gt 1MB)) {
    Move-Item -Force $log "$log.1"
}
$stFile = Join-Path $stDir "status.json"
$holdFile = Join-Path $stDir "HOLD"

function Write-Log([string]$msg) {
    $line = "{0} {1}{2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $(if ($DryRun) { "[dry run] " } else { "" }), $msg
    Write-Host $line
    Add-Content -Path $log -Value $line
}

function Get-Utc { (Get-Date).ToUniversalTime() }
function Format-Utc($d) { if ($null -eq $d) { $null } else { $d.ToString("yyyy-MM-ddTHH:mm:ssZ") } }
function Parse-Utc($s) {
    if (-not $s) { return $null }
    try { return [datetime]::Parse($s, [Globalization.CultureInfo]::InvariantCulture, [Globalization.DateTimeStyles]::AdjustToUniversal -bor [Globalization.DateTimeStyles]::AssumeUniversal) }
    catch { return $null }
}

# ---------------------------------------------------------------- previous state
$prev = $null
try { $prev = Get-Content -Raw -Path $stFile -ErrorAction Stop | ConvertFrom-Json } catch { $prev = $null }
$now = Get-Utc
$launches = @()
if ($prev -and $prev.launches) {
    $launches = @($prev.launches | Where-Object { $t = Parse-Utc $_; $t -and ($now - $t).TotalMinutes -lt 60 })
}
$downSince = if ($prev) { Parse-Utc $prev.down_since } else { $null }
$alerted = [bool]($prev -and $prev.alerted)
$lastUp = if ($prev) { Parse-Utc $prev.last_seen_up } else { $null }

# ---------------------------------------------------------------- 1. is it up?
$procs = @()
try {
    $procs = @(Get-CimInstance Win32_Process -Filter "Name='claude.exe'" -ErrorAction Stop |
        Where-Object { $_.CommandLine -and $_.CommandLine -match '--remote-control' -and $_.CommandLine.Contains($ClaudeSessionName) })
} catch {
    Write-Log "process query failed: $($_.Exception.Message)"
}
$up = $procs.Count -gt 0
$hold = Test-Path $holdFile
$action = "none"
$note = ""

if ($up) {
    $lastUp = $now
    if ($downSince) { Write-Log ("up again (pid {0}) after {1:N0} min down" -f $procs[0].ProcessId, ($now - $downSince).TotalMinutes) }
    $downSince = $null
    $alerted = $false
} else {
    if (-not $downSince) { $downSince = $now }
    if ($hold) {
        $action = "hold"
        $note = "HOLD file present: not relaunching"
    } elseif ($launches.Count -ge $MaxLaunchesPerHour) {
        $action = "throttled"
        $note = "$($launches.Count) launches in the last hour: waiting"
        Write-Log "down; $note"
    } else {
        # ------------------------------------------------------------ 2. launch
        if (-not $ClaudeDir) { $ClaudeDir = $Repo }
        if (-not $ClaudeExe) {
            $cmd = Get-Command claude -ErrorAction SilentlyContinue | Select-Object -First 1
            if ($cmd) { $ClaudeExe = $cmd.Source }
            else { $ClaudeExe = Join-Path $env:USERPROFILE ".local\bin\claude.exe" }
        }
        if (-not (Test-Path $ClaudeExe)) {
            $action = "error"
            $note = "claude not found at $ClaudeExe"
            Write-Log $note
        } elseif (-not (Test-Path $ClaudeDir)) {
            $action = "error"
            $note = "folder $ClaudeDir not found"
            Write-Log $note
        } else {
            $projKey = ($ClaudeDir.TrimEnd('\') -replace '[:\\/.]', '-')
            $projDir = Join-Path $env:USERPROFILE (".claude\projects\" + $projKey)
            $hasConv = @(Get-ChildItem -Path $projDir -Filter *.jsonl -ErrorAction SilentlyContinue).Count -gt 0
            $mode = if ($hasConv) { "--continue " } else { "" }
            $name = $ClaudeSessionName.Replace("'", "''")
            $exeQ = $ClaudeExe.Replace("'", "''")
            $dirQ = $ClaudeDir.Replace("'", "''")
            $inner = "Set-Location -LiteralPath '$dirQ'; & '$exeQ' $mode--remote-control '$name'"
            $psExe0 = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
            if ($DryRun) {
                Write-Log "down; would open a window: $inner"
                $action = "would_launch"
            } else {
                Start-Process -FilePath $psExe0 -ArgumentList @("-NoExit", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", $inner) -WorkingDirectory $ClaudeDir | Out-Null
                $launches += (Format-Utc $now)
                $action = "launched"
                Write-Log ("down; started '{0}' in {1} ({2})" -f $ClaudeSessionName, $ClaudeDir, $(if ($hasConv) { 'continuing its last conversation' } else { 'new conversation' }))
            }
        }
    }
    # ---------------------------------------------------------------- 3. alert
    $downMin = ($now - $downSince).TotalMinutes
    if (-not $hold -and -not $alerted -and $downMin -ge $AlertAfterMin) {
        $msg = ("The scope Claude session '{0}' has been down {1:N0} min ({2} relaunch(es) in the last hour). Desktop: photonscript scope claude-status." -f $ClaudeSessionName, $downMin, $launches.Count)
        if ($DryRun) {
            Write-Log "would alert: $msg"
        } elseif (Test-Path $Exe) {
            # One attempt per outage, whatever notify answers: a failing
            # Pushover must not turn into a retry every 5 minutes.
            $ErrorActionPreference = "Continue"
            $out = (& $Exe notify $msg --title "Scope Claude session down" --priority 0 2>&1 | Out-String).Trim()
            $rc = $LASTEXITCODE
            $ErrorActionPreference = "Stop"
            $alerted = $true
            Write-Log ("alert sent (notify exit {0}): {1}{2}" -f $rc, $msg, $(if ($rc -ne 0 -and $out) { " | $out" } else { "" }))
        } else {
            Write-Log "alert skipped: $Exe not found"
        }
    }
}

# ---------------------------------------------------------------- 4. status file
$status = [ordered]@{
    checked_at   = Format-Utc $now
    up           = $up
    pids         = @($procs | ForEach-Object { $_.ProcessId })
    session_name = $ClaudeSessionName
    last_seen_up = Format-Utc $lastUp
    down_since   = Format-Utc $downSince
    action       = $action
    note         = $note
    hold         = $hold
    launches     = @($launches)
    alerted      = $alerted
    max_launches_per_hour = $MaxLaunchesPerHour
    interval_min = 5
}
if (-not $DryRun) {
    ($status | ConvertTo-Json -Depth 4) | Set-Content -Path $stFile -Encoding UTF8
} else {
    Write-Log ("status: " + ($status | ConvertTo-Json -Depth 4 -Compress))
}
exit 0
