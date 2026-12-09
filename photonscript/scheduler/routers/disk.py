"""Disk tab: where the image drive goes and what could be freed.

GET /disk                     the Disk page
GET /api/disk                 the cached scan (scheduler/disk_usage.py):
                              drive, areas (hardlink-aware unique bytes),
                              rejected totals, nights x rig (kept / rejected /
                              unjudged / calibration, synced, integrated,
                              archived), reclaimable estimates and the
                              PowerShell commands. ?refresh=1 starts a new
                              scan in the background; the first call with no
                              cache starts one too. Never waits for a scan.
GET /api/disk/paths?kind=     text/plain, one path per line: every link of
                              each file in a cleanup list (rejected |
                              thesky_old | old_synced_nights | night with
                              date= and optional rig=)

GET  /api/disk/cleanup/preview  PS-308: what the saved cleanup rules would
                              delete (totals, sample, plan_id)
GET  /api/disk/cleanup/paths    text/plain, every link the preview deletes
POST /api/disk/cleanup/apply    {"plan_id"}: delete the previewed plan (409
                              when it changed since the preview)
GET  /api/disk/cleanup/log      the newest cleanups

Only /api/disk/cleanup/apply deletes (rejected lights whose every link is
in a capture folder; scheduler/disk_cleanup.py). Everything else is read
only; the PowerShell commands are for Jeremy to review and run himself.
"""
from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, PlainTextResponse

from photonscript.shared.json_safe import SafeJSONResponse as JSONResponse

router = APIRouter()


def _app():
    from photonscript.scheduler import app
    return app


def _sync():
    """(pending basenames or None, capped) from the Syncthing remoteneed
    cache; never blocks on Syncthing."""
    a = _app()
    try:
        pending = a._syncthing_pending_names()
    except Exception:  # noqa: BLE001 - sync state is optional here
        pending = None
    return pending, bool(a._remoteneed_cache.get("capped"))


@router.get("/disk", response_class=HTMLResponse)
async def disk_page(request: Request):
    a = _app()
    return a.templates.TemplateResponse(request, "disk.html", {
        "version": a.VERSION, "observatory": a.get_config().get_observatory()})


@router.get("/api/disk")
def api_disk(refresh: bool = False):
    from photonscript.scheduler import disk_usage as du
    cfg = _app().get_config()
    started = False
    if refresh or du.cached(cfg) is None:
        started = du.refresh_bg(cfg)
    pending, capped = _sync()
    out = du.report(cfg, pending=pending, capped=capped)
    out["scan_started"] = started
    if started:
        out["scanning"] = True
    return out


@router.get("/api/disk/paths")
def api_disk_paths(kind: str, date: str = "", rig: str = ""):
    from photonscript.scheduler import disk_usage as du
    cfg = _app().get_config()
    pending, capped = _sync()
    try:
        out = du.paths(cfg, kind, pending=pending, capped=capped,
                       date=date, rig=rig)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    if out is None:
        return JSONResponse(status_code=409, content={
            "detail": "no disk scan yet: open the Disk tab or GET "
                      "/api/disk?refresh=1 and wait for it to finish"})
    return PlainTextResponse("\n".join(out) + ("\n" if out else ""))


# --- PS-308 cleanup (scheduler/disk_cleanup.py): the only deleting route ------

def _no_scan(e) -> JSONResponse:
    return JSONResponse(status_code=409, content={"detail": str(e)})


@router.get("/api/disk/cleanup/preview")
def api_cleanup_preview():
    """What the saved cleanup rules would delete now: totals by category,
    reason and night, a sample of files and the plan_id Delete needs."""
    from photonscript.scheduler import disk_cleanup as dc
    try:
        return dc.preview(_app().get_config())
    except dc.NoScan as e:
        return _no_scan(e)


@router.get("/api/disk/cleanup/paths")
def api_cleanup_paths():
    """text/plain: every link the preview would delete, one per line."""
    from photonscript.scheduler import disk_cleanup as dc
    try:
        out = dc.plan_paths(_app().get_config())
    except dc.NoScan as e:
        return _no_scan(e)
    return PlainTextResponse("\n".join(out) + ("\n" if out else ""))


@router.post("/api/disk/cleanup/apply")
async def api_cleanup_apply(request: Request):
    """Delete the previewed plan: body {"plan_id": <from the preview>}. 409
    when the files changed since the preview (preview again)."""
    import asyncio
    from photonscript.scheduler import disk_cleanup as dc
    try:
        body = await request.json()
    except ValueError:
        body = {}
    plan_id = str((body or {}).get("plan_id") or "")
    try:
        return await asyncio.to_thread(dc.apply, _app().get_config(), plan_id)
    except (dc.NoScan, dc.StalePlan) as e:
        return _no_scan(e)


@router.get("/api/disk/cleanup/log")
def api_cleanup_log(limit: int = 20):
    from photonscript.scheduler import disk_cleanup as dc
    cfg = _app().get_config()
    return {"runs": dc.log_tail(cfg, limit), "settings": dc.settings(cfg)}
