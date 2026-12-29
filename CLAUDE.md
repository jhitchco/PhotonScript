# PhotonScript - session bootstrap

Before doing anything else, read:
1. docs/HANDBOOK.md - what/where this system is (both machines, deploy loop,
   nightly flow, PixInsight pipeline, hard-won PJSR lessons, session context)
2. docs/HARDWARE.md - rig facts + open unknowns

Mission: maximize every hour of shutter time; turn it into award-winning
astrophotography.

Non-negotiables for Claude sessions (details in HANDBOOK section 7):
- Work in the git checkout C:\dev\PhotonScript: one branch per change
  (ps-<n>-short-slug, commits start "PS-<n>:"), cut from origin/main (GitHub's
  default branch since 2026-11-29). Push the branch, open a PR into main
  and merge it yourself once the tests pass (PS-291: Jeremy's default since
  2026-12-01). Never push to main directly and never force-push (main is
  protected). Deploys stay Jeremy's: after a merge he pulls main and runs
  .\deploy\deploy.ps1 (it refuses a dirty tree and ships only committed work,
  PS-56). Claude runs it only when Jeremy says so in the session; the scope
  refuses a restart while ARMED or PAUSED_UNSAFE unless -AllowArmed /
  -AllowPaused (HANDBOOK section 3). The old cp -rf into the mounted Claude
  folder is retired
- Night facts on the dashboard: GET /api/nightplan (tonight's schedule),
  /api/arm (armer state), /api/morning/report?date= (a night's report card),
  /api/report/<date>/email-bundle ("sent" says whether the after-action email
  went out), /api/night/probe (RC16 elongation probes: focus, tracking or
  not tracking, tallied across nights, PS-311)
- "The mount cannot slew" (TheSky LastSlewError 24002, PS-324): TheSky and
  NINA still read connected and tracking, but every slew and park fails.
  mount_fault_mode=stop pauses both rigs and pages. The fix is by hand:
  Bisque TCS > Utilities > Reboot Normally, reconnect, check, then Resume.
  See it in /api/mount/ledger (thesky.last_slew_error)
- The mount is on USB but TheSky hangs on "Connecting" (PS-325): its
  controller needs a power cycle, System page > Mount power or
  /api/mount/power (HANDBOOK "Mount power cycle"). Ask Jeremy first, each
  time; outlet 1 only
- Scope C: space: every image there is ONE hardlinked copy (captures,
  Library, OneDrive), so deleting capture folders frees nothing. Free space
  with the Disk tab's Cleanup rules (PS-308, rejected subs only, Preview
  then Delete) and never by deleting from the Library (syncs to the desktop)
- Read and admin the scope from the desktop with `photonscript scope`
  (PS-315): status, `config get` (quote a live setting only after reading it
  there), logs, report, `get /api/...`, `post /api/... --yes`, `run --`. It
  calls the dashboard API directly over Tailscale (PS_SCOPE_URL, then
  PS_DEPLOY_URL from the desktop .env; token PS_ADMIN_TOKEN or
  PS_REMOTE_CLI_TOKEN). Still ask Jeremy before a write that deletes, sends
  email or arms
- What the API cannot do on the scope PC itself (TheSky dialogs, Windows
  UI) goes through the remote Claude session "scope pc - image the sky",
  not guesses from the desktop; start messages with `[msg <date>-<n>]` and
  expect `ACK <id>` back (no ACK in 10 min = not delivered, PS-318)
- Never write into the ninashare mount (receive-only Syncthing)
- The dashboard is https://<scope-host>.<tailnet>.ts.net/ (tailscale serve
  -> :8100; direct http://<scope-host>.<tailnet>.ts.net:8100/ or raw
  http://<scope-tailnet-ip>:8100 on-tailnet). Desktop Claude Code reaches
  it directly; only a cowork / cloud sandbox (no Tailscale) needs the
  Claude-in-Chrome extension. The real address is PS_SCOPE_URL in the
  desktop .env (PS_DEPLOY_URL for :8100)
- The repo is public: never commit the scope's tailnet name or IP (a test
  fails if one appears); use the placeholders above
- No credentials handling; no AstroBin scraping for data tables
- Run pytest with explicit exit-status checks (no `| tail` masking)
