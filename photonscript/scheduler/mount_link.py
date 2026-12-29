"""PS-322: no imaging while NINA #1 has no mount.

On seven December 2026 nights (12-11, 12, 13, 14, 18, 19, 25) NINA #1 could
not connect the mount at pre-config (the Bisque driver threw a
NullReferenceException; TheSky was not answering, or had no mount). Every
slew, center and tracking step was skipped with "Telescope not connected",
and both cameras still shot all night: 26 h of RC16 and 36 h of Piggy-600
subs off target. The alerts said "Nothing was stopped". Restarting TheSky by
hand on 12-20 brought the mount back in under a minute.

before_dispatch()   before NINA #1 is loaded (pre-config, resume, restart):
    1. NINA #1 reads the mount connected, or connects it now: go.
    2. It cannot: TheSky64 is restarted, once per night and never while the
       safety monitor reads UNSAFE, then NINA #1 tries again.
    3. Still not: "held". Neither NINA is started, one priority 1 page, and
       at pre-config the armer tries again every RETRY_MIN, so the night
       starts by itself once the mount is back.

watch()             every armer tick while RUNNING: NINA #1 reads the mount
    not connected during its sequence. One reconnect after RECONNECT_S; still
    gone after STOP_S = pause both rigs (as PS-324 does) and page.

Only a clear "not connected" acts. A NINA #1 that cannot be read, or any
error in here, never holds or stops a night. The connect is the one the
sequence's start area makes anyway (the driver may unpark on it). Nothing
here slews, homes or parks.

mount_link_mode: stop (default) | alert (page only) | off.
"""
from __future__ import annotations

import asyncio
import logging
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

logger = logging.getLogger(__name__)

MODES = ("stop", "alert", "off")
KIND = "mount_link"
RETRY_MIN = 5.0
PAGE_EVERY_MIN = 60.0
RECONNECT_S = 60.0
STOP_S = 180.0
CONNECT_WAIT_S = 30.0   # good connects took 5 s, at times 22, and 44 after a restart
CLOSE_WAIT_S = 20.0
PORT_WAIT_S = 120.0
SETTLE_S = 5.0
EXE_NAME = "thesky64.exe"
EXE_ROOTS = (r"C:\Program Files (x86)\Software Bisque", r"C:\Program Files\Software Bisque")
FIX = ("TheSky: Telescope > Connect. If it hangs or says 'motor indexing', the mount "
       "needs its power cycled (System page > Mount power)")
TITLE = "PhotonScript MOUNT NOT CONNECTED"


def mode(cfg) -> str:
    m = str(getattr(cfg, "mount_link_mode", "stop") or "stop").strip().lower()
    return m if m in MODES else "stop"


# ------------------------------------------------------------------ NINA #1

async def read_connected(cfg) -> bool | None:
    """NINA #1's mount Connected flag, None when NINA cannot say."""
    from photonscript.scheduler.nina_watchdog import _api_get
    m = await _api_get(str(getattr(cfg, "nina_base_url", "") or ""),
                       "/equipment/mount/info")
    c = (m or {}).get("Connected")
    return c if isinstance(c, bool) else None


async def _sleep(seconds: float) -> None:
    """asyncio.sleep, a seam the offline tests replace."""
    await asyncio.sleep(seconds)


async def connect(cfg, armer) -> tuple[bool | None, str]:
    """(connected, error): connect through NINA #1. None = NINA not readable
    or the PS-238 guard kept its hands off, neither of which is a verdict."""
    from photonscript.scheduler import unpark_guard
    from photonscript.scheduler.preflight import _ensure_connected
    try:
        ok, _payload, err = await _ensure_connected(cfg, "mount", attempts=2, armer=armer)
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"
    if ok:
        return True, ""
    if unpark_guard.is_skip(err):
        return None, str(err)
    # A slow connect may still land. And _ensure_connected says "not
    # connected" for a NINA that is down too, which is no verdict on the mount.
    for _ in range(int(CONNECT_WAIT_S / 3)):
        if await read_connected(cfg):
            return True, ""
        await _sleep(3)
    up = await read_connected(cfg)
    if up is None:
        return None, str(err or "NINA #1 cannot be read")
    return up, "" if up else str(err or "not connected")


# ------------------------------------------------------------------ TheSky

