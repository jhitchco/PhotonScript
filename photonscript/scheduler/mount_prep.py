"""Bring the mount to a state where TheSky's ProTrack boxes are enabled, flip
them, and put the mount back as it was found (PS-312, CLI only).

Why: TheSky greys "Activate ProTrack" / "Enable tracking adjustments" until
its mount is connected, unparked and tracking (PS-255). By day the mount is
parked and not tracking, so the helper alone reports "greyed". This module
does what a person would do at the scope: unpark, start sidereal tracking,
wait for the boxes, tick / untick them (scheduler.protrack_ui), then stop
tracking and park again.

How the mount is moved: NINA #1's ninaAPI (the same link tpoint-autocal
--unpark uses; NINA owns the mount's ASCOM connection):
    GET /equipment/mount/unpark
    GET /equipment/mount/tracking?mode=0   (0 sidereal, 4 stopped)
    GET /equipment/mount/park
All from the ninaAPI 2.2.15 spec; none of the three has run on the scope yet
(first use is the test: run it with you at the scope).

It never slews, syncs, homes or changes the park position. An unpark and
sidereal tracking move nothing but the RA axis at the sky rate, and the gate
below keeps that at the polar park (Dec >= 80), far from anywhere the Sun can
be (|Dec| <= 23.5 deg).

Gates (any one refuses, nothing is sent):
- the armer is DISARMED or COMPLETE (a night owns the mount otherwise), and
  it is re-read between every step;
- NINA #1's sequence is not RUNNING;
- NINA #1 has the mount connected, it is not slewing, and its Dec >= 80 deg;
- NINA #1's safety monitor is readable and reads safe (the tpoint-autocal
  --unpark rule), re-read between steps;
- the ProTrack gates of protrack_ui (an empty TPoint model refuses "on").
Any failure, a cancel or Ctrl-C after a step went out restores first: tracking
stopped if this run started it, then parked if this run unparked. If the
restore itself fails the result says so in capitals; nothing retries.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from photonscript.scheduler import protrack_ui as pu

logger = logging.getLogger(__name__)

IDLE = ("DISARMED", "COMPLETE")
POLAR_DEC_MIN = 80.0
UNPARK_TIMEOUT_S = 120.0
TRACK_TIMEOUT_S = 30.0
ENABLE_TIMEOUT_S = 45.0
PARK_TIMEOUT_S = 240.0
POLL_S = 2.0
SIDEREAL, STOPPED = 0, 4


class NinaMount:
    """NINA #1's mount over ninaAPI, one short event loop per call."""

    def __init__(self, base_url: str):
        self.base_url = base_url

    def _call(self, name: str, *args, path: str | None = None):
        from photonscript.telescope_agent.nina_client import NinaClient

        async def go():
            c = NinaClient(self.base_url)
            try:
                if path:
                    return await c._get(path)
                return await getattr(c, name)(*args)
            finally:
                await c.close()
        return asyncio.run(go())

    def info(self) -> dict:
        return self._call("get_mount_info") or {}

    def safety(self) -> dict:
        return self._call("get_safety_info") or {}

    def sequence_state(self) -> dict:
        return self._call("get_sequence_status") or {}

    def unpark(self):
        return self._call("", path="/equipment/mount/unpark")

    def park(self):
        return self._call("", path="/equipment/mount/park")

    def tracking(self, mode: int):
        return self._call("", path=f"/equipment/mount/tracking?mode={int(mode)}")


def _dec(info: dict):
    v = info.get("Declination")
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parked(info: dict):
    return bool(info["AtPark"]) if "AtPark" in info else None


def _tracking(info: dict):
    for k in ("TrackingEnabled", "Tracking"):
        if k in info:
            return bool(info[k])
    return None


