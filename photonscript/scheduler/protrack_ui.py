"""ProTrack on / off through TheSky's own window (PS-312).

Why: TheSky's scripting has no ProTrack property (PS-250 probed every
candidate name on 2026-11-11, all undefined) and PS-104 removed the
undocumented DoCommandStr write. ProTrack is two check boxes in the TPoint
Module window, ProTrack tab: "Activate ProTrack" and "Enable tracking
adjustments". The scope PC Claude session ticked and read them by Windows UI
Automation on 2026-11-11; this module is that, as a repeatable helper.

How: a PowerShell script (System.Windows.Automation, no extra packages)
finds TheSky64's windows, finds the two check boxes by name, reads their
toggle state and enabled flag, and (action "set") flips only those two boxes
through the TogglePattern (no mouse, no keyboard, no menu, no Apply). It
never opens a window, never touches the mount, NINA or any other control.
It prints one JSON object; `parse` turns that into the dict this module
returns.

Limits (reported, never guessed):
- the scope PC dashboard runs this on the scope PC itself, in the logged-on
  desktop session. A service session sees no windows: "no TheSky window".
- the TPoint Module window must be open (the helper does not open it); if it
  is not, `windows` lists what it did see so the next step is obvious.
- TheSky greys both boxes until the mount tracks (protrack_recheck): a greyed
  box is reported `greyed`, not changed. Turn it on once the mount tracks.
- every box is read back after a change; `ok` is true only when the state
  asked for is what the read-back shows.

Guards in `set_protrack` (the endpoint): "on" is refused while the active
TPoint model has no fitted model (ProTrack on an empty model trails); "off"
is refused while a night runs (a sub in flight). Reads are always allowed.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

BOXES = {
    "activate": "Activate ProTrack",
    "adjustments": "Enable tracking adjustments",
}
NIGHT_RUNNING = ("RUNNING", "WATCHING")
TIMEOUT_S = 45

# Pure UI Automation. $Action read|set, $Want on|off. Output: one JSON line.
# The ONLY writes are Toggle() calls on the two named check boxes in "set".
PS_SCRIPT = r'''
param([string]$Action = 'read', [string]$Want = 'on')
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$res = [ordered]@{ ok = $false; running = $false; windows = @(); boxes = @(); toggled = @(); note = '' }
function Emit { $script:res | ConvertTo-Json -Depth 6 -Compress }
try {
  $pn = if ($env:PS_PROTRACK_UI_PROC) { $env:PS_PROTRACK_UI_PROC } else { 'TheSky64' }   # override: tests only
  $procs = @(Get-Process -Name $pn -ErrorAction SilentlyContinue)
  if ($procs.Count -eq 0) { $res.note = 'TheSky64 is not running'; Emit; exit 0 }
  $res.running = $true
  $pids = @($procs | ForEach-Object { $_.Id })
  function Get-Wins {
    $all = $AE::RootElement.FindAll('Children', [System.Windows.Automation.Condition]::TrueCondition)
    $out = @(); foreach ($w in $all) { if ($pids -contains $w.Current.ProcessId) { $out += $w } }
    return ,$out
  }
  function Get-Boxes($wins) {
    # match by NAME and require a TogglePattern (a real check box); the control
    # type is not trusted (UI Automation may call a check box a Pane)
    $found = @()
    foreach ($w in $wins) {
      foreach ($e in $w.FindAll('Descendants', [System.Windows.Automation.Condition]::TrueCondition)) {
        $n = [string]$e.Current.Name
        $key = $null
        if ($n -match '^\s*Activate\s+ProTrack\s*$') { $key = 'activate' }
        elseif ($n -match '^\s*Enable\s+tracking\s+adjustments\s*$') { $key = 'adjustments' }
        if (-not $key) { continue }
        $p = $null
        if (-not $e.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$p)) { continue }
        $found += [pscustomobject]@{ key = $key; name = $n; state = ([string]$p.Current.ToggleState).ToLower(); enabled = [bool]$e.Current.IsEnabled; el = $e; pat = $p }
      }
    }
    return ,$found
  }
  $wins = Get-Wins
  $res.windows = @($wins | ForEach-Object { [string]$_.Current.Name })
  $boxes = Get-Boxes $wins
  if ($boxes.Count -eq 0) {
    # the ProTrack tab may not be the selected one: select the tab only
    $tcond = New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, [System.Windows.Automation.ControlType]::TabItem)
    foreach ($w in $wins) {
      foreach ($t in $w.FindAll('Descendants', $tcond)) {
        if ([string]$t.Current.Name -match '^\s*ProTrack\s*$') {
          $sp = $null
          if ($t.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$sp)) { $sp.Select(); Start-Sleep -Milliseconds 400 }
        }
      }
    }
    $boxes = Get-Boxes (Get-Wins)
  }
  if ($boxes.Count -eq 0) {
    $res.note = 'no ProTrack check boxes found: open the TPoint Module window (ProTrack tab) in TheSky'
    Emit; exit 0
  }
  if ($Action -eq 'set') {
    $wantState = if ($Want -eq 'on') { 'on' } else { 'off' }
    foreach ($key in @('activate', 'adjustments')) {
      $b = @($boxes | Where-Object { $_.key -eq $key }) | Select-Object -First 1
      if (-not $b -or -not $b.pat) { continue }
      if ($b.state -eq $wantState) { continue }
      if (-not $b.enabled) { continue }            # greyed: report, do not force
      $b.pat.Toggle(); $res.toggled += $key
      Start-Sleep -Milliseconds 500
      $boxes = Get-Boxes (Get-Wins)                # re-find: the second box may enable now
    }
  }
  $res.boxes = @($boxes | ForEach-Object { [ordered]@{ key = $_.key; name = $_.name; state = $_.state; enabled = $_.enabled } })
  $res.ok = $true
  Emit
} catch {
  $res.note = 'UI Automation error: ' + $_.Exception.Message
  Emit
}
'''


def _script_path(config) -> Path:
    base = Path(getattr(config, "data_dir", None) or tempfile.gettempdir())
    d = base / "thesky"
    d.mkdir(parents=True, exist_ok=True)
    p = d / "protrack_ui.ps1"
    if not p.exists() or p.read_text(encoding="utf-8") != PS_SCRIPT:
        p.write_text(PS_SCRIPT, encoding="utf-8")
    return p


def default_runner(config, action: str, want: str) -> str:
    """Run the PowerShell helper; returns its stdout. Windows only."""
    if os.name != "nt":
        return json.dumps({"ok": False, "running": False,
                           "note": "ProTrack helper runs on the scope PC (Windows) only"})
    ps = _script_path(config)
    cp = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
         "-File", str(ps), "-Action", action, "-Want", want],
        capture_output=True, text=True, timeout=TIMEOUT_S)
    return (cp.stdout or "").strip() or json.dumps(
        {"ok": False, "note": "no output from the helper: " + (cp.stderr or "").strip()[:200]})


def parse(stdout: str) -> dict:
    """The helper's JSON -> the dict this module returns. Never raises."""
    out = {"ok": False, "running": False, "windows": [], "activate": None,
           "adjustments": None, "activate_enabled": None, "adjustments_enabled": None,
           "protrack": None, "greyed": None, "toggled": [], "note": ""}
    try:
        line = [ln for ln in (stdout or "").splitlines() if ln.strip().startswith("{")][-1]
        d = json.loads(line)
    except Exception:  # noqa: BLE001
        out["note"] = "unreadable helper output: " + (stdout or "")[:200]
        return out
    out["ok"] = bool(d.get("ok"))
    out["running"] = bool(d.get("running"))
    out["windows"] = [str(w) for w in (d.get("windows") or [])][:12]
    out["toggled"] = [str(t) for t in (d.get("toggled") or [])]
    out["note"] = str(d.get("note") or "")
    boxes = d.get("boxes") or []
    if isinstance(boxes, dict):          # PowerShell collapses a one-item array
        boxes = [boxes]
    for b in boxes:
        k = b.get("key")
        if k in BOXES:
            st = str(b.get("state") or "unknown").lower()
            out[k] = st if st in ("on", "off") else None
            out[k + "_enabled"] = bool(b.get("enabled"))
    states = [out["activate"], out["adjustments"]]
    if all(s == "on" for s in states):
        out["protrack"] = "on"
    elif any(s == "off" for s in states):
        out["protrack"] = "off"
    en = [out["activate_enabled"], out["adjustments_enabled"]]
    if any(e is not None for e in en):
        out["greyed"] = any(e is False for e in en)
    return out