def _sky_procs() -> list:
    import psutil
    return [p for p in psutil.process_iter(["name", "exe"])
            if str(p.info.get("name") or "").lower() == EXE_NAME]


def find_exe(procs=(), roots=EXE_ROOTS) -> str | None:
    """The running TheSky64's exe, else the installed one: never TheSkyX, nor
    the beta copies Bisque's updater keeps under branches\\."""
    for p in procs:
        if p.info.get("exe"):
            return str(p.info["exe"])
    for root in roots:
        hits = [p for p in (Path(root).glob("**/TheSky64.exe") if Path(root).is_dir() else ())
                if "branches" not in {x.lower() for x in p.relative_to(root).parts}]
        hits.sort(key=lambda p: (len(p.parts), str(p)))
        if hits:
            return str(hits[0])
    return None


def launch(exe: str) -> None:
    """Start exe through cmd's start, so it is not a child that dies with the
    service. No pipes: the app could hold them open and block this forever."""
    subprocess.run(["cmd", "/c", "start", "", exe], cwd=str(Path(exe).parent),
                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=30)


def restart_thesky(cfg) -> tuple[bool, str]:
    """Close TheSky64 (politely, then by force), start it again and wait for
    its TCP port. Blocking: run it in a thread."""
    import time

    import psutil

    from photonscript.scheduler.app_lifecycle import port_open
    procs = _sky_procs()
    exe = find_exe(procs)
    if not exe:
        return False, "TheSky64.exe not found"
    for force in ([], ["/F"]):
        for p in procs:
            subprocess.run(["taskkill", "/PID", str(p.pid), *force],
                           capture_output=True, timeout=15)
        _gone, procs = psutil.wait_procs(procs, timeout=CLOSE_WAIT_S)
        if not procs:
            break
    if procs:
        return False, "TheSky64 could not be closed"
    launch(exe)
    host = str(getattr(cfg, "thesky_tcp_host", "localhost") or "localhost")
    port = int(getattr(cfg, "thesky_tcp_port", 3040) or 3040)
    end = time.monotonic() + PORT_WAIT_S
    while time.monotonic() < end:
        if port_open(host, port):
            time.sleep(SETTLE_S)
            return True, "TheSky was restarted"
        time.sleep(2)
    return False, f"TheSky did not answer within {PORT_WAIT_S:.0f} s of its restart"


async def _restart(cfg) -> tuple[bool, str]:
    try:
        return await asyncio.to_thread(restart_thesky, cfg)
    except Exception as e:  # noqa: BLE001
        return False, f"the TheSky restart failed ({type(e).__name__}: {e})"


async def _safe(cfg) -> bool | None:
    from photonscript.scheduler.unpark_guard import read_safe
    return await read_safe(cfg)


# ------------------------------------------------------------------ shared

def _event(cfg, value: str, detail: str, now: datetime, **extra) -> None:
    try:
        from photonscript.shared.night_events import events_path
        from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
        append_jsonl(events_path(cfg, night_of(cfg, now)),
                     {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                      "kind": KIND, "value": value, "detail": detail, **extra})
    except Exception as e:  # noqa: BLE001
        logger.warning("mount link event not logged: %s", e)


async def _page(cfg, msg: str, notify, title: str = TITLE, priority: int = 1) -> None:
    if notify is None:
        from photonscript.shared.pushover import notify as _n
        notify = _n
    try:
        await notify(cfg, msg, title=title, priority=priority,
                     kind="act" if priority else "info", safety=bool(priority))
    except Exception as e:  # noqa: BLE001
        logger.warning("mount link page not sent: %s", e)


# ------------------------------------------------------------------ before a dispatch

