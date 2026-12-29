"""PS-325: power cycle the mount through the observatory's web power switch.

The Paramount's controller sometimes hangs: Windows still lists its USB port
but TheSky cannot connect. Cutting its power for a minute brings it back. The
switch's web page logs out and has no "remember me", so every cycle used to
wait for Jeremy to log in by hand.

    login    PS_POWER_SWITCH_URL / _USER / _PASSWORD in the scope PC's .env
             (`photonscript power-login` opens a window for the last two).
             The page's own scheme: POST login.tgi with md5(challenge + user +
             password + challenge). Never logged, returned or put in a page.
    outlet   OUTLET (1) only, a constant. No function here takes an outlet
             number: 7 is the USB hub and 8 is this PC. The switch's own name
             for outlet 1 must hold "telescope", or nothing is switched.
    gate     armer DISARMED or COMPLETE and no NINA sequence running, checked
             before the cycle; one at a time; the caller must send confirm.
             Nothing in PhotonScript starts a cycle by itself.
    cycle    pending file, OFF, mount gone from USB, OFF_S seconds, ON (with
             retries, always, whatever failed after OFF), mount back on USB.
             The USB device decides; the switch's own state column was seen
             to be wrong.
    crash    if PhotonScript stops while the outlet is off, the pending file
             is still there and the next start turns the outlet on.
    after    nothing else: it never connects, unparks, homes or moves the
             mount. Connect by hand in TheSky.

Routes: routers/mount_power.py. Log: data_dir/mount_power/log.jsonl.
"""
from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

OUTLET = 1                         # Telescope. Never a parameter.
OUTLET_NAME = "telescope"
MOUNT_USB = "VID_2527&PID_1770"    # Software Bisque MKS 6000
OFF_S = 60.0
GONE_WAIT_S = 20.0
BACK_WAIT_S = 60.0
ON_TRIES = 6
ON_RETRY_S = 10.0
IDLE_STATES = ("DISARMED", "COMPLETE")
PUSH_TITLE = "PhotonScript: mount power needs you"
BY_HAND = ("Log in to the power switch page and turn outlet 1 (Telescope) ON, or ask "
           "AARO to")

_LOCK = threading.Lock()           # held while a cycle or power-on runs
_NOW: dict = {}                    # what the running job is doing


class SwitchError(Exception):
    """Something the switch did or did not do. Never holds the login."""


def _utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def configured(cfg) -> bool:
    return all(str(getattr(cfg, f"power_switch_{k}", "") or "").strip()
               for k in ("url", "user", "password"))


# ------------------------------------------------------------------ switch

def login_response(challenge: str, user: str, password: str) -> str:
    """What the page's calcResponse() sends as Password."""
    return hashlib.md5((challenge + user + password + challenge).encode("utf-8")).hexdigest()


def find_challenge(page: str) -> str | None:
    for tag in re.findall(r"<input\b[^>]*>", page, re.IGNORECASE):
        if re.search(r"name\s*=\s*[\"']?Challenge\b", tag, re.IGNORECASE):
            m = re.search(r"value\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))", tag, re.IGNORECASE)
            if m:
                return html.unescape(next(g for g in m.groups() if g is not None))
    return None


def outlet_name(page: str, outlet: int = OUTLET) -> str | None:
    """The switch's name for an outlet: the text of the table row that holds
    its outlet?<n>= link. None when the page has no such row."""
    for row in re.split(r"<tr\b", page, flags=re.IGNORECASE)[1:]:
        if not re.search(rf"outlet\?{outlet}=", row):
            continue
        cells = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", c))).strip()
                 for c in re.split(r"<td\b[^>]*>", row, flags=re.IGNORECASE)[1:]]
        if len(cells) >= 2 and cells[0] == str(outlet):
            return cells[1]
    return None