def read_state(config, runner=None) -> dict:
    """Read the two boxes. Never changes anything."""
    run = runner or default_runner
    try:
        return parse(run(config, "read", "on"))
    except Exception as e:  # noqa: BLE001
        return {**parse(""), "note": f"helper failed: {e}"}


def refusal(config, want: bool, armer_state: str, preflight=None) -> str | None:
    """Why a change must not run now, else None."""
    st = str(armer_state or "").upper()
    if not want and st in NIGHT_RUNNING:
        return f"armer is {st}: ProTrack is not turned off while a night runs"
    if want:
        try:
            if preflight is None:
                from photonscript.scheduler import tpoint_preflight as tp
                preflight = tp.evaluate(config, guided=False)
            if str((preflight or {}).get("level") or "").lower() == "block":
                return ("the active TPoint model is empty (" +
                        str((preflight or {}).get("line") or "no fitted model") +
                        "): ProTrack on an empty model trails")
        except Exception as e:  # noqa: BLE001
            return f"could not check the TPoint model first ({e}): not changing ProTrack"
    return None


def set_protrack(config, want: bool, armer_state: str = "", runner=None,
                 preflight=None) -> dict:
    """Turn ProTrack on / off and read it back. `ok` only when the read-back
    shows the state asked for."""
    why = refusal(config, want, armer_state, preflight)
    if why:
        return {**parse(""), "ok": False, "refused": True, "note": why,
                "wanted": "on" if want else "off"}
    run = runner or default_runner
    wanted = "on" if want else "off"
    try:
        res = parse(run(config, "set", wanted))
    except Exception as e:  # noqa: BLE001
        return {**parse(""), "note": f"helper failed: {e}", "wanted": wanted}
    res["wanted"] = wanted
    if res["ok"] and res["protrack"] != wanted:
        res["ok"] = False
        if res["greyed"]:
            res["note"] = ("TheSky has the boxes greyed (the mount is parked or not tracking): "
                           "turn ProTrack on once the mount tracks")
        elif not res["note"]:
            res["note"] = f"read-back shows ProTrack {res['protrack'] or 'unknown'}, not {wanted}"
    logger.info("ProTrack %s: ok=%s state=%s toggled=%s note=%s", wanted, res["ok"],
                res["protrack"], res["toggled"], res["note"])
    return res


def format_text(res: dict) -> str:
    """One readable block for the CLI (and the logs)."""
    pt = res.get("protrack")
    head = f"ProTrack: {pt.upper()}" if pt else "ProTrack: unknown"
    bits = []
    if res.get("activate"):
        bits.append(f"Activate ProTrack {res['activate']}")
    if res.get("adjustments"):
        bits.append(f"Enable tracking adjustments {res['adjustments']}")
    if res.get("greyed"):
        bits.append("boxes greyed (mount not tracking)")
    if res.get("toggled"):
        bits.append("changed: " + ", ".join(res["toggled"]))
    lines = [head + (" (" + "; ".join(bits) + ")" if bits else "")]
    if res.get("note"):
        lines.append("  " + res["note"])
    if not pt and res.get("windows"):
        lines.append("  TheSky windows seen: " + " | ".join(res["windows"]))
    return "\n".join(lines)
