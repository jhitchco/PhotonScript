"""Telescope Agent — runs on the Windows telescope PC.

Monitors NINA and PHD2, validates captured images, and reports status
back to the scheduler via the message bus. Includes the nanny escalation
ladder: Pushover warn -> (optional) abort-to-safe. NINA's own Safety
Monitor remains the hard weather backstop.
"""

from __future__ import annotations

import asyncio
import logging
import os
import platform
from datetime import datetime, timedelta
from pathlib import Path, PureWindowsPath
from typing import Optional
from uuid import uuid4

from photonscript.shared.config import PhotonScriptConfig
from photonscript.shared.models import (
    AgentMessage, AgentRole, CapturedImage, FilterType, GuidingMetrics,
    ImageStatus, SessionState, TelescopeState,
)
from photonscript.shared.messagebus import get_message_bus
from photonscript.shared.json_safe import finite_or_none as _finite
from photonscript.shared.pushover import notify
from photonscript.shared.star_measure import MEASURE_VERSION
from photonscript.telescope_agent.nina_client import NinaClient
from photonscript.telescope_agent.phd2_client import (PHD2Client, ReadOnlyPHD2,
                                                      guide_rms_text)
from photonscript.telescope_agent.image_validator import validate_image

logger = logging.getLogger(__name__)

# On Windows, use watchdog for file system monitoring
IS_WINDOWS = platform.system() == "Windows"


def _pier_side(v) -> str | None:
    """ninaAPI SideOfPier (pierEast / pierWest / 0 / 1 / East) -> East|West."""
    if v is None:
        return None
    s = str(v).strip().lower()
    if s in ("0", "piereast", "east"):
        return "East"
    if s in ("1", "pierwest", "west"):
        return "West"
    return None


class _AgentCameraPort:
    """The cooler recovery's camera port over this agent's NinaClient (the
    camera only: never another device)."""

    def __init__(self, nina):
        self.nina = nina

    async def camera(self) -> dict | None:
        try:
            return await self.nina.get_camera_info()
        except Exception as e:  # noqa: BLE001
            logger.warning("cooler recovery camera read failed: %s", e)
            return None

    @staticmethod
    def _check(res) -> None:
        if isinstance(res, dict) and res.get("Success") is False:
            raise RuntimeError(str(res.get("Error") or "ninaAPI Success false"))

    async def disconnect(self) -> None:
        self._check(await self.nina.disconnect_camera())

    async def connect(self) -> None:
        self._check(await self.nina.connect_camera())

    async def cool(self, setpoint: float, minutes: float) -> None:
        self._check(await self.nina.cool_camera(setpoint, minutes=minutes))