def gates(armer_state: str, info: dict | None, safety: dict | None,
          seq: dict | None) -> str | None:
    """Why the mount must not be touched now, else None. Pure."""
    st = str(armer_state or "").upper()
    if st not in IDLE:
        return (f"armer is {st or 'unknown'}: the mount belongs to the night "
                "(DISARMED or COMPLETE only)")
    if not seq or str(seq.get("State") or "").upper() == "RUNNING":
        return "NINA #1's sequence is running (or its state is unreadable): not touching the mount"
    if not info or info.get("Connected") is False or _parked(info) is None:
        return "NINA #1 does not have the mount connected: connect it in NINA first"
    if info.get("Slewing"):
        return "the mount is slewing: not touching it"
    dec = _dec(info)
    if dec is None or dec < POLAR_DEC_MIN:
        return (f"the mount's Dec is {dec if dec is not None else 'unreadable'}, not at the polar "
                f"park (Dec >= {POLAR_DEC_MIN:.0f}): not starting tracking anywhere the Sun could be")
    if not safety or safety.get("Connected") is False or safety.get("IsSafe") is None:
        return "NINA #1's safety monitor is unreadable: not touching the mount"
    if safety.get("IsSafe") is not True:
        return "the safety monitor reads UNSAFE: not touching the mount"
    return None


def plan(info: dict) -> list[str]:
    """The mount steps this run would send, from the state found."""
    steps = []
    if _parked(info):
        steps.append("unpark")
    if not _tracking(info) or _parked(info):
        steps.append("start sidereal tracking")
    return steps


def toggle_with_prep(cfg, want: bool, *, nina, armer_state: Callable[[], str],
                     say: Callable[[str], None] = lambda s: None,
                     confirm: Callable[[str], bool] | None = None,
                     dry_run: bool = False, sleep: Callable[[float], None] = time.sleep,
                     mono: Callable[[], float] = time.monotonic,
                     runner=None, preflight=None) -> dict:
    """ProTrack on / off; when TheSky has the boxes greyed, unpark + track,
    toggle, then restore. Returns the protrack_ui result plus `steps`,
    `mount` (found / now / restored) and `note`."""
    wanted = "on" if want else "off"
    out = {"wanted": wanted, "steps": [], "mount": {}}

    def step(s: str) -> None:
        out["steps"].append(s)
        say(s)

    why = pu.refusal(cfg, want, armer_state(), preflight)
    if why:
        return {**pu.parse(""), **out, "ok": False, "refused": True, "note": why}
    first = pu.read_state(cfg, runner=runner)
    if first.get("ok") and first.get("protrack") == wanted:
        return {**first, **out, "ok": True, "note": f"ProTrack is already {wanted}: nothing to do"}
    if not first.get("greyed"):
        res = pu.set_protrack(cfg, want, armer_state(), runner=runner, preflight=preflight)
        return {**res, **out}

    step("TheSky has the ProTrack boxes greyed (mount parked or not tracking).")
    try:
        info, safety, seq = nina.info(), nina.safety(), nina.sequence_state()
    except Exception as e:  # noqa: BLE001
        return {**first, **out, "ok": False, "note": f"could not read NINA #1 ({e}): not touching the mount"}
    why = gates(armer_state(), info, safety, seq)
    if why:
        return {**first, **out, "ok": False, "refused": True, "note": why}
    todo = plan(info)
    out["mount"]["found"] = {"parked": _parked(info), "tracking": _tracking(info),
                             "dec": _dec(info)}
    if not todo:
        return {**first, **out, "ok": False,
                "note": "the mount is already unparked and tracking, yet TheSky still greys "
                        "the boxes: check TheSky's mount connection and the TPoint Module window"}
    text = ("mount steps: " + ", ".join(todo) + "; then " + wanted.upper() + " ProTrack; "
            "then " + "stop tracking" + (" and park" if _parked(info) else "") + " again")
    step(text)
    if dry_run:
        return {**first, **out, "ok": False, "dry_run": True, "note": "dry run: nothing sent"}
    if confirm is not None and not confirm(text):
        return {**first, **out, "ok": False, "note": "cancelled: nothing sent"}

    started_tracking = unparked = False
    res = first
    note = ""

    def still_ok() -> str | None:
        return gates(armer_state(), nina.info(), nina.safety(), nina.sequence_state())

    def wait(pred, timeout: float) -> bool:
        end = mono() + timeout
        while True:
            try:
                if pred():
                    return True
            except Exception:  # noqa: BLE001
                pass
            if mono() >= end:
                return False
            sleep(POLL_S)

    try:
        if _parked(info):
            step("unpark (NINA #1)")
            try:
                nina.unpark()
            except Exception as e:  # noqa: BLE001
                if "timeout" not in type(e).__name__.lower():
                    raise
            unparked = True               # sent: restore parks it again either way
            if not wait(lambda: _parked(nina.info()) is False, UNPARK_TIMEOUT_S):
                raise RuntimeError(f"the mount still reads parked {UNPARK_TIMEOUT_S:.0f} s after the unpark")
        if _tracking(nina.info()) is not True:
            try:
                bad = still_ok()
            except Exception as e:  # noqa: BLE001
                bad = f"could not re-read NINA #1 ({e})"
            if bad:
                raise RuntimeError(bad)
            step("start sidereal tracking (NINA #1)")
            started_tracking = True
            nina.tracking(SIDEREAL)
            if not wait(lambda: _tracking(nina.info()) is True, TRACK_TIMEOUT_S):
                raise RuntimeError("the mount does not report tracking")
        step("waiting for TheSky to enable the ProTrack boxes")
        if not wait(lambda: pu.read_state(cfg, runner=runner).get("greyed") is False, ENABLE_TIMEOUT_S):
            raise RuntimeError("TheSky still greys the boxes with the mount tracking")
        bad = still_ok()
        if bad:
            raise RuntimeError(bad)
        step(f"ProTrack {wanted} (TheSky's TPoint Module window)")
        res = pu.set_protrack(cfg, want, armer_state(), runner=runner, preflight=preflight)
        note = res.get("note") or ""
    except BaseException as e:  # noqa: BLE001 - restore first, then report / re-raise
        note = f"{type(e).__name__}: {e}" if not isinstance(e, RuntimeError) else str(e)
        res = {**res, "ok": False}
        if isinstance(e, KeyboardInterrupt):
            step("interrupted: restoring the mount")
        _restore(nina, out, started_tracking, unparked, wait, step)
        out["mount"]["restore_note"] = note
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        return {**res, **out, "note": note}
    restored = _restore(nina, out, started_tracking, unparked, wait, step)
    final = {**res, **out}
    if not restored:
        final["ok"] = False
        final["note"] = ("MOUNT NOT RESTORED: " + out["mount"].get("restore_note", "") +
                         " - check it in NINA / TheSky now. " + note).strip()
    else:
        final["note"] = note
    return final


