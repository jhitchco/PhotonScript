"""PS-324: stop the night and page when TheSky says the mount cannot slew.

2026-12-22 19:13:40 MST: a slew failed with LastSlewError 24002 (Bisque
ERR_MKS_MOTOR_POSERRORLIM, "The mount cannot slew": a motor's position error
went over its limit). The mount ledger pushed the bare code at normal
priority and both rigs kept imaging: 0 of 107 subs kept. The mount still
read connected and tracking. The next night the code had not changed, so
nothing fired at all: 0 of 95 kept.

The mount ledger (PS-252) calls check() after each TheSky read. It acts on
FAULT_CODES only (228, "FindHome not supported", and the like are not a dead
mount), and only on a fresh sign of the fault:

  new       LastSlewError changed to a fault code
  nina      the code is an old one and NINA #1 has just logged a failed slew
            (AscomTelescope SlewTo...): the fault left from an earlier night

An old code by itself never stops a night: TheSky may keep it after the
mount was rebooted, until the next good slew.

  RUNNING   (mode stop) the armer's Pause, now, both rigs, and one priority
            1 page. Resume on the dashboard re-dispatches; if the next slew
            fails too, it stops again.
  ARMED     the page; the pause follows if the night starts within PENDING_MIN
  else      the page, at most one per PAGE_EVERY_MIN

mount_fault_mode: stop (default) | alert (page only) | off. Needs the mount
ledger running (mount_ledger_mode alert or observe). PhotonScript never
slews, parks, homes or reboots the mount here.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

MODES = ("stop", "alert", "off")
KIND = "mount_fault"
FAULT_CODES = {24002: "The mount cannot slew: a motor's position error went over its limit"}
FRESH_MIN = 10.0        # a NINA slew error older than this is history
PENDING_MIN = 10.0
PAGE_EVERY_MIN = 60.0
FIX = ("TheSky: Bisque TCS > Utilities > Reboot/Update Firmware > Reboot Normally, "
       "reconnect the mount, check that Show Status no longer says 'cannot slew'")
CAUSES = "If it comes back: balance, transport lock, an obstacle or a snagged cable"

_NINA_SLEW_ERROR = re.compile(r"\|ERROR\|AscomTelescope\.cs\|SlewTo", re.I)


def mode(cfg) -> str:
    m = str(getattr(cfg, "mount_fault_mode", "stop") or "stop").strip().lower()
    return m if m in MODES else "stop"


def fault_code(truth: dict | None) -> int | None:
    """TheSky's LastSlewError when it is one of FAULT_CODES."""
    try:
        code = int((truth or {}).get("last_slew_error"))
    except (TypeError, ValueError):
        return None
    return code if code in FAULT_CODES else None


def _fresh_nina_error(rows, now: datetime) -> bool:
    for r in rows or []:
        if not _NINA_SLEW_ERROR.search(str(r.get("line") or "")):
            continue
        try:
            t = datetime.fromisoformat(str(r.get("t")).rstrip("Z"))
        except ValueError:
            continue
        if now - t <= timedelta(minutes=FRESH_MIN):
            return True
    return False


def trigger(res: dict, now: datetime) -> str | None:
    """'new' | 'nina' | None for one ledger tick's result."""
    if fault_code(res.get("thesky")) is None:
        return None
    for e in res.get("event_rows") or []:
        if e.get("what") == "slew_error" and e.get("code") in FAULT_CODES:
            return "new"
    return "nina" if _fresh_nina_error(res.get("nina_rows"), now) else None


def text(code: int, why: str, action: str) -> str:
    head = f"{FAULT_CODES[code]} (TheSky error {code})."
    if why == "nina":
        head += " NINA's slew just failed on it again."
    return f"{head} {action} To fix: {FIX}. {CAUSES}. PhotonScript did not move the mount."


def _event(cfg, value: str, detail: str, now: datetime, **extra) -> None:
    try:
        from photonscript.shared.night_events import events_path
        from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
        append_jsonl(events_path(cfg, night_of(cfg, now)),
                     {"t": iso_z(now), "rig": "rc16", "src": "photonscript",
                      "kind": KIND, "value": value, "detail": detail, **extra})
    except Exception as e:  # noqa: BLE001
        logger.warning("mount fault event not logged: %s", e)


_STATE: dict = {}


async def check(cfg, armer, res: dict, now: datetime | None = None, notify=None,
                state: dict | None = None) -> dict:
    """One check on a mount_ledger.tick() result. notify and state are
    injectable for tests. Returns {"state", ...}."""
    now = now or datetime.utcnow()
    st = state if state is not None else _STATE
    md = mode(cfg)
    if md == "off":
        return {"state": "off"}
    if not res.get("thesky"):
        return {"state": "unknown"}
    code = fault_code(res["thesky"])
    if code is None:
        st.clear()
        return {"state": "ok"}
    armed = str(getattr(armer, "state", "") or "")
    why = trigger(res, now)
    pend = st.get("pending")
    if why is None and pend and armed == "RUNNING" and now <= pend["until"]:
        why = pend["why"]
    if why is None:
        return {"state": "fault", "code": code}

    stopping = md == "stop" and armed == "RUNNING"
    if md == "stop" and armed == "ARMED":
        st["pending"] = {"why": why, "until": now + timedelta(minutes=PENDING_MIN)}
    last = st.get("paged_at")
    if not stopping and last and now - last < timedelta(minutes=PAGE_EVERY_MIN):
        return {"state": "paged", "code": code, "why": why}

    paused = None
    if stopping:
        st.pop("pending", None)
        try:
            r = await armer.pause(piggy="pause", when="now", now=now,
                                  by=f"the mount fault stop (TheSky {code})")
            paused = bool(r.get("ok"))
        except Exception as e:  # noqa: BLE001
            logger.exception("mount fault: pause failed")
            r, paused = {"detail": str(e)}, False
        action = ("Stopping both rigs now; after the fix press Resume on the dashboard."
                  if paused else
                  f"The stop FAILED ({r.get('detail')}): use Stop & Make Safe or NINA.")
    elif armed == "RUNNING":
        action = "Nothing was stopped (mount_fault_mode=alert): subs from here are wasted."
    elif armed == "WATCHING":
        action = "The sequence is NINA's own, so nothing was stopped: stop it in NINA."
    else:
        action = f"Nothing is imaging from PhotonScript (armer {armed or 'unknown'})."
    msg = text(code, why, action)
    st["paged_at"] = now
    value = "alert" if paused is None else "stop" if paused else "stop_failed"
    _event(cfg, value, msg, now, code=code, why=why, armer=armed)
    if notify is None:
        from photonscript.shared.pushover import notify as _notify
        notify = _notify
    try:
        await notify(cfg, msg, title="PhotonScript MOUNT CANNOT SLEW", priority=1,
                     kind="act", safety=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("mount fault page not sent: %s", e)
    logger.warning(msg)
    return {"state": value, "code": code, "why": why, "paused": paused}
