"""PS-326: are both NINAs driving the same focuser?

2026-12-28: NINA #2 (Piggy-600) had the ZWO ASCOM driver "ZWO Focuser (1)",
labelled EAF(PigAstro), but that driver picks its focuser by USB index, and
index 0 was the RC16's focuser that evening. The Piggy-600's autofocus drove
the RC16 focuser from 5048 to about 11000 and ruined two 240 s Ha subs.
Preflight had passed 14 of 14: nothing read the focusers.

Two NINAs on one focuser report the same thing, so this compares ninaAPI
/equipment/focuser/info on NINA #1 and NINA #2:

    names       both drivers name the unit ("EAF(MainRC16)", ZWO's native
                driver): the same name = shared, different names = separate
    positions   otherwise the exact same position, not 0, on two reads
                READ_GAP_S apart = shared, unless the temperatures are more
                than TEMP_TOL_C apart. Two separate focusers do not sit on
                the same step by chance (the RC16 near 5100, the Piggy-600
                near 10950)
    unknown     a focuser not connected or moving, or both counters at 0.
                Unknown never blocks: it says "not checked"

focuser_shared_check = block (default) | warn | off. In block a shared
focuser is a failed preflight check, a priority-1 page at arm, and no
dispatch: neither NINA is loaded, because nothing here can tell which of the
two is on the wrong focuser. Read only, except that a disconnected focuser
is connected first (preflight and dispatch), as connect-all does.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime

logger = logging.getLogger(__name__)

MODES = ("block", "warn", "off")
KIND = "focuser_shared"
PUSH_TITLE = "PhotonScript focuser check"
READ_GAP_S = 2.0
MAX_READS = 4
TEMP_TOL_C = 2.0
INFO = "/equipment/focuser/info"

# A driver name that carries the unit's own name: "EAF(PigAstro)". The ASCOM
# driver answers "ZWO Focuser", "ZWO Focuser (1)": an index, not a unit.
_UNIT_NAME = re.compile(r"^\s*EAF\s*\(\s*(\S.*?)\s*\)\s*$", re.I)

FIX = ("in NINA #1 and NINA #2 open Equipment > Focuser and pick each focuser "
       "by its own name, EAF(<name>), not \"ZWO Focuser (1)\" or \"(2)\" "
       "(those go by USB order); check that the two positions differ, then "
       "arm again")


def mode(cfg) -> str:
    m = str(getattr(cfg, "focuser_shared_check", "block") or "block").strip().lower()
    return m if m in MODES else "block"


def applies(cfg) -> bool:
    return mode(cfg) != "off" and bool(getattr(cfg, "piggyback_enabled", False))


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v:
        return None
    return float(v)


def reading(info) -> dict:
    """A ninaAPI focuser/info payload -> the fields judged here."""
    d = info if isinstance(info, dict) else {}
    return {"connected": d.get("Connected") is True,
            "position": _num(d.get("Position")),
            "temperature": _num(d.get("Temperature")),
            "moving": bool(d.get("IsMoving")),
            "name": str(d.get("Name") or d.get("DisplayName") or "").strip()}


def unit_name(name: str) -> str | None:
    m = _UNIT_NAME.match(name or "")
    return m.group(1).lower() if m else None


def judge(a: dict, b: dict) -> tuple[str, str]:
    """(shared | separate | unknown, why) from one reading of each NINA."""
    off = [n for n, r in (("NINA #1", a), ("NINA #2", b)) if not r["connected"]]
    if off:
        return "unknown", f"focuser not connected in {' and '.join(off)}"
    ua, ub = unit_name(a["name"]), unit_name(b["name"])
    if ua and ub:
        return (("shared", f"both are on {a['name']}") if ua == ub
                else ("separate", f"{a['name']} and {b['name']}"))
    if a["moving"] or b["moving"]:
        return "unknown", "a focuser is moving"
    pa, pb = a["position"], b["position"]
    if pa is None or pb is None:
        return "unknown", "no position reading"
    if pa != pb:
        return "separate", f"positions {pa:.0f} and {pb:.0f}"
    if pa == 0:
        return "unknown", "both focusers read position 0"
    ta, tb = a["temperature"], b["temperature"]
    if ta is not None and tb is not None and abs(ta - tb) > TEMP_TOL_C:
        return "separate", f"same position {pa:.0f} but {ta:.1f} C and {tb:.1f} C"
    temp = f" and {ta:.1f} C" if ta is not None and tb is not None else ""
    return "shared", f"both read position {pa:.0f}{temp}"


async def _get(cfg, rig: str) -> dict:
    from photonscript.scheduler.nina_watchdog import _api_get, rig_base
    return reading(await _api_get(rig_base(cfg, rig), INFO, 5.0))


async def _connect(cfg, rig: str) -> None:
    from photonscript.scheduler.preflight import _ensure_connected
    from photonscript.shared.rigs import rig_config
    await _ensure_connected(rig_config(cfg, rig), "focuser", attempts=1)


async def check(cfg, connect: bool = False, get=None, connector=None,
                sleep=asyncio.sleep) -> dict | None:
    """The verdict record, None when the check is off or there is one rig.
    connect=True connects a disconnected focuser once and reads again.
    Never raises. get / connector / sleep are for tests."""
    if not applies(cfg):
        return None
    get, connector = get or _get, connector or _connect

    async def both() -> tuple[dict, dict]:
        a, b = await asyncio.gather(get(cfg, "rc16"), get(cfg, "piggyback"))
        return a, b
    a = b = reading(None)
    try:
        a, b = await both()
        missing = [r for r, v in (("rc16", a), ("piggyback", b)) if not v["connected"]]
        if connect and missing:
            await asyncio.gather(*(connector(cfg, r) for r in missing),
                                 return_exceptions=True)
            a, b = await both()
        # Never stop a night on one read: shared (or unknown, a move may just
        # be ending) counts once two reads in a row agree
        verdict, why, prev = "unknown", "the readings kept changing", None
        for left in range(MAX_READS - 1, -1, -1):
            v, w = judge(a, b)
            if v == "separate" or v == prev or not (a["connected"] and b["connected"]):
                verdict, why = v, w
                break
            prev = v
            if left:
                await sleep(READ_GAP_S)
                a, b = await both()
    except Exception as e:  # noqa: BLE001
        verdict, why = "unknown", f"{type(e).__name__}: {e}"
    shared = verdict == "shared"
    enforced = shared and mode(cfg) == "block"
    level = ("block" if enforced else "warn") if shared else (
        "ok" if verdict == "separate" else "unknown")
    line = {"shared": f"both NINAs are on the SAME focuser ({why})",
            "separate": f"separate focusers ({why})",
            "unknown": f"not checked: {why}"}[verdict]
    return {"verdict": verdict, "level": level, "enforced": enforced,
            "mode": mode(cfg), "line": line, "fix": FIX if shared else None,
            "nina1": a, "nina2": b,
            "at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")}


def push_text(rec: dict | None) -> str | None:
    """The page for a shared focuser, None otherwise."""
    if not rec or rec.get("verdict") != "shared":
        return None
    then = ("The night will not start until it is fixed."
            if rec.get("enforced") else
            "The night starts anyway (focuser_shared_check=warn): each autofocus "
            "will throw the other telescope out of focus.")
    return f"Focusers: {rec['line']}. {then} Fix: {rec['fix']}."


def event(cfg, rec: dict, phase: str, night: str | None = None,
          now: datetime | None = None) -> None:
    """One run event kind "focuser_shared" (value = verdict). Never raises."""
    try:
        from photonscript.shared.night_events import events_path
        from photonscript.shared.phd2_store import append_jsonl, iso_z, night_of
        now = now or datetime.utcnow()
        append_jsonl(events_path(cfg, night or night_of(cfg, now)),
                     {"t": iso_z(now), "rig": "both", "src": "photonscript",
                      "kind": KIND, "value": rec.get("verdict"), "phase": phase,
                      "enforced": rec.get("enforced"), "detail": rec.get("line")})
    except Exception as e:  # noqa: BLE001
        logger.warning("focuser check event not logged: %s", e)