class Switch:
    """One logged-in visit to the switch. Can only switch OUTLET."""

    def __init__(self, cfg, transport=None, timeout: float = 10.0):
        import httpx
        self._user = str(cfg.power_switch_user)
        self._password = str(cfg.power_switch_password)
        base = str(cfg.power_switch_url).strip().rstrip("/") + "/"
        self._c = httpx.Client(base_url=base, timeout=timeout, transport=transport,
                               follow_redirects=True, trust_env=False,
                               headers={"Referer": base})

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._c.close()

    def _req(self, method: str, path: str, **kw) -> str:
        import httpx
        try:
            r = self._c.request(method, path, **kw)
        except httpx.HTTPError as e:
            raise SwitchError(f"power switch not reachable ({type(e).__name__})") from None
        if r.status_code >= 400:
            raise SwitchError(f"power switch answered HTTP {r.status_code}")
        return r.text

    def login(self) -> str:
        """Log in and return outlet 1's name; SwitchError when the login is
        refused or outlet 1 is not the telescope."""
        ch = find_challenge(self._req("GET", ""))
        if ch is None:
            raise SwitchError("the power switch's login page looks different; not logging in")
        self._req("POST", "login.tgi", data={
            "Username": self._user,
            "Password": login_response(ch, self._user, self._password)})
        page = self._req("GET", "index.htm")
        if find_challenge(page) is not None:
            raise SwitchError("the power switch refused the login; run "
                              "photonscript power-login and restart PhotonScript")
        name = outlet_name(page)
        if name is None:
            raise SwitchError("the power switch's outlet page looks different; "
                              "nothing was switched")
        if OUTLET_NAME not in name.lower():
            raise SwitchError(f"outlet {OUTLET} is named '{name}', not Telescope; "
                              "nothing was switched")
        return name

    def turn(self, on: bool) -> None:
        page = self._req("GET", f"outlet?{OUTLET}={'ON' if on else 'OFF'}")
        if find_challenge(page) is not None:
            raise SwitchError("the power switch logged out before switching")


# ------------------------------------------------------------------ mount on USB

USB_PS = ("@(Get-CimInstance Win32_PnPEntity | Where-Object { $_.Present -and "
          f"$_.DeviceID -like '*{MOUNT_USB}*' }}).Count")


def mount_on_usb(timeout: float = 30.0) -> bool | None:
    """True / False, None when Windows could not say."""
    if sys.platform != "win32":
        return None
    try:
        p = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", USB_PS],
                           capture_output=True, text=True, timeout=timeout,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return int((p.stdout or "").strip()) > 0
    except Exception as e:  # noqa: BLE001
        logger.warning("mount power: USB not readable: %s", type(e).__name__)
        return None


# ------------------------------------------------------------------ files

def power_dir(cfg) -> Path:
    return Path(cfg.data_dir) / "mount_power"


def pending_path(cfg) -> Path:
    return power_dir(cfg) / "outlet_off.json"