class TelescopeAgent:
    """Main telescope monitoring agent.

    Responsibilities:
    - Connect to NINA and PHD2 on the local Windows machine
    - Watch the image output directory for new captures
    - Validate each captured image for quality (FWHM, tracking, eccentricity)
    - Escalate systemic problems (consecutive rejects, cooling, collimation)
    - Report state and image events to the scheduler via message bus
    """

    def __init__(self, config: PhotonScriptConfig, rig: str = "rc16",
                 phd2: PHD2Client | None = None):
        self.config = config
        self.rig = rig  # "rc16" (main) or "piggyback" (2nd NINA, OSC)
        self.nina = NinaClient(config.nina_base_url)
        # One PHD2 connection (its guide camera is on the RC16's OAG): the
        # RC16 agent owns it; the Piggy-600 agent gets the RC16 agent's
        # client (orchestrator) and sees it through a read-only view, so it
        # neither opens a second connection nor redoes the scale / RMS work
        # nor can send a command. Without a shared client a non-RC16 agent
        # opens its own connection, still read-only.
        self._phd2_owned = phd2 is None
        self._phd2_client = phd2 if phd2 is not None else PHD2Client(
            config.phd2_host, config.phd2_port, config=config)
        self.phd2 = (self._phd2_client if rig == "rc16"
                     else ReadOnlyPHD2(self._phd2_client))
        if self._phd2_owned:
            self._phd2_client.quiet_reason_fn = self._phd2_quiet_reason
        self._rms_logged_at: float | None = None  # PS-70 RMS log rate limit
        self.bus = get_message_bus()
        self.state = TelescopeState(rig=rig)
        self._mount_log = None        # PS-67 mount log (RC16, owns the mount)
        self._events = None           # PS-67 night events (both rigs)
        self._last_pointing: dict = {}  # PS-67: previous sub's position
        self._running = False
        self._watch_dir = Path(config.image_watch_dir)
        # Nanny / escalation state
        self._consecutive_rejects = 0
        self._alerted: set[str] = set()  # de-duped alert keys
        # Cooling watchdog (cooler-stall recovery, built on first poll)
        self._cool_watch = None
        # Dew-heater watchdog state
        self._dew_last_set: float = 0.0
        self._dew_api_broken = False
        # Safety-monitor watchdog state
        self._safety_bad_since: float | None = None
        self._safety_bad_reads = 0  # consecutive Connected:False polls (debounce)
        self._safety_fix_attempts = 0
        self._safety_last_attempt: float = 0.0
        self._safety_last_escalate: float = 0.0
        self._safety_aborted = False
        self._safety_device_id = ""   # chooser Id last seen connected (learned)
        self._safety_idle = False     # watchdog parked (daytime, not armed)
        self._last_safe: bool | None = None  # last safety read (PS-91 D3)
        # PS-91 non-star lock guard (RC16 agent only; see _guard_tick)
        self.guard = None
        self._guard_ep: dict = {}        # kind -> open episode
        self._guard_cap = None
        self._guard_seq = 0
        self._guard_rates = None         # (RA, Dec) px/s at the current Dec
        self._guard_rates_at = 0.0
        self._guard_skip_note = None
        self._hotpix = None
        self._hotpix_mtime = None
        self._flip_running = False
        self._pier_last: str | None = None   # PS-92 passive post-flip check
        self._flip_at: float | None = None
        self.calmgr = None                   # PS-93 calibration manager (RC16)
        self.reauditor = None                # PS-89 settings re-audit (RC16)
        self.tuner = None                    # PS-90 guide-star tuner (RC16)
        self.viability = None                # PS-85 per-block guide-star check
        self._wheel_filter: str | None = None  # PS-90: NINA's filter (canonical)
        # PS-99: latched copies of the LIVE_KEYS (see _live_sync)
        self._live: dict = {}
        self._guard_recovering = 0       # recoveries in flight

    async def start(self):
        """Start the telescope agent and begin monitoring."""
        self._running = True
        logger.info("Telescope Agent starting on %s", platform.node())
        logger.info("Image watch directory: %s", self._watch_dir)

        # Register PHD2 update callback
        self.phd2.on_update(self._on_guiding_update)
        # PS-296: with another guide program (guider_app) nothing here may
        # talk to PHD2: no guard, calibration manager, audit, tuner,
        # viability check or pulse-refusal watch
        from photonscript.shared.guider import guider_app, uses_phd2
        phd2_on = uses_phd2(self.config)
        if not phd2_on:
            logger.info("%s agent: guider_app %s, PHD2 subsystems off",
                        getattr(self, "rig", "?"), guider_app(self.config))
        guard = (phd2_on and getattr(self, "rig", "rc16") == "rc16"
                 and getattr(self.config, "guard_enabled", True))
        if guard:
            self._guard_setup()
        if phd2_on:
            self._calmgr_setup()
            self._audit_setup()
            self._tuner_setup()
            self._viability_setup()

        # Launch monitoring tasks
        tasks = [
            asyncio.create_task(self._nina_poll_loop()),
            asyncio.create_task(self._safety_loop()),
            asyncio.create_task(self._phd2_monitor()),
            asyncio.create_task(self._file_watch_loop()),
            asyncio.create_task(self._state_broadcast_loop()),
            asyncio.create_task(self._heartbeat_loop()),
        ]
        if guard:
            tasks.append(asyncio.create_task(self._guard_loop()))
        if (phd2_on and getattr(self, "rig", "rc16") == "rc16"
                and int(getattr(self.config, "phd2_pulse_refusal_min", 3) or 0) > 0):
            tasks.append(asyncio.create_task(self._pulse_refusal_loop()))  # PS-167

        # Listen for commands from scheduler
        self.bus.subscribe("command", self._on_command)

        try:
            await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            logger.info("Telescope Agent shutting down")
        finally:
            await self.nina.close()
            if getattr(self, "_phd2_owned", True):   # never the shared one
                await getattr(self, "_phd2_client", self.phd2).disconnect()

    async def stop(self):
        self._running = False

    # ------------------------------------------------------------------
    # Nanny escalation
    # ------------------------------------------------------------------

    async def _escalate(self, key: str, message: str, severe: bool = False):
        """Escalation ladder: Pushover warn -> (optional) abort-to-safe.

        Alerts are de-duplicated by key. NINA's own Safety Monitor remains
        the hard weather backstop — this layer is quality control on top.
        """
        if key in self._alerted:
            return
        self._alerted.add(key)
        logger.warning("NANNY ALERT [%s] %s", key, message)
        # PS-212: a severe alarm is an act, except a run of rejected subs
        # while the night pilot acts on the sub doctor (its "needs a human"
        # push says the same thing with the cause and the fix)
        kind = "act" if severe else "info"
        if severe and key.startswith("rejects-"):
            try:
                from photonscript.scheduler.night_pilot import mode as pilot_mode
                if pilot_mode(self.config) != "off":
                    kind = "info"
            except Exception:  # noqa: BLE001
                pass
        await notify(self.config, message, title="PhotonScript NANNY",
                     priority=1 if severe else 0, kind=kind)
        if severe and self.config.auto_abort_on_severe:
            logger.warning("auto_abort_on_severe enabled — stopping sequence")
            await self.nina.stop_sequence()
            await notify(self.config, "Sequence stopped by nanny.", priority=1, kind="act", safety=True)

    async def _next_milestone(self) -> str:
        """Hours until the armer does its next thing (best-effort)."""
        try:
            import httpx
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(
                    f"http://localhost:{self.config.scheduler_port}/api/arm")
                d = r.json()
        except Exception:  # noqa: BLE001
            return ""
        now = datetime.utcnow()

        def hrs(iso):
            if not iso:
                return None
            delta = (datetime.fromisoformat(iso.rstrip("Z")) - now
                     ).total_seconds() / 3600
            return round(delta, 1) if delta > 0 else None

        state = d.get("state", "DISARMED")
        if state == "ARMED":
            h = hrs(d.get("preconfig_utc"))
            return f" Next: pre-config in {h}h." if h else ""
        if state == "RUNNING":
            hd = hrs(d.get("dusk_utc"))
            if hd:
                return f" Next: imaging starts in {hd}h."
            h = hrs(d.get("dawn_utc"))
            return f" {h}h of dark remaining until shutdown." if h else ""
        if state == "PAUSED_UNSAFE":
            h = hrs(d.get("dawn_utc"))
            return (f" Paused (unsafe); {h}h of dark left — resumes if safe, "
                    "makes safe at dawn." if h else "")
        return ""

    async def _heartbeat_loop(self):
        """Low-priority 'still alive' ping with time-to-next-milestone."""
        while self._running:
            await asyncio.sleep(self.config.heartbeat_minutes * 60)
            milestone = await self._next_milestone()
            await notify(
                self.config,
                f"Nanny alive. {self.state.images_captured_tonight} subs tonight, "
                f"state={self.state.session_state.value}.{milestone}",
                title="PhotonScript heartbeat",
                priority=-1,
             kind="info")

    # ------------------------------------------------------------------
    # Focuser reporting position 0 (2026-10-08: the RC16 EAF fell off USB,
    # NINA kept it Connected at Position 0 for days)
    # ------------------------------------------------------------------

    FOCUSER_ZERO_GRACE_S = 60   # position 0 this long while imaging -> page

    def _focuser_live_pos(self):
        """The poll loop's last focuser Position, or None when the focuser
        is not connected or was never read (only a connected 0 counts)."""
        f = getattr(self, "_focuser_info", None)
        if not f or f.get("Connected") is False:
            return None
        return f.get("Position")

    async def _focuser_zero_watch(self, focuser: dict | None) -> None:
        """One priority push per rig per night (key focuser-zero-<rig>-
        <night>, latched across restarts) when this rig's focuser reports
        Position 0 for FOCUSER_ZERO_GRACE_S while its NINA is imaging, plus a
        run event focuser_zero. Off with focuser_zero_alert. Never raises."""
        import time as _t
        try:
            if not getattr(self.config, "focuser_zero_alert", True):
                return
            from photonscript.scheduler.focuser_zero import is_zero_reading
            imaging = (getattr(self.state, "session_state", None)
                       == SessionState.IMAGING)
            if not (imaging and is_zero_reading(focuser)):
                self._focuser_zero_since = None
                return
            now = _t.monotonic()
            since = getattr(self, "_focuser_zero_since", None)
            if since is None:
                self._focuser_zero_since = now
                return
            if now - since < self.FOCUSER_ZERO_GRACE_S:
                return
            from photonscript.shared import phd2_store as store
            night = store.night_of(self.config)
            if getattr(self, "_focuser_zero_night", None) == night:
                return            # already handled this night (this process)
            self._focuser_zero_night = night
            await self._focuser_zero_alarm(focuser, night)
        except Exception as e:  # noqa: BLE001 - never stop the poll loop
            logger.warning("focuser-zero watch errored: %s", e)

    async def _focuser_zero_alarm(self, focuser: dict, night: str) -> None:
        from photonscript.scheduler.focuser_zero import ALERT_TITLE, alert_text
        from photonscript.shared import phd2_store as store
        from photonscript.shared.pushover import record
        rig = getattr(self, "rig", "rc16")
        msg = alert_text(self.config, rig, focuser,
                         getattr(self.state, "current_target", None))
        logger.warning("focuser at 0: %s", msg)
        try:
            from photonscript.shared.night_events import events_path
            store.append_jsonl(events_path(self.config, night), {
                "t": store.iso_z(datetime.utcnow()), "rig": rig,
                "src": "focuser", "kind": "focuser_zero", "value": 0,
                "detail": msg})
        except Exception as e:  # noqa: BLE001
            logger.warning("focuser-zero run event not written: %s", e)
        if store.alert_once(self.config, f"focuser-zero-{rig}-{night}"):
            await notify(self.config, msg, title=ALERT_TITLE, priority=1, kind="act")
        else:
            record(self.config, msg, title=ALERT_TITLE, priority=1,
                   reason="focuser-zero-once-per-night")

    # ------------------------------------------------------------------
    # Autofocus that keeps restarting without finishing (2026-10-08..11:
    # 55 AUTOFOCUS-STARTING, 54 points, no finish, no page for three nights)
    # ------------------------------------------------------------------

    AF_STALL_POLL_S = 120   # read NINA's event history this often (imaging)

    async def _af_stall_watch(self, focuser: dict | None) -> None:
        """While this rig's NINA is imaging, every AF_STALL_POLL_S read its
        event history (and the last AF report) and page once per rig per
        night (key af-stall-<rig>-<night>, latched across restarts) when
        af_stall_runs autofocus runs in a row ended with fewer than
        af_stall_min_points points or no completed fit. Runs cut by an
        unsafe roof or a sequence end do not count. Off with af_stall_alert.
        Read only (GETs); never raises."""
        import time as _t
        try:
            if not getattr(self.config, "af_stall_alert", True):
                return
            if (getattr(self.state, "session_state", None)
                    != SessionState.IMAGING):
                return
            now_m = _t.monotonic()
            last = getattr(self, "_af_stall_polled", None)
            if last is not None and now_m - last < self.AF_STALL_POLL_S:
                return
            self._af_stall_polled = now_m
            from photonscript.scheduler import af_stall
            from photonscript.shared import phd2_store as store
            now = datetime.utcnow()
            if getattr(self, "_af_watch_since", None) is None:
                self._af_watch_since = now
            reports = getattr(self, "_af_reports", None)
            if reports is None:
                reports = self._af_reports = {}
            try:
                rep = await self.nina.get_last_af()
                if af_stall.report_ok(rep) is not None:
                    reports[str(rep.get("Timestamp"))] = rep
            except Exception as e:  # noqa: BLE001 - no report is not a failure
                logger.debug("last-af read failed: %s", e)
            night = store.night_of(self.config, now)
            if getattr(self, "_af_stall_night", None) == night:
                return            # already handled this night (this process)
            events = await self.nina.get_event_history()
            runs = af_stall.tonight(self.config, af_stall.af_runs(
                events, list(reports.values())), night)
            n = int(getattr(self.config, "af_stall_runs", 3) or 3)
            m = int(getattr(self.config, "af_stall_min_points", 4) or 4)
            streak = af_stall.stall(runs, n, m, now=now,
                                    watching_since=self._af_watch_since)
            if not streak:
                return
            self._af_stall_night = night
            await self._af_stall_alarm(streak, focuser, night, m)
        except Exception as e:  # noqa: BLE001 - never stop the poll loop
            logger.warning("autofocus stall watch errored: %s", e)

    async def _af_stall_alarm(self, streak: list, focuser: dict | None,
                              night: str, min_points: int) -> None:
        from photonscript.scheduler import af_stall
        from photonscript.shared import phd2_store as store
        from photonscript.shared.pushover import record
        rig = getattr(self, "rig", "rc16")
        msg = af_stall.alert_text(self.config, rig, streak, focuser, min_points)
        logger.warning("autofocus stall: %s", msg)
        try:
            from photonscript.shared.night_events import events_path
            store.append_jsonl(events_path(self.config, night), {
                "t": store.iso_z(datetime.utcnow()), "rig": rig,
                "src": "autofocus", "kind": "af_stall", "value": len(streak),
                "detail": msg, **af_stall.summary(streak)})
        except Exception as e:  # noqa: BLE001
            logger.warning("autofocus stall run event not written: %s", e)
        # 2026-10-25: the RC16 on an unguided moon-fill carrier: info only
        # unless the Piggy-600's autofocus fails too (carrier_quiet)
        kind = "act"
        if rig == "rc16":
            try:
                from photonscript.scheduler.carrier_quiet import af_kind
                kind = af_kind(self.config, night, "act",
                               when=datetime.utcnow())
            except Exception:  # noqa: BLE001
                kind = "act"
        if kind != "act":
            record(self.config, msg, title=af_stall.ALERT_TITLE, priority=0,
                   reason="carrier-not-judged")
        elif store.alert_once(self.config, f"af-stall-{rig}-{night}"):
            await notify(self.config, msg, title=af_stall.ALERT_TITLE, priority=1, kind="act")
        else:
            record(self.config, msg, title=af_stall.ALERT_TITLE, priority=1,
                   reason="af-stall-once-per-night")

    # ------------------------------------------------------------------
    # Monitoring loops
    # ------------------------------------------------------------------

    COOL_ALERT_GRACE_S = 1200  # off-setpoint this long before the "cooling" alert

    async def _dew_heater_watchdog(self, camera: dict):
        """Cooler ON => window dew heater ON, always (2026-09-08 request).

        The heater draws a couple of watts; a fogged window in monsoon
        humidity costs a night. The driver does not reliably report heater
        state, so while the cooler is on we (re)assert the heater at most
        every 15 minutes. If the NINA API cannot switch it, escalate once
        via Pushover and stand down.
        """
        import time
        if self._dew_api_broken or not camera.get("CoolerOn"):
            return
        if self._cooling_hold(camera):  # PS-79: never after the dawn shutdown
            return
        if camera.get("HasDewHeater") is False:
            return  # this camera has no heater to switch (don't false-alarm)
        if camera.get("DewHeaterOn") is True:
            self._dew_last_set = time.monotonic()
            return
        if time.monotonic() - self._dew_last_set < 900:
            return
        try:
            await self.nina.set_dew_heater(True)
            self._dew_last_set = time.monotonic()
            logger.info("Dew-heater watchdog: heater ON asserted "
                        "(cooler is running)")
        except Exception as e:  # noqa: BLE001
            self._dew_api_broken = True
            logger.warning("Dew-heater watchdog: NINA API cannot switch the "
                           "heater (%s) — manual toggle needed", e)
            await self._escalate(
                "dew-heater",
                "Cooler is ON but the dew heater cannot be switched via the "
                "NINA API — turn it ON manually (Equipment > Camera).")

    SAFETY_POLL_S = 15         # dedicated safety loop cadence (independent poll)
    SAFETY_GRACE_S = 120       # tolerate a brief drop before acting
    SAFETY_FAST_ATTEMPTS = 5   # quick reconnects at poll pace, then steady retry
    SAFETY_RETRY_S = 60        # after the fast burst: keep RE-connecting every 60s
    SAFETY_SLOW_RETRY_S = 3600 # re-ESCALATE (Pushover) every 60 min while down
                               # (config safety_disconnect_repeat_min overrides)
    SAFETY_ABORT_AFTER_S = 300 # persistent-disconnect abort threshold (opt-in)
    SAFETY_QUIET_RECHECK_S = 300  # PS-151: re-check an unwatched rig every 5 min

    async def _safety_loop(self):
        """Run the safety-monitor watchdog on its OWN cadence, isolated from the
        camera/mount poll. A slow or failing NINA call elsewhere must never keep
        the reconnect from firing — the safety monitor is the one device that,
        left disconnected, lets the rig image a closed roof."""
        while self._running:
            try:
                await self._safety_monitor_watchdog()
            except Exception as e:  # noqa: BLE001 - never let this loop die
                logger.warning("safety loop iteration errored: %s", e)
            await asyncio.sleep(self.SAFETY_POLL_S)

    # Armer states in which a night is in progress (mirrors
    # photonscript.scheduler.armer.LIVE_STATES; a test keeps them in sync).
    # PS-152: LIVE, not ACTIVE: a watched sideloaded night (PS-136 WATCHING)
    # is a night too, so the cooler / dew / safety watchdogs and the guide
    # guard's "no night armed" check treat it as one.
    _ARMER_ACTIVE_STATES = ("ARMED", "RUNNING", "PAUSED_UNSAFE", "PAUSED_OPERATOR",
                            "WATCHING")

    def _armer_state(self) -> str | None:
        """The armer's persisted state, or None when there is no readable
        state file."""
        import json
        p = Path(getattr(self.config, "data_dir", ".")) / "armer_state.json"
        try:
            return json.loads(p.read_text(encoding="utf-8")).get("state")
        except Exception:  # noqa: BLE001
            return None

    def _phd2_quiet_reason(self) -> str | None:
        """2026-10-16: why a PHD2 connect failure is not worth a WARNING
        now (armer DISARMED / COMPLETE, or the armed night is unguided), or
        None (a guided night, or no readable armer state: keep warning)."""
        st = self._armer_state()
        if st is None:
            return None
        if st not in self._ARMER_ACTIVE_STATES:
            return f"armer {st}"
        from photonscript.scheduler.armer import armer_guided_now
        return None if armer_guided_now(self.config) else "unguided night"

    def _cooling_hold(self, camera: dict | None = None) -> str | None:
        """PS-79: why the cooler / dew watchdogs must leave the camera alone,
        or None.

        After the dawn shutdown (armer COMPLETE) or a disarm the rig is shut
        down until the next arm: NINA's WarmCamera keeps the TEC on for up to
        15 min while it warms, and the watchdogs used to read that as "cooler
        on" and turn the dew heater back on, alert "cooler on at the wrong
        setpoint" and even reconnect and re-cool the camera. No armer state
        file at all keeps the old behavior (nothing says the rig is shut
        down). The camera's own setpoint is deliberately NOT used to spot a
        warm: a wrong setpoint while armed is exactly what the cooling alert
        must still report."""
        st = self._armer_state()
        if st is not None and st not in self._ARMER_ACTIVE_STATES:
            return f"armer {st} (shut down until the next arm)"
        return None

    def _log_hold(self, why: str | None) -> None:
        if why and why != getattr(self, "_hold_logged", None):
            logger.info("Cooler/dew watchdogs standing down [%s]: %s",
                        getattr(self, "rig", "rc16"), why)
        self._hold_logged = why

    def _armer_active(self) -> bool:
        """True when the scheduler's armer has a night in progress. Read from
        its persisted state file so this works in any run mode."""
        import json
        p = Path(getattr(self.config, "data_dir", ".")) / "armer_state.json"
        try:
            state = json.loads(p.read_text(encoding="utf-8")).get("state")
        except Exception:  # noqa: BLE001 - no file / unreadable = not armed
            return False
        return state in self._ARMER_ACTIVE_STATES

    def _safety_watch_needed(self) -> bool:
        """The reconnect watchdog only matters when the rig could be imaging:
        a night is armed, or the sun is down. In daylight with nothing armed
        it stays out of the way (no reconnect cycling while you swap devices
        in NINA, no DISCONNECTED pushes about a monitor nobody is using)."""
        if self._armer_active():
            return True
        from datetime import timezone
        from photonscript.shared.pushover import sun_altitude_deg
        try:
            lat = float(self.config.observatory_lat)
            lon = float(self.config.observatory_lon)
        except (AttributeError, TypeError, ValueError):
            return True  # unknown site: stay on (fail safe)
        alt = sun_altitude_deg(lat, lon, datetime.now(timezone.utc))
        return alt <= float(getattr(self.config, "safety_watchdog_sun_alt_deg", -3.0))

    def _rig_nina_label(self) -> str:
        """'NINA #1 (RC16)' / 'NINA #2 (Piggy-600)' for pushes."""
        from photonscript.shared.rigs import PIGGYBACK, rig_label
        rig = getattr(self, "rig", "rc16")
        n = 2 if rig == PIGGYBACK else 1
        return f"NINA #{n} ({rig_label(self.config, rig)})"

    async def _safety_unwatched_reason(self, nina_down: bool) -> str | None:
        """PS-151: why this rig's DISCONNECTED push should be a once-a-night
        note instead of the hourly SEVERE reminder, or None to keep the
        reminder.

        2026-10-02/03 the nanny pushed "Safety monitor DISCONNECTED" every
        hour for NINA #2 while NINA #2 was not running at all. The hourly
        reminder is kept whenever the rig is expected to be imaging:
          - tonight has a sideload (PS-123) for this rig,
          - RC16 only: the armer has a night in progress (armed, running,
            paused or watching), or
          - this rig's NINA answers and runs a sequence (a hand-started night
            or the armer's piggyback companion), or its sequence state cannot
            be read (fail safe).
        Otherwise (NINA unreachable, or up and idle with nothing planned for
        this rig) nobody is relying on that monitor tonight."""
        from photonscript.shared.rigs import RC16
        rig = getattr(self, "rig", "rc16")
        try:
            from photonscript.scheduler.auto_armer import sideload_tonight
            if sideload_tonight(self.config, rig=rig):
                return None
        except Exception:  # noqa: BLE001 - unreadable events: fail safe
            return None
        if rig == RC16:
            st = self._armer_state()
            if st in self._ARMER_ACTIVE_STATES or st == "WATCHING":
                return None
        label = self._rig_nina_label()
        if nina_down:
            return f"{label} is not running"
        # The scheduler's reader (/sequence/state, else /sequence/json), the
        # one the auto-arm guard and the PS-136 watch already use live.
        try:
            from photonscript.scheduler.sideload import (nina_running,
                                                         read_sequence_state)
            tree, _err = await read_sequence_state(self.config.nina_base_url)
        except Exception:  # noqa: BLE001 - can't tell: keep the reminder
            return None
        if tree is None or nina_running(tree):
            return None  # unreadable (fail safe) or imaging
        return f"{label} is not running a sequence and nothing is planned for it"

    def _safety_reset(self) -> None:
        self._safety_bad_since = None
        self._safety_bad_reads = 0
        self._safety_fix_attempts = 0
        self._safety_last_attempt = 0.0
        self._safety_last_escalate = 0.0
        self._safety_aborted = False
        self._alerted.discard("safety-disconnected")

    def _safety_target_id(self) -> str:
        """Which monitor a reconnect should name: the configured pin for this
        rig, else the device last seen connected, else '' (NINA's selection)."""
        return ((getattr(self.config, "safety_monitor_device_id", "") or "").strip()
                or getattr(self, "_safety_device_id", "") or "")

    async def _safety_connect(self) -> None:
        target = self._safety_target_id()
        if not target:
            await self.nina.connect_safety()
            return
        try:
            await self.nina.connect_safety(target)
        except Exception as e:  # noqa: BLE001 - pinned Id gone? fall back
            logger.warning("Safety-monitor watchdog: connect to %s failed (%s) — "
                           "falling back to NINA's selected device", target, e)
            await self.nina.connect_safety()

    async def _safety_monitor_watchdog(self):
        """Keep the NINA safety monitor CONNECTED all night — a disconnected
        monitor is as dangerous as bad weather, because the sequence goes
        blind to the sky.

        2026-09-09/11/13 lessons: the ASCOM Alpaca monitor ("AARO Safety Obs 2")
        is slow (poll cycles routinely run 2-10 s against a 2 s interval) and
        NINA eventually drops it on a Connected-property error (seen 2026-09-13
        01:33). The watchdog: reconnects fast at first, then keeps RE-connecting
        every 60 s for the rest of the night (never backs off to 30-min gaps, so
        it recovers within ~1 min of the device coming back); on a stubborn drop
        it cycles disconnect->connect to clear a wedged ASCOM handle; escalates
        SEVERE and re-alerts every 30 min while still down; and — if
        safety_disconnect_aborts is set — stops a RUNNING sequence blind too long.
        """
        import time
        from photonscript.shared.models import SessionState
        if not self._safety_watch_needed():
            if not getattr(self, "_safety_idle", False):
                logger.info("Safety-monitor watchdog idle [%s]: sun up and "
                            "nothing armed", getattr(self, "rig", "rc16"))
                self._safety_idle = True
            self._safety_reset()
            return
        if getattr(self, "_safety_idle", False):
            logger.info("Safety-monitor watchdog active [%s]",
                        getattr(self, "rig", "rc16"))
            self._safety_idle = False
        nina_down = False
        try:
            info = await self.nina.get_safety_info()
        except Exception as _e:  # noqa: BLE001 - NINA itself unreachable
            nina_down = True
            # NINA down = we are BLIND to safety — at least as bad as a
            # disconnected monitor. Don't return mute: log (once, on transition)
            # and fall into the same escalation path so sustained blindness
            # alerts. The grace period still absorbs brief NINA blips.
            if self._safety_bad_since is None:
                logger.warning("Safety-monitor watchdog: NINA unreachable (%s) "
                               "— treating as safety-blind", _e)
            info = {"Connected": False}

        self._last_safe = (bool(info["IsSafe"]) if info.get("Connected")
                           and info.get("IsSafe") is not None else None)
        if info.get("Connected"):
            dev = info.get("DeviceId") or ""
            if dev and dev != getattr(self, "_safety_device_id", ""):
                logger.info("Safety-monitor watchdog [%s]: tracking %s",
                            getattr(self, "rig", "rc16"), dev)
                self._safety_device_id = dev
            if self._safety_bad_since is not None:
                logger.info("Safety-monitor watchdog: monitor connected again")
            self._safety_bad_since = None
            self._safety_bad_reads = 0
            self._safety_fix_attempts = 0
            self._safety_last_attempt = 0.0
            self._safety_last_escalate = 0.0
            self._safety_aborted = False
            self._alerted.discard("safety-disconnected")
            return

        # Debounce: require Connected:False on 2 consecutive SAFETY_POLL_S polls
        # before latching _safety_bad_since, so one racy/slow AlpacaDynamic3 read
        # can't start the down-clock or arm remediation. A single blip returns
        # early; SAFETY_GRACE_S still absorbs longer drops before any action.
        self._safety_bad_reads = getattr(self, "_safety_bad_reads", 0) + 1
        if self._safety_bad_reads < 2:
            return  # first bad read — treat as transient, wait for confirmation
        now = time.monotonic()
        if self._safety_bad_since is None:
            self._safety_bad_since = now
            return
        down_s = now - self._safety_bad_since
        if down_s < self.SAFETY_GRACE_S:
            return  # brief blip — don't act yet

        # --- escalate (severe), and repeat every 30 min while still down ----
        repeat_s = 60 * float(getattr(self.config, "safety_disconnect_repeat_min",
                                      self.SAFETY_SLOW_RETRY_S / 60))
        if now - self._safety_last_escalate >= repeat_s:
            self._safety_last_escalate = now
            why = await self._safety_unwatched_reason(nina_down)
        else:
            why = ""
        if why:
            # PS-151: rig not expected to image tonight. One informational
            # push per night, then re-check every SAFETY_QUIET_RECHECK_S so
            # the hourly reminder starts promptly if the rig joins the night.
            self._safety_last_escalate = (now - repeat_s
                                          + self.SAFETY_QUIET_RECHECK_S)
            from photonscript.shared.phd2_store import night_of
            await self._escalate(
                f"safety-unwatched:{night_of(self.config)}",
                f"{why}; its safety monitor is not watched tonight "
                f"(disconnected {int(down_s // 60)} min). No hourly reminders "
                "unless it starts imaging.")
        elif why is None:
            self._alerted.discard("safety-disconnected")  # allow re-fire
            await self._escalate(
                "safety-disconnected",
                f"Safety monitor DISCONNECTED for {int(down_s // 60)} min — the "
                "sequence is blind to weather and may image a closed roof. "
                "Auto-reconnect is running; if it persists, reconnect it in "
                "NINA (Equipment > Safety Monitor).", severe=True)

        # --- reconnect: fast burst, then keep trying every 60s (never give up) -
        interval = 0 if self._safety_fix_attempts < self.SAFETY_FAST_ATTEMPTS \
            else self.SAFETY_RETRY_S
        if now - self._safety_last_attempt >= interval:
            self._safety_last_attempt = now
            self._safety_fix_attempts += 1
            try:
                # After the first plain attempt, cycle disconnect->connect: a
                # wedged ASCOM handle (the Connected-property error NINA hit)
                # often needs a clean drop before it will re-attach.
                if self._safety_fix_attempts > 1:
                    try:
                        await self.nina.disconnect_safety()
                        await asyncio.sleep(1)
                    except Exception:  # noqa: BLE001 - best effort
                        pass
                await self._safety_connect()
                # The slow AlpacaDynamic3 driver often still reads
                # Connected:False for a few seconds right after a SUCCESSFUL
                # connect. Don't trust a single immediate read — poll over a
                # short settle window before declaring the reconnect failed,
                # otherwise a good reconnect never clears _safety_bad_since and
                # the watchdog re-cycles the monitor every 60 s.
                ok = False
                for _ in range(4):  # ~ up to 6 s for the slow Alpaca driver
                    await asyncio.sleep(1.5)
                    try:
                        if (await self.nina.get_safety_info()).get("Connected"):
                            ok = True
                            break
                    except Exception:  # noqa: BLE001
                        pass
                if ok:
                    logger.info("Safety-monitor watchdog: reconnected on "
                                "attempt %d", self._safety_fix_attempts)
                    await self._escalate(
                        "safety-reconnected",
                        "Safety monitor was disconnected and has been "
                        "auto-reconnected — the sequence can see weather again.")
                    self._safety_bad_since = None
                    self._safety_bad_reads = 0
                    self._safety_fix_attempts = 0
                    self._safety_last_escalate = 0.0
                    self._safety_aborted = False
                    self._alerted.discard("safety-disconnected")
                    return
            except Exception as e:  # noqa: BLE001
                logger.warning("Safety-monitor watchdog: reconnect attempt %d "
                               "failed: %s", self._safety_fix_attempts, e)

        # --- last resort: stop a sequence that has been blind too long ------
        if (getattr(self.config, "safety_disconnect_aborts", False)
                and not self._safety_aborted
                and self.state.session_state == SessionState.IMAGING
                and down_s >= self.SAFETY_ABORT_AFTER_S):
            self._safety_aborted = True
            logger.warning("safety_disconnect_aborts: stopping sequence — "
                           "safety monitor blind for %ds while imaging",
                           int(down_s))
            try:
                await self.nina.stop_sequence()
            except Exception as e:  # noqa: BLE001
                logger.error("safety-abort stop_sequence failed: %s", e)
            await self._escalate(
                "safety-abort",
                "Sequence STOPPED: the safety monitor was disconnected while "
                "imaging and could not be recovered — imaging blind is worse "
                "than losing the night. Reconnect it in NINA and re-arm.",
                severe=True)

    async def _sequence_warming(self) -> str | None:
        """PS-327: has this rig's NINA sequence reached its Warm Camera step?
        Not asked while ARMED: before tonight's dispatch NINA can still hold
        last night's finished sequence, and pre-cool must be watched."""
        from photonscript.shared import cooler_recovery as cr
        if self._armer_state() == "ARMED":
            return None
        return await cr.sequence_warming(self.config.nina_base_url)

    async def _cooling_watchdog(self, camera: dict):
        """Cooler-stall recovery (shared.cooler_recovery), one per rig.

        Observed 2026-07-03..05 (OGMA reported CoolerOn with 0 % power, the
        sensor never left ambient) and 2026-10-16 (both cameras at 32 to 35
        C with the cooler effectively off after the evening Cool Camera
        failed; the cooler gate skipped every block). While the armer
        expects cooling (ARMED / RUNNING / PAUSED_* / WATCHING in the cold
        window) a stall over cooler_stall_window_min (cooler off, TEC power
        near 0, or the sensor not dropping) disconnects and reconnects THIS
        rig's camera and cools again: never while it is exposing, at most
        cooler_stall_max_attempts a night, cooler_stall_spacing_min apart,
        one Pushover per attempt result."""
        from photonscript.shared import cooler_recovery as cr
        watch = getattr(self, "_cool_watch", None)
        if watch is None:
            watch = cr.CoolerStallWatch(
                self.config, getattr(self, "rig", "rc16"),
                _AgentCameraPort(self.nina),
                setpoint=float(self.config.camera_setpoint_c),
                cool_minutes=float(getattr(self.config, "cool_ramp_minutes", 0.0)),
                source="watchdog",
                notify_fn=lambda *a, **k: notify(*a, **k),
                sleep=lambda s: asyncio.sleep(s),
                warming_fn=self._sequence_warming)
            self._cool_watch = watch
        expected, _why = cr.cooling_expected(self.config)
        try:
            await watch.tick(camera, expected)
        except Exception as e:  # noqa: BLE001 - never stop the poll loop
            logger.warning("cooler recovery [%s] errored: %s",
                           getattr(self, "rig", "rc16"), e)

    SEQ_POLL_EVERY = 3   # PS-174: /sequence/json on every 3rd 5 s cycle

    async def _nina_poll_loop(self):
        """Poll NINA for equipment state every few seconds."""
        while self._running:
            try:
                self._live_sync()   # PS-99: pick up System page saves
            except Exception as e:  # noqa: BLE001 - never stop the poll
                logger.warning("PS-99 config sync failed: %s", e)
            try:
                # Get camera info
                camera = await self.nina.get_camera_info()
                self.state.camera_temp_c = _finite(camera.get("Temperature"))
                self.state.camera_cooling_on = camera.get("CoolerOn", False)

                # Cooling watch: cooler on but sensor off-setpoint (the 0°C
                # incident). Must PERSIST past COOL_ALERT_GRACE_S: a normal
                # cool-down takes minutes and used to be indistinguishable.
                # (This loop only started receiving real data on 2026-09-26,
                # when the client moved to the ninaAPI v2 /info endpoints.)
                import time as _t
                hold = self._cooling_hold(camera)  # PS-79
                self._log_hold(hold)
                off = (not hold and self.state.camera_cooling_on
                       and self.state.camera_temp_c is not None
                       and abs(self.state.camera_temp_c - self.config.camera_setpoint_c)
                       > self.config.cooling_tolerance_c)
                if not off:
                    self._cool_off_since = None
                elif getattr(self, "_cool_off_since", None) is None:
                    self._cool_off_since = _t.monotonic()
                elif _t.monotonic() - self._cool_off_since >= self.COOL_ALERT_GRACE_S:
                    await self._escalate(
                        "cooling",
                        f"Sensor at {self.state.camera_temp_c:.1f}C with cooler on for "
                        f"{self.COOL_ALERT_GRACE_S // 60} min — setpoint is "
                        f"{self.config.camera_setpoint_c:.1f}C",
                    )
                await self._cooling_watchdog(camera)
                await self._dew_heater_watchdog(camera)
                # NB: the safety-monitor watchdog runs in its OWN loop
                # (_safety_loop), NOT here — so a slow/failing camera or mount
                # poll can never skip the safety reconnect (2026-09-13 lesson:
                # the monitor dropped at 01:33 and nothing reattempted it).

                # Get mount info. PS-67: only the rig whose NINA owns the
                # mount reads it (NINA #2 has none, and its zeros used to
                # overwrite the RC16's position in /api/status).
                from photonscript.shared.rigs import rig_devices
                if "mount" in rig_devices(getattr(self, "rig", "rc16")):
                    mount = await self.nina.get_mount_info()
                    # 2026-10-16: a disconnected mount reports 0.0 RA / Dec
                    # and NaN alt / az: RA / Dec unknown (None), never 0.0
                    from photonscript.shared.json_safe import finite_or_none
                    conn = mount.get("Connected")
                    known = conn is None or bool(conn)
                    self.state.mount_ra = (finite_or_none(mount.get("RightAscension"))
                                           if known else None)
                    self.state.mount_dec = (finite_or_none(mount.get("Declination"))
                                            if known else None)
                    self.state.mount_tracking = mount.get("Tracking", False)
                    # PS-91 / PS-92: park, slew and pier side for the guard
                    self.state.mount_at_park = mount.get("AtPark")
                    self.state.mount_slewing = mount.get("Slewing")
                    self.state.mount_side_of_pier = _pier_side(mount.get("SideOfPier"))
                    # PS-121: alt / az and Connected for /api/status
                    # alt / az: NaN when unknown (None); a finite value is
                    # kept (PS-121 shows it with the Connected flag)
                    self.state.mount_alt = finite_or_none(mount.get("Altitude"))
                    self.state.mount_az = finite_or_none(mount.get("Azimuth"))
                    self.state.mount_connected = None if conn is None else bool(conn)
                    self._log_mount(mount)
                    await self._split_guard(mount)   # PS-27

                if getattr(self, "rig", "rc16") == "rc16":
                    await self._poll_filter()   # PS-90
                    await self._poll_nina_guider()   # PS-296

                # Get focuser info
                focuser = {}
                try:
                    focuser = await self.nina.get_focuser_info()
                    self.state.focuser_position = focuser.get("Position")
                    self._focuser_info = focuser
                except Exception:
                    self._focuser_info = None
                await self._focuser_zero_watch(focuser)
                await self._af_stall_watch(focuser)
                # PS-182: cooler history (temp, TEC power, focuser temp as
                # the ambient proxy) for the darks window chooser; throttled
                # to cooler_history_sample_s, never raises
                from photonscript.scheduler.cooler_history import record
                record(self.config, getattr(self, "rig", "rc16"), camera,
                       focuser_temp=(focuser or {}).get("Temperature"),
                       source="agent")

                # Get sequence status. PS-174: /sequence/json is the heaviest
                # ninaAPI read (the whole container tree), so it runs every
                # SEQ_POLL_EVERY-th cycle (15 s), not every 5 s.
                n = getattr(self, "_seq_poll_n", 0)
                self._seq_poll_n = n + 1
                if n % self.SEQ_POLL_EVERY:
                    self.state.updated_at = datetime.utcnow()
                    await asyncio.sleep(5)
                    continue
                seq = await self.nina.get_sequence_status()
                status = seq.get("State", "IDLE").upper()
                state_map = {
                    "IDLE": SessionState.IDLE,
                    "RUNNING": SessionState.IMAGING,
                    "PAUSED": SessionState.PAUSED,
                }
                self.state.session_state = state_map.get(status, SessionState.IDLE)
                self._flip_running = bool(seq.get("MeridianFlip", False))
                self._log_event("nina", "instruction", seq.get("Running") or "")

                # Current target from sequence
                current = seq.get("CurrentTarget")
                if current:
                    self.state.current_target = current.get("Name")

                self.state.updated_at = datetime.utcnow()

            except Exception as e:
                logger.debug("NINA poll error (may not be running): %s", e)

            await asyncio.sleep(5)

    def _log_mount(self, mount: dict) -> None:
        """PS-67: append a mount-log line on a change (never raises)."""
        if not getattr(self.config, "mount_log_enabled", True):
            return
        try:
            if getattr(self, "_mount_log", None) is None:
                from photonscript.shared.mount_log import MountLogger
                self._mount_log = MountLogger(self.config, getattr(self, "rig", "rc16"))
            self._mount_log.observe(mount)
        except Exception as e:  # noqa: BLE001
            logger.debug("mount log skipped: %s", e)

    async def _split_guard(self, mount: dict) -> None:
        """PS-27: feed the shared motion tracker (the Piggy-600 settle gate
        reads it) and, with piggyback_abort_on_move on, abort the
        Piggy-600's current OSC light on a slew / flip / jump. Talks only
        to NINA #2; never raises."""
        try:
            from photonscript.scheduler.split_guard import on_rc16_mount
            await on_rc16_mount(self.config, mount)
        except Exception as e:  # noqa: BLE001
            logger.debug("split guard skipped: %s", e)

    def _log_event(self, src: str, kind: str, value, **extra) -> None:
        """PS-67: append a night-timeline event on a change (never raises)."""
        try:
            if getattr(self, "_events", None) is None:
                from photonscript.shared.night_events import EventLog
                self._events = EventLog(self.config, getattr(self, "rig", "rc16"))
            if kind == "rms":
                self._events.rms(value, extra.get("units") or "px")
            else:
                self._events.change(src, kind, value, **extra)
        except Exception as e:  # noqa: BLE001
            logger.debug("night event skipped: %s", e)

    async def _phd2_monitor(self):
        """Connect to PHD2 and monitor guiding events. A shared client (the
        Piggy-600 agent reading the RC16 agent's) is run by its owner: no
        second connection, scale refresh or event loop here. PS-296: no
        PHD2 at all when guider_app is another program."""
        from photonscript.shared.guider import uses_phd2
        if not uses_phd2(self.config):
            return
        if not getattr(self, "_phd2_owned", True):
            logger.info("%s agent: PHD2 read-only through the RC16 agent's "
                        "connection", getattr(self, "rig", "?"))
            return
        client = getattr(self, "_phd2_client", self.phd2)
        while self._running:
            connected = await client.connect()
            if connected:
                await client.refresh_pixel_scale()
                await client.refresh_exposure()   # PS-90
            if connected:
                loop_task = await client.start_event_loop()
                if getattr(self, "calmgr", None) is not None:
                    # PS-93: is the active calibration still PHD2's?
                    self.calmgr.connected()
                await loop_task
            # Reconnect after delay
            await asyncio.sleep(10)

    NINA_GUIDE_KEEP_S = 3 * 3600   # PS-296: NINA guider samples kept

    async def _poll_nina_guider(self) -> None:
        """PS-296: with a guide program other than PHD2 (guider_app), the
        guider state and RMS come from NINA's /equipment/guider/info on each
        poll: state.guiding (the sub's guide_state) and a sample list the
        per-sub RMS is taken from (shared.guider.window_rms). PHD2: nothing
        here (its event monitor feeds both). Never raises."""
        from photonscript.shared.guider import nina_view, uses_phd2
        if uses_phd2(self.config):
            return
        import time as _t
        try:
            v = nina_view(await self.nina.get_guider_info())
        except Exception as e:  # noqa: BLE001
            logger.debug("NINA guider poll skipped: %s", e)
            return
        if not v["readable"]:
            return
        from photonscript.shared.models import GuidingMetrics, GuidingState
        state = GuidingState(v["state"])
        tot = v["rms_total_arcsec"]
        self.state.guiding = GuidingMetrics(
            state=state, rms_ra_arcsec=v["rms_ra_arcsec"],
            rms_dec_arcsec=v["rms_dec_arcsec"], rms_total_arcsec=tot,
            units="arcsec" if tot is not None else "px")
        now = _t.time()
        samples = getattr(self, "_nina_guide_samples", None)
        if samples is None:
            samples = self._nina_guide_samples = []
        samples.append((now, v["state"], tot))
        cut = now - self.NINA_GUIDE_KEEP_S
        while samples and samples[0][0] < cut:
            samples.pop(0)
        if v["state"] != getattr(self, "_nina_guide_last", None):
            self._nina_guide_last = v["state"]
            self._log_event("guider", "guider", v["state"])

    # PS-70: judge guide RMS only on a real window of guide steps (30 steps is
    # about a minute at 2 s exposures), and log the breach at most every 5 min.
    RMS_MIN_SAMPLES = 30
    RMS_LOG_EVERY_S = 300

    async def _on_guiding_update(self, metrics: GuidingMetrics):
        """Called when PHD2 reports updated guiding metrics.

        The threshold (quality_tracking_rms_max) is TOTAL RMS in ARCSEC. It is
        only compared while PHD2 is actually guiding, over a full window, and
        only when the guide pixel scale is known: a pixel number is never
        compared with an arcsec threshold (the pre-PS-70 bug: "Guide RMS 98\""
        was 98 guide pixels). Both rigs' agents watch the same PHD2, so only
        the RC16 agent (the guide camera is on its OAG) logs and pushes."""
        self.state.guiding = metrics
        if getattr(self, "rig", "rc16") != "rc16":
            return
        try:  # PS-27: PHD2 settling, for the Piggy-600 settle gate
            import time as _t
            from photonscript.shared.mount_motion import TRACKER
            TRACKER.observe_guider(bool(getattr(self.phd2, "settling", False)),
                                   _t.time())
        except Exception:  # noqa: BLE001
            pass
        # PS-67: guider state changes and a 60 s RMS sample for the timeline
        _gs = str(getattr(metrics.state, "value", metrics.state) or "").lower()
        self._log_event("phd2", "guider", _gs)
        if _gs == "guiding" and metrics.samples:
            if metrics.units == "arcsec" and metrics.rms_total_arcsec is not None:
                self._log_event("phd2", "rms", metrics.rms_total_arcsec,
                                units="arcsec")
            else:
                self._log_event("phd2", "rms", metrics.rms_total_px, units="px")
        if str(getattr(metrics.state, "value", metrics.state)).lower() != "guiding":
            return
        if metrics.samples < self.RMS_MIN_SAMPLES:
            return
        if metrics.units != "arcsec" or metrics.rms_total_arcsec is None:
            return
        limit = float(self.config.quality_tracking_rms_max)
        if metrics.rms_total_arcsec <= limit:
            return
        import time as _t
        now = _t.monotonic()
        if self._rms_logged_at is None or now - self._rms_logged_at >= self.RMS_LOG_EVERY_S:
            self._rms_logged_at = now
            logger.warning("Guiding RMS %s exceeds threshold %.2f\"",
                           guide_rms_text(metrics), limit)
        await self._escalate(
            f"rms-{datetime.utcnow():%Y%m%d%H}",  # re-alert at most hourly
            f"Guide RMS {guide_rms_text(metrics)} over threshold {limit:.2f}\"",
        )

    # ------------------------------------------------------------------
    # PS-91 non-star lock guard
    # ------------------------------------------------------------------

    GUARD_TICK_S = 60
    GUARD_RATES_EVERY_S = 600
    GUARD_CLOSE_TICKS = 2   # clean ticks before an episode closes

    def _guard_setup(self) -> None:
        from photonscript.telescope_agent.guard_recovery import RecoveryCap
        from photonscript.telescope_agent.guide_guard import NonStarLockGuard
        self.guard = NonStarLockGuard(self.config, hotpix=self._load_hotpix())
        self._guard_cap = RecoveryCap()
        self.phd2.on_event(self._on_phd2_event)

    def _calmgr_setup(self) -> None:
        """PS-93: the calibration manager listens on the RC16 agent only
        (the guide camera is on its OAG)."""
        if getattr(self, "rig", "rc16") != "rc16":
            return
        from photonscript.telescope_agent.phd2_calmanager import CalManager
        self.calmgr = CalManager(self.config, self.phd2, self.nina)
        self.calmgr.attach()

    def _audit_setup(self) -> None:
        """PS-89: re-audit PHD2's settings 60 s after a ConfigurationChange
        (RC16 agent only); pushes only a new FAIL while a night is armed."""
        if getattr(self, "rig", "rc16") != "rc16":
            return
        from photonscript.scheduler.phd2_audit import ReAuditor
        # PS-66: push only for an armed GUIDED night (still records otherwise)
        from photonscript.scheduler.armer import armer_guided_now
        self.reauditor = ReAuditor(self.config,
                                   armed_fn=lambda: armer_guided_now(self.config))
        self.phd2.on_event(self.reauditor.on_event)

    def _tuner_setup(self) -> None:
        """PS-90: the guide-star tuner runs in the RC16 agent only (the guide
        camera is on its OAG); phd2_tune_mode=off leaves it out entirely."""
        if getattr(self, "rig", "rc16") != "rc16":
            return
        from photonscript.telescope_agent.guide_tuner import GuideStarTuner, tune_mode
        if tune_mode(self.config) == "off":
            return
        self.tuner = GuideStarTuner(self.config, self.phd2, context_fn=self._tuner_context)
        self.tuner.attach()

    # PS-99: agent-read keys a System page save applies live (the web app
    # shares this config object in full mode). selftest_on_fail is read by
    # pulse_selftest itself, latched per run there.
    LIVE_KEYS = ("guard_auto_recover", "guard_on_fail", "phd2_tune_mode")

    def _live_busy(self) -> str | None:
        """Why a changed LIVE_KEY must wait (None = apply now): a guard
        recovery or a pulse self-test is in progress."""
        from photonscript.telescope_agent import phd2_ops
        if getattr(self, "_guard_recovering", 0):
            return "guard recovery"
        owner = phd2_ops.owner()
        if owner in ("guard", "selftest"):
            return f"PHD2 held by {owner}"
        return None

    def _live_sync(self) -> None:
        """PS-99: copy the LIVE_KEYS from the config into the latch, unless a
        recovery or self-test is running (then the change applies at the
        next sync after it finishes). Turning phd2_tune_mode on from off
        builds the tuner that startup left out."""
        if not hasattr(self, "_live"):
            self._live = {}
        if self._live and self._live_busy():
            return
        changed = []
        for k in self.LIVE_KEYS:
            v = getattr(self.config, k, None)
            if k in self._live and self._live[k] != v:
                changed.append(k)
                logger.info("PS-99 config %s: %r -> %r (applied live)",
                            k, self._live[k], v)
            self._live[k] = v
        if ("phd2_tune_mode" in changed and getattr(self, "tuner", None) is None
                and getattr(self, "_running", False)):
            self._tuner_setup()
            if self.tuner is not None and getattr(self, "viability", None) is not None:
                self.viability.tuner = self.tuner

    def _live_get(self, key: str, default=None):
        """A LIVE_KEY's latched value (the config's on first use)."""
        if key not in getattr(self, "_live", {}):
            self._live_sync()
        v = self._live.get(key)
        return default if v is None else v

    def _viability_setup(self) -> None:
        """PS-85: the per-block guide-star check runs in the RC16 agent only;
        guide_block_mode=off leaves it out entirely."""
        if getattr(self, "rig", "rc16") != "rc16":
            return
        from photonscript.scheduler.guide_blocks import block_mode
        if block_mode(self.config) == "off":
            return
        from photonscript.telescope_agent.guide_viability import ViabilityMonitor
        self.viability = ViabilityMonitor(self.config, self.phd2,
                                          context_fn=self._tuner_context,
                                          tuner=getattr(self, "tuner", None))
        self.viability.attach()

    def _tuner_context(self) -> dict:
        """What the tuner needs from the agent (None = unknown)."""
        return {"target": self.state.current_target,
                "filter": getattr(self, "_wheel_filter", None) or (
                    self.state.current_filter.value if self.state.current_filter else None),
                "mount_ra": self.state.mount_ra, "mount_dec": self.state.mount_dec,
                "slewing": bool(self.state.mount_slewing),
                "flip": bool(getattr(self, "_flip_running", False)),
                "guard_open": bool((getattr(self, "_guard_ep", None) or {}).get("non_star"))}

    async def _poll_filter(self) -> None:
        """PS-90: the RC16 filter now (NINA's filter wheel), canonical name;
        a change goes to the tuner (the OAG sits behind the wheel)."""
        try:
            fw = await self.nina.get_filter_wheel_info() or {}
        except Exception as e:  # noqa: BLE001
            logger.debug("filter wheel poll failed: %s", e)
            return
        sel = fw.get("SelectedFilter")
        name = (sel.get("Name") if isinstance(sel, dict) else sel) or None
        if not name:
            return
        name = self.config.reverse_filter_map().get(str(name), str(name))
        if name != getattr(self, "_wheel_filter", None):
            self._wheel_filter = name
            if getattr(self, "tuner", None) is not None:
                self.tuner.filter_changed(name)
            if getattr(self, "viability", None) is not None:
                self.viability.filter_changed(name)   # PS-85

    def _load_hotpix(self):
        """The hot-pixel map, re-read when its file changes."""
        from photonscript.shared import phd2_store as store
        from photonscript.telescope_agent import guide_hotpix
        p = store.hotpix_path(self.config)
        try:
            mtime = p.stat().st_mtime
        except OSError:
            mtime = None
        if mtime != getattr(self, "_hotpix_mtime", None):
            self._hotpix_mtime = mtime
            self._hotpix = guide_hotpix.load(self.config) if mtime else None
        return getattr(self, "_hotpix", None)

    async def _on_phd2_event(self, event: dict) -> None:
        """Lock events go straight to the guard (D5); never awaits PHD2
        (this runs inside the client's socket reader)."""
        if self.guard is None:
            return
        found = self.guard.feed(event)
        if found and self.phd2.app_state == "Guiding":
            asyncio.get_running_loop().create_task(
                self._guard_act(found, tick=False))

    async def _guard_loop(self):
        while self._running:
            await asyncio.sleep(self.GUARD_TICK_S)
            try:
                await self._guard_tick()
            except Exception as e:  # noqa: BLE001 - never let the guard die
                logger.warning("guard tick errored: %s", e)

    async def _guard_rates_now(self):
        """(RA, Dec) px/s a pulse moves the star now: PHD2's calibration
        rates (px/s at the calibration Dec), RA rescaled by cos Dec."""
        import math
        import time as _t
        if (self._guard_rates is not None
                and _t.monotonic() - self._guard_rates_at < self.GUARD_RATES_EVERY_S):
            return self._guard_rates
        self._guard_rates_at = _t.monotonic()
        try:
            cal = await self.phd2.get_calibration_data()
        except Exception as e:  # noqa: BLE001
            logger.debug("guard: no calibration data (%s)", e)
            return self._guard_rates
        if not cal or not cal.get("calibrated"):
            self._guard_rates = None
            return None
        xr, yr = float(cal.get("xRate") or 0), float(cal.get("yRate") or 0)
        cdec, dec = cal.get("declination"), self.state.mount_dec
        if cdec is not None and dec is not None:
            c0 = math.cos(math.radians(float(cdec)))
            if abs(c0) > 0.05:
                xr *= abs(math.cos(math.radians(float(dec))) / c0)
        self._guard_rates = (xr, yr) if xr and yr else None
        return self._guard_rates

    async def _guard_context(self):
        import time as _t
        from photonscript.telescope_agent import phd2_ops
        from photonscript.telescope_agent.guide_guard import GuardContext
        guiding = self.phd2.app_state == "Guiding"
        return GuardContext(
            frames=self.phd2.recent_frames(1800), app_state=self.phd2.app_state,
            scale=self.phd2.pixel_scale, binning=self.phd2.binning,
            lock=self.phd2.lock_position, at_park=self.state.mount_at_park,
            tracking=self.state.mount_tracking,
            safe=getattr(self, "_last_safe", None),
            armer_active=self._armer_active() if self._armer_state() else None,
            ops_busy=phd2_ops.busy(),
            rates_px_s=await self._guard_rates_now() if guiding else None,
            now=_t.time())

    async def _guard_tick(self):
        """One guard pass: build the context, confirm D1 with PHD2's star
        image when its HFD test trips, act on the verdicts."""
        if self.guard is None:
            return
        if not self.phd2.connected:
            await self._guard_act([], tick=True)   # let open episodes close
            return
        hp = self._load_hotpix()
        if hp is not self.guard.hotpix:
            self.guard.set_hotpix(hp)
        ctx = await self._guard_context()
        if self.guard.wants_star_image(ctx):
            from photonscript.telescope_agent.guide_guard import peak_fraction
            from photonscript.telescope_agent.guide_viability import profile_sanity
            try:
                img = await self.phd2.get_star_image()
                ctx.star_peak_frac = peak_fraction(img)
                prof = profile_sanity(img, int(getattr(
                    self.config, "phd2_guide_full_scale_adu", 65535) or 65535))
                ctx.star_profile_ok = None if prof is None else bool(prof["ok"])  # PS-85 D6
            except Exception as e:  # noqa: BLE001
                logger.debug("guard: get_star_image failed: %s", e)
        await self._guard_act(self.guard.verdicts(ctx), tick=True)
        await self._flip_watch(ctx)

    FLIP_WATCH_S = 180.0

    async def _flip_watch(self, ctx) -> None:
        """PS-92 passive check: after a pier-side change while guiding, judge
        the first 3 min of guiding with the shared response logic. 'not
        moving' is a pulse-path FAIL; Dec 'reversed' alerts with the PS-93
        fix. A later target on the new side re-runs the active test (its
        cache is keyed by pier side)."""
        side = self.state.mount_side_of_pier
        last = getattr(self, "_pier_last", None)
        if side and last and side != last and ctx.app_state in (
                "Guiding", "Calibrating", "LostLock", "Looping", "Stopped"):
            self._flip_at = ctx.now
            logger.info("pier side %s -> %s: watching the next %.0f s of guiding",
                        last, side, self.FLIP_WATCH_S)
        if side:
            self._pier_last = side
        t0 = getattr(self, "_flip_at", None)
        if t0 is None or ctx.app_state != "Guiding":
            return
        frames = [f for f in ctx.frames if f["t"] >= t0 and not f.get("drop")
                  and not f.get("settling")]
        if not frames or frames[-1]["t"] - frames[0]["t"] < self.FLIP_WATCH_S:
            return
        self._flip_at = None
        try:
            from photonscript.shared import phd2_store as store
            from photonscript.telescope_agent import pulse_selftest as ps
        except ImportError:
            return
        verdict, axes = ps.passive_verdict(frames, ctx.rates_px_s, ctx.scale)
        night = store.night_of(self.config)
        if getattr(self, "calmgr", None) is not None:
            # PS-93: Dec runaway alert / flip verified on the calibration
            await self.calmgr.flip_check(frames, ctx.rates_px_s, ctx.scale, side,
                                         verdict)
        ev = {a: {k: axes[a].get(k) for k in ("response", "response_verdict",
                                              "commanded_arcsec_min",
                                              "observed_arcsec_min")}
              for a in axes}
        if verdict == "FAIL":
            bad = [a.upper() for a in ("ra", "dec")
                   if axes[a].get("response_verdict") == "not moving"]
            await ps.record_passive_fail(
                self.config, f"after the meridian flip {', '.join(bad)} pulses "
                "did not move the star", source="post-flip", evidence=ev,
                night=night, pier_side=side)
        elif verdict == "REVERSED":
            await ps.record_passive_fail(
                self.config, "Dec corrections reversed after the flip",
                source="post-flip", evidence=ev, night=night, pier_side=side,
                verdict="REVERSED")
            from photonscript.telescope_agent.phd2_calmanager import flip_alerts
            if flip_alerts(self.config):   # PS-93 phd2_flip_action
                await ps.passive_reversed_alert(
                    self.config, f"response {axes['dec'].get('response')}", night, side)

    async def _guard_act(self, verdicts, tick: bool = True) -> None:
        """Open / update / close episodes, log them, alert once per night,
        and (guard_auto_recover only) recover. D4 on a real star goes to the
        PS-92 pulse-path FAIL record instead."""
        from photonscript.shared import phd2_store as store
        from photonscript.telescope_agent.guide_guard import (
            IMPOSSIBLE, LOW_SNR, NO_CORR, NON_STAR, PULSES)
        now = datetime.utcnow()
        night = store.night_of(self.config, now)
        path = store.guard_path(self.config, night)
        self._live_sync()   # PS-99: no-op while a recovery is running
        auto = bool(self._live_get("guard_auto_recover", False))
        for v in verdicts:
            if v.kind == PULSES:
                await self._guard_pulses_not_moving(v, night)
        for kind in (NON_STAR, IMPOSSIBLE, LOW_SNR, NO_CORR):
            vs = [v for v in verdicts if v.kind == kind]
            ep = self._guard_ep.get(kind)
            if vs and ep is None:
                self._guard_seq += 1
                ep = {"id": f"{night}-{now:%H%M%S}-{self._guard_seq}",
                      "kind": kind, "codes": sorted({v.code for v in vs}),
                      "clean": 0}
                self._guard_ep[kind] = ep
                detail = "; ".join(v.detail for v in vs)
                lock = self.phd2.lock_position
                store.append_jsonl(path, {
                    "event": "open", "id": ep["id"], "t_utc": store.iso_z(now),
                    "kind": kind, "codes": ep["codes"], "detail": detail,
                    "evidence": {v.code: v.evidence for v in vs},
                    "lock": list(lock) if lock else None,
                    "target": self.state.current_target,
                    "app_state": self.phd2.app_state, "observe_only": not auto})
                logger.warning("GUARD %s episode %s: %s", kind, ep["id"], detail)
                if kind == LOW_SNR:
                    # PS-85: guiding on noise; the per-block decision pushes
                    # (once per target per night), so no guard push here
                    await self._lowsnr_switch(vs[0])
                elif kind == NO_CORR:
                    await self._nocorr_alarm(vs, night, now)   # PS-155
                elif not auto:
                    what = ("locked on a non-star (hot pixel or artifact)"
                            if kind == NON_STAR else "guiding in an impossible state")
                    await self._guard_alert(
                        night, f"Guide guard: PHD2 {what} at {now:%H:%M}Z: "
                        f"{detail}. Observe-only tonight (guard_auto_recover "
                        "off): subs in the episode are marked guide_lock "
                        "WARN. Check the PHD2 star profile.")
            elif vs and ep is not None:
                ep["clean"] = 0
                new = sorted(set(ep["codes"]) | {v.code for v in vs})
                if new != ep["codes"]:
                    ep["codes"] = new
                    store.append_jsonl(path, {
                        "event": "update", "id": ep["id"],
                        "t_utc": store.iso_z(now), "codes": new})
            elif tick and ep is not None:
                ep["clean"] += 1
                if ep["clean"] >= self.GUARD_CLOSE_TICKS:
                    store.append_jsonl(path, {
                        "event": "close", "id": ep["id"], "t_utc": store.iso_z(now),
                        "codes": ep["codes"],
                        "reason": f"no verdict for {self.GUARD_CLOSE_TICKS} ticks "
                                  f"(PHD2 {self.phd2.app_state})"})
                    self._guard_ep.pop(kind, None)
            if vs and auto and kind in (NON_STAR, IMPOSSIBLE):
                await self._guard_recover(kind, vs, night, path)

    NOCORR_CAUSES = (
        "Likely causes: the mount driver rejecting PulseGuide (2026-10-06: "
        "TheSky's ASCOM driver failed IsSlewing / PulseGuide on every pulse; "
        "PHD2 debug log 'pulseguide command failed': reconnect the mount in "
        "PHD2, see photonscript guide-recover), Max RA / Dec duration 0 (Brain > "
        "Algorithms), mount guide output off (Advanced Settings > Guiding > "
        "Shared Parameters: Enable mount guide output), or guiding paused.")

    async def _nocorr_alarm(self, vs, night: str, now) -> None:
        """PS-155 guard D7 / D8: PHD2 reports Guiding but the star is not
        being corrected. One priority push per night (key nocorr-<night>),
        a run event, then the PS-156 unguided fallback decides (mode alert /
        auto; it pushes on its own). Never raises."""
        from photonscript.shared import phd2_store as store
        from photonscript.shared.pushover import record
        detail = " ".join(v.detail for v in vs)
        msg = (f"PHD2 is guiding but not correcting ({now:%H:%M}Z, "
               f"{self.state.current_target or 'no target'}): {detail} "
               + self.NOCORR_CAUSES)
        try:
            from photonscript.shared.night_events import events_path
            store.append_jsonl(events_path(self.config, night), {
                "t": store.iso_z(now), "rig": "rc16", "src": "phd2",
                "kind": "no_corrections", "value": ",".join(v.code for v in vs),
                "detail": detail, "evidence": {v.code: v.evidence for v in vs}})
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-155 run event not written: %s", e)
        try:
            if store.alert_once(self.config, f"nocorr-{night}"):
                await notify(self.config, msg, title="PhotonScript PHD2 not correcting",
                             priority=1, kind="act")
            else:
                record(self.config, msg, title="PhotonScript PHD2 not correcting",
                       priority=1, reason="nocorr-once-per-night")
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-155 page failed: %s", e)
        try:
            from photonscript.scheduler.armer import request_guide_fallback
            await request_guide_fallback(self.config, f"guard {vs[0].code}: "
                                         "PHD2 guiding but not correcting",
                                         source=f"guard {vs[0].code}")
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-156 fallback request failed: %s", e)

    # PS-167: PHD2's debug log says the mount driver refused a guide pulse
    PULSE_REFUSAL_TICK_S = 30.0

    async def _pulse_refusal_loop(self):
        """Tail PHD2's debug log (read only) and page once per night when the
        mount driver refuses guide pulses (pulse_refusal_watch). Never lets
        an error end the loop."""
        from photonscript.telescope_agent.pulse_refusal_watch import PulseRefusalWatch
        watch = PulseRefusalWatch(self.config)
        while self._running:
            await asyncio.sleep(self.PULSE_REFUSAL_TICK_S)
            try:
                hit = await asyncio.to_thread(watch.poll)
                if hit:
                    await self._pulse_refusal_alarm(hit)
            except Exception as e:  # noqa: BLE001
                logger.warning("pulse-refusal watch errored: %s", e)

    async def _pulse_refusal_alarm(self, hit: dict) -> None:
        """One priority-1 page per night (key pulserefused-<night>) with the
        exact error and the operator fix, plus a run event pulse_refused.
        Nothing is commanded: recovery is `photonscript guide-recover`, run
        by the operator. Never raises."""
        from photonscript.shared import phd2_store as store
        from photonscript.shared.pushover import record
        from photonscript.telescope_agent.pulse_refusal_watch import page_text
        night, s = hit["night"], hit["summary"]
        target = getattr(getattr(self, "state", None), "current_target", None)
        msg = page_text(hit, target)
        logger.warning("PHD2 pulse refused: %s", msg)
        try:
            from photonscript.shared.night_events import events_path
            store.append_jsonl(events_path(self.config, night), {
                "t": hit.get("t_utc"), "rig": "rc16", "src": "phd2",
                "kind": "pulse_refused", "value": hit["cause"],
                "detail": s.get("first_error"), "file": hit.get("file"),
                "evidence": {k: s.get(k) for k in (
                    "refusals", "members", "first_error_at", "mount_connected_at",
                    "hresult", "silenced")}})
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-167 run event not written: %s", e)
        title = "PhotonScript PHD2 mount refuses pulses"
        try:
            if store.alert_once(self.config, f"pulserefused-{night}"):
                await notify(self.config, msg, title=title, priority=1, kind="act")
            else:
                record(self.config, msg, title=title, priority=1,
                       reason="pulserefused-once-per-night")
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-167 page failed: %s", e)

    async def _lowsnr_switch(self, verdict) -> None:
        """PS-85 guard D6: PHD2 is guiding on noise. guide_block_mode auto:
        stop PHD2 (never keep guiding on noise) and ask the armer to run this
        target's current filter block unguided. observe: the decision is only
        recorded and pushed (once per target per night). Never raises."""
        try:
            from photonscript.scheduler.armer import request_block_unguided
            from photonscript.scheduler.guide_blocks import block_mode
            mode = block_mode(self.config)
            if mode == "off":
                return
            ctx = self._tuner_context()
            target, filt = ctx.get("target"), ctx.get("filter")
            if mode == "auto":
                from photonscript.telescope_agent import phd2_ops
                try:
                    async with phd2_ops.hold("blocks"):
                        await self.phd2.stop_capture()
                except Exception as e:  # noqa: BLE001
                    logger.warning("PS-85: stop guiding on noise failed: %s", e)
            if getattr(self, "viability", None) is not None and target and filt:
                self.viability.forget(target, filt)
            if target and filt:
                await request_block_unguided(self.config, target, filt,
                                             f"guard D6: {verdict.detail}",
                                             source="guard D6",
                                             evidence=verdict.evidence)
        except Exception as e:  # noqa: BLE001
            logger.warning("PS-85 low-SNR switch failed: %s", e)

    async def _guard_recover(self, kind, vs, night, path) -> None:
        """PS-99: holds the config latch for the whole recovery, so a
        guard_on_fail saved mid-recovery applies to the next one."""
        self._guard_recovering = getattr(self, "_guard_recovering", 0) + 1
        try:
            await self._guard_recover_step(kind, vs, night, path)
        finally:
            self._guard_recovering -= 1

    async def _guard_recover_step(self, kind, vs, night, path) -> None:
        from photonscript.shared import phd2_store as store
        from photonscript.telescope_agent import guard_recovery as gr
        from photonscript.telescope_agent.guide_guard import IMPOSSIBLE
        ep = self._guard_ep.get(kind) or {}
        if kind == IMPOSSIBLE:
            res = await gr.stop_impossible(self.phd2)
        else:
            res = await gr.recover(
                self.phd2, self.config, self._hotpix,
                target=self.state.current_target or "?", cap=self._guard_cap,
                slewing=self.state.mount_slewing,
                flip_running=getattr(self, "_flip_running", False))
        rec = {"event": "recovery", "id": ep.get("id"),
               "t_utc": store.iso_z(datetime.utcnow())}
        if res.get("skipped"):
            # log a skip once per reason, not every tick
            if res["skipped"] != getattr(self, "_guard_skip_note", None):
                self._guard_skip_note = res["skipped"]
                store.append_jsonl(path, dict(rec, ok=None, detail=res["skipped"],
                                              steps=[]))
            return
        self._guard_skip_note = None
        store.append_jsonl(path, dict(rec, ok=res.get("ok"),
                                      detail=res.get("detail"),
                                      steps=res.get("steps")))
        if res.get("ok"):
            logger.warning("GUARD recovery ok: %s", res.get("detail"))
            return
        reason = (f"guard recovery failed ({res.get('detail')}) after "
                  + ", ".join(v.code for v in vs))
        await self._guard_alert(night, f"Guide guard: {reason}. Guiding is not "
                                "on a real star; subs are marked guide_lock WARN.")
        if str(self._live_get("guard_on_fail", "alert")).lower() == "unguided":
            from photonscript.scheduler.armer import request_fallback_unguided
            await request_fallback_unguided(self.config, reason)

    async def _guard_alert(self, night: str, msg: str) -> None:
        """One guard Pushover per night (key guard-<night>); the rest are
        audited only."""
        from photonscript.shared import phd2_store as store
        from photonscript.shared.pushover import record
        if store.alert_once(self.config, f"guard-{night}"):
            await notify(self.config, msg, title="PhotonScript guide guard",
                         priority=1, kind="act")
        else:
            record(self.config, msg, title="PhotonScript guide guard",
                   priority=1, reason="guard-once-per-night")

    async def _guard_pulses_not_moving(self, verdict, night: str) -> None:
        """D4 on a real star: the pulse path, not the star (PS-92 FAIL)."""
        try:
            from photonscript.telescope_agent.pulse_selftest import record_passive_fail
        except ImportError:  # PS-92 not present
            logger.warning("GUARD D4 (pulses not moving): %s", verdict.detail)
            return
        await record_passive_fail(self.config, verdict.detail, source="guard D4",
                                  evidence=verdict.evidence, night=night,
                                  pier_side=self.state.mount_side_of_pier)

    def _guide_lock_for(self, start, exp_s, guide_state) -> str | None:
        """PS-91 grading input: 'non-star' when a guard non-star episode
        overlaps the exposure, 'star' when guided with the guard watching,
        None otherwise (no guard on this rig, or not guiding)."""
        if (getattr(self, "rig", "rc16") != "rc16" or start is None
                or not getattr(self.config, "guard_enabled", True)):
            return None
        try:
            from photonscript.shared import phd2_store as store
            end = start + timedelta(seconds=float(exp_s or 0))
            wins = store.nonstar_windows(self.config,
                                         store.night_of(self.config, start),
                                         now=datetime.utcnow())
            if any(a < end and b > start for a, b in wins):
                return "non-star"
        except Exception as e:  # noqa: BLE001
            logger.debug("guide lock lookup skipped: %s", e)
            return None
        return "star" if guide_state in ("guiding", "settling") else None

    def _guide_rms_for(self, start, exp_s) -> dict:
        """The sub's own guide RMS (phd2_client.window_rms over the frames
        between the exposure start and end). No start, no PHD2 frames in the
        window or no pixel scale: rms_arcsec None. Never raises."""
        out = {"rms_arcsec": None, "frames": 0, "drops": 0}
        if start is None:
            return out
        try:
            from datetime import timezone

            from photonscript.shared.guider import uses_phd2
            if not uses_phd2(self.config):   # PS-296: NINA guider samples
                from photonscript.shared.guider import window_rms as nina_rms
                t0 = (start.replace(tzinfo=timezone.utc).timestamp()
                      if start.tzinfo is None else start.timestamp())
                return nina_rms(getattr(self, "_nina_guide_samples", None),
                                t0, t0 + float(exp_s or 0))
            from photonscript.telescope_agent.phd2_client import window_rms
            t0 = start.replace(tzinfo=timezone.utc).timestamp()                 if start.tzinfo is None else start.timestamp()
            t1 = t0 + float(exp_s or 0)
            return window_rms(self.phd2.recent_frames(), t0, t1,
                              self.phd2.pixel_scale)
        except Exception as e:  # noqa: BLE001
            logger.debug("sub guide RMS skipped: %s", e)
            return out

    def _nocorr_for(self, start, exp_s) -> bool:
        """PS-165 grading input: did a PHD2 no-corrections episode (PS-155)
        overlap this exposure? Both rigs: the Piggy-600 rides the same
        mount. Never raises."""
        if start is None:
            return False
        try:
            from photonscript.shared import phd2_store as store
            wins = store.nocorr_windows(self.config,
                                        store.night_of(self.config, start),
                                        now=datetime.utcnow())
            return store.in_windows(wins, start, exp_s)
        except Exception as e:  # noqa: BLE001
            logger.debug("no-corrections lookup skipped: %s", e)
            return False

    async def _file_watch_loop(self):
        """Watch the image output directory for new FITS/TIFF files.

        Uses polling on Windows since watchdog may need additional setup.
        """
        seen_files: set[str] = set()
        exts = (".fits", ".fit", ".tif", ".tiff", ".xisf")

        def _scan():
            # NINA nests output in date/target/LIGHT subfolders — walk the tree
            return [f for ext in exts
                    for f in self._watch_dir.rglob(f"*{ext}")]

        # PS-55: the tree walk runs in a worker thread. On the scope PC a
        # night folder with thousands of subs took 5 s per rglob on the loop
        # (stalls.log 2026-10-31), holding the API, armer and agents.
        def _scan_if_exists():
            return _scan() if self._watch_dir.exists() else None

        # Initialize with existing files
        for f in await asyncio.to_thread(_scan_if_exists) or []:
            seen_files.add(str(f))

        while self._running:
            try:
                found = await asyncio.to_thread(_scan_if_exists)
                if found is None:
                    await asyncio.sleep(10)
                    continue

                for f in found:
                    fpath = str(f)
                    if fpath in seen_files:
                        continue

                    # Wait for file to finish writing
                    await asyncio.sleep(2)
                    size1 = f.stat().st_size
                    await asyncio.sleep(1)
                    size2 = f.stat().st_size
                    if size1 != size2:
                        continue  # Still being written

                    seen_files.add(fpath)
                    await self._process_new_image(f)

            except Exception as e:
                logger.error("File watch error: %s", e)

            await asyncio.sleep(3)

    @staticmethod
    def _canonical_capture_name(name) -> str:
        """PS-78: the target a live name refers to, '' when it names none.
        NINA's running container ("Heart Nebula imaging (repeats while safe
        and up)_Container") maps to "Heart Nebula"; a structural loop such as
        the Piggy-600's OSC_LIGHT_LOOP_Container maps to '' so the header
        match / plan rule / dawn correlation name the sub instead."""
        try:
            from photonscript.shared.target_names import canonical_target
            return canonical_target(name) or ""
        except Exception as e:  # noqa: BLE001
            logger.debug("target canonicalize skipped: %s", e)
            s = str(name or "").strip()
            return "" if s == "?" else s

    async def _process_new_image(self, file_path: Path):
        """Process a newly captured image — validate quality and report."""
        # Calibration frames (darks/flats/bias) are inventoried by the
        # calibration panel, not graded as lights: skip by folder or header
        _CAL_DIRS = {"DARK", "DARKS", "FLAT", "FLATS", "BIAS", "BIASES",
                     "SNAPSHOT"}
        if any(p.upper() in _CAL_DIRS for p in file_path.parts):
            return
        hdr = {}
        try:
            from astropy.io import fits as _fits
            hdr = dict(_fits.getheader(file_path))
            imagetyp = str(hdr.get("IMAGETYP", "LIGHT")).strip().upper()
            if imagetyp and "LIGHT" not in imagetyp:
                logger.debug("Skipping %s frame: %s", imagetyp,
                             file_path.name)
                return
        except Exception:  # noqa: BLE001 — unreadable yet; let grading retry
            pass
        logger.info("New image detected: %s", file_path.name)

        # Metadata: FITS header first (authoritative), filename fallback.
        # NINA's current pattern is <date>_<time>__<F>_<exp>.00s_<idx>;
        # the old split('_') read the TIME token as the filter and the empty
        # token as the exposure, so every live record since 2026-07-28 was
        # logged as L / 300s / target=<date>  (2026-09-04 lesson).
        import re as _re
        stem = file_path.stem
        filter_str = str(hdr.get("FILTER") or "").strip()
        if not filter_str:
            m = _re.search(r"__([A-Za-z][A-Za-z0-9]*)_", stem)
            filter_str = m.group(1) if m else "L"
        # NINA profile filter name (e.g. 'H') -> canonical (Ha)
        filter_str = self.config.reverse_filter_map().get(filter_str, filter_str)
        try:
            filter_type = FilterType(filter_str)
        except ValueError:
            filter_type = FilterType.LUMINANCE

        try:
            exposure_seconds = float(hdr.get("EXPTIME") or 0)
        except (TypeError, ValueError):
            exposure_seconds = 0.0
        if not exposure_seconds:
            m = _re.search(r"_(\d+(?:\.\d+)?)s", stem)
            exposure_seconds = float(m.group(1)) if m else 300.0

        target_name = str(hdr.get("OBJECT") or "").strip()
        object_in_header = bool(target_name)
        target_name = self._canonical_capture_name(target_name)  # PS-78
        if not target_name:
            tok = stem.split("_")[0]
            if not _re.match(r"^\d{4}-\d{2}-\d{2}$", tok):
                target_name = tok
        if not target_name:
            # NINA knows the active target even when it doesn't stamp OBJECT —
            # the poll loop keeps it in state.current_target (the 2026-09-11
            # donut night logged 11 subs as '?' with a live target the whole
            # time). Trust it as the primary fallback.
            live = self._canonical_capture_name(  # PS-78: not the container
                getattr(self.state, "current_target", ""))
            if live and live != "?":
                target_name = live
        if not target_name:
            # PS-51: the mount's RA/DEC is in every RC16 header; match it to a
            # campaign target now, so the sub is named from the first moment
            # (a 2-target night used to log every sub as '?'). Piggy-600
            # frames carry no coordinates and fall through to the plan rule /
            # the dawn time-correlation pass.
            try:
                from photonscript.scheduler.identify import target_from_header
                hit = target_from_header(self.config, hdr)
                if hit:
                    target_name = hit
            except Exception as e:  # noqa: BLE001
                logger.debug("header target match skipped: %s", e)
        if not target_name:
            # unambiguous if the night's plan has exactly one target
            try:
                from photonscript.scheduler.runs import _plan_target_names
                date_tok = next((p for p in file_path.parts
                                 if _re.match(r"^\d{4}-\d{2}-\d{2}$", p)), None)
                if date_tok:
                    names = _plan_target_names(self.config, date_tok)
                    if len(names) == 1:
                        target_name = names[0]
            except Exception:  # noqa: BLE001
                pass
        if not target_name:
            target_name = "?"

        # Stamp the resolved name back into the FITS OBJECT header when NINA
        # left it blank, so downstream tools (PixInsight, identify, the runs
        # page) carry the target instead of '?'. Never overwrites an existing
        # OBJECT; entirely best-effort.
        if (target_name != "?" and not object_in_header
                and getattr(self.config, "stamp_fits_object", True)):
            try:
                from photonscript.shared.fits_object import stamp_object
                stamp_object(file_path, target_name)
            except Exception as e:  # noqa: BLE001
                logger.debug("OBJECT stamp skipped for %s: %s",
                             file_path.name, e)

        # PS-21: measure, then grade ONCE with the full context through
        # shared.qa_rules.evaluate, the same rules the backfill grader uses
        # (frame metrics + sensor temp vs the configured setpoint + guiding
        # snapshot + PS-71 roof-closed / parked signatures + night medians).
        quality = validate_image(str(file_path), self.config, rig=self.rig)
        _g = self.state.guiding
        # GuidingState is a str Enum: str() gives 'GuidingState.GUIDING', so
        # the old str(...).lower() in ("guiding", ...) test never matched and
        # the live RMS gate never ran. Compare the enum value.
        _gs = getattr(_g, "state", "")
        guide_state = str(getattr(_gs, "value", _gs) or "").lower()
        # The piggyback is a one-shot-color rig: record its filter as OSC
        # regardless of NINA's (empty/L) filter token.
        rec_filter = "OSC" if self.rig != "rc16" else filter_type.value
        night = rel_in_night = None
        try:
            watch = Path(self.config.image_watch_dir)
            rel = file_path.relative_to(watch)
            night = rel.parts[0] if rel.parts and \
                rel.parts[0][:2] == "20" else datetime.utcnow().strftime("%Y-%m-%d")
            # PS-147: "/" separators (the subs log's canonical form)
            rel_in_night = Path(*rel.parts[1:]).as_posix() \
                if len(rel.parts) > 1 else file_path.name
        except ValueError:
            pass
        from photonscript.shared import qa_rules
        from photonscript.shared.rigs import light_epoch_fields
        from photonscript.telescope_agent.image_validator import image_metrics
        start = wins = None
        try:  # PS-71 inputs: exposure start + UNSAFE safety-monitor windows
            from photonscript.shared.qa_signatures import exposure_start
            from photonscript.shared.safety_history import unsafe_windows
            start = exposure_start(hdr.get("DATE-OBS"),
                                   datetime.utcnow(), exposure_seconds)
            if start is not None:
                wins, _src = unsafe_windows(
                    self.config, start,
                    start + timedelta(seconds=exposure_seconds or 0))
        except Exception as e:  # noqa: BLE001 - never lose a sub over this
            logger.warning("safety history skipped for %s: %s",
                           file_path.name, e)
        night_ctx = None
        if night:
            try:  # night medians so far for this rig + target + filter
                from photonscript.scheduler.runs import _load_subs
                key = (self.rig, target_name, rec_filter)
                night_ctx = qa_rules.night_context(
                    [r for r in _load_subs(self.config, night)
                     if qa_rules.group_key(r) == key]).get(key)
            except Exception as e:  # noqa: BLE001
                logger.debug("night context skipped: %s", e)
        # PS-70: only an arcsec RMS is judged (None without the guide pixel
        # scale). 2026-10-13: from the guide frames inside THIS exposure
        # only, else None (the rolling snapshot kept the last sample while
        # PHD2 was stopped or lost the star: 34.84" on every 10-12 sub)
        _win = self._guide_rms_for(start, exposure_seconds)
        quality.tracking_rms_arcsec = _win["rms_arcsec"]
        guide_lock = self._guide_lock_for(start, exposure_seconds, guide_state)
        nocorr = self._nocorr_for(start, exposure_seconds)   # PS-165
        point = self._sub_pointing(hdr, start, exposure_seconds, target_name)
        slew = self._slew_straddle(start, exposure_seconds, night)
        metrics = image_metrics(quality)
        # target core clipped (shared.core_sat): a small cutout of the FITS
        from photonscript.shared.core_sat import sub_core
        core = sub_core(self.config, self.rig, file_path, hdr or None,
                        target_name, night=night, rel_file=rel_in_night)
        metrics.update(core_sat_px=core.get("core_sat_px"),
                       core_peak_adu=core.get("core_peak_adu"))
        metrics.update(exp_s=exposure_seconds,
                       ccd_temp=self.state.camera_temp_c,
                       set_temp=hdr.get("SET-TEMP"),
                       guide_rms=quality.tracking_rms_arcsec,
                       guide_state=guide_state, guide_lock=guide_lock,
                       guide_nocorr=nocorr or None,
                       pointing_offset_arcmin=point.get("off_target_arcmin"),
                       pointing_note=point.get("note"),
                       pointing_src=point.get("src"),
                       slew_overlap_s=slew.get("overlap_s"),
                       slew_note=slew.get("note"))
        # focuser position 0 = disconnected or frozen (2026-10-08 RC16 EAF):
        # the header FOCPOS and the poll loop's live read, both judged
        from photonscript.shared.optics_state import optics_fields
        focpos = optics_fields(hdr)["focpos"]
        live_pos = self._focuser_live_pos()
        metrics.update(focpos=focpos, focuser_live_pos=live_pos)
        card = qa_rules.evaluate(metrics, qa_rules.context(
            self.config, self.rig, target_name, rec_filter, night=night_ctx,
            unsafe_windows=wins, start_utc=start,
            image_type=str(hdr.get("IMAGETYP") or "LIGHT")))
        quality.passed_qa = card.passed
        quality.rejection_reason = card.reason
        qa_flag = card.qa_flag

        # Create image record
        image = CapturedImage(
            id=str(uuid4()),
            project_id="",  # Will be matched by scheduler
            filename=file_path.name,
            file_path=str(file_path),
            file_size_bytes=file_path.stat().st_size,
            target_name=target_name,
            filter_type=filter_type,
            exposure_seconds=exposure_seconds,
            camera_temp_c=self.state.camera_temp_c,
            status=ImageStatus.VALIDATED if quality.passed_qa else ImageStatus.REJECTED,
            quality=quality,
        )

        self.state.images_captured_tonight += 1
        self.state.last_image = image
        self.state.current_filter = filter_type

        # Persist per-sub record for the Imaging Runs page (night = local
        # date folder NINA used, i.e. the parent date directory if present)
        try:
            from photonscript.scheduler.runs import append_sub_record
            from photonscript.shared.sub_time import window_fields
            from photonscript.shared.optics_state import optics_fields
            if night is None:
                raise ValueError(f"{file_path} is not under image_watch_dir")
            rec = {
                "rig": self.rig,
                "file": rel_in_night, "abs_path": str(file_path),
                "time": datetime.utcnow().isoformat() + "Z",
                # PS-162: the exposure window (DATE-OBS based); `time`
                # above stays the processing time for compatibility
                **window_fields(start, exposure_seconds),
                # PS-164: focuser position / rotator angle from the header
                **optics_fields(hdr),
                # the poll loop's focuser read at grading (0 rejects)
                "focuser_live_pos": live_pos,
                "target": target_name, "filter": rec_filter,
                # PS-152: a test / calibration sub, kept out of medians
                **({"test": True} if qa_rules.is_test_record(
                    {"target": target_name}) else {}),
                # 2026-10-24: a TPoint mapping / autocal frame is never a target
                **qa_rules.calibration_run_fields(target_name),
                "exp_s": exposure_seconds,
                "ccd_temp": self.state.camera_temp_c,
                "hfr": quality.hfr_pixels, "fwhm_arcsec": quality.fwhm_arcsec,
                "stars": quality.star_count, "ecc": quality.eccentricity,
                # PS-94: 2x2-binned measure (RC16), both ecc in sqrt form
                "ecc_bin": quality.ecc_bin, "hfr_bin": quality.hfr_bin_px,
                "ecc_def": "sqrt(1-(b/a)^2)",
                # PS-83: measured by shared.star_measure (both graders)
                "measure_v": MEASURE_VERSION,
                # PS-146: what the judged ecc / FWHM came from
                **(quality.shape or {}),
                "background": quality.background_adu,
                # PS-21: measured inputs live grading used to drop
                "noise": quality.noise_adu,
                "setpoint_c": card.thresholds.get("setpoint_c"),
                "set_temp": hdr.get("SET-TEMP"),
                **light_epoch_fields(hdr),  # PS-122: dark epoch
                "guide_rms": (round(quality.tracking_rms_arcsec, 3)
                              if quality.tracking_rms_arcsec is not None
                              else None),
                # the guided frames inside the exposure the RMS came from
                "guide_rms_frames": _win["frames"],
                "guide_state": guide_state or None,
                "guide_lock": guide_lock,
                **({"guide_nocorr": True} if nocorr else {}),   # PS-165
                "corner_spread": quality.corner_spread,
                "clipped_pct": quality.clipped_pct,
                "sat_stars_pct": quality.sat_star_pct,
                "swamp": quality.swamp_factor,
                "exposure": quality.exposure_flag,
                # PS-117 (b): sky rate + read-noise penalty (light budget)
                "sky_adu": quality.sky_adu, "sky_e_s": quality.sky_e_s,
                "sky_e_s_ch": quality.sky_e_s_ch,
                "rn_penalty_pct": quality.rn_penalty_pct,
                # PS-108: full-resolution pixel counts + background spread
                "sat_px": quality.sat_px, "sat_px_pct": quality.sat_px_pct,
                "zero_px": quality.zero_px, "zero_px_pct": quality.zero_px_pct,
                "max_adu": quality.max_adu, "sat_adu": quality.sat_adu,
                "bg_median": quality.bg_median, "bg_mad": quality.bg_mad,
                # target core: core_sat_px, core_peak_adu, core_p999, ...
                **core,
                # PS-67: offset from the named target (sidecar has the rest)
                "pointing_offset_arcmin": point.get("off_target_arcmin"),
                "pointing_note": point.get("note"),
                "pointing_src": point.get("src"),   # PS-107
            }
            if slew:   # PS-13: rigs riding the RC16 mount only
                rec.update(slew_overlap_s=slew.get("overlap_s"),
                           slew_note=slew.get("note"))
            try:  # sub doctor: the trail axis of the stars (PS-95 axial stats)
                from photonscript.scheduler.sub_doctor import elongation
                el = elongation(quality.star_table)
                if el:
                    rec.update(elong_axis_deg=el.get("axis_deg"),
                               elong_r=el.get("R"),
                               elong_tang=el.get("tangential_frac"))
            except Exception as ee:  # noqa: BLE001
                logger.debug("elongation skipped: %s", ee)
            # passed_qa, reason, qa_flag, scorecard, auto_verdict,
            # auto_reason, drivers (+ reviewed / review_source when all green)
            rec.update(card.record_fields())
            append_sub_record(self.config, night, rec)
            try:  # PS-67: where the sub was pointing (runs/<night>_pointing.jsonl)
                from photonscript.shared.pointing import append_record
                if point.get("src") is not None or point.get("target"):
                    append_record(self.config, night,
                                  {**point, "file": rel_in_night})
            except Exception as pe:  # noqa: BLE001
                logger.debug("pointing record skipped: %s", pe)
            try:  # PS-80: the stars behind the medians, for the overlay
                from photonscript.shared.star_table import write as _w_stars
                _w_stars(self.config, night, rel_in_night, quality.star_table,
                         rig=self.rig)
            except Exception as se:  # noqa: BLE001
                logger.debug("star sidecar skipped: %s", se)
            # Pre-warm the runs-grid thumbnail (w=264) so the Runs page never
            # blocks generating it on first view. The RC16 gets this in the
            # backfill grade; the piggyback is graded live here, so warm it now.
            # Best-effort and nested so a thumbnail miss never drops the record.
            try:
                from photonscript.scheduler.runs import (
                    thumbnail, PREWARM_THUMB_WIDTH)
                thumbnail(self.config, night, rel_in_night,
                          width=PREWARM_THUMB_WIDTH, annotate=False,
                          fill_prewarm=True)
            except Exception as te:  # noqa: BLE001
                logger.debug("thumb pre-warm skipped: %s", te)
            try:  # PS-212: first light per rig, RC16 target switches (story)
                from photonscript.scheduler import night_story
                await night_story.after_sub(self.config, night, rec,
                                            rig=getattr(self, "rig", "rc16"))
            except Exception as ne:  # noqa: BLE001
                logger.debug("night story after sub skipped: %s", ne)
        except Exception as e:  # noqa: BLE001
            # A failed sub-record write means this exposure silently never
            # reaches the runs page, library, or transfer funnel — a real
            # imaging loss, not a cosmetic miss. Surface it loudly (was DEBUG).
            self._sub_write_failures = getattr(self, "_sub_write_failures", 0) + 1
            logger.error("Sub record append FAILED (%s) — sub %s NOT recorded; "
                         "it will be missing from the runs page and library",
                         e, locals().get("rel_in_night", "?"))

        # Sub doctor: why the last subs were bad and what to do (one push per
        # cause per rig per night; opt-in remedies). Never costs the sub.
        if night and (not quality.passed_qa
                      or getattr(self, "_sd_active", False)):
            try:
                from photonscript.telescope_agent.sub_doctor_live import after_sub
                self._sd_active = bool(await after_sub(self, night))
            except Exception as de:  # noqa: BLE001
                logger.warning("sub doctor errored: %s", de)

        # Nanny: consecutive rejects mean something systemic (clouds, dew,
        # focus loss, tracking) — a single bad sub is just a bad sub.
        # PS-148: through-focus optics-test subs are defocused on purpose;
        # PS-152: unguided tracking-test rungs are expected to fail too. Test
        # and calibration subs neither count toward nor reset the streak.
        # 2026-10-25: an unguided moon-fill carrier's RC16 subs are expected
        # to be rejected (carrier_quiet): neither counted nor reset, so no
        # NANNY severe and no auto abort that would cost the Piggy-600 its
        # pointing.
        from photonscript.shared.target_names import is_test_target
        if is_test_target(target_name):
            pass
        elif self._carrier_sub(target_name, night):
            pass
        elif quality.passed_qa:
            self._consecutive_rejects = 0
        else:
            self._consecutive_rejects += 1
            if self._consecutive_rejects >= self.config.consecutive_reject_limit:
                await self._escalate(
                    f"rejects-{datetime.utcnow():%Y%m%d%H}",
                    f"{self._consecutive_rejects} consecutive rejected subs "
                    f"(last: {quality.rejection_reason})",
                    severe=True,
                )

        # Collimation/tilt watch (RC16): corner FWHM spread trending high.
        # PS-95: off by default (optics_corner_alert); the persistent
        # tilt/collimation finding from the nightly optics report replaces it.
        if (getattr(self.config, "optics_corner_alert", False)
                and quality.corner_spread is not None
                and quality.corner_spread > self.config.quality_corner_spread_max):
            await self._escalate(
                f"corners-{datetime.utcnow():%Y%m%d}",  # at most daily
                f"Corner FWHM spread {quality.corner_spread:.2f} exceeds "
                f"{self.config.quality_corner_spread_max:.2f} — check collimation/tilt",
            )

        # Report to scheduler
        await self.bus.publish(AgentMessage(
            sender=AgentRole.TELESCOPE,
            recipient=AgentRole.SCHEDULER,
            msg_type="image_captured",
            payload=image.model_dump(mode="json"),
        ))

        # Report quality
        qa_status = "PASS" if quality.passed_qa else f"REJECT ({quality.rejection_reason})"
        logger.info(
            "Image %s: FWHM=%.1f\" HFR=%.1fpx Stars=%d Ecc=%.2f — %s",
            file_path.name, quality.fwhm_arcsec or 0, quality.hfr_pixels or 0,
            quality.star_count, quality.eccentricity or 0, qa_status,
        )

        await self.bus.publish(AgentMessage(
            sender=AgentRole.TELESCOPE,
            recipient=AgentRole.LIBRARIAN,
            msg_type="image_quality_report",
            payload={
                "image_id": image.id,
                "file_path": str(file_path),
                "passed_qa": quality.passed_qa,
                "quality": quality.model_dump(mode="json"),
            },
        ))

    def _carrier_sub(self, target_name, night) -> bool:
        """This rig is the RC16 and the sub is on an unguided moon-fill
        carrier (scheduler/carrier_quiet.py). Never raises."""
        if getattr(self, "rig", "rc16") != "rc16":
            return False
        try:
            from photonscript.scheduler.carrier_quiet import carrier_for
            return carrier_for(self.config, target=target_name,
                               night=night or None) is not None
        except Exception:  # noqa: BLE001
            return False

    def _slew_straddle(self, start, exp_s, night) -> dict:
        """PS-13: did this sub expose through an RC16 move? Only for a rig
        riding the RC16 mount (its NINA has no mount). The mount log the RC16
        agent writes, else the night's RC16 frames so far (header RA/Dec).
        The dawn pass (slew_gate.night_pass) re-judges it with the whole
        night. Never raises: {} = not judged (the check skips)."""
        try:
            from photonscript.shared.rigs import rig_devices
            if start is None or "mount" in rig_devices(getattr(self, "rig", "rc16")):
                return {}
            from photonscript.scheduler.slew_gate import NightWindows
            from photonscript.shared import mount_log
            from photonscript.shared.phd2_store import night_of
            lines = mount_log.load(self.config, night_of(self.config, start))
            recs = None
            if night:   # RC16 frames are read only when the log misses it
                from photonscript.scheduler.runs import _load_subs
                recs = _load_subs(self.config, night)
            nw = NightWindows(self.config, lines=lines, records=recs)
            a = nw.assess(start, start + timedelta(seconds=float(exp_s or 0)))
            return a if a.get("overlap_s") is not None else {}
        except Exception as e:  # noqa: BLE001 - never lose a sub over this
            logger.debug("slew straddle skipped: %s", e)
            return {}

    def _sub_pointing(self, hdr: dict, start, exp_s, target) -> dict:
        """PS-67: this sub's pointing record and target offset. RC16 from its
        header; the Piggy-600 (no coordinates in its frames) from the mount
        log the RC16 agent writes. Never raises: {} when unknown."""
        try:
            from photonscript.shared import pointing
            lines = None
            if pointing.from_header(hdr) is None and start is not None:
                from photonscript.shared import mount_log
                from photonscript.shared.phd2_store import night_of
                lines = mount_log.load(self.config, night_of(self.config, start))
            rig = getattr(self, "rig", "rc16")
            prev = getattr(self, "_last_pointing", {}) or {}
            rec = pointing.sub_pointing(self.config, rig, hdr, start, exp_s,
                                        target, mount_lines=lines, prev=prev)
            self._last_pointing = rec
            return rec
        except Exception as e:  # noqa: BLE001 - never lose a sub over this
            logger.debug("pointing skipped: %s", e)
            return {}

    async def _state_broadcast_loop(self):
        """Periodically broadcast telescope state to the scheduler."""
        while self._running:
            await self.bus.publish(AgentMessage(
                sender=AgentRole.TELESCOPE,
                recipient=AgentRole.SCHEDULER,
                msg_type="telescope_state_update",
                payload=self.state.model_dump(mode="json"),
            ))
            await asyncio.sleep(10)

    async def _on_command(self, msg: AgentMessage):
        """Handle commands from the scheduler."""
        if msg.recipient != AgentRole.TELESCOPE:
            return

        action = msg.payload.get("action")
        logger.info("Received command: %s", action)

        if action == "start_sequence":
            file_path = msg.payload.get("sequence_file")
            if file_path:
                await self.nina.load_sequence(file_path)
                await self.nina.start_sequence()

        elif action == "stop_sequence":
            await self.nina.stop_sequence()

        elif action in ("start_guiding", "stop_guiding", "dither"):
            if getattr(self, "rig", "rc16") != "rc16":
                return    # PHD2 is the RC16 agent's (read-only view here)
            # PS-91: these now go through call(), so a refusal raises
            try:
                await getattr(self.phd2, action)()
            except Exception as e:  # noqa: BLE001
                logger.warning("PHD2 %s failed: %s", action, e)
