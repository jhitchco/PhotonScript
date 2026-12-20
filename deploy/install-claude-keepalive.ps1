# PS-318: register (or remove) the "PhotonScript Claude Keepalive" task on
# the SCOPE PC. It runs deploy\claude-session-keepalive.ps1 at jeremy's logon
# and every 5 minutes after, in his interactive session (so a relaunched
# claude window opens on his desktop, never in session 0). The script
# relaunches the scope Claude session ("scope pc - image the sky") when no
# claude --remote-control process with that name runs, at most 3 times an
# hour, and alerts once after 15 min down.
#
# Run on the scope PC (normal or elevated PowerShell; a task for your own
# account needs no elevation), or from the desktop through the admin API:
#   photonscript scope task install install-claude-keepalive.ps1 --yes -- -DryRun
#   powershell -ExecutionPolicy Bypass -File C:\astro\PhotonScript\deploy\install-claude-keepalive.ps1 -DryRun
#   powershell -ExecutionPolicy Bypass -File C:\astro\PhotonScript\deploy\install-claude-keepalive.ps1
#   ... -Uninstall    remove the task
#
# No credentials: nothing here asks for, reads or stores a password or token.

param(
    [string]$User = "jeremy",
    [string]$Repo = "C:\astro\PhotonScript",
    [string]$TaskName = "PhotonScript Claude Keepalive",
    [int]$EveryMin = 5,
    [switch]$DryRun,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        if ($DryRun) { Write-Host "would remove '$TaskName'"; exit 0 }
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    } else {
        Write-Host "No scheduled task named '$TaskName'."
    }
    exit 0
}

$script = Join-Path $Repo "deploy\claude-session-keepalive.ps1"
if (-not (Test-Path $script)) {
    Write-Host "Script not found: $script" -ForegroundColor Red
    exit 1
}

$account = "$env:COMPUTERNAME\$User"
$psExe = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
$action = New-ScheduledTaskAction -Execute $psExe `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`" -Repo `"$Repo`"" `
    -WorkingDirectory $Repo
$every = New-TimeSpan -Minutes $EveryMin
# At logon (2 min in, after reboot-recovery's own launch at 1 min), and a
# daily trigger that repeats every -EveryMin minutes for a day, so the check
# runs around the clock without a new logon.
$tLogon = New-ScheduledTaskTrigger -AtLogOn -User $account
$tLogon.Delay = "PT2M"
$tRepeat = New-ScheduledTaskTrigger -Daily -At (Get-Date).Date.AddMinutes(1)
$tmp = New-ScheduledTaskTrigger -Once -At (Get-Date).Date -RepetitionInterval $every -RepetitionDuration (New-TimeSpan -Days 1)
$tRepeat.Repetition = $tmp.Repetition
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 2) `
    -MultipleInstances IgnoreNew `
    -StartWhenAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$desc = "Every $EveryMin min: relaunch the scope Claude session ('scope pc - image the sky') when it is not running (deploy\claude-session-keepalive.ps1). Installed by deploy\install-claude-keepalive.ps1 (PS-318)."

if ($DryRun) {
    Write-Host ("would register '{0}': at logon of {1} + 2 min and every {2} min, Interactive, runs {3} {4}" -f $TaskName, $account, $EveryMin, $action.Execute, $action.Arguments)
    exit 0
}
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger @($tLogon, $tRepeat) `
    -Settings $settings -Principal $principal -Description $desc -Force | Out-Null
Write-Host "Registered scheduled task '$TaskName' (runs as $account, Interactive, every $EveryMin min)." -ForegroundColor Green
Write-Host ""
Write-Host "Test by hand: powershell -ExecutionPolicy Bypass -File $script -DryRun"
Write-Host "Status:       GET /api/claude-session (desktop: photonscript scope claude-status)"
Write-Host "Pause:        create <data_dir>\claude_session\HOLD"
Write-Host "Log:          <data_dir>\logs\claude-session.log"