async def before_dispatch(cfg, armer, state: dict, *, night=None, now=None,
                          connect_fn=None, restart_fn=None, safe_fn=None,
                          notify=None) -> dict:
    """{"state": ok | recovered | held | alert | unknown | off, "detail"}.
    Only "held" keeps the dispatch back. state: the armer's memory for the
    night ({"restarted": night, "paged_at"}). Never raises."""
    now = now or datetime.utcnow()
    md = mode(cfg)
    if md == "off":
        return {"state": "off", "detail": ""}
    connect_fn, restart_fn = connect_fn or connect, restart_fn or _restart
    try:
        ok, err = await connect_fn(cfg, armer)
        if ok is not False:
            if ok:
                state.pop("paged_at", None)
            return {"state": "ok" if ok else "unknown", "detail": err}
        logger.warning("mount link: NINA #1 cannot connect the mount: %s", err)
        if state.get("restarted") == night and night is not None:
            tried = "TheSky was already restarted once tonight."
        elif await (safe_fn or _safe)(cfg) is False:
            tried = "TheSky was not restarted: the safety monitor reads UNSAFE."
        else:
            state["restarted"] = night
            up, how = await restart_fn(cfg)
            tried = f"{how[:1].upper()}{how[1:]}{', which did not help' if up else ''}."
            if up:
                ok, err2 = await connect_fn(cfg, armer)
                if ok:
                    state.pop("paged_at", None)
                    msg = ("NINA #1 could not connect the mount; restarting TheSky fixed it. "
                           "The night goes on.")
                    _event(cfg, "recovered", msg, now, error=err)
                    await _page(cfg, msg, notify, "PhotonScript mount reconnected", 0)
                    return {"state": "recovered", "detail": msg}
                err = err2 or err
        held = md == "stop"
        what = ("Neither camera is started." if held else
                "The night starts anyway (mount_link_mode=alert): subs will be off target.")
        msg = f"NINA #1 cannot connect the mount ({err}). {tried} {what} To fix: {FIX}."
        last = state.get("paged_at")
        if not last or now - last >= timedelta(minutes=PAGE_EVERY_MIN):
            state["paged_at"] = now
            _event(cfg, "held" if held else "alert", msg, now, error=err)
            await _page(cfg, msg, notify)
        logger.warning(msg)
        return {"state": "held" if held else "alert", "detail": msg}
    except Exception as e:  # noqa: BLE001
        logger.exception("mount link check failed; the dispatch goes on")
        return {"state": "unknown", "detail": f"{type(e).__name__}: {e}"}


# ------------------------------------------------------------------ during the night

async def watch(cfg, armer, state: dict, *, now=None, read_fn=None, busy_fn=None,
                connect_fn=None, notify=None) -> dict:
    """One RUNNING tick. state: {"since", "tried", "paged"}. Never raises."""
    now = now or datetime.utcnow()
    md = mode(cfg)
    if md == "off":
        return {"state": "off"}
    try:
        up = await (read_fn or read_connected)(cfg)
        if up is None:
            return {"state": "unknown"}
        if up:
            state.clear()
            return {"state": "ok"}
        if busy_fn is None:
            from photonscript.scheduler.dawn_mount_check import nina_busy as busy_fn
        if (armer.dispatch_in_flight() or not await busy_fn(cfg)
                or await armer._sequence_warming(cfg.nina_base_url)):
            state.pop("since", None)    # starting, idle, or its End area
            return {"state": "skip"}
        since = state.setdefault("since", now)
        gone = (now - since).total_seconds()
        if gone >= RECONNECT_S and not state.get("tried"):
            state["tried"] = True
            ok, err = await (connect_fn or connect)(cfg, armer)
            if ok:
                msg = "NINA #1 lost the mount and PhotonScript reconnected it."
                state.clear()
                _event(cfg, "reconnected", msg, now)
                logger.warning(msg)
                return {"state": "reconnected"}
            state["error"] = err
        if gone < STOP_S or state.get("paged"):
            return {"state": "lost", "gone_s": gone}
        paused = None
        if md == "stop":
            r = await armer.pause(piggy="pause", when="now", now=now,
                                  by="the mount connection check")
            paused = bool(r.get("ok"))
        state["paged"] = True
        action = ("Nothing was stopped (mount_link_mode=alert): subs from here are wasted."
                  if paused is None else
                  "Stopping both rigs now; after the fix press Resume on the dashboard."
                  if paused else
                  f"The stop FAILED ({r.get('detail')}): use Stop & Make Safe or NINA.")
        msg = (f"NINA #1 lost the mount {gone / 60:.0f} min ago and it did not reconnect "
               f"({state.get('error') or 'no error given'}). {action} To fix: {FIX}.")
        value = "alert" if paused is None else "stop" if paused else "stop_failed"
        if paused:
            state.clear()
        _event(cfg, value, msg, now)
        await _page(cfg, msg, notify)
        logger.warning(msg)
        return {"state": value}
    except Exception as e:  # noqa: BLE001
        logger.warning("mount link watch failed: %s", e)
        return {"state": "error", "why": str(e)}
