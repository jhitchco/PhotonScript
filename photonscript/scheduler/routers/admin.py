"""PS-316 / PS-317: the scope's admin API, for the desktop's
`photonscript scope` CLI. Every route needs the X-PhotonScript-Token header
(scheduler/admin_auth.py) and is audited to <data_dir>/admin/audit.jsonl.

GET  /api/admin/whoami                 the token kind and the caller
GET  /api/admin/audit?limit=100        the admin audit log, newest first
POST /api/admin/service/restart        {"force": false}: restart PhotonScript
                                       WITHOUT pulling code (PS-317)
GET  /api/admin/logs?source=&lines=    a log from a fixed list (LOG_SOURCES)
GET  /api/admin/update-state           <data_dir>/update_state.json
GET  /api/admin/tasks                  the scope's scheduled tasks (not
                                       Microsoft's own)
POST /api/admin/tasks/action           {"name", "action": run|end|enable|disable}
POST /api/admin/tasks/install          {"script": "install-<x>.ps1", "args": [...]}
                                       runs one of the repo's deploy\\install-*.ps1
                                       scripts, the way scheduled tasks are added

2026-12-20, Jeremy: "A restart should not be refused if it's armed, and it
should be able to add scheduled tasks. Basically, there's no limit on
administrative tasks." So a restart goes ahead while ARMED or PAUSED (the
armer's restore() reattaches the night); only RUNNING / WATCHING (a sequence
in flight) and a grading job writing need {"force": true}.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Request

from photonscript.scheduler import admin_auth as aa
from photonscript.shared.json_safe import SafeJSONResponse as JSONResponse

logger = logging.getLogger("photonscript.admin")

router = APIRouter()

REPO = Path(__file__).resolve().parents[3]
DEPLOY = REPO / "deploy"
INSTALL_RX = re.compile(r"^install-[a-z0-9][a-z0-9-]*\.ps1$")
TASK_ACTIONS = ("run", "end", "enable", "disable")
MAX_LINES = 5000

# source -> path under <data_dir>/logs (fixed list: no caller-chosen paths)
LOG_SOURCES = {
    "service": "photonscript.log",
    "supervisor": "supervisor.log",
    "wrapper": "wrapper.log",
    "reboot-recovery": "reboot-recovery.log",
    "observatory-apps": "observatory-apps.log",
    "claude-session": "claude-session.log",
}


def _cfg():
    from photonscript.scheduler.app import get_config
    return get_config()


def _armer_state() -> str:
    try:
        from photonscript.scheduler.app import get_armer
        return str(get_armer().state or "").upper()
    except Exception:  # noqa: BLE001
        return ""


def _grading_jobs() -> list[str]:
    try:
        from photonscript.scheduler.runs import running_jobs
        return running_jobs()
    except Exception:  # noqa: BLE001
        return []


def _supervisor_pid(cfg) -> Optional[int]:
    from photonscript.shared import supervisor as sv
    return sv.running_supervisor_pid(cfg)


def _schedule_exit(delay_s: float = 0.5) -> None:
    """Graceful stop with exit 0 after this response goes out; the RESTART
    marker makes the supervisor start it again at once (no alert, no crash
    count, no self-update: that only runs on exit 42)."""
    import os as _os
    import threading as _th
    from photonscript import orchestrator

    def _hard():
        logger.error("Graceful restart took over 15 s: exiting hard")
        _os._exit(0)

    def _go():
        if orchestrator.request_exit(0):
            t = _th.Timer(15.0, _hard)
        else:   # not under the orchestrator (dev server)
            t = _th.Timer(0.1, lambda: _os._exit(0))
        t.daemon = True
        t.start()

    asyncio.get_running_loop().call_later(delay_s, _go)


def _run(argv: list[str], timeout_s: float) -> dict:
    """subprocess.run without a shell; the seam the tests replace."""
    try:
        r = subprocess.run(argv, capture_output=True, text=True, timeout=timeout_s,
                           cwd=str(REPO), creationflags=getattr(
                               subprocess, "CREATE_NO_WINDOW", 0))
    except FileNotFoundError as e:
        return {"rc": 127, "stdout": "", "stderr": str(e)}
    except subprocess.TimeoutExpired as e:
        return {"rc": 124, "stdout": (e.stdout or "") if isinstance(e.stdout, str) else "",
                "stderr": f"timed out after {timeout_s:.0f} s"}
    return {"rc": r.returncode, "stdout": r.stdout[-200_000:], "stderr": r.stderr[-50_000:]}


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return b if isinstance(b, dict) else {}


# ------------------------------------------------------------- PS-316
@router.get("/api/admin/whoami")
async def api_admin_whoami(who: dict = Depends(aa.require_admin)):
    return {"ok": True, **who}


@router.get("/api/admin/audit")
async def api_admin_audit(limit: int = 100, who: dict = Depends(aa.require_admin)):
    return {"entries": aa.read_audit(_cfg(), max(1, min(int(limit), 2000)))}


# ------------------------------------------------------------- PS-317
def restart_blockers(state: str, jobs: list[str], supervised: bool) -> list[str]:
    """Why a restart needs {"force": true} (empty = go). ARMED and PAUSED_*
    never block (Jeremy, 2026-12-20). No supervisor always blocks, even
    with force: the service would stay down."""
    why = []
    if not supervised:
        why.append("no supervisor is running, so the service would stay down "
                   "(start it with Start-ScheduledTask PhotonScript)")
        return why
    if state in ("RUNNING", "WATCHING"):
        why.append(f"armer is {state}: a sequence is in flight. The night is "
                   "reattached after the restart, but pass force=true to do it")
    if jobs:
        why.append("grading job(s) running: " + "; ".join(jobs)
                   + ". Pass force=true to restart anyway")
    return why


@router.post("/api/admin/service/restart")
async def api_admin_restart(request: Request, who: dict = Depends(aa.require_admin)):
    cfg = _cfg()
    body = await _body(request)
    force = bool(body.get("force"))
    state = _armer_state()
    supervised = _supervisor_pid(cfg) is not None
    why = restart_blockers(state, _grading_jobs(), supervised)
    hard_block = not supervised
    if why and (hard_block or not force):
        aa.audit(cfg, {**who, "event": "restart_refused", "state": state,
                       "detail": why})
        return JSONResponse(status_code=409, content={"detail": " ".join(why)})
    from photonscript.shared import supervisor as sv
    sv.create_restart(cfg)
    aa.audit(cfg, {**who, "event": "restart", "state": state, "force": force})
    logger.warning("Restart requested via the admin API (state %s, force %s): "
                   "graceful stop, the supervisor starts it again", state, force)
    _schedule_exit()
    return {"ok": True, "state": state, "detail": "Restarting (no code update). "
            "GET /api/health answers again in about 30 s."}


@router.get("/api/admin/logs")
async def api_admin_logs(source: str = "service", lines: int = 200,
                         who: dict = Depends(aa.require_admin)):
    from photonscript.shared.logmonitor import last_lines
    name = LOG_SOURCES.get(str(source).strip().lower())
    if name is None:
        return JSONResponse(status_code=400, content={
            "detail": f"unknown source {source!r}: one of {', '.join(LOG_SOURCES)}"})
    p = Path(_cfg().data_dir) / "logs" / name
    if not p.exists():
        return {"source": source, "path": str(p), "missing": True, "lines": []}
    n = max(1, min(int(lines), MAX_LINES))
    return {"source": source, "path": str(p), "missing": False,
            "lines": [ln.rstrip("\r\n") for ln in last_lines(p, n)]}


@router.get("/api/admin/update-state")
async def api_admin_update_state(who: dict = Depends(aa.require_admin)):
    from photonscript.shared import updater
    p = updater.state_path(_cfg())
    try:
        return {"path": str(p), "state": json.loads(p.read_text(encoding="utf-8"))}
    except (OSError, ValueError):
        return {"path": str(p), "state": None}


def parse_schtasks_csv(text: str) -> list[dict]:
    """`schtasks /query /fo csv /v` -> rows for tasks outside \\Microsoft\\
    (the header repeats per folder; repeats are skipped)."""
    keep = {"TaskName": "name", "Status": "status", "Next Run Time": "next_run",
            "Last Run Time": "last_run", "Last Result": "last_result",
            "Run As User": "run_as", "Task To Run": "action",
            "Scheduled Task State": "enabled", "Schedule Type": "schedule",
            "Logon Mode": "logon_mode"}
    out, seen = [], set()
    for row in csv.DictReader(io.StringIO(text)):
        name = (row.get("TaskName") or "").strip()
        if not name or name == "TaskName" or name.startswith("\\Microsoft\\"):
            continue
        rec = {v: (row.get(k) or "").strip() for k, v in keep.items()}
        key = (rec["name"], rec["schedule"], rec["next_run"])
        if key in seen:
            continue
        seen.add(key)
        out.append(rec)
    return out


@router.get("/api/admin/tasks")
async def api_admin_tasks(who: dict = Depends(aa.require_admin)):
    r = await asyncio.to_thread(_run, ["schtasks", "/query", "/fo", "csv", "/v"], 60)
    if r["rc"] != 0:
        return JSONResponse(status_code=502, content={
            "detail": f"schtasks failed ({r['rc']}): {r['stderr'][:500]}"})
    return {"tasks": parse_schtasks_csv(r["stdout"])}


_TASK_NAME_RX = re.compile(r"^[\\A-Za-z0-9 _.\-()]{1,200}$")


def task_argv(name: str, action: str) -> list[str]:
    """schtasks argv for one action on one task; ValueError on junk."""
    name = str(name or "").strip()
    if not _TASK_NAME_RX.match(name) or ".." in name:
        raise ValueError(f"bad task name {name!r}")
    if name.startswith("\\Microsoft\\"):
        raise ValueError("Windows' own tasks are not managed here")
    action = str(action or "").strip().lower()
    if action == "run":
        return ["schtasks", "/run", "/tn", name]
    if action == "end":
        return ["schtasks", "/end", "/tn", name]
    if action == "enable":
        return ["schtasks", "/change", "/tn", name, "/enable"]
    if action == "disable":
        return ["schtasks", "/change", "/tn", name, "/disable"]
    raise ValueError(f"bad action {action!r}: one of {', '.join(TASK_ACTIONS)}")


@router.post("/api/admin/tasks/action")
async def api_admin_task_action(request: Request, who: dict = Depends(aa.require_admin)):
    cfg = _cfg()
    body = await _body(request)
    try:
        argv = task_argv(body.get("name"), body.get("action"))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    r = await asyncio.to_thread(_run, argv, 60)
    aa.audit(cfg, {**who, "event": "task_action", "argv": argv, "rc": r["rc"]})
    return JSONResponse(status_code=200 if r["rc"] == 0 else 502,
                        content={"ok": r["rc"] == 0, "argv": argv, **r})


def install_argv(script: str, args, deploy: Path = DEPLOY) -> list[str]:
    """powershell argv for deploy\\<script> (an install-*.ps1 that exists in
    this checkout) with string args; ValueError otherwise."""
    script = str(script or "").strip()
    if not INSTALL_RX.match(script):
        raise ValueError(f"{script!r}: only deploy\\install-*.ps1 scripts")
    path = deploy / script
    if not path.is_file():
        raise ValueError(f"{script}: not in deploy\\ on this checkout")
    args = list(args or [])
    if not all(isinstance(a, str) and "\n" not in a and "\r" not in a for a in args):
        raise ValueError("args must be single-line strings")
    return ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy",
            "Bypass", "-File", str(path), *args]


@router.post("/api/admin/tasks/install")
async def api_admin_task_install(request: Request, who: dict = Depends(aa.require_admin)):
    cfg = _cfg()
    body = await _body(request)
    try:
        argv = install_argv(body.get("script"), body.get("args"))
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    timeout_s = max(10.0, min(float(body.get("timeout_s") or 180), 900.0))
    r = await asyncio.to_thread(_run, argv, timeout_s)
    aa.audit(cfg, {**who, "event": "task_install", "script": body.get("script"),
                   "args": body.get("args"), "rc": r["rc"]})
    return JSONResponse(status_code=200 if r["rc"] == 0 else 502,
                        content={"ok": r["rc"] == 0, "script": body.get("script"), **r})
