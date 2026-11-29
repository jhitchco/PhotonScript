# PhotonScript - session bootstrap

Before doing anything else, read:
1. docs/HANDBOOK.md - what/where this system is (both machines, deploy loop,
   nightly flow, PixInsight pipeline, hard-won PJSR lessons, session context)
2. docs/HARDWARE.md - rig facts + open unknowns

Mission: maximize every hour of shutter time; turn it into award-winning
astrophotography.

Non-negotiables for Claude sessions (details in HANDBOOK section 7):
- Never push to GitHub; Jeremy commits, then deploys with .\deploy\deploy.ps1
  (it refuses a dirty tree and ships only committed work, PS-56)
- Work in the git checkout C:\dev\PhotonScript: one local branch per change,
  cut from origin/main (GitHub's default branch since 2026-11-29); Jeremy
  merges. The old cp -rf into the mounted Claude folder is retired
- Anything that must happen on the scope PC itself goes through the remote
  Claude session "scope pc - image the sky", not guesses from the desktop
- Never write into the ninashare mount (receive-only Syncthing)
- The dashboard (https://teles-feb25.lobster-bleak.ts.net/ via tailscale serve
  -> :8100; direct http://teles-feb25.lobster-bleak.ts.net:8100/ or raw
  http://100.94.189.77:8100 on-tailnet) is reachable ONLY via the
  Claude-in-Chrome extension, not from the sandbox
- No credentials handling; no AstroBin scraping for data tables
- Run pytest with explicit exit-status checks (no `| tail` masking)