def _log(cfg, rec: dict) -> None:
    try:
        power_dir(cfg).mkdir(parents=True, exist_ok=True)
        with open(power_dir(cfg) / "log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        logger.warning("mount power log not written: %s", e)


def last(cfg) -> dict | None:
    try:
        lines = (power_dir(cfg) / "log.jsonl").read_text(encoding="utf-8").splitlines()
        return json.loads(lines[-1])
    except (OSError, ValueError, IndexError):
        return None


# ------------------------------------------------------------------ gate

async def blocked(cfg, armer, seq_fn=None) -> str | None:
    """Why the mount's power must not be touched now, or None."""
    state = str(getattr(armer, "state", "") or "DISARMED") if armer is not None else "DISARMED"
    if state not in IDLE_STATES:
        return f"the armer is {state}; disarm first"
    from photonscript.scheduler.com_heal import night_block
    return await night_block(cfg, armer, datetime.utcnow(), seq_fn)


# ------------------------------------------------------------------ jobs

def _step(text: str) -> None:
    _NOW["step"] = text
    logger.info("mount power: %s", text)


def _wait_usb(want: bool, limit_s: float, usb_fn, sleep, clock) -> bool | None:
    """Poll until the mount's USB presence is `want`: True, False (time ran
    out), None (Windows never said)."""
    t0, seen = clock(), None
    while True:
        v = usb_fn()
        if v is not None:
            seen = v
            if v is want:
                return True
        if clock() - t0 >= limit_s:
            return None if seen is None else False
        sleep(2.0)


def _turn_on(switch_fn, sleep) -> str | None:
    """Turn the outlet on, a fresh login per try. None, or the last error."""
    err = None
    for i in range(ON_TRIES):
        if i:
            sleep(ON_RETRY_S)
        try:
            with switch_fn() as sw:
                sw.login()
                sw.turn(True)
            return None
        except Exception as e:  # noqa: BLE001
            err = str(e) if isinstance(e, SwitchError) else type(e).__name__
            logger.warning("mount power: turning the outlet on failed (try %d): %s", i + 1, err)
    return err


def _power_on(cfg, res: dict, switch_fn, usb_fn, sleep, clock) -> dict:
    """ON, clear the pending file, wait for the mount on USB."""
    _step("turning the outlet on")
    err = _turn_on(switch_fn, sleep)
    if err:
        return {**res, "status": "still_off",
                "detail": f"The mount may still be OFF: {err}. {BY_HAND}."}
    res["on_at"] = _utc()
    pending_path(cfg).unlink(missing_ok=True)
    _step("waiting for the mount on USB")
    res["usb_back"] = _wait_usb(True, BACK_WAIT_S, usb_fn, sleep, clock)
    if res["usb_back"]:
        return {**res, "status": "ok", "detail": "The mount is powered and back on USB. "
                "Nothing was connected or moved."}
    return {**res, "status": "on_not_seen",
            "detail": "The outlet was turned on, but the mount is not on USB"
                      + (" (Windows could not say)." if res["usb_back"] is None else ".")}


def cycle(cfg, *, switch_fn=None, usb_fn=mount_on_usb, sleep=time.sleep,
          clock=time.monotonic, off_s: float = OFF_S) -> dict:
    """The whole power cycle, blocking (about 90 s). Never raises.
    status: ok | not_switched | off_not_seen | on_not_seen | still_off."""
    switch_fn = switch_fn or (lambda: Switch(cfg))
    res: dict = {"action": "cycle", "started": _utc()}
    tried_off = False
    failed = None
    try:
        _step("logging in to the power switch")
        with switch_fn() as sw:
            res["outlet_name"] = sw.login()
            # On disk before OFF: a crash from here on still ends in ON.
            power_dir(cfg).mkdir(parents=True, exist_ok=True)
            pending_path(cfg).write_text(json.dumps({"off_at": _utc()}), encoding="utf-8")
            tried_off = True
            _step("turning the outlet off")
            sw.turn(False)
        res["off_at"] = _utc()
        res["usb_gone"] = _wait_usb(False, GONE_WAIT_S, usb_fn, sleep, clock)
        _step(f"off; waiting {off_s:g} seconds")
        sleep(off_s)
    except Exception as e:  # noqa: BLE001
        failed = str(e) if isinstance(e, SwitchError) else type(e).__name__
        logger.warning("mount power cycle: %s", failed)
    if not tried_off:
        return {**res, "status": "not_switched", "detail": f"Nothing was switched: {failed}"}
    res = _power_on(cfg, res, switch_fn, usb_fn, sleep, clock)
    if res["status"] == "ok" and (failed or res.get("usb_gone") is not True):
        why = failed or ("the mount never left USB" if res.get("usb_gone") is False
                         else "Windows could not say whether the mount left USB")
        res.update(status="off_not_seen", detail=f"The outlet is on, but the power may not "
                   f"have been cut: {why}. Nothing was connected or moved.")
    return res


def power_on(cfg, *, switch_fn=None, usb_fn=mount_on_usb, sleep=time.sleep,
             clock=time.monotonic) -> dict:
    """Only turn the outlet on."""
    return _power_on(cfg, {"action": "on", "started": _utc()},
                     switch_fn or (lambda: Switch(cfg)), usb_fn, sleep, clock)


def check(cfg, switch_fn=None) -> dict:
    """Log in and read outlet 1's name. Switches nothing."""
    if not configured(cfg):
        return {"ok": False, "detail": "the power switch login is not set up"}
    try:
        with (switch_fn or (lambda: Switch(cfg)))() as sw:
            return {"ok": True, "outlet": OUTLET, "name": sw.login()}
    except SwitchError as e:
        return {"ok": False, "detail": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "detail": type(e).__name__}


async def _page(cfg, res: dict, notify=None) -> None:
    try:
        if notify is None:
            from photonscript.shared.pushover import notify
        await notify(cfg, res["detail"], title=PUSH_TITLE, priority=1, kind="act", safety=True)
    except Exception as e:  # noqa: BLE001
        logger.warning("mount power page failed: %s", type(e).__name__)


async def run_job(cfg, job, notify=None) -> dict:
    """Run cycle / power_on in a thread and log it. The caller holds _LOCK;
    this releases it."""
    try:
        res = await asyncio.to_thread(job, cfg)
        res["finished"] = _utc()
        _log(cfg, res)
        logger.info("mount power %s: %s: %s", res["action"], res["status"], res["detail"])
        if res["status"] == "still_off":
            await _page(cfg, res, notify)
        return res
    finally:
        _NOW.clear()
        _LOCK.release()


async def start(cfg, armer, action: str, *, job=None, seq_fn=None, notify=None) -> dict:
    """Gate and start "cycle" or "on" in the background.
    status: started | busy | refused | not_configured."""
    job = job or {"cycle": cycle, "on": power_on}[action]
    if not configured(cfg):
        return {"status": "not_configured", "detail": "The power switch login is not set up: "
                "run photonscript power-login on the scope PC, then restart PhotonScript."}
    if not _LOCK.acquire(blocking=False):
        return {"status": "busy", "detail": "A mount power job is already running."}
    try:
        why = await blocked(cfg, armer, seq_fn) if action == "cycle" else None
        if why is None:
            _NOW.update(action=action, step="starting", since=_utc())
            task = asyncio.create_task(run_job(cfg, job, notify))
            _TASKS.add(task)
            task.add_done_callback(_TASKS.discard)
            return {"status": "started", "action": action}
    except BaseException:
        _LOCK.release()
        raise
    _LOCK.release()
    return {"status": "refused", "detail": f"Not now: {why}."}


_TASKS: set = set()


async def resume(cfg, *, job=None, notify=None) -> dict | None:
    """At startup: the outlet was off when PhotonScript stopped, so turn it on."""
    if not pending_path(cfg).exists():
        return None
    if not configured(cfg):
        res = {"action": "on", "status": "still_off", "started": _utc(),
               "detail": f"The mount may still be OFF and the login is missing. {BY_HAND}."}
        _log(cfg, res)
        await _page(cfg, res, notify)
        return res
    if not _LOCK.acquire(blocking=False):
        return None
    logger.warning("mount power: the outlet was off when PhotonScript stopped; turning it on")
    _NOW.update(action="on", step="starting", since=_utc())
    return await run_job(cfg, job or power_on, notify)


async def status(cfg, armer) -> dict:
    """For the page. No login, no switch traffic."""
    on = await asyncio.to_thread(mount_on_usb)
    return {"configured": configured(cfg), "outlet": OUTLET, "running": dict(_NOW) or None,
            "blocked": None if _NOW else await blocked(cfg, armer), "mount_on_usb": on,
            "outlet_left_off": pending_path(cfg).exists(), "last": last(cfg)}