def _restore(nina, out, started_tracking: bool, unparked: bool, wait, step) -> bool:
    """Stop tracking if this run started it, park if this run unparked.
    True when the mount is back as found."""
    ok = True
    problems = []
    if started_tracking:
        step("stop tracking (NINA #1)")
        try:
            nina.tracking(STOPPED)
            if not wait(lambda: _tracking(nina.info()) is False, TRACK_TIMEOUT_S):
                ok = False
                problems.append("tracking still reads on after the stop")
        except Exception as e:  # noqa: BLE001
            ok = False
            problems.append(f"stop tracking failed ({e})")
    if unparked:
        step("park (NINA #1)")
        try:
            nina.park()
        except Exception as e:  # noqa: BLE001
            if "timeout" not in type(e).__name__.lower():
                ok = False
                problems.append(f"park failed ({e})")
        if not wait(lambda: _parked(nina.info()) is True, PARK_TIMEOUT_S):
            ok = False
            problems.append(f"the mount does not read parked {PARK_TIMEOUT_S:.0f} s after the park")
    try:
        now = nina.info()
        out["mount"]["now"] = {"parked": _parked(now), "tracking": _tracking(now)}
    except Exception:  # noqa: BLE001
        out["mount"]["now"] = None
    out["mount"]["restored"] = ok
    if problems:
        out["mount"]["restore_note"] = "; ".join(problems)
    return ok
