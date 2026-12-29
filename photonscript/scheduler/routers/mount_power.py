"""PS-325 mount power routes.

GET  /api/mount/power        login set up or not, what is running, the last result
GET  /api/mount/power/check  log in and read outlet 1's name; switches nothing
POST /api/mount/power        {"action": "cycle" | "on", "confirm": true}; answers
                             at once, progress in the GET. The body must be JSON,
                             so a page on another site cannot send it.
"""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

router = APIRouter()


def _cfg():
    from photonscript.scheduler.app import get_config
    return get_config()


def _armer():
    from photonscript.scheduler.app import get_armer
    return get_armer()


@router.get("/api/mount/power")
async def mount_power_status():
    from photonscript.scheduler import mount_power as mp
    return await mp.status(_cfg(), _armer())


@router.get("/api/mount/power/check")
async def mount_power_check():
    from photonscript.scheduler import mount_power as mp
    return await asyncio.to_thread(mp.check, _cfg())


@router.post("/api/mount/power")
async def mount_power_run(request: Request):
    from photonscript.scheduler import mount_power as mp
    if not request.headers.get("content-type", "").lower().startswith("application/json"):
        return JSONResponse(status_code=415, content={"detail": "send JSON"})
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or body.get("action") not in ("cycle", "on"):
        return JSONResponse(status_code=400, content={"detail": "action must be cycle or on"})
    if body.get("confirm") is not True:
        return JSONResponse(status_code=400, content={"detail": "confirm must be true"})
    res = await mp.start(_cfg(), _armer(), body["action"])
    code = {"started": 202, "not_configured": 503}.get(res["status"], 409)
    return JSONResponse(status_code=code, content=res)
