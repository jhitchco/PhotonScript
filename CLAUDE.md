# PhotonScript - session bootstrap

Before doing anything else, read:
1. docs/HANDBOOK.md - what/where this system is (both machines, deploy loop,
   nightly flow, PixInsight pipeline, hard-won PJSR lessons, session context)
2. docs/HARDWARE.md - rig facts + open unknowns

Mission: maximize every hour of shutter time; turn it into award-winning
astrophotography.

Non-negotiables for Claude sessions (details in HANDBOOK section 7):
- Push your work to a branch (ps-<n>-short-slug, commits start "PS-<n>:") and
  open a PR into main; Jeremy merges. Never push to main directly and never
  force-push (main is protected). Deploys stay Jeremy's: after a merge he pulls
  main on the desktop and runs .\deploy\deploy.ps1 (it refuses a dirty tree
  and ships only committed work, PS-56)
- A session without GitHub access delivers code with cp -rf into the mounted
  Claude folder instead (never rm -rf)
- Never write into the ninashare mount (receive-only Syncthing)
- The dashboard (https://teles-feb25.lobster-bleak.ts.net/ via tailscale serve
  -> :8100; direct http://teles-feb25.lobster-bleak.ts.net:8100/ or raw
  http://100.94.189.77:8100 on-tailnet) is reachable ONLY via the
  Claude-in-Chrome extension, not from the sandbox
- No credentials handling; no AstroBin scraping for data tables
- Run pytest with explicit exit-status checks (no `| tail` masking)
